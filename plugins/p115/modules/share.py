"""Read-only 115 anonymous share snapshot reader."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import re

import httpx

from hms.sdk.v1.drives import BIGINT_MAX, MAX_TIMESTAMP, ReadBudget, ReadBudgetExceeded, ShareInfo, ShareNode
from hms.sdk.v1.errors import AppError

from . import client as p115

ENDPOINT = "https://webapi.115.com/share/snap"
REQUEST_TIMEOUT_SECONDS = 30.0
PAGE_SIZE = 1000
MAX_PAGES = 100
MAX_NODES = 20_000
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_VIDEO_SUFFIXES = p115._VIDEO_SUFFIXES

_VALIDATION_INVALID_SHARE_KEYWORDS = (
    "取消", "失效", "不存在", "已删除", "过期", "提取码", "访问码", "密码",
    "参数无效", "参数不正确", "invalid", "cancelled", "canceled", "expired",
    "not found", "wrong password", "passcode", "receive_code",
)
_VALIDATION_INVALID_ERRNOS = frozenset({
    4100008, 4100009, 4100010, 4100011, 4100012, 4100013, 4100018, 4100024,
})


def _error():
    return AppError("115 分享读取失败，请稍后重试", 502, "ExternalServiceError")


def _timeout():
    return AppError("115 分享读取超时，请稍后重试", 504, "ExternalServiceError")


def _context(share_code, receive_code, parent_id="0"):
    if (not isinstance(share_code, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", share_code)
            or not isinstance(receive_code, str) or not re.fullmatch(r"(?:[A-Za-z0-9]{4})?", receive_code)
            or not isinstance(parent_id, str) or not re.fullmatch(r"0|[1-9][0-9]{0,24}", parent_id)):
        raise AppError("115 分享参数无效", 400, "ValidationError")
    return share_code, receive_code, parent_id


def _integer(value, *, minimum=0, maximum=BIGINT_MAX):
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,25}", value):
        number = int(value)
    else:
        raise _error()
    if not minimum <= number <= maximum:
        raise _error()
    return number


def _id(value):
    number = _integer(value, maximum=10**25 - 1)
    return str(number)


def _name(value, maximum=4096):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise _error()
    return value


def _first(mapping, keys, default=None):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _metadata(data):
    meta = data.get("shareinfo", {})
    if not isinstance(meta, dict):
        raise _error()
    title = _first(meta, ("share_title", "title"), data.get("share_title"))
    if title in (None, ""):
        title = "115分享"
    else:
        title = _name(title, 512)
    raw_size = _first(meta, ("size", "file_size", "share_size", "total_size", "total_file_size"))
    size = None if raw_size is None else _integer(raw_size)
    raw_expiry = _first(meta, ("expire_time", "share_ex_time", "end_time"))
    expiry = None if raw_expiry is None else _integer(raw_expiry, minimum=-1, maximum=MAX_TIMESTAMP)
    if expiry == 0:
        expiry = None
    return ShareInfo(title=title, size_bytes=size, expire_at=expiry)


def _location(data, parent_id):
    """Optional server breadcrumbs; absent paths remain current-layer relative."""
    if "cid" in data and _id(data["cid"]) != parent_id:
        raise _error()
    if "path" not in data:
        return "/", None
    parts = data["path"]
    if not isinstance(parts, list) or not 1 <= len(parts) <= 512:
        raise _error()
    names, ids = [], []
    previous = None
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            raise _error()
        cid = _id(part.get("cid"))
        if cid in ids:
            raise _error()
        if index == 0:
            if cid != "0":
                raise _error()
        else:
            if _id(part.get("pid")) != previous:
                raise _error()
            name = _name(_first(part, ("name", "n")))
            if "/" in name:
                raise _error()
            names.append(name)
        ids.append(cid)
        previous = cid
    if previous != parent_id:
        raise _error()
    path = "/" + "/".join(names)
    if len(path) > 8192:
        raise _error()
    return path, tuple(zip(ids, ("", *names)))


def _modified(raw):
    value = _first(raw, ("te", "t", "user_ptime"))
    if value is None or value == "" or type(value) is int and value == 0 or value == "0":
        return None
    stamp = _integer(value, maximum=MAX_TIMESTAMP)
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        raise _error() from None


def _node(raw, parent_id, parent_path):
    if not isinstance(raw, dict):
        raise _error()
    is_dir = "fid" not in raw
    identity = _id(raw.get("cid") if is_dir else raw.get("fid"))
    if identity == "0" or identity == parent_id:
        raise _error()
    parent_key = "pid" if is_dir else "cid"
    if parent_key in raw and _id(raw[parent_key]) != parent_id:
        raise _error()
    name = _name(_first(raw, ("n", "name", "fn", "file_name")))
    if "/" in name:
        raise _error()
    size_value = _first(raw, ("s", "size", "fs"), 0 if is_dir else None)
    size = _integer(size_value)
    sha1 = None
    if not is_dir:
        raw_sha = _first(raw, ("sha", "sha1"))
        if isinstance(raw_sha, str) and re.fullmatch(r"[0-9A-Fa-f]{40}", raw_sha.strip()):
            sha1 = raw_sha.strip().upper()
    path = parent_path.rstrip("/") + "/" + name if parent_path else name
    return ShareNode(
        file_id=identity,
        parent_id=parent_id,
        name=name,
        path=path,
        is_dir=is_dir,
        size_bytes=size,
        modified_at=_modified(raw),
        is_video=not is_dir and name.rsplit(".", 1)[-1].casefold() in _VIDEO_SUFFIXES,
        sha1=sha1,
    )


@asynccontextmanager
async def _share_client_scope(client):
    if client is not None:
        yield client
    else:
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
        ) as owned:
            yield owned


class P115ShareReader(p115._ClientOwner):
    def __init__(self, *, client: httpx.AsyncClient | None = None, read_budget: ReadBudget | None = None):
        if read_budget is not None and type(read_budget) is not ReadBudget:
            raise ValueError('Invalid read budget')
        super().__init__(client)
        self._read_budget = read_budget
        self._root_cache: tuple[tuple[str, str], tuple[ShareNode, ...]] | None = None
        self._validation_capture: dict | None = None

    def set_validation_capture(self, captured: dict | None) -> None:
        self._validation_capture = captured

    async def __aenter__(self):
        if self._client is None:
            owned = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            await owned.__aenter__()
            self._owned_client = self._client = owned
        return self

    async def aclose(self):
        self._root_cache = None
        await super().aclose()

    async def _fetch(self, client, share_code, receive_code, parent_id, *, limit, offset):
        content = await p115._request_bytes(
            client,
            ENDPOINT,
            maximum=MAX_RESPONSE_BYTES,
            read_budget=self._read_budget,
            timeout=REQUEST_TIMEOUT_SECONDS,
            params={
                "share_code": share_code,
                "receive_code": receive_code,
                "cid": parent_id,
                "limit": limit,
                "offset": offset,
                "asc": 1,
                "o": "file_name",
            },
        )
        if self._read_budget is not None:
            self._read_budget.check()
        value = json.loads(content)
        if self._read_budget is not None:
            self._read_budget.check()
        if isinstance(value, dict) and (
            value.get("state") is False or value.get("state") == 0
        ):
            raw_msg = str(value.get("error") or value.get("msg") or value.get("message") or "")
            raw_errno = value.get("errno") or value.get("errNo") or value.get("errcode")
            errno_int = int(raw_errno) if isinstance(raw_errno, (int, str)) and str(raw_errno).lstrip("-").isdigit() else None
            if errno_int in _VALIDATION_INVALID_ERRNOS or any(k in raw_msg.lower() for k in _VALIDATION_INVALID_SHARE_KEYWORDS):
                if self._validation_capture is not None:
                    self._validation_capture["invalid_reason"] = "远端分享已取消、不存在或提取码错误"
                raise AppError("远端分享已取消、不存在或提取码错误", 410, "ShareUnavailableError")
        if (not isinstance(value, dict)
                or not (value.get("state") is True or type(value.get("state")) is int and value["state"] == 1)
                or not isinstance(value.get("data"), dict)):
            raise _error()
        return value["data"]

    async def info(self, *, share_code: str, receive_code: str) -> ShareInfo:
        _context(share_code, receive_code)
        if self._read_budget is not None:
            self._read_budget.check()
        self._root_cache = None
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + REQUEST_TIMEOUT_SECONDS
            async with asyncio.timeout_at(deadline), _share_client_scope(self._client) as client:
                data = await self._fetch(client, share_code, receive_code, "0", limit=1, offset=0)
                result = _metadata(data)
                try:
                    count = _integer(data.get("count"), maximum=MAX_NODES)
                    items = data.get("list")
                    if count == 1 and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
                        if "offset" in data and _integer(data["offset"]) != 0:
                            raise _error()
                        path, _ = _location(data, "0")
                        node = _node(items[0], "0", path)
                        self._root_cache = ((share_code, receive_code), (node,))
                except AppError:
                    pass
                except ValueError as _exc:
                    if type(_exc).__name__ != 'ValidationError':
                        raise
                if loop.time() >= deadline:
                    self._root_cache = None
                    raise _timeout()
                if self._read_budget is not None:
                    self._read_budget.check()
                return result
        except ReadBudgetExceeded:
            self._root_cache = None
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout() from None
        except AppError as exc:
            if exc.status == 410:
                raise
            if exc.status == 504:
                raise _timeout() from None
            raise _error() from None
        except Exception:
            raise _error() from None

    async def browse(
        self,
        *,
        share_code: str,
        receive_code: str,
        parent_id: str = "0",
    ) -> list[ShareNode]:
        _context(share_code, receive_code, parent_id)
        if self._read_budget is not None:
            self._read_budget.check()
        if parent_id == "0" and self._root_cache is not None and self._root_cache[0] == (share_code, receive_code):
            return list(self._root_cache[1])
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + REQUEST_TIMEOUT_SECONDS
            async with asyncio.timeout_at(deadline), _share_client_scope(self._client) as client:
                nodes, seen = [], set()
                total, location = None, None
                has_offset = None
                for _ in range(MAX_PAGES):
                    offset = len(nodes)
                    data = await self._fetch(
                        client, share_code, receive_code, parent_id,
                        limit=PAGE_SIZE, offset=offset,
                    )
                    count = _integer(data.get("count"), maximum=MAX_NODES)
                    path, fingerprint = _location(data, parent_id)
                    if total is None:
                        total, location = count, (path, fingerprint)
                        has_offset = "offset" in data
                    if count != total or location != (path, fingerprint):
                        raise _error()
                    if has_offset != ("offset" in data):
                        raise _error()
                    if "offset" in data and _integer(data["offset"]) != offset:
                        raise _error()
                    items = data.get("list")
                    if (not isinstance(items, list) or len(items) > PAGE_SIZE
                            or offset + len(items) > total or not items and offset < total):
                        raise _error()
                    for raw in items:
                        node = _node(raw, parent_id, path)
                        if node.file_id in seen:
                            raise _error()
                        seen.add(node.file_id)
                        nodes.append(node)
                    if loop.time() >= deadline:
                        raise _timeout()
                    if len(nodes) == total:
                        result = sorted(nodes, key=lambda node: (not node.is_dir, node.name.casefold()))
                        if loop.time() >= deadline:
                            raise _timeout()
                        if self._read_budget is not None:
                            self._read_budget.check()
                        return result
                raise _error()
        except ReadBudgetExceeded:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout() from None
        except AppError as exc:
            if exc.status == 410:
                raise
            if exc.status == 504:
                raise _timeout() from None
            raise _error() from None
        except Exception:
            raise _error() from None
