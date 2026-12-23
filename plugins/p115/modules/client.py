"""Read-only 115 directory, index, status, and behavior-change feed client."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import re

import httpx

from hms.sdk.v1.drives import DriveChange, DriveChangeBatch, DriveNode, ReadBudget, ReadBudgetExceeded
from hms.sdk.v1.errors import AppError

REQUEST_TIMEOUT_SECONDS = 30.0
MAX_PAGES = 100
MAX_NODES = 20_000
PAGE_SIZE = 1000
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_READ_ENDPOINTS = frozenset({
    "https://webapi.115.com/files",
    "https://webapi.115.com/files/index_info",
    "https://my.115.com/proapi/3.0/index.php",
    "https://webapi.115.com/files/get_info",
    "https://webapi.115.com/files/copy",
    "https://proapi.115.com/android/2.0/user/upload_key",
})
_VIDEO_SUFFIXES = frozenset({
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "m4v",
    "ts", "m2ts", "webm", "mpg", "mpeg", "rmvb", "iso",
})


def _error(message="115 服务响应无效，请稍后重试"):
    return AppError(message, 502, "ExternalServiceError")


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,24}", value):
        raise AppError("115 文件或目录 ID 无效")
    return value


def _number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,25}", value):
        return int(value)
    raise _error()


def _name(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise _error()
    return value


def _cookie(value):
    if not isinstance(value, str) or not value or len(value) > 16_384 or any(ord(c) < 32 or ord(c) > 126 for c in value):
        raise AppError("115 Cookie 无效", 400, "ConfigurationError")
    return value


@asynccontextmanager
async def _client_scope(client, *, timeout=None):
    if client is not None:
        yield client
    else:
        effective_timeout = REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=effective_timeout,
        ) as owned:
            yield owned


async def _request_bytes(
    client,
    url,
    *,
    params=None,
    data=None,
    cookie=None,
    maximum=None,
    png=False,
    user_agent=None,
    read_budget=None,
    timeout=None,
):
    if read_budget is not None and type(read_budget) is not ReadBudget:
        raise ValueError('Invalid read budget')
    effective_maximum = MAX_RESPONSE_BYTES if maximum is None else maximum
    effective_timeout = REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
    headers = {"Accept": "image/png" if png else "application/json", "Accept-Encoding": "identity"}
    if cookie is not None:
        headers["Cookie"] = cookie
    if user_agent:
        headers["User-Agent"] = user_agent
    request = httpx.Request(
        "POST" if data is not None else "GET",
        url,
        params=params,
        data=data,
        headers=headers,
        extensions={"timeout": httpx.Timeout(effective_timeout).as_dict()},
    )
    directory_json = (
        url in {
            "https://webapi.115.com/files",
            "https://webapi.115.com/files/get_info",
            "https://webapi.115.com/share/snap",
            "https://webapi.115.com/files/index_info",
        }
        and data is None
        and not png
    )
    download_json = (
        url in {"https://proapi.115.com/app/chrome/downurl", "https://proapi.115.com/app/share/downurl"}
        and data is not None
        and not png
    )
    if read_budget is None:
        return await _response_bytes(
            client, request, maximum=effective_maximum, png=png,
            directory_json=directory_json, download_json=download_json,
        )
    async with read_budget.timeout():
        return await _response_bytes(
            client, request, maximum=effective_maximum, png=png,
            read_budget=read_budget, directory_json=directory_json, download_json=download_json,
        )


async def _response_bytes(
    client, request, *, maximum, png, read_budget=None, directory_json=False, download_json=False
):
    response_budget = read_budget.start_request() if read_budget is not None else None
    response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    primary = None
    try:
        if read_budget is not None:
            read_budget.check()
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _error()
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if (mime != ("image/png" if png else "application/json")
                and not (directory_json and mime == "text/html")
                and not (download_json and mime in {"text/html", "text/plain"})):
            raise _error()
        declared = response.headers.get("content-length", "")
        if declared and (not declared.isdigit() or int(declared) > maximum):
            raise _error()
        content = bytearray()
        chunks = response.stream if response_budget is not None else response.aiter_bytes()
        async for chunk in chunks:
            if response_budget is not None:
                response_budget.charge(len(chunk))
            if len(content) + len(chunk) > maximum:
                raise _error()
            content.extend(chunk)
        if read_budget is not None:
            read_budget.check()
        return bytes(content)
    except BaseException as error:
        primary = error
        raise
    finally:
        if read_budget is None:
            await response.aclose()
        else:
            try:
                await _drain_response_close(response)
            except BaseException as error:
                if isinstance(error, asyncio.CancelledError) or not isinstance(
                    primary, (asyncio.CancelledError, ReadBudgetExceeded, KeyboardInterrupt, SystemExit)
                ):
                    raise


async def _drain_response_close(response):
    """Metered reads retain their response until close settles, even if recancelled."""
    task = asyncio.create_task(response.aclose())
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancelled = error
        except BaseException:
            break
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    return task.result()


async def _json(client, url, *, object_pairs_hook=None, **kwargs):
    content = await _request_bytes(client, url, **kwargs)
    if kwargs.get('read_budget') is not None:
        kwargs['read_budget'].check()
    payload = json.loads(content, object_pairs_hook=object_pairs_hook)
    if not isinstance(payload, dict) or not (
        payload.get("state") is True or type(payload.get("state")) is int and payload["state"] == 1
    ):
        raise _error()
    return payload


def _directory_path(payload, parent_id):
    path = payload.get("path")
    if not isinstance(path, list) or not path or len(path) > 512:
        raise _error()
    names = []
    previous = ""
    for index, part in enumerate(path):
        if not isinstance(part, dict):
            raise _error()
        cid = str(_number(part.get("cid")))
        if index == 0:
            if cid != "0":
                raise _error()
        else:
            if str(_number(part.get("pid"))) != previous:
                raise _error()
            names.append(_name(part.get("name")))
        previous = cid
    if previous != parent_id:
        raise AppError("115 目录不存在", 404, "NotFoundError")
    if "cid" in payload and str(_number(payload["cid"])) != parent_id:
        raise _error()
    return "/" + "/".join(names), path


def _modified(value):
    if value in (None, "", 0, "0"):
        return None
    timestamp = _number(value)
    if timestamp > 10_000_000_000:
        timestamp //= 1000
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        raise _error() from None


def _extract_file_meta(raw: dict) -> dict[str, str]:
    """Extract safe optional 115 metadata (pickcode, sha1) for non-directory nodes."""
    if not isinstance(raw, dict) or "fid" not in raw:
        return {}
    meta: dict[str, str] = {}
    pc = raw.get("pc")
    if isinstance(pc, str) and re.fullmatch(r"[A-Za-z0-9]{1,128}", pc):
        meta["pickcode"] = pc
    sha_raw = raw.get("sha") if raw.get("sha") is not None else raw.get("sha1")
    if isinstance(sha_raw, str) and re.fullmatch(r"[0-9A-Fa-f]{40}", sha_raw):
        meta["sha1"] = sha_raw.upper()
    return meta


def _node(raw, parent_id, parent_path) -> DriveNode:
    if not isinstance(raw, dict):
        raise _error()
    is_dir = "fid" not in raw
    file_id = str(_number(raw.get("cid") if is_dir else raw.get("fid")))
    actual_parent = str(_number(raw.get("pid") if is_dir else raw.get("cid")))
    if file_id == "0" or actual_parent != parent_id or file_id == parent_id:
        raise _error()
    name = _name(raw.get("n") or raw.get("fn") or raw.get("file_name"))
    return {
        "file_id": file_id,
        "parent_id": actual_parent,
        "name": name,
        "path": parent_path.rstrip("/") + "/" + name,
        "is_dir": is_dir,
        "size_bytes": _number(raw.get("s") or raw.get("fs") or 0),
        "modified_at": _modified(raw.get("te")),
        "is_video": not is_dir and name.rsplit(".", 1)[-1].lower() in _VIDEO_SUFFIXES,
    }


class _ClientOwner:
    """Optional context lifecycle; an injected client always stays caller-owned."""

    def __init__(self, client=None):
        self._client = client
        self._owned_client = None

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
        if self._owned_client is not None:
            owned, self._owned_client = self._owned_client, None
            self._client = None
            await owned.aclose()

    async def __aexit__(self, exc_type, exc, traceback):
        await self.aclose()


class P115ReadAdapter(_ClientOwner):
    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        read_budget=None,
        include_index_meta: bool = False,
    ):
        self._cookie = _cookie(cookie)
        if read_budget is not None and type(read_budget) is not ReadBudget:
            raise ValueError('Invalid read budget')
        self._read_budget = read_budget
        self._include_index_meta = bool(include_index_meta)
        self.file_meta: dict[str, dict[str, str]] = {}
        super().__init__(client)

    async def _fetch(self, client, endpoint, **params):
        if endpoint not in _READ_ENDPOINTS:
            raise _error()
        return await _json(
            client, endpoint, params=params, cookie=self._cookie, read_budget=self._read_budget
        )

    async def _files(self, client, parent_id, *, offset=0, limit=None):
        return await self._fetch(
            client,
            "https://webapi.115.com/files",
            cid=parent_id,
            limit=PAGE_SIZE if limit is None else limit,
            offset=offset,
            aid=1,
            count_folders=1,
            cur=1,
            show_dir=1,
            record_open_time=0,
            asc=1,
            fc_mix=1,
            o="",
            custom_order=2,
        )

    async def browse(self, parent_id: str = "0") -> list[DriveNode]:
        parent_id = _identifier(parent_id)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), _client_scope(self._client) as client:
                return [node for node, _ in await self._browse_rows(client, parent_id)]
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _error() from None

    async def _browse_rows(self, client, parent_id, *, raw_file_id=None):
        """Validate the complete directory, retaining at most one requested raw row."""
        result = []
        seen = set()
        total = None
        parent_path = None
        for _ in range(MAX_PAGES):
            payload = await self._files(client, parent_id, offset=len(result))
            current_path, _ = _directory_path(payload, parent_id)
            count = _number(payload.get("count"))
            if count > MAX_NODES:
                raise _error("115 目录超出读取预算，请选择较小目录")
            if total is None:
                total, parent_path = count, current_path
            if count != total or current_path != parent_path:
                raise _error("115 目录发生变化，请重试")
            if "offset" in payload and _number(payload["offset"]) != len(result):
                raise _error()
            data = payload.get("data")
            if not isinstance(data, list) or len(data) > PAGE_SIZE or len(result) + len(data) > total:
                raise _error()
            if not data and len(result) < total:
                raise _error()
            for raw in data:
                node = _node(raw, parent_id, parent_path)
                if node["file_id"] in seen:
                    raise _error("115 目录分页重复，请重试")
                seen.add(node["file_id"])
                meta = _extract_file_meta(raw) if not node["is_dir"] else {}
                if meta:
                    self.file_meta[node["file_id"]] = meta
                    if self._include_index_meta:
                        node = {**node, **meta}
                result.append((node, raw if node["file_id"] == raw_file_id else None))
            if len(result) == total:
                return result
        raise _error("115 目录超出读取预算，请选择较小目录")

    async def item(self, item_id: str) -> DriveNode:
        """Read a directory breadcrumb in one request; never scan for a file."""
        item_id = _identifier(item_id)
        if item_id == "0":
            return {
                "file_id": "0",
                "parent_id": "",
                "name": "根目录",
                "path": "/",
                "is_dir": True,
                "size_bytes": 0,
                "modified_at": None,
                "is_video": False,
            }
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), _client_scope(self._client) as client:
                payload = await self._files(client, item_id, limit=1)
                path, parts = _directory_path(payload, item_id)
                target = parts[-1]
                return {
                    "file_id": item_id,
                    "parent_id": str(_number(target.get("pid"))),
                    "name": _name(target.get("name")),
                    "path": path,
                    "is_dir": True,
                    "size_bytes": 0,
                    "modified_at": None,
                    "is_video": False,
                }
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _error() from None

    async def validate_directory(self, directory_id: str) -> DriveNode:
        """Verify even root with one bounded read, without scanning children."""
        directory_id = _identifier(directory_id)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), _client_scope(self._client) as client:
                payload = await self._files(client, directory_id, limit=1)
                path, parts = _directory_path(payload, directory_id)
                target = parts[-1]
                return {
                    "file_id": directory_id,
                    "parent_id": "" if directory_id == "0" else str(_number(target.get("pid"))),
                    "name": "根目录" if directory_id == "0" else _name(target.get("name")),
                    "path": path,
                    "is_dir": True,
                    "size_bytes": 0,
                    "modified_at": None,
                    "is_video": False,
                }
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _error() from None

    async def status(self) -> dict:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), _client_scope(self._client) as client:
                match = re.search(r"(?:^|;)\s*UID=([0-9]{1,25})(?:_|;|$)", self._cookie)
                account = {}
                if match:
                    payload = await self._fetch(
                        client,
                        "https://my.115.com/proapi/3.0/index.php",
                        method="user_info",
                        uid=match.group(1),
                    )
                    account = payload.get("data")
                    if not isinstance(account, dict) or not account:
                        raise _error()
                else:
                    _directory_path(await self._files(client, "0", limit=1), "0")
                space_payload = await self._fetch(
                    client,
                    "https://webapi.115.com/files/index_info",
                    count_space_nums=0,
                )
                data = space_payload.get("data")
                if not isinstance(data, dict):
                    raise _error()
                space = data.get("space_info", {})
                if not isinstance(space, dict):
                    raise _error()

                def text(value):
                    return value[:256] if isinstance(value, str) else ""

                def size(key):
                    value = space.get(key, {})
                    return text(value.get("size_format")) if isinstance(value, dict) else ""

                username = text(account.get("user_name") or account.get("username"))
                return {
                    "configured": True,
                    "available": True,
                    "drive_type": "115",
                    "uid": match.group(1) if match else "",
                    "username": username,
                    "user_name": username,
                    "nickname": text(account.get("nickname")),
                    "account_label": username or (match.group(1) if match else ""),
                    "space_total": size("all_total"),
                    "space_used": size("all_use"),
                    "space_remain": size("all_remain"),
                }
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _error() from None


class P115IndexChangeAdapter(P115ReadAdapter):
    """Read-only app behavior feed; shared transport bounds every page."""
    page_interval = 5.0
    _next_behavior_read = {}

    async def changes(self, cursor=None, *, limit=200, max_pages=5):
        if cursor is not None:
            _identifier(cursor)
        if type(limit) is not int or not 1 <= limit <= 200 or type(max_pages) is not int or not 1 <= max_pages <= 5:
            raise _error()
        collected, seen, latest, complete = [], set(), '0', False
        for page in range(1 if cursor is None else max_pages):
            # Reserve the next read before yielding; multiple roots on the
            # same account share pacing, even when their cursors differ.
            key = hashlib.sha256(self._cookie.encode()).hexdigest()
            now = asyncio.get_running_loop().time()
            due = max(now, self._next_behavior_read.get(key, now)) if self.page_interval else now
            self._next_behavior_read[key] = due + self.page_interval
            if len(self._next_behavior_read) > 128:
                for stale in [k for k, value in self._next_behavior_read.items() if value < now]:
                    self._next_behavior_read.pop(stale, None)
            if due > now:
                await asyncio.sleep(due - now)
            payload = await _json(
                self._client,
                'https://proapi.115.com/android/behavior/detail',
                params={'limit': limit, 'offset': page * limit},
                cookie=self._cookie,
                read_budget=self._read_budget,
            )
            data = payload.get('data')
            rows = data.get('list') if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) > limit:
                raise _error()
            if page == 0 and rows:
                latest = str(_number(rows[0].get('id')))
            if cursor is None:
                return DriveChangeBatch(cursor=latest, complete=True, items=[])
            for row in rows:
                if type(row) is not dict:
                    raise _error()
                identity = str(_number(row.get('id')))
                if identity == cursor:
                    complete = True
                    break
                if identity in seen:
                    raise _error()
                seen.add(identity)
                kind = _number(row.get('type'))
                if kind not in {1, 2, 5, 6, 14, 17, 18, 20, 22, 23, 24}:
                    continue
                collected.append(DriveChange(
                    event_id=identity,
                    kind='delete' if kind == 22 else 'upsert',
                    file_id=str(_number(row.get('file_id'))),
                    parent_id=str(_number(row.get('parent_id'))),
                    is_dir=kind in {17, 18, 20} or (
                        kind != 24
                        and _number(row.get('file_category', 0)) == 0
                        and _number(row.get('file_type', 0)) == 0
                    ),
                ))
            if complete:
                break
            if len(rows) < limit:
                complete = cursor == '0'
                break
        return DriveChangeBatch(cursor=latest, complete=complete, items=list(reversed(collected)))
