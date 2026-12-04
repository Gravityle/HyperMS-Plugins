"""Bounded 115 offline task lifecycle adapter (list / submit / delete / clear)."""
from __future__ import annotations

import asyncio
import json
import math
import re
import unicodedata

import httpx

from hms.sdk.v1.drives import (
    OfflineCookieExpired,
    OfflineInputError,
    OfflineRejected,
    OfflineUncertain,
)

from . import rsa as p115_rsa
from .transfer import (
    CLOSE_TIMEOUT_SECONDS,
    MAX_RESPONSE_BYTES,
    REQUEST_TIMEOUT_SECONDS,
    _close,
    _pairs,
    _text,
)

ENDPOINT = "https://lixian.115.com/lixianssp/?ac=add_task_urls"
TASK_LISTS_ENDPOINT = "https://lixian.115.com/lixian/?ct=lixian&ac=task_lists"
TASK_DEL_ENDPOINT = "https://lixian.115.com/lixian/?ct=lixian&ac=task_del"
TASK_CLEAR_ENDPOINT = "https://lixian.115.com/lixian/?ct=lixian&ac=task_clear"

APP_VER = "27.0.5.7"
OFFLINE_USER_AGENT = "Mozilla/5.0 115Browser/27.0.5.7"

CLEAR_MODE_FLAGS: dict[str, int] = {
    "completed": 0,
    "all": 1,
    "failed": 2,
}
_STATUS_NAMES: dict[int, str] = {
    2: "completed",
    1: "downloading",
    0: "pending",
    -1: "failed",
}
_HASH_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_COOKIE_EXPIRED_CODES = frozenset({99, 990001})


def _parse_payload(content: bytes, *, reject_false_without_code: bool = False) -> dict:
    try:
        payload = json.loads(
            content,
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(OfflineUncertain()),
        )
    except Exception:
        raise OfflineUncertain() from None
    if not isinstance(payload, dict):
        raise OfflineUncertain()
    codes: list[int] = []
    for field in ("errno", "errNo", "errcode", "error_code", "code"):
        if field not in payload:
            continue
        value = payload[field]
        if type(value) is int and abs(value) <= 2**31 - 1:
            codes.append(value)
        elif (
            isinstance(value, str)
            and re.fullmatch(r"-?[0-9]{1,10}", value)
            and abs(int(value)) <= 2**31 - 1
        ):
            codes.append(int(value))
        else:
            raise OfflineUncertain()
    if any(code in _COOKIE_EXPIRED_CODES for code in codes):
        raise OfflineCookieExpired()
    state = payload.get("state")
    if (
        (
            state is True
            or (type(state) is int and state == 1)
            or (
                state is None
                and isinstance(payload.get("data"), str)
                and payload["data"]
            )
        )
        and all(code == 0 for code in codes)
    ):
        return payload
    if state is False and any(code != 0 for code in codes):
        raise OfflineRejected()
    if reject_false_without_code and state is False:
        raise OfflineRejected()
    raise OfflineUncertain()


def _outcome(content: bytes) -> None:
    _parse_payload(content, reject_false_without_code=False)


def _safe_int(value: object, *, default: int = 0) -> int:
    if type(value) is int and abs(value) <= 2**53 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,16}", value.strip()):
        parsed = int(value.strip())
        if abs(parsed) <= 2**53 - 1:
            return parsed
    return default


def _safe_nonneg_int(value: object, *, default: int = 0) -> int:
    parsed = _safe_int(value, default=default)
    return parsed if parsed >= 0 else default


def _clean_text(value: object, *, max_length: int, secret: str = "") -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        ch for ch in value.strip() if unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
    )[:max_length].strip()
    if secret and secret in cleaned:
        return ""
    return cleaned


def _clean_file_id(value: object) -> str:
    if type(value) is int:
        return str(value) if 0 < value <= 10**25 - 1 else ""
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"[1-9][0-9]{0,24}", stripped):
            return stripped
    return ""


def _normalize_percent(raw_percent: object, *, status_code: int) -> float:
    if type(raw_percent) in (int, float) and math.isfinite(float(raw_percent)):
        return round(min(100.0, max(0.0, float(raw_percent))), 2)
    if isinstance(raw_percent, str):
        stripped = raw_percent.strip().rstrip("%").strip()
        if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,6})?", stripped):
            return round(min(100.0, max(0.0, float(stripped))), 2)
    return 100.0 if status_code == 2 else 0.0


