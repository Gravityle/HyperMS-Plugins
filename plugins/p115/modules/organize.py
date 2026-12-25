"""115 drive write organize adapter (mkdir, move, batch_rename, delete)."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any
import unicodedata

import httpx

from hms.sdk.v1.drives import (
    OrganizeCookieExpired,
    OrganizeInputError,
    OrganizeRejected,
    OrganizeUncertain,
)

from .client import P115ReadAdapter

ADD_FOLDER_ENDPOINT = "https://webapi.115.com/files/add"
MOVE_ITEMS_ENDPOINT = "https://webapi.115.com/files/move"
BATCH_RENAME_ENDPOINT = "https://webapi.115.com/files/batch_rename"
DELETE_ITEMS_ENDPOINT = "https://webapi.115.com/rb/delete"
_WRITE_ENDPOINTS = frozenset({
    ADD_FOLDER_ENDPOINT,
    MOVE_ITEMS_ENDPOINT,
    BATCH_RENAME_ENDPOINT,
    DELETE_ITEMS_ENDPOINT,
})

MAX_RESPONSE_BYTES = 256 * 1024
REQUEST_TIMEOUT_SECONDS = 30.0
CLOSE_TIMEOUT_SECONDS = 0.5
MAX_BATCH_ITEMS = 500
MAX_PATH_DEPTH = 16

_CID_PATTERN = r"0|[1-9][0-9]{0,24}"
_FID_PATTERN = r"[1-9][0-9]{0,24}"
_COOKIE_PATTERN = r"[\x20-\x7e]{1,16384}"

_FOLDER_EXISTS_CODES = frozenset({20003, 20004, 21003, 91002})
_FOLDER_EXISTS_PHRASES = ("已存在", "已经存在", "同名", "重复", "already exist", "exists")
_AUTH_CODES = frozenset({99, 990001, 40101000})
_AUTH_PHRASES = ("请先登录", "未登录", "重新登录", "登录已失效", "cookie")
_MESSAGE_FIELDS = ("message", "error", "msg", "error_msg", "errMsg")
_WINDOWS_RESERVED_RE = re.compile(r'[:*?"<>|]+')


class _FolderAlreadyExists(Exception):
    pass


def _text(value: Any, pattern: str) -> str:
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise OrganizeInputError()
    return value


def sanitize_drive_name(raw_name: Any) -> str:
    """Normalize a single folder or file name for 115 storage without path separators."""
    if not isinstance(raw_name, str):
        raise OrganizeInputError()
    if "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
        raise OrganizeInputError()
    for ch in raw_name:
        cat = unicodedata.category(ch)
        if ord(ch) < 32 or cat in {"Cc", "Cf", "Cs"}:
            raise OrganizeInputError()
    cleaned = _WINDOWS_RESERVED_RE.sub(" ", raw_name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    if not cleaned or cleaned in {".", ".."} or len(cleaned) > 255:
        raise OrganizeInputError()
    return cleaned


async def _close(resource: Any) -> Any:
    """Bound cleanup, cancel and reap its task, preserving caller cancellation."""
    task = asyncio.create_task(resource.aclose())
    deadline = asyncio.get_running_loop().time() + CLOSE_TIMEOUT_SECONDS
    cancelled = None
    expired = False
    while not task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            expired = True
            task.cancel()
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            cancelled = exc
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if not task.cancelled():
                cancelled = exc
        except Exception:
            break
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    if expired:
        if not task.cancelled():
            task.exception()
        raise OrganizeUncertain()
    return task.result()


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OrganizeUncertain()
        result[key] = value
    return result


def _parse_codes(payload: dict[str, Any]) -> list[int]:
    codes: list[int] = []
    for field in ("errno", "errNo", "errcode", "error_code", "code"):
        if field not in payload:
            continue
        value = payload[field]
        if value is None:
            continue
        if type(value) is int and abs(value) <= 2**31 - 1:
            codes.append(value)
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                continue
            if re.fullmatch(r"-?[0-9]{1,10}", stripped) and abs(int(stripped)) <= 2**31 - 1:
                codes.append(int(stripped))
            else:
                raise OrganizeUncertain()
        else:
            raise OrganizeUncertain()
    return codes


def _extract_id(source: Any, keys: tuple[str, ...]) -> str | None:
    if not isinstance(source, dict):
        return None
    for key in keys:
        if key not in source:
            continue
        raw = source[key]
        if type(raw) is int and raw > 0:
            candidate = str(raw)
        elif isinstance(raw, str):
            candidate = raw.strip()
        else:
            continue
        if re.fullmatch(_FID_PATTERN, candidate):
            return candidate
    return None


def _parse_outcome(content: bytes, *, allow_folder_exists: bool = False) -> dict[str, Any]:
    try:
        payload = json.loads(
            content,
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(OrganizeUncertain()),
        )
    except OrganizeUncertain:
        raise
    except Exception:
        raise OrganizeUncertain() from None

    if not isinstance(payload, dict):
        raise OrganizeUncertain()

    codes = _parse_codes(payload)
    messages = [
        payload[field]
        for field in _MESSAGE_FIELDS
        if isinstance(payload.get(field), str)
    ]

    if any(code in _AUTH_CODES for code in codes):
        raise OrganizeCookieExpired()
    for msg in messages:
        lowered = msg.casefold()
        if any(phrase in lowered for phrase in _AUTH_PHRASES):
            raise OrganizeCookieExpired()

    state = payload.get("state")
    if allow_folder_exists:
        if any(code in _FOLDER_EXISTS_CODES for code in codes):
            raise _FolderAlreadyExists()
        if state is False:
            for msg in messages:
                lowered = msg.casefold()
                if any(phrase in lowered for phrase in _FOLDER_EXISTS_PHRASES):
                    raise _FolderAlreadyExists()

    if (state is True or (type(state) is int and state == 1)) and all(code == 0 for code in codes):
        return payload
    if state is False and (not codes or all(code != 0 for code in codes)):
        raise OrganizeRejected()
    raise OrganizeUncertain()


class P115OrganizeAdapter:
    """Official 115 webapi write operations for folder tree creation, move, and rename."""

    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        read_adapter: Any = None,
    ) -> None:
        self._cookie = _text(cookie, _COOKIE_PATTERN)
        self._client = client
        self._owned = False
        self._read_adapter = read_adapter
        self._last_browse_meta: dict[str, Any] | None = None

    async def __aenter__(self) -> P115OrganizeAdapter:
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            self._owned = True
        return self

    async def aclose(self) -> None:
        if self._owned:
            client, self._client, self._owned = self._client, None, False
            await _close(client)

    async def __aexit__(self, exc_type: Any, primary: BaseException | None, traceback: Any) -> bool:
        try:
            await self.aclose()
        except BaseException as cleanup:
            if isinstance(primary, asyncio.CancelledError):
                return False
            if isinstance(cleanup, asyncio.CancelledError):
                raise
            if isinstance(primary, (OrganizeInputError, OrganizeCookieExpired, OrganizeRejected, OrganizeUncertain)):
                return False
            if not isinstance(cleanup, Exception):
                raise
            raise OrganizeUncertain() from None
        return False

    async def _browse_dir(self, parent_cid: str) -> list[Any]:
        cid = _text(parent_cid, _CID_PATTERN)
        if self._read_adapter is not None:
            nodes = list(await self._read_adapter.browse(cid))
            meta = getattr(self._read_adapter, "last_browse_meta", None)
            self._last_browse_meta = dict(meta) if isinstance(meta, dict) else None
            return nodes
        if self._client is None:
            raise OrganizeInputError()
        reader = P115ReadAdapter(self._cookie, client=self._client)
        try:
            nodes = list(await reader.browse(cid))
            meta = getattr(reader, "last_browse_meta", None)
            self._last_browse_meta = dict(meta) if isinstance(meta, dict) else None
            return nodes
        except asyncio.CancelledError:
            raise
        except Exception:
            raise OrganizeUncertain() from None

    async def _find_existing_folder_cid(self, parent_cid: str, folder_name: str) -> str | None:
        nodes = await self._browse_dir(parent_cid)
        for node in nodes:
            is_dir = getattr(node, "is_dir", None)
            name = getattr(node, "name", None)
            file_id = getattr(node, "file_id", None)
            if isinstance(node, dict):
                is_dir = node.get("is_dir")
                name = node.get("name")
                file_id = node.get("file_id")
            if bool(is_dir) and name == folder_name and isinstance(file_id, str) and re.fullmatch(_FID_PATTERN, file_id):
                return file_id
        if isinstance(self._last_browse_meta, dict) and bool(self._last_browse_meta.get("truncated")):
            raise OrganizeUncertain()
        return None

    async def _create_folder_detail(self, parent_cid: str, folder_name: str) -> tuple[str, bool]:
        pid = _text(parent_cid, _CID_PATTERN)
        sanitized = sanitize_drive_name(folder_name)
        try:
            payload = await self._post(
                ADD_FOLDER_ENDPOINT,
                {"pid": pid, "cname": sanitized},
                allow_folder_exists=True,
            )
        except _FolderAlreadyExists:
            existing_cid = await self._find_existing_folder_cid(pid, sanitized)
            if existing_cid is not None:
                return existing_cid, False
            raise OrganizeUncertain() from None

        data_obj = payload.get("data")
        created_cid = (
            _extract_id(payload, ("cid", "file_id", "category_id"))
            or _extract_id(data_obj, ("cid", "file_id", "category_id"))
        )
        if created_cid is None:
            browsed_cid = await self._find_existing_folder_cid(pid, sanitized)
            if browsed_cid is not None:
                return browsed_cid, True
            raise OrganizeUncertain()
        return created_cid, True

    async def create_folder(self, parent_cid: str, folder_name: str) -> str:
        cid, _created = await self._create_folder_detail(parent_cid, folder_name)
        return cid

    async def ensure_path(self, base_cid: str, relative_segments: list[str]) -> tuple[str, list[str]]:
        current_cid = _text(base_cid, _CID_PATTERN)
        if not isinstance(relative_segments, (list, tuple)) or len(relative_segments) > MAX_PATH_DEPTH:
            raise OrganizeInputError()
        normalized_segments = [sanitize_drive_name(seg) for seg in relative_segments]
        if not normalized_segments:
            return current_cid, []

        created_segments: list[str] = []
        for seg in normalized_segments:
            existing_cid = await self._find_existing_folder_cid(current_cid, seg)
            if existing_cid is not None:
                current_cid = existing_cid
                continue
            current_cid, was_created = await self._create_folder_detail(current_cid, seg)
            if was_created:
                created_segments.append(seg)
        return current_cid, created_segments

    async def move_items(self, target_cid: str, file_ids: list[str]) -> None:
        pid = _text(target_cid, _CID_PATTERN)
        if not isinstance(file_ids, (list, tuple)):
            raise OrganizeInputError()
        if not file_ids:
            return
        if len(file_ids) > MAX_BATCH_ITEMS:
            raise OrganizeInputError()

        deduped: list[str] = []
        seen: set[str] = set()
        for raw_id in file_ids:
            fid = _text(raw_id, _FID_PATTERN)
            if fid not in seen:
                seen.add(fid)
                deduped.append(fid)

        if not deduped:
            return

        form_data: dict[str, str] = {"pid": pid}
        for index, fid in enumerate(deduped):
            form_data[f"fid[{index}]"] = fid
        await self._post(MOVE_ITEMS_ENDPOINT, form_data)

    async def batch_rename(
        self,
        rename_map: dict[str, str],
        *,
        current_names: dict[str, str] | None = None,
    ) -> None:
        if not isinstance(rename_map, dict):
            raise OrganizeInputError()
        if not rename_map:
            return
        if len(rename_map) > MAX_BATCH_ITEMS:
            raise OrganizeInputError()

        form_data: dict[str, str] = {}
        for raw_fid, raw_new_name in rename_map.items():
            fid = _text(raw_fid, _FID_PATTERN)
            new_name = sanitize_drive_name(raw_new_name)
            if current_names is not None and raw_fid in current_names:
                old_raw = current_names[raw_fid]
                if isinstance(old_raw, str) and old_raw.strip() == new_name:
                    continue
            form_data[f"files_new_name[{fid}]"] = new_name

        if not form_data:
            return

        await self._post(BATCH_RENAME_ENDPOINT, form_data)

    async def delete_files(self, file_ids: list[str], parent_cid: str = "") -> None:
        if not isinstance(parent_cid, str):
            raise OrganizeInputError()
        pid = _text(parent_cid, _CID_PATTERN) if parent_cid != "" else ""
        if not isinstance(file_ids, (list, tuple)):
            raise OrganizeInputError()
        if not file_ids:
            return
        if len(file_ids) > MAX_BATCH_ITEMS:
            raise OrganizeInputError()

        deduped: list[str] = []
        seen: set[str] = set()
        for raw_id in file_ids:
            fid = _text(raw_id, _FID_PATTERN)
            if fid not in seen:
                seen.add(fid)
                deduped.append(fid)

        if not deduped:
            return

        form_data: dict[str, str] = {"ignore_warn": "1"}
        if pid != "":
            form_data["pid"] = pid
        for index, fid in enumerate(deduped):
            form_data[f"fid[{index}]"] = fid
        await self._post(DELETE_ITEMS_ENDPOINT, form_data)

    async def _post(
        self,
        endpoint: str,
        data: dict[str, str],
        *,
        allow_folder_exists: bool = False,
    ) -> dict[str, Any]:
        if self._client is None or endpoint not in _WRITE_ENDPOINTS:
            raise OrganizeInputError()

        request = httpx.Request(
            "POST",
            endpoint,
            data=data,
            headers={
                "Cookie": self._cookie,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            extensions={"timeout": httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()},
        )
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                response = await self._client.send(
                    request,
                    stream=True,
                    auth=None,
                    follow_redirects=False,
                )
                primary: BaseException | None = None
                try:
                    if not 200 <= response.status_code < 300:
                        raise OrganizeUncertain()
                    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                        raise OrganizeUncertain()
                    if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() not in {
                        "application/json",
                        "text/html",
                        "text/plain",
                    }:
                        raise OrganizeUncertain()
                    declared = response.headers.get("content-length")
                    if declared is not None and (
                        not re.fullmatch(r"[0-9]{1,12}", declared) or int(declared) > MAX_RESPONSE_BYTES
                    ):
                        raise OrganizeUncertain()
                    content = bytearray()
                    async for chunk in response.stream:
                        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise OrganizeUncertain()
                        content.extend(chunk)
                    return _parse_outcome(bytes(content), allow_folder_exists=allow_folder_exists)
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
                            raise OrganizeUncertain() from None
        except asyncio.CancelledError:
            raise
        except (OrganizeCookieExpired, OrganizeRejected, OrganizeUncertain, _FolderAlreadyExists):
            raise
        except Exception:
            raise OrganizeUncertain() from None