def _normalize_task(raw: object, *, secret: str = "") -> dict:
    if not isinstance(raw, dict):
        raise OfflineUncertain()
    info_hash = _clean_text(raw.get("info_hash"), max_length=128, secret=secret)
    if not info_hash or not _HASH_PATTERN.fullmatch(info_hash):
        raise OfflineUncertain()
    status_code = _safe_int(raw.get("status"), default=0)
    status = _STATUS_NAMES.get(status_code, "unknown")
    raw_pct = raw.get("percentDone") if "percentDone" in raw else raw.get("percent_done")
    percent_done = _normalize_percent(raw_pct, status_code=status_code)
    name = _clean_text(raw.get("name"), max_length=512, secret=secret) or info_hash
    return {
        "info_hash": info_hash,
        "name": name,
        "size": _safe_nonneg_int(raw.get("size"), default=0),
        "status": status,
        "status_code": status_code,
        "percent_done": percent_done,
        "file_id": _clean_file_id(raw.get("file_id")),
        "delete_file_id": _clean_file_id(raw.get("delete_file_id")),
        "add_time": _safe_nonneg_int(raw.get("add_time"), default=0),
        "url": _clean_text(raw.get("url"), max_length=2048, secret=secret),
    }


class P115OfflineAdapter:
    def __init__(self, cookie: str, client: httpx.AsyncClient | None = None):
        try:
            self._cookie = _text(cookie, r"[\x20-\x7e]{1,16384}")
        except Exception:
            raise OfflineInputError() from None
        self._client = client
        self._owned = False

    async def __aenter__(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            self._owned = True
        return self

    async def aclose(self):
        if self._owned:
            client, self._client, self._owned = self._client, None, False
            await _close(client)

    async def __aexit__(self, exc_type, primary, traceback):
        try:
            await self.aclose()
        except BaseException as cleanup:
            if isinstance(primary, asyncio.CancelledError):
                return False
            if isinstance(cleanup, asyncio.CancelledError):
                raise
            if isinstance(primary, (OfflineCookieExpired, OfflineRejected, OfflineUncertain)):
                return False
            if not isinstance(cleanup, Exception):
                raise
            raise OfflineUncertain() from None

    async def _post_lixian(
        self,
        endpoint: str,
        data: dict[str, str],
        *,
        headers: dict[str, str] | None = None,
        reject_false_without_code: bool = False,
    ) -> dict:
        if self._client is None:
            raise OfflineInputError()
        request_headers = {
            "Cookie": self._cookie,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if headers:
            request_headers.update(headers)
        request = httpx.Request(
            "POST",
            endpoint,
            data=data,
            headers=request_headers,
            extensions={"timeout": httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()},
        )
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                response = await self._client.send(
                    request, stream=True, auth=None, follow_redirects=False
                )
                primary = None
                try:
                    if not 200 <= response.status_code < 300:
                        raise OfflineUncertain()
                    if (
                        response.headers.get("content-encoding", "identity")
                        .strip()
                        .lower()
                        != "identity"
                    ):
                        raise OfflineUncertain()
                    if (
                        response.headers.get("content-type", "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                        not in {"application/json", "text/html", "text/plain"}
                    ):
                        raise OfflineUncertain()
                    declared = response.headers.get("content-length")
                    if declared is not None and (
                        not re.fullmatch(r"[0-9]{1,12}", declared)
                        or int(declared) > MAX_RESPONSE_BYTES
                    ):
                        raise OfflineUncertain()
                    content = bytearray()
                    async for chunk in response.stream:
                        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise OfflineUncertain()
                        content.extend(chunk)
                    return _parse_payload(
                        bytes(content),
                        reject_false_without_code=reject_false_without_code,
                    )
                except BaseException as exc:
                    primary = exc
                    raise
                finally:
                    try:
                        await _close(response)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if not isinstance(primary, asyncio.CancelledError):
                            raise OfflineUncertain() from None
        except asyncio.CancelledError:
            raise
        except (OfflineCookieExpired, OfflineRejected, OfflineUncertain):
            raise
        except Exception:
            raise OfflineUncertain() from None

    async def add_task_url(self, *, url: str, directory_id: str) -> None:
        if self._client is None:
            raise OfflineInputError()
        if not isinstance(url, str) or not (1 <= len(url) <= 8192):
            raise OfflineInputError()
        try:
            cid = _text(directory_id, r"[1-9][0-9]{0,24}")
        except Exception:
            raise OfflineInputError() from None
        uid_match = re.search(r"(?:^|;)\s*UID=([1-9][0-9]{0,24})(?:_|;|$)", self._cookie)
        if not uid_match:
            raise OfflineCookieExpired()
        uid = uid_match.group(1)

        payload = {
            "ac": "add_task_urls",
            "app_ver": APP_VER,
            "uid": uid,
            "url[0]": url,
            "wp_path_id": cid,
        }
        try:
            plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            encoded, key = p115_rsa.encode(plaintext)
        except Exception:
            raise OfflineUncertain() from None

        outer = await self._post_lixian(
            ENDPOINT,
            {"data": encoded},
            headers={"User-Agent": OFFLINE_USER_AGENT},
            reject_false_without_code=True,
        )
        encrypted_data = outer.get("data")
        if not isinstance(encrypted_data, str) or not encrypted_data:
            raise OfflineUncertain()

        try:
            decoded_bytes = p115_rsa.decode(encrypted_data, key)
        except Exception:
            raise OfflineUncertain() from None

        inner = _parse_payload(decoded_bytes, reject_false_without_code=True)
        results = inner.get("result")
        if isinstance(results, list) and results:
            first = results[0]
            if not isinstance(first, dict):
                raise OfflineUncertain()
            item_codes: list[int] = []
            for field in ("errno", "errNo", "errcode", "error_code", "code"):
                if field not in first:
                    continue
                val = first[field]
                if type(val) is int and abs(val) <= 2**31 - 1:
                    item_codes.append(val)
                elif (
                    isinstance(val, str)
                    and re.fullmatch(r"-?[0-9]{1,10}", val)
                    and abs(int(val)) <= 2**31 - 1
                ):
                    item_codes.append(int(val))
                else:
                    raise OfflineUncertain()
            if any(code in _COOKIE_EXPIRED_CODES for code in item_codes):
                raise OfflineCookieExpired()
            first_state = first.get("state")
            if first_state is False:
                raise OfflineRejected()
            if any(code != 0 for code in item_codes):
                raise OfflineRejected()
            if not (first_state is True or (type(first_state) is int and first_state == 1)):
                raise OfflineUncertain()

    async def list_tasks(self, *, page: int = 1) -> dict:
        if type(page) is not int or not (1 <= page <= 10_000):
            raise OfflineInputError()
        payload = await self._post_lixian(
            TASK_LISTS_ENDPOINT,
            {"page": str(page)},
            reject_false_without_code=True,
        )
        raw_tasks = payload.get("tasks")
        if raw_tasks is None:
            raw_tasks = []
        if not isinstance(raw_tasks, list) or len(raw_tasks) > 500:
            raise OfflineUncertain()
        tasks = [_normalize_task(item, secret=self._cookie) for item in raw_tasks]
        count = _safe_nonneg_int(payload.get("count"), default=len(tasks))
        resolved_page = _safe_nonneg_int(payload.get("page"), default=page) or page
        default_pages = 1 if (count > 0 or tasks) else 0
        page_count = _safe_nonneg_int(payload.get("page_count"), default=default_pages)
        return {
            "page": resolved_page,
            "page_count": page_count,
            "count": count,
            "tasks": tasks,
        }

    async def delete_tasks(self, *, hashes: list[str], delete_files: bool = False) -> dict:
        if (
            not isinstance(hashes, list)
            or not (1 <= len(hashes) <= 100)
            or type(delete_files) is not bool
        ):
            raise OfflineInputError()
        normalized: list[str] = []
        seen: set[str] = set()
        for raw_hash in hashes:
            if not isinstance(raw_hash, str):
                raise OfflineInputError()
            cleaned = raw_hash.strip()
            if not _HASH_PATTERN.fullmatch(cleaned):
                raise OfflineInputError()
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        if not normalized:
            raise OfflineInputError()
        form_data: dict[str, str] = {"flag": "1" if delete_files else "0"}
        for idx, info_hash in enumerate(normalized):
            form_data[f"hash[{idx}]"] = info_hash
        await self._post_lixian(
            TASK_DEL_ENDPOINT,
            form_data,
            reject_false_without_code=True,
        )
        return {
            "deleted_hashes": normalized,
            "deleted_count": len(normalized),
            "delete_files": delete_files,
        }

    async def clear_tasks(self, *, mode: str = "completed") -> dict:
        if not isinstance(mode, str) or mode not in CLEAR_MODE_FLAGS:
            raise OfflineInputError()
        flag = CLEAR_MODE_FLAGS[mode]
        await self._post_lixian(
            TASK_CLEAR_ENDPOINT,
            {"flag": str(flag)},
            reject_false_without_code=True,
        )
        return {
            "mode": mode,
            "flag": flag,
            "cleared": True,
        }
