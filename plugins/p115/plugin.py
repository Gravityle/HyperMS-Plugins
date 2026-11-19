"""Standalone 115 drive plugin package for HyperMS.

Merges 115 read, QR login, anonymous share read, share playback, owned file
resource resolution, share transfer, offline task management, cloud share CRUD,
cookie verification, organize write operations, RSA wire codec, and link
recognition into one self-contained plugin module without importing
hms.plugins.builtin_* or hms.drives.p115* / hms.drives.link_recognizers.*.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import json
import math
import re
import secrets
import struct
from time import time
from typing import Any, Callable
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
import zlib

import httpx

from hms.auth import AppError
from hms.drives.contracts import DriveNode
from hms.drives.file_contracts import FileResource
from hms.drives.read_budget import ReadBudget, ReadBudgetExceeded
from hms.drives.registered_share_playback import (
    RegisteredSharePlaybackContext,
    RegisteredShareResolution,
)
from hms.drives.share_contracts import BIGINT_MAX, MAX_TIMESTAMP, ShareInfo, ShareNode
from hms.drives.share_playback_contracts import (
    SharePlaybackContext,
    SharePlaybackResolution,
    _rebuild,
    rebuild_share_playback_context,
)
from hms.drives.transfer_errors import (
    OfflineCookieExpired,
    OfflineInputError,
    OfflineRejected,
    OfflineUncertain,
    OrganizeCookieExpired,
    OrganizeInputError,
    OrganizeRejected,
    OrganizeUncertain,
    TransferAlreadyReceived,
    TransferInputError,
    TransferRejected,
    TransferUncertain,
)
from hms.plugins.share_recognition_contracts import (
    CONFLICT,
    INVALID,
    LinkRecognitionError,
    RecognitionMatch,
)


# ---------------------------------------------------------------------------
# RSA wire codec (adapted from MIT-licensed 115driver v1.2.0)
# ---------------------------------------------------------------------------

_RSA_MODULUS = int(
    '8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021'
    '36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633'
    '8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1'
    '0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683',
    16,
)
_RSA_EXPONENT = 65537
_RSA_BLOCK_BYTES = 128
_RSA_MAX_PLAINTEXT_BYTES = 64 * 1024
_RSA_MAX_CIPHERTEXT_BYTES = 128 * 1024
_RSA_SEED = bytes.fromhex(
    'f0e569aebfdcbf8a1a45e8be7da673b8de8fe7c445da86c49b648b146ab4f1aa'
    '3801359e26692c86006b4fa5363462a62a966818f24afdbd6b978f4d8f8913b7'
    '6c8e93ed0e0d483ed72f88d8fefe7e8650954fd1eb832634db667b9c7e9d7a81'
    '32eab633de3aa95934663baaba816048b9d5819cf86c8477ff5478265fbee81e'
    '369f34805c452c9b76d51b8fccc3b8f5'
)
_RSA_CLIENT_KEY = bytes.fromhex('7806ad4c33865d184c013f46')


def _rsa_derive(seed: bytes, size: int) -> bytes:
    return bytes(
        ((seed[i] + _RSA_SEED[size * i]) & 255) ^ _RSA_SEED[size * (size - i - 1)]
        for i in range(size)
    )


def _rsa_xor(data: bytes, key: bytes) -> bytes:
    remainder = len(data) % 4
    return bytes(
        value ^ key[(i if i < remainder else i - remainder) % len(key)]
        for i, value in enumerate(data)
    )


def _rsa_encode(plaintext: bytes) -> tuple[str, bytes]:
    if type(plaintext) is not bytes or not 1 <= len(plaintext) <= _RSA_MAX_PLAINTEXT_BYTES:
        raise ValueError('Invalid 115 protocol data')
    key = secrets.token_bytes(16)
    transformed = key + _rsa_xor(_rsa_xor(plaintext, _rsa_derive(key, 4))[::-1], _RSA_CLIENT_KEY)
    encrypted = bytearray()
    for start in range(0, len(transformed), _RSA_BLOCK_BYTES - 11):
        chunk = transformed[start:start + _RSA_BLOCK_BYTES - 11]
        padding = bytes(secrets.randbelow(255) + 1 for _ in range(_RSA_BLOCK_BYTES - len(chunk) - 3))
        block = b'\x00\x02' + padding + b'\x00' + chunk
        encrypted.extend(pow(int.from_bytes(block, 'big'), _RSA_EXPONENT, _RSA_MODULUS).to_bytes(_RSA_BLOCK_BYTES, 'big'))
    return base64.b64encode(encrypted).decode('ascii'), key


def _rsa_decode(ciphertext: str, key: bytes) -> bytes:
    if (type(ciphertext) is not str or not ciphertext
            or len(ciphertext) > ((_RSA_MAX_CIPHERTEXT_BYTES + 2) // 3) * 4
            or type(key) is not bytes or len(key) != 16):
        raise ValueError('Invalid 115 protocol data')
    encrypted = base64.b64decode(ciphertext, validate=True)
    if (not encrypted or len(encrypted) > _RSA_MAX_CIPHERTEXT_BYTES
            or len(encrypted) % _RSA_BLOCK_BYTES
            or base64.b64encode(encrypted).decode('ascii') != ciphertext):
        raise ValueError('Invalid 115 protocol data')
    recovered = bytearray()
    for start in range(0, len(encrypted), _RSA_BLOCK_BYTES):
        value = int.from_bytes(encrypted[start:start + _RSA_BLOCK_BYTES], 'big')
        if value >= _RSA_MODULUS:
            raise ValueError('Invalid 115 protocol data')
        block = pow(value, _RSA_EXPONENT, _RSA_MODULUS).to_bytes(_RSA_BLOCK_BYTES, 'big')
        delimiter = block.find(b'\x00', 2)
        if block[:2] != b'\x00\x01' or delimiter < 10 or block[2:delimiter] != b'\xff' * (delimiter - 2):
            raise ValueError('Invalid 115 protocol data')
        recovered.extend(block[delimiter + 1:])
        if len(recovered) > _RSA_MAX_PLAINTEXT_BYTES + 16:
            raise ValueError('Invalid 115 protocol data')
    if len(recovered) <= 16:
        raise ValueError('Invalid 115 protocol data')
    server_key, payload = bytes(recovered[:16]), bytes(recovered[16:])
    return _rsa_xor(_rsa_xor(payload, _rsa_derive(server_key, 12))[::-1], _rsa_derive(key, 4))


# ---------------------------------------------------------------------------
# Playback User-Agent helper
# ---------------------------------------------------------------------------

_MAX_USER_AGENT_LENGTH = 512


def _playback_user_agent(value, *, optional=False):
    """Preserve exact printable ASCII bytes, without echoing rejected input."""
    if value is None and optional:
        return None
    if (type(value) is not str or not 1 <= len(value) <= _MAX_USER_AGENT_LENGTH
            or not value.strip() or value != value.strip()
            or any(ord(char) < 32 or ord(char) > 126 for char in value)):
        raise ValueError('Invalid playback User-Agent')
    return value


# ---------------------------------------------------------------------------
# Core read transport & P115ReadAdapter
# ---------------------------------------------------------------------------

_P115_REQUEST_TIMEOUT_SECONDS = 30.0
_READ_MAX_PAGES = 100
_READ_MAX_NODES = 20_000
_READ_PAGE_SIZE = 1000
_P115_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_READ_ENDPOINTS = frozenset({
    "https://webapi.115.com/files",
    "https://webapi.115.com/files/index_info",
    "https://my.115.com/proapi/3.0/index.php",
})
_P115_VIDEO_SUFFIXES = frozenset({
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "m4v",
    "ts", "m2ts", "webm", "mpg", "mpeg", "rmvb", "iso",
})


def _p115_error(message="115 服务响应无效，请稍后重试"):
    return AppError(message, 502, "ExternalServiceError")


def _p115_identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,24}", value):
        raise AppError("115 文件或目录 ID 无效")
    return value


def _p115_number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,25}", value):
        return int(value)
    raise _p115_error()


def _p115_name(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise _p115_error()
    return value


def _p115_cookie(value):
    if not isinstance(value, str) or not value or len(value) > 16_384 or any(ord(c) < 32 or ord(c) > 126 for c in value):
        raise AppError("115 Cookie 无效", 400, "ConfigurationError")
    return value


@asynccontextmanager
async def _p115_client_scope(client):
    if client is not None:
        yield client
    else:
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=_P115_REQUEST_TIMEOUT_SECONDS,
        ) as owned:
            yield owned


async def _p115_request_bytes(
    client,
    url,
    *,
    params=None,
    data=None,
    cookie=None,
    maximum=_P115_MAX_RESPONSE_BYTES,
    png=False,
    user_agent=None,
    read_budget=None,
):
    if read_budget is not None and type(read_budget) is not ReadBudget:
        raise ValueError('Invalid read budget')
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
        extensions={"timeout": httpx.Timeout(_P115_REQUEST_TIMEOUT_SECONDS).as_dict()},
    )
    directory_json = (
        url in {"https://webapi.115.com/files", "https://webapi.115.com/share/snap", "https://webapi.115.com/files/index_info"}
        and data is None
        and not png
    )
    download_json = (
        url in {"https://proapi.115.com/app/chrome/downurl", "https://proapi.115.com/app/share/downurl"}
        and data is not None
        and not png
    )
    if read_budget is None:
        return await _p115_response_bytes(
            client, request, maximum=maximum, png=png,
            directory_json=directory_json, download_json=download_json,
        )
    async with read_budget.timeout():
        return await _p115_response_bytes(
            client, request, maximum=maximum, png=png,
            read_budget=read_budget, directory_json=directory_json, download_json=download_json,
        )


async def _p115_response_bytes(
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
            raise _p115_error()
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if (mime != ("image/png" if png else "application/json")
                and not (directory_json and mime == "text/html")
                and not (download_json and mime in {"text/html", "text/plain"})):
            raise _p115_error()
        declared = response.headers.get("content-length", "")
        if declared and (not declared.isdigit() or int(declared) > maximum):
            raise _p115_error()
        content = bytearray()
        chunks = response.stream if response_budget is not None else response.aiter_bytes()
        async for chunk in chunks:
            if response_budget is not None:
                response_budget.charge(len(chunk))
            if len(content) + len(chunk) > maximum:
                raise _p115_error()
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
                await _p115_drain_response_close(response)
            except BaseException as error:
                if isinstance(error, asyncio.CancelledError) or not isinstance(
                    primary, (asyncio.CancelledError, ReadBudgetExceeded, KeyboardInterrupt, SystemExit)
                ):
                    raise


async def _p115_drain_response_close(response):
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


async def _p115_json(client, url, *, object_pairs_hook=None, **kwargs):
    content = await _p115_request_bytes(client, url, **kwargs)
    if kwargs.get('read_budget') is not None:
        kwargs['read_budget'].check()
    payload = json.loads(content, object_pairs_hook=object_pairs_hook)
    if not isinstance(payload, dict) or not (
        payload.get("state") is True or type(payload.get("state")) is int and payload["state"] == 1
    ):
        raise _p115_error()
    return payload


def _read_directory_path(payload, parent_id):
    path = payload.get("path")
    if not isinstance(path, list) or not path or len(path) > 512:
        raise _p115_error()
    names = []
    previous = ""
    for index, part in enumerate(path):
        if not isinstance(part, dict):
            raise _p115_error()
        cid = str(_p115_number(part.get("cid")))
        if index == 0:
            if cid != "0":
                raise _p115_error()
        else:
            if str(_p115_number(part.get("pid"))) != previous:
                raise _p115_error()
            names.append(_p115_name(part.get("name")))
        previous = cid
    if previous != parent_id:
        raise AppError("115 目录不存在", 404, "NotFoundError")
    if "cid" in payload and str(_p115_number(payload["cid"])) != parent_id:
        raise _p115_error()
    return "/" + "/".join(names), path


def _read_modified(value):
    if value in (None, "", 0, "0"):
        return None
    timestamp = _p115_number(value)
    if timestamp > 10_000_000_000:
        timestamp //= 1000
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        raise _p115_error() from None


def _read_extract_file_meta(raw: dict) -> dict[str, str]:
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


def _read_node(raw, parent_id, parent_path) -> DriveNode:
    if not isinstance(raw, dict):
        raise _p115_error()
    is_dir = "fid" not in raw
    file_id = str(_p115_number(raw.get("cid") if is_dir else raw.get("fid")))
    actual_parent = str(_p115_number(raw.get("pid") if is_dir else raw.get("cid")))
    if file_id == "0" or actual_parent != parent_id or file_id == parent_id:
        raise _p115_error()
    name = _p115_name(raw.get("n") or raw.get("fn") or raw.get("file_name"))
    return {
        "file_id": file_id,
        "parent_id": actual_parent,
        "name": name,
        "path": parent_path.rstrip("/") + "/" + name,
        "is_dir": is_dir,
        "size_bytes": _p115_number(raw.get("s") or raw.get("fs") or 0),
        "modified_at": _read_modified(raw.get("te")),
        "is_video": not is_dir and name.rsplit(".", 1)[-1].lower() in _P115_VIDEO_SUFFIXES,
    }


class _P115ClientOwner:
    """Optional context lifecycle; an injected client always stays caller-owned."""

    def __init__(self, client=None):
        self._client = client
        self._owned_client = None

    async def __aenter__(self):
        if self._client is None:
            owned = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=_P115_REQUEST_TIMEOUT_SECONDS,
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


class P115ReadAdapter(_P115ClientOwner):
    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        read_budget=None,
        include_index_meta: bool = False,
    ):
        self._cookie = _p115_cookie(cookie)
        if read_budget is not None and type(read_budget) is not ReadBudget:
            raise ValueError('Invalid read budget')
        self._read_budget = read_budget
        self._include_index_meta = bool(include_index_meta)
        self.file_meta: dict[str, dict[str, str]] = {}
        super().__init__(client)

    async def _fetch(self, client, endpoint, **params):
        if endpoint not in _READ_ENDPOINTS:
            raise _p115_error()
        return await _p115_json(
            client, endpoint, params=params, cookie=self._cookie, read_budget=self._read_budget
        )

    async def _files(self, client, parent_id, *, offset=0, limit=None):
        return await self._fetch(
            client,
            "https://webapi.115.com/files",
            cid=parent_id,
            limit=_READ_PAGE_SIZE if limit is None else limit,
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
        parent_id = _p115_identifier(parent_id)
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                return [node for node, _ in await self._browse_rows(client, parent_id)]
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _p115_error() from None

    async def _browse_rows(self, client, parent_id, *, raw_file_id=None):
        """Validate the complete directory, retaining at most one requested raw row."""
        result = []
        seen = set()
        total = None
        parent_path = None
        for _ in range(_READ_MAX_PAGES):
            payload = await self._files(client, parent_id, offset=len(result))
            current_path, _ = _read_directory_path(payload, parent_id)
            count = _p115_number(payload.get("count"))
            if count > _READ_MAX_NODES:
                raise _p115_error("115 目录超出读取预算，请选择较小目录")
            if total is None:
                total, parent_path = count, current_path
            if count != total or current_path != parent_path:
                raise _p115_error("115 目录发生变化，请重试")
            if "offset" in payload and _p115_number(payload["offset"]) != len(result):
                raise _p115_error()
            data = payload.get("data")
            if not isinstance(data, list) or len(data) > _READ_PAGE_SIZE or len(result) + len(data) > total:
                raise _p115_error()
            if not data and len(result) < total:
                raise _p115_error()
            for raw in data:
                node = _read_node(raw, parent_id, parent_path)
                if node["file_id"] in seen:
                    raise _p115_error("115 目录分页重复，请重试")
                seen.add(node["file_id"])
                meta = _read_extract_file_meta(raw) if not node["is_dir"] else {}
                if meta:
                    self.file_meta[node["file_id"]] = meta
                    if self._include_index_meta:
                        node = {**node, **meta}
                result.append((node, raw if node["file_id"] == raw_file_id else None))
            if len(result) == total:
                return result
        raise _p115_error("115 目录超出读取预算，请选择较小目录")

    async def item(self, item_id: str) -> DriveNode:
        """Read a directory breadcrumb in one request; never scan for a file."""
        item_id = _p115_identifier(item_id)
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
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await self._files(client, item_id, limit=1)
                path, parts = _read_directory_path(payload, item_id)
                target = parts[-1]
                return {
                    "file_id": item_id,
                    "parent_id": str(_p115_number(target.get("pid"))),
                    "name": _p115_name(target.get("name")),
                    "path": path,
                    "is_dir": True,
                    "size_bytes": 0,
                    "modified_at": None,
                    "is_video": False,
                }
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _p115_error() from None

    async def validate_directory(self, directory_id: str) -> DriveNode:
        """Verify even root with one bounded read, without scanning children."""
        directory_id = _p115_identifier(directory_id)
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await self._files(client, directory_id, limit=1)
                path, parts = _read_directory_path(payload, directory_id)
                target = parts[-1]
                return {
                    "file_id": directory_id,
                    "parent_id": "" if directory_id == "0" else str(_p115_number(target.get("pid"))),
                    "name": "根目录" if directory_id == "0" else _p115_name(target.get("name")),
                    "path": path,
                    "is_dir": True,
                    "size_bytes": 0,
                    "modified_at": None,
                    "is_video": False,
                }
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _p115_error() from None

    async def status(self) -> dict:
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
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
                        raise _p115_error()
                else:
                    _read_directory_path(await self._files(client, "0", limit=1), "0")
                space_payload = await self._fetch(
                    client,
                    "https://webapi.115.com/files/index_info",
                    count_space_nums=0,
                )
                data = space_payload.get("data")
                if not isinstance(data, dict):
                    raise _p115_error()
                space = data.get("space_info", {})
                if not isinstance(space, dict):
                    raise _p115_error()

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
            raise _p115_error() from None


# ---------------------------------------------------------------------------
# QR login adapter
# ---------------------------------------------------------------------------

_LOGIN_APPS = frozenset({"web", "android", "ios", "tv", "alipaymini", "wechatmini"})
_LOGIN_MAX_QRCODE_BYTES = 256 * 1024
_LOGIN_ORIGIN = "https://qrcodeapi.115.com"
_LOGIN_STATES = {0: "waiting", 1: "scanned", 2: "confirmed", -1: "expired", -2: "cancelled"}


def _login_app(app):
    if not isinstance(app, str) or app not in _LOGIN_APPS:
        raise AppError("115 登录设备类型无效")
    return app


def _login_token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise AppError("115 二维码参数无效")
    return value


def _login_token_data(data):
    if not isinstance(data, dict) or set(data) != {"uid", "sign", "time"}:
        raise AppError("115 二维码参数无效")
    if type(data["time"]) is not int or not 0 < data["time"] < 10**13:
        raise AppError("115 二维码参数无效")
    return {"uid": _login_token(data["uid"]), "sign": _login_token(data["sign"]), "time": data["time"]}


async def _login_close_response(response):
    """Finish closing the login stream even when its caller is cancelled."""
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


async def _login_json(client, endpoint, *, app="android", token_data=None):
    """Endpoint-specific MIME exceptions for the official token and poll GETs."""
    if endpoint == "token":
        url = f"{_LOGIN_ORIGIN}/api/1.0/{_login_app(app)}/1.0/token/"
        params, compatible_mime = None, "text/html"
    elif endpoint == "poll":
        url = f"{_LOGIN_ORIGIN}/get/status/"
        params, compatible_mime = _login_token_data(token_data), "text/plain"
    else:
        raise _p115_error()
    request = httpx.Request(
        "GET",
        url,
        params=params,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        extensions={"timeout": httpx.Timeout(_P115_REQUEST_TIMEOUT_SECONDS).as_dict()},
    )
    response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    primary = None
    try:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _p115_error()
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in {"application/json", compatible_mime}:
            raise _p115_error()
        declared = response.headers.get("content-length")
        if declared is not None and (
            not re.fullmatch(r"[0-9]+", declared) or int(declared) > _P115_MAX_RESPONSE_BYTES
        ):
            raise _p115_error()
        content = bytearray()
        async for chunk in response.stream:
            if len(content) + len(chunk) > _P115_MAX_RESPONSE_BYTES:
                raise _p115_error()
            content.extend(chunk)
        if declared is not None and len(content) != int(declared):
            raise _p115_error()
        payload = json.loads(content)
        if not isinstance(payload, dict) or not (
            payload.get("state") is True or type(payload.get("state")) is int and payload["state"] == 1
        ):
            raise _p115_error()
        return payload
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            await _login_close_response(response)
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError) or primary is None:
                raise


def _login_png(content):
    """Check bounded PNG framing, dimensions, chunk CRCs, and terminator."""
    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise _p115_error()
    offset, chunks, image_data = 8, 0, False
    while offset + 12 <= len(content):
        length = struct.unpack_from(">I", content, offset)[0]
        kind = content[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(content) or not re.fullmatch(b"[A-Za-z]{4}", kind):
            raise _p115_error()
        data = content[offset + 8:offset + 8 + length]
        crc = struct.unpack_from(">I", content, offset + 8 + length)[0]
        if zlib.crc32(kind + data) & 0xffffffff != crc:
            raise _p115_error()
        if chunks == 0:
            if kind != b"IHDR" or length != 13:
                raise _p115_error()
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", data)
            if not (
                0 < width <= 2048
                and 0 < height <= 2048
                and depth in {1, 2, 4, 8, 16}
                and color in {0, 2, 3, 4, 6}
                and compression == filtering == 0
                and interlace in {0, 1}
            ):
                raise _p115_error()
        elif kind == b"IHDR":
            raise _p115_error()
        if kind == b"IDAT":
            image_data = True
        if kind == b"IEND":
            if length or not image_data or end != len(content):
                raise _p115_error()
            return content
        offset, chunks = end, chunks + 1
    raise _p115_error()


class P115LoginAdapter(_P115ClientOwner):
    async def start(self, app="android") -> dict:
        app = _login_app(app)
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await _login_json(client, "token", app=app)
                data = payload.get("data")
                if not isinstance(data, dict):
                    raise _p115_error()
                try:
                    token = _login_token_data({key: data.get(key) for key in ("uid", "sign", "time")})
                except AppError:
                    raise _p115_error() from None
                content = await _p115_request_bytes(
                    client,
                    f"{_LOGIN_ORIGIN}/api/1.0/web/1.0/qrcode",
                    params={"uid": token["uid"]},
                    png=True,
                    maximum=_LOGIN_MAX_QRCODE_BYTES,
                )
                return {"token_data": token, "qrcode": base64.b64encode(_login_png(content)).decode("ascii")}
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _p115_error() from None

    async def poll(self, token_data) -> str:
        token = _login_token_data(token_data)
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await _login_json(client, "poll", token_data=token)
                data = payload.get("data")
                status = data.get("status") if isinstance(data, dict) else None
                if type(status) is not int or status not in _LOGIN_STATES:
                    raise _p115_error()
                return _LOGIN_STATES[status]
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _p115_error() from None

    async def result(self, uid, app="android") -> dict:
        uid, app = _login_token(uid), _login_app(app)
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await _p115_json(
                    client,
                    f"{_LOGIN_ORIGIN}/app/1.0/{app}/1.0/login/qrcode/",
                    data={"account": uid},
                    user_agent="UPhone/1.0.0" if app == "ios" else None,
                )
                data = payload.get("data")
                if not isinstance(data, dict):
                    raise _p115_error()
                cookies = data.get("cookie")
                if isinstance(cookies, dict):
                    selected = {key: cookies[key] for key in ("UID", "CID", "SEID", "KID") if key in cookies}
                    if not {"UID", "CID", "SEID"} <= selected.keys() or any(
                        not isinstance(value, str) or not value or re.search(r"[;\s]", value)
                        for value in selected.values()
                    ):
                        raise _p115_error()
                    cookies = "; ".join(f"{key}={value}" for key, value in selected.items())
                try:
                    cookie = _p115_cookie(cookies)
                except AppError:
                    raise _p115_error() from None
                parts = [part.strip().split("=", 1) for part in cookie.split(";") if part.strip()]
                if any(len(part) != 2 or not re.fullmatch(r"[A-Za-z0-9_]+", part[0]) or not part[1] for part in parts):
                    raise _p115_error()
                names = [part[0] for part in parts]
                if len(names) != len(set(names)) or not {"UID", "CID", "SEID"} <= set(names):
                    raise _p115_error()
                cookie = "; ".join(f"{key}={value}" for key, value in parts if key in {"UID", "CID", "SEID", "KID"})
                user_id = data.get("user_id")
                user_name = data.get("user_name")
                vip = data.get("is_vip")
                return {
                    "cookie": cookie,
                    "user_info": {
                        "user_id": (
                            str(user_id)
                            if type(user_id) is int or isinstance(user_id, str) and re.fullmatch(r"[0-9]{1,25}", user_id)
                            else ""
                        ),
                        "user_name": user_name[:256] if isinstance(user_name, str) else "",
                        "is_vip": vip if type(vip) is int and 0 <= vip <= 100 else None,
                    },
                }
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _p115_error() from None


# ---------------------------------------------------------------------------
# Anonymous share snapshot reader
# ---------------------------------------------------------------------------

_SHARE_ENDPOINT = "https://webapi.115.com/share/snap"
_SHARE_REQUEST_TIMEOUT_SECONDS = 30.0
_SHARE_PAGE_SIZE = 1000
_SHARE_MAX_PAGES = 100
_SHARE_MAX_NODES = 20_000
_SHARE_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_SHARE_VIDEO_SUFFIXES = _P115_VIDEO_SUFFIXES


def _share_error():
    return AppError("115 分享读取失败，请稍后重试", 502, "ExternalServiceError")


def _share_timeout():
    return AppError("115 分享读取超时，请稍后重试", 504, "ExternalServiceError")


def _share_context(share_code, receive_code, parent_id="0"):
    if (not isinstance(share_code, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", share_code)
            or not isinstance(receive_code, str) or not re.fullmatch(r"(?:[A-Za-z0-9]{4})?", receive_code)
            or not isinstance(parent_id, str) or not re.fullmatch(r"0|[1-9][0-9]{0,24}", parent_id)):
        raise AppError("115 分享参数无效", 400, "ValidationError")
    return share_code, receive_code, parent_id


def _share_integer(value, *, minimum=0, maximum=BIGINT_MAX):
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,25}", value):
        number = int(value)
    else:
        raise _share_error()
    if not minimum <= number <= maximum:
        raise _share_error()
    return number


def _share_id(value):
    number = _share_integer(value, maximum=10**25 - 1)
    return str(number)


def _share_name(value, maximum=4096):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise _share_error()
    return value


def _share_first(mapping, keys, default=None):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _share_metadata(data):
    meta = data.get("shareinfo", {})
    if not isinstance(meta, dict):
        raise _share_error()
    title = _share_first(meta, ("share_title", "title"), data.get("share_title"))
    if title in (None, ""):
        title = "115分享"
    else:
        title = _share_name(title, 512)
    raw_size = _share_first(meta, ("size", "file_size", "share_size", "total_size", "total_file_size"))
    size = None if raw_size is None else _share_integer(raw_size)
    raw_expiry = _share_first(meta, ("expire_time", "share_ex_time", "end_time"))
    expiry = None if raw_expiry is None else _share_integer(raw_expiry, minimum=-1, maximum=MAX_TIMESTAMP)
    if expiry == 0:
        expiry = None
    return ShareInfo(title=title, size_bytes=size, expire_at=expiry)


def _share_location(data, parent_id):
    """Optional server breadcrumbs; absent paths remain current-layer relative."""
    if "cid" in data and _share_id(data["cid"]) != parent_id:
        raise _share_error()
    if "path" not in data:
        return "/", None
    parts = data["path"]
    if not isinstance(parts, list) or not 1 <= len(parts) <= 512:
        raise _share_error()
    names, ids = [], []
    previous = None
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            raise _share_error()
        cid = _share_id(part.get("cid"))
        if cid in ids:
            raise _share_error()
        if index == 0:
            if cid != "0":
                raise _share_error()
        else:
            if _share_id(part.get("pid")) != previous:
                raise _share_error()
            name = _share_name(_share_first(part, ("name", "n")))
            if "/" in name or "\\" in name:
                raise _share_error()
            names.append(name)
        ids.append(cid)
        previous = cid
    if previous != parent_id:
        raise _share_error()
    path = "/" + "/".join(names)
    if len(path) > 8192:
        raise _share_error()
    return path, tuple(zip(ids, ("", *names)))


def _share_modified(raw):
    value = _share_first(raw, ("te", "t", "user_ptime"))
    if value is None or value == "" or type(value) is int and value == 0 or value == "0":
        return None
    stamp = _share_integer(value, maximum=MAX_TIMESTAMP)
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        raise _share_error() from None


def _share_node(raw, parent_id, parent_path):
    if not isinstance(raw, dict):
        raise _share_error()
    is_dir = "fid" not in raw
    identity = _share_id(raw.get("cid") if is_dir else raw.get("fid"))
    if identity == "0" or identity == parent_id:
        raise _share_error()
    parent_key = "pid" if is_dir else "cid"
    if parent_key in raw and _share_id(raw[parent_key]) != parent_id:
        raise _share_error()
    name = _share_name(_share_first(raw, ("n", "name", "fn", "file_name")))
    if "/" in name or "\\" in name:
        raise _share_error()
    size_value = _share_first(raw, ("s", "size", "fs"), 0 if is_dir else None)
    size = _share_integer(size_value)
    path = parent_path.rstrip("/") + "/" + name if parent_path else name
    return ShareNode(
        file_id=identity,
        parent_id=parent_id,
        name=name,
        path=path,
        is_dir=is_dir,
        size_bytes=size,
        modified_at=_share_modified(raw),
        is_video=not is_dir and name.rsplit(".", 1)[-1].casefold() in _SHARE_VIDEO_SUFFIXES,
    )


class P115ShareReader(_P115ClientOwner):
    def __init__(self, *, client: httpx.AsyncClient | None = None, read_budget: ReadBudget | None = None):
        if read_budget is not None and type(read_budget) is not ReadBudget:
            raise ValueError('Invalid read budget')
        super().__init__(client)
        self._read_budget = read_budget
        self._root_cache: tuple[tuple[str, str], tuple[ShareNode, ...]] | None = None

    async def aclose(self):
        self._root_cache = None
        await super().aclose()

    async def _fetch(self, client, share_code, receive_code, parent_id, *, limit, offset):
        content = await _p115_request_bytes(
            client,
            _SHARE_ENDPOINT,
            maximum=_SHARE_MAX_RESPONSE_BYTES,
            read_budget=self._read_budget,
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
        if (not isinstance(value, dict)
                or not (value.get("state") is True or type(value.get("state")) is int and value["state"] == 1)
                or not isinstance(value.get("data"), dict)):
            raise _share_error()
        return value["data"]

    async def info(self, *, share_code: str, receive_code: str) -> ShareInfo:
        _share_context(share_code, receive_code)
        if self._read_budget is not None:
            self._read_budget.check()
        self._root_cache = None
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _SHARE_REQUEST_TIMEOUT_SECONDS
            async with asyncio.timeout_at(deadline), _p115_client_scope(self._client) as client:
                data = await self._fetch(client, share_code, receive_code, "0", limit=1, offset=0)
                result = _share_metadata(data)
                try:
                    count = _share_integer(data.get("count"), maximum=_SHARE_MAX_NODES)
                    items = data.get("list")
                    if count == 1 and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
                        if "offset" in data and _share_integer(data["offset"]) != 0:
                            raise _share_error()
                        path, _ = _share_location(data, "0")
                        node = _share_node(items[0], "0", path)
                        self._root_cache = ((share_code, receive_code), (node,))
                except AppError:
                    pass
                except ValueError as _exc:
                    if type(_exc).__name__ != 'ValidationError':
                        raise
                if loop.time() >= deadline:
                    self._root_cache = None
                    raise _share_timeout()
                if self._read_budget is not None:
                    self._read_budget.check()
                return result
        except ReadBudgetExceeded:
            self._root_cache = None
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise _share_timeout() from None
        except AppError as exc:
            if exc.status == 504:
                raise _share_timeout() from None
            raise _share_error() from None
        except Exception:
            raise _share_error() from None

    async def browse(
        self,
        *,
        share_code: str,
        receive_code: str,
        parent_id: str = "0",
    ) -> list[ShareNode]:
        _share_context(share_code, receive_code, parent_id)
        if self._read_budget is not None:
            self._read_budget.check()
        if parent_id == "0" and self._root_cache is not None and self._root_cache[0] == (share_code, receive_code):
            return list(self._root_cache[1])
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _SHARE_REQUEST_TIMEOUT_SECONDS
            async with asyncio.timeout_at(deadline), _p115_client_scope(self._client) as client:
                nodes, seen = [], set()
                total, location = None, None
                has_offset = None
                for _ in range(_SHARE_MAX_PAGES):
                    offset = len(nodes)
                    data = await self._fetch(
                        client, share_code, receive_code, parent_id,
                        limit=_SHARE_PAGE_SIZE, offset=offset,
                    )
                    count = _share_integer(data.get("count"), maximum=_SHARE_MAX_NODES)
                    path, fingerprint = _share_location(data, parent_id)
                    if total is None:
                        total, location = count, (path, fingerprint)
                        has_offset = "offset" in data
                    if count != total or location != (path, fingerprint):
                        raise _share_error()
                    if has_offset != ("offset" in data):
                        raise _share_error()
                    if "offset" in data and _share_integer(data["offset"]) != offset:
                        raise _share_error()
                    items = data.get("list")
                    if (not isinstance(items, list) or len(items) > _SHARE_PAGE_SIZE
                            or offset + len(items) > total or not items and offset < total):
                        raise _share_error()
                    for raw in items:
                        node = _share_node(raw, parent_id, path)
                        if node.file_id in seen:
                            raise _share_error()
                        seen.add(node.file_id)
                        nodes.append(node)
                    if loop.time() >= deadline:
                        raise _share_timeout()
                    if len(nodes) == total:
                        result = sorted(nodes, key=lambda node: (not node.is_dir, node.name.casefold()))
                        if loop.time() >= deadline:
                            raise _share_timeout()
                        if self._read_budget is not None:
                            self._read_budget.check()
                        return result
                raise _share_error()
        except ReadBudgetExceeded:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise _share_timeout() from None
        except AppError as exc:
            if exc.status == 504:
                raise _share_timeout() from None
            raise _share_error() from None
        except Exception:
            raise _share_error() from None


# ---------------------------------------------------------------------------
# Owned file resource adapter
# ---------------------------------------------------------------------------

_FILE_ENDPOINT = 'https://proapi.115.com/app/chrome/downurl'
_FILE_USER_AGENT = 'Mozilla/5.0 HyperMS/1.0'


def _file_unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Invalid 115 protocol data')
        result[key] = value
    return result


def _file_download_policy(
    url: str,
    now: int,
    user_agent: str = _FILE_USER_AGENT,
) -> tuple[dict[str, str], int | None]:
    user_agent = _playback_user_agent(user_agent)
    if (type(url) is not str or not url or len(url) > 8192
            or any(ord(c) < 33 or ord(c) > 126 for c in url) or '\\' in url
            or re.search(r'%(?![0-9A-Fa-f]{2})', url)):
        raise _p115_error()
    parsed = urlsplit(url)
    host = parsed.hostname
    if (parsed.scheme != 'https' or not parsed.netloc or not host
            or parsed.username is not None or parsed.password is not None or parsed.fragment
            or parsed.port is not None and not 1 <= parsed.port <= 65535):
        raise _p115_error()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        if (len(host) > 253 or len(labels) < 2
                or any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) for label in labels)
                or not re.fullmatch(r'[A-Za-z]{2,63}', labels[-1])
                or labels[-1].lower() in {'localhost', 'local', 'internal', 'invalid', 'test', 'example'}):
            raise _p115_error()
    else:
        if not address.is_global:
            raise _p115_error()
    query = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=256, errors='strict')
    flags = [value for name, value in query if name == 'f']
    if len(flags) != 1 or flags[0] not in ('', '1'):
        raise _p115_error()
    expiry = [value for name, value in query if name == 't']
    expires_at = None
    if expiry:
        if len(expiry) != 1 or not re.fullmatch(r'[1-9][0-9]{0,11}', expiry[0]):
            raise _p115_error()
        expires_at = int(expiry[0])
        if expires_at <= now or expires_at > 253_402_300_799:
            raise _p115_error()
    return ({'User-Agent': user_agent} if flags[0] == '1' else {}), expires_at


class P115FileResourceAdapter(P115ReadAdapter):
    async def _resolve_by_pickcode(
        self,
        client: httpx.AsyncClient,
        *,
        parent_id: str,
        file_id: str,
        pickcode: str | None,
        user_agent: str,
        expected_name: str | None = None,
        expected_size_bytes: int | None = None,
    ) -> FileResource:
        if type(pickcode) is not str or not re.fullmatch(r'[A-Za-z0-9]{1,128}', pickcode):
            raise _p115_error()
        encoded, key = _rsa_encode(json.dumps({'pickcode': pickcode}, separators=(',', ':')).encode('utf-8'))
        outer = await _p115_json(
            client,
            _FILE_ENDPOINT,
            params={'t': int(time())},
            data={'data': encoded},
            cookie=self._cookie,
            user_agent=user_agent,
            object_pairs_hook=_file_unique_object,
        )
        encrypted = outer.get('data')
        if type(encrypted) is not str:
            raise _p115_error()
        payload = json.loads(_rsa_decode(encrypted, key), object_pairs_hook=_file_unique_object)
        if type(payload) is not dict or set(payload) != {file_id}:
            raise _p115_error()
        info = payload[file_id]
        if type(info) is not dict or info.get('pick_code') != pickcode:
            raise _p115_error()
        file_name = _p115_name(info.get('file_name'))
        file_size = _p115_number(info.get('file_size'))
        if expected_name is not None and file_name != expected_name:
            raise _p115_error()
        if expected_size_bytes is not None and file_size != expected_size_bytes:
            raise _p115_error()
        meta: dict[str, str] = {'pickcode': pickcode}
        sha_raw = info.get('sha1') if info.get('sha1') is not None else info.get('sha')
        if isinstance(sha_raw, str) and re.fullmatch(r'[0-9A-Fa-f]{40}', sha_raw):
            meta['sha1'] = sha_raw.upper()
        self.file_meta[file_id] = meta
        target = info.get('url')
        if type(target) is not dict:
            raise _p115_error()
        url = target.get('url')
        headers, expires_at = _file_download_policy(url, int(time()), user_agent)
        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name=file_name,
            size_bytes=file_size,
            url=url,
            headers=headers,
            expires_at=expires_at,
        )

    async def resolve(
        self,
        *,
        parent_id: str,
        file_id: str,
        user_agent: str | None = None,
        pickcode: str | None = None,
    ) -> FileResource:
        user_agent = _playback_user_agent(user_agent) if user_agent is not None else _FILE_USER_AGENT
        parent_id, file_id = _p115_identifier(parent_id), _p115_identifier(file_id)
        if pickcode is not None and (type(pickcode) is not str or not re.fullmatch(r'[A-Za-z0-9]{1,128}', pickcode)):
            raise _p115_error()
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                if pickcode:
                    return await self._resolve_by_pickcode(
                        client,
                        parent_id=parent_id,
                        file_id=file_id,
                        pickcode=pickcode,
                        user_agent=user_agent,
                    )
                rows = await self._browse_rows(client, parent_id, raw_file_id=file_id)
                matches = [(node, raw) for node, raw in rows if node['file_id'] == file_id and not node['is_dir']]
                if len(matches) != 1:
                    raise AppError('115 文件不存在', 404, 'NotFoundError')
                node, raw = matches[0]
                resolved_pc = raw.get('pc') if isinstance(raw, dict) else None
                return await self._resolve_by_pickcode(
                    client,
                    parent_id=parent_id,
                    file_id=file_id,
                    pickcode=resolved_pc,
                    user_agent=user_agent,
                    expected_name=node['name'],
                    expected_size_bytes=node['size_bytes'],
                )
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError, OverflowError):
            raise _p115_error() from None


# ---------------------------------------------------------------------------
# Share playback adapters (account chrome & plugin-current chrome)
# ---------------------------------------------------------------------------

_SP_PLAYBACK_MODE_KEY = 'p115.share.account.chrome'
_SP_SHARE_READER_KEY = 'p115.share'
_SP_ENDPOINT = 'https://proapi.115.com/app/share/downurl'
_SP_BIGINT_MAX = 9_223_372_036_854_775_807


def _sp_timeout():
    return AppError('115 分享播放解析超时，请稍后重试', 504, 'ExternalServiceError')


def _sp_name(value):
    if (type(value) is not str or not value.strip() or len(value) > 4096
            or '/' in value or '\\' in value
            or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in value)):
        raise _p115_error()
    return value


class P115SharePlaybackAdapter(_P115ClientOwner):
    """Consume core's current private context; never retain its credential."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        super().__init__(client)

    async def __aenter__(self) -> 'P115SharePlaybackAdapter':
        return await super().__aenter__()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await super().__aexit__(exc_type, exc, tb)

    async def resolve(self, *, context: SharePlaybackContext) -> SharePlaybackResolution:
        try:
            context = rebuild_share_playback_context(context)
            user_agent = context.user_agent.get_secret_value() if context.user_agent is not None else _FILE_USER_AGENT
            snapshot = context.snapshot
            target = snapshot.target
            reference = target.reference
            if (target.playback_mode_key != _SP_PLAYBACK_MODE_KEY
                    or target.credential_mode != 'account'
                    or reference.platform != '115'
                    or snapshot.share_reader_key != _SP_SHARE_READER_KEY
                    or context.credential is None):
                raise _p115_error()
            resource, resolved_at = await _sp_resolve_resource(
                self._client,
                parent_id=reference.parent_id,
                file_id=reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                credential=context.credential.get_secret_value(),
                user_agent=user_agent,
            )
            return SharePlaybackResolution(snapshot=snapshot, resource=resource, resolved_at=resolved_at)
        except (TimeoutError, httpx.TimeoutException):
            raise _sp_timeout() from None
        except Exception:
            raise _p115_error() from None


async def _sp_resolve_resource(client, *, parent_id, file_id, share_code, receive_code, credential, user_agent):
    """One reviewed wire protocol shared by fixed-account and plugin-current modes."""
    parent_id = _p115_identifier(parent_id)
    file_id = _p115_identifier(file_id)
    if file_id == '0':
        raise _p115_error()
    share_code, receive_code, _ = _share_context(share_code, receive_code, parent_id)
    cookie = _p115_cookie(credential)
    encoded, key = _rsa_encode(
        json.dumps(
            {'share_code': share_code, 'receive_code': receive_code, 'file_id': file_id},
            separators=(',', ':'),
        ).encode('utf-8')
    )
    async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(client) as active_client:
        outer = await _p115_json(
            active_client,
            _SP_ENDPOINT,
            data={'data': encoded},
            cookie=cookie,
            user_agent=user_agent,
            object_pairs_hook=_file_unique_object,
        )
        encrypted = outer.get('data')
        if type(encrypted) is not str:
            raise _p115_error()
        data = json.loads(_rsa_decode(encrypted, key), object_pairs_hook=_file_unique_object)
        if type(data) is not dict:
            raise _p115_error()
        wire_id = data.get('fid')
        if type(wire_id) is int:
            wire_id = str(wire_id)
        if type(wire_id) is not str or wire_id != file_id:
            raise _p115_error()
        size = _p115_number(data.get('fs'))
        if size > _SP_BIGINT_MAX:
            raise _p115_error()
        name = _sp_name(data.get('fn'))
        url_info = data.get('url')
        if type(url_info) is not dict:
            raise _p115_error()
        url = url_info.get('url')
        resolved_at = int(time())
        headers, expires_at = _file_download_policy(url, resolved_at, user_agent)
        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name=name,
            size_bytes=size,
            url=url,
            headers=headers,
            expires_at=expires_at,
        ), resolved_at


class P115CurrentSharePlaybackAdapter(_P115ClientOwner):
    """No persistent account binding; core provides this request's current credential."""

    async def resolve(self, *, context):
        try:
            context = _rebuild(context, RegisteredSharePlaybackContext)
            if (context.mode_key != 'p115.share.current.chrome'
                    or context.reader_key != _SP_SHARE_READER_KEY
                    or context.reference.platform != '115'):
                raise ValueError
            resource, resolved_at = await _sp_resolve_resource(
                self._client,
                parent_id=context.reference.parent_id,
                file_id=context.reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                credential=context.credential.get_secret_value(),
                user_agent=context.user_agent.get_secret_value(),
            )
            return RegisteredShareResolution(
                reference=context.reference,
                request_id=context.request_id,
                resource=resource,
                resolved_at=resolved_at,
            )
        except (TimeoutError, httpx.TimeoutException):
            raise _sp_timeout() from None
        except Exception:
            raise _p115_error() from None


# ---------------------------------------------------------------------------
# Share transfer adapter
# ---------------------------------------------------------------------------

_XFER_ENDPOINT = "https://webapi.115.com/share/receive"
_XFER_MAX_RESPONSE_BYTES = 256 * 1024
_XFER_REQUEST_TIMEOUT_SECONDS = 30.0
_XFER_CLOSE_TIMEOUT_SECONDS = 0.5
_XFER_DUPLICATE_CODES = frozenset({4100024})
_XFER_DUPLICATE_PHRASES = ('已接收过', '重复接收', '已经转存过')
_XFER_MESSAGE_FIELDS = ('message', 'error', 'msg', 'error_msg', 'errMsg')


def _xfer_text(value, pattern):
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise TransferInputError()
    return value


async def _xfer_close(resource):
    """Bound cleanup, cancel and reap its task, preserving caller cancellation."""
    task = asyncio.create_task(resource.aclose())
    deadline = asyncio.get_running_loop().time() + _XFER_CLOSE_TIMEOUT_SECONDS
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
        raise TransferUncertain()
    return task.result()


def _xfer_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TransferUncertain()
        result[key] = value
    return result


def _xfer_outcome(content):
    payload = json.loads(
        content,
        object_pairs_hook=_xfer_pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(TransferUncertain()),
    )
    if not isinstance(payload, dict):
        raise TransferUncertain()
    codes = []
    for field in ('errno', 'errNo', 'errcode', 'error_code', 'code'):
        if field not in payload:
            continue
        value = payload[field]
        if type(value) is int and abs(value) <= 2**31 - 1:
            codes.append(value)
        elif isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,10}', value) and abs(int(value)) <= 2**31 - 1:
            codes.append(int(value))
        else:
            raise TransferUncertain()
    if any(code in _XFER_DUPLICATE_CODES for code in codes):
        raise TransferAlreadyReceived()
    for field in _XFER_MESSAGE_FIELDS:
        value = payload.get(field)
        if isinstance(value, str) and any(phrase in value for phrase in _XFER_DUPLICATE_PHRASES):
            raise TransferAlreadyReceived()
    state = payload.get('state')
    if (state is True or type(state) is int and state == 1) and all(code == 0 for code in codes):
        return
    if state is False and codes and all(code != 0 for code in codes) and len(set(codes)) == 1:
        raise TransferRejected()
    raise TransferUncertain()


class P115TransferAdapter:
    def __init__(self, cookie, client=None):
        self._cookie = _xfer_text(cookie, r'[\x20-\x7e]{1,16384}')
        self._client = client
        self._owned = False

    async def __aenter__(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=_XFER_REQUEST_TIMEOUT_SECONDS,
            )
            self._owned = True
        return self

    async def aclose(self):
        if self._owned:
            client, self._client, self._owned = self._client, None, False
            await _xfer_close(client)

    async def __aexit__(self, exc_type, primary, traceback):
        try:
            await self.aclose()
        except BaseException as cleanup:
            if isinstance(primary, asyncio.CancelledError):
                return False
            if isinstance(cleanup, asyncio.CancelledError):
                raise
            if isinstance(primary, (TransferRejected, TransferAlreadyReceived, TransferUncertain)):
                return False
            if not isinstance(cleanup, Exception):
                raise
            raise TransferUncertain() from None

    async def transfer_file(self, *, share_code, receive_code, file_id, directory_id) -> None:
        await self._post({
            'share_code': _xfer_text(share_code, r'[A-Za-z0-9]{1,64}'),
            'receive_code': _xfer_text(receive_code, r'(?:[A-Za-z0-9]{4})?'),
            'file_id': _xfer_text(file_id, r'[1-9][0-9]{0,24}'),
            'cid': _xfer_text(directory_id, r'[1-9][0-9]{0,24}'),
        })

    async def transfer_share(self, *, share_code, receive_code, directory_id) -> None:
        await self._post({
            'share_code': _xfer_text(share_code, r'[A-Za-z0-9]{1,64}'),
            'receive_code': _xfer_text(receive_code, r'(?:[A-Za-z0-9]{4})?'),
            'file_id': '',
            'cid': _xfer_text(directory_id, r'[1-9][0-9]{0,24}'),
        })

    async def _post(self, data) -> None:
        if self._client is None:
            raise TransferInputError()
        request = httpx.Request(
            'POST',
            _XFER_ENDPOINT,
            data=data,
            headers={
                'Cookie': self._cookie,
                'Accept': 'application/json',
                'Accept-Encoding': 'identity',
            },
            extensions={'timeout': httpx.Timeout(_XFER_REQUEST_TIMEOUT_SECONDS).as_dict()},
        )
        try:
            async with asyncio.timeout(_XFER_REQUEST_TIMEOUT_SECONDS):
                response = await self._client.send(request, stream=True, auth=None, follow_redirects=False)
                primary = None
                try:
                    if not 200 <= response.status_code < 300:
                        raise TransferUncertain()
                    if response.headers.get('content-encoding', 'identity').strip().lower() != 'identity':
                        raise TransferUncertain()
                    if response.headers.get('content-type', '').split(';', 1)[0].strip().lower() not in {
                        'application/json', 'text/html', 'text/plain',
                    }:
                        raise TransferUncertain()
                    declared = response.headers.get('content-length')
                    if declared is not None and (
                        not re.fullmatch(r'[0-9]{1,12}', declared) or int(declared) > _XFER_MAX_RESPONSE_BYTES
                    ):
                        raise TransferUncertain()
                    content = bytearray()
                    async for chunk in response.stream:
                        if len(content) + len(chunk) > _XFER_MAX_RESPONSE_BYTES:
                            raise TransferUncertain()
                        content.extend(chunk)
                    _xfer_outcome(bytes(content))
                except BaseException as exc:
                    primary = exc
                    raise
                finally:
                    try:
                        await _xfer_close(response)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if not isinstance(primary, asyncio.CancelledError):
                            raise TransferUncertain() from None
        except asyncio.CancelledError:
            raise
        except (TransferRejected, TransferAlreadyReceived, TransferUncertain):
            raise
        except Exception:
            raise TransferUncertain() from None


# ---------------------------------------------------------------------------
# Offline task lifecycle adapter
# ---------------------------------------------------------------------------

_OFF_ENDPOINT = "https://lixian.115.com/lixianssp/?ac=add_task_urls"
_OFF_TASK_LISTS_ENDPOINT = "https://lixian.115.com/lixian/?ct=lixian&ac=task_lists"
_OFF_TASK_DEL_ENDPOINT = "https://lixian.115.com/lixian/?ct=lixian&ac=task_del"
_OFF_TASK_CLEAR_ENDPOINT = "https://lixian.115.com/lixian/?ct=lixian&ac=task_clear"

_OFF_APP_VER = "27.0.5.7"
_OFF_USER_AGENT = "Mozilla/5.0 115Browser/27.0.5.7"

_OFF_CLEAR_MODE_FLAGS: dict[str, int] = {
    "completed": 0,
    "all": 1,
    "failed": 2,
}
_OFF_STATUS_NAMES: dict[int, str] = {
    2: "completed",
    1: "downloading",
    0: "pending",
    -1: "failed",
}
_OFF_HASH_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_OFF_COOKIE_EXPIRED_CODES = frozenset({99, 990001})


def _off_parse_payload(content: bytes, *, reject_false_without_code: bool = False) -> dict:
    try:
        payload = json.loads(
            content,
            object_pairs_hook=_xfer_pairs,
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
    if any(code in _OFF_COOKIE_EXPIRED_CODES for code in codes):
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


def _off_outcome(content: bytes) -> None:
    _off_parse_payload(content, reject_false_without_code=False)


def _off_safe_int(value: object, *, default: int = 0) -> int:
    if type(value) is int and abs(value) <= 2**53 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,16}", value.strip()):
        parsed = int(value.strip())
        if abs(parsed) <= 2**53 - 1:
            return parsed
    return default


def _off_safe_nonneg_int(value: object, *, default: int = 0) -> int:
    parsed = _off_safe_int(value, default=default)
    return parsed if parsed >= 0 else default


def _off_clean_text(value: object, *, max_length: int, secret: str = "") -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        ch for ch in value.strip() if unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
    )[:max_length].strip()
    if secret and secret in cleaned:
        return ""
    return cleaned


def _off_clean_file_id(value: object) -> str:
    if type(value) is int:
        return str(value) if 0 < value <= 10**25 - 1 else ""
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"[1-9][0-9]{0,24}", stripped):
            return stripped
    return ""


def _off_normalize_percent(raw_percent: object, *, status_code: int) -> float:
    if type(raw_percent) in (int, float) and math.isfinite(float(raw_percent)):
        return round(min(100.0, max(0.0, float(raw_percent))), 2)
    if isinstance(raw_percent, str):
        stripped = raw_percent.strip().rstrip("%").strip()
        if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,6})?", stripped):
            return round(min(100.0, max(0.0, float(stripped))), 2)
    return 100.0 if status_code == 2 else 0.0


def _off_normalize_task(raw: object, *, secret: str = "") -> dict:
    if not isinstance(raw, dict):
        raise OfflineUncertain()
    info_hash = _off_clean_text(raw.get("info_hash"), max_length=128, secret=secret)
    if not info_hash or not _OFF_HASH_PATTERN.fullmatch(info_hash):
        raise OfflineUncertain()
    status_code = _off_safe_int(raw.get("status"), default=0)
    status = _OFF_STATUS_NAMES.get(status_code, "unknown")
    raw_pct = raw.get("percentDone") if "percentDone" in raw else raw.get("percent_done")
    percent_done = _off_normalize_percent(raw_pct, status_code=status_code)
    name = _off_clean_text(raw.get("name"), max_length=512, secret=secret) or info_hash
    return {
        "info_hash": info_hash,
        "name": name,
        "size": _off_safe_nonneg_int(raw.get("size"), default=0),
        "status": status,
        "status_code": status_code,
        "percent_done": percent_done,
        "file_id": _off_clean_file_id(raw.get("file_id")),
        "delete_file_id": _off_clean_file_id(raw.get("delete_file_id")),
        "add_time": _off_safe_nonneg_int(raw.get("add_time"), default=0),
        "url": _off_clean_text(raw.get("url"), max_length=2048, secret=secret),
    }


class P115OfflineAdapter:
    def __init__(self, cookie: str, client: httpx.AsyncClient | None = None):
        try:
            self._cookie = _xfer_text(cookie, r"[\x20-\x7e]{1,16384}")
        except Exception:
            raise OfflineInputError() from None
        self._client = client
        self._owned = False

    async def __aenter__(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=_XFER_REQUEST_TIMEOUT_SECONDS,
            )
            self._owned = True
        return self

    async def aclose(self):
        if self._owned:
            client, self._client, self._owned = self._client, None, False
            await _xfer_close(client)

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
            extensions={"timeout": httpx.Timeout(_XFER_REQUEST_TIMEOUT_SECONDS).as_dict()},
        )
        try:
            async with asyncio.timeout(_XFER_REQUEST_TIMEOUT_SECONDS):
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
                        or int(declared) > _XFER_MAX_RESPONSE_BYTES
                    ):
                        raise OfflineUncertain()
                    content = bytearray()
                    async for chunk in response.stream:
                        if len(content) + len(chunk) > _XFER_MAX_RESPONSE_BYTES:
                            raise OfflineUncertain()
                        content.extend(chunk)
                    return _off_parse_payload(
                        bytes(content),
                        reject_false_without_code=reject_false_without_code,
                    )
                except BaseException as exc:
                    primary = exc
                    raise
                finally:
                    try:
                        await _xfer_close(response)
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
            cid = _xfer_text(directory_id, r"[1-9][0-9]{0,24}")
        except Exception:
            raise OfflineInputError() from None
        uid_match = re.search(r"(?:^|;)\s*UID=([1-9][0-9]{0,24})(?:_|;|$)", self._cookie)
        if not uid_match:
            raise OfflineCookieExpired()
        uid = uid_match.group(1)

        payload = {
            "ac": "add_task_urls",
            "app_ver": _OFF_APP_VER,
            "uid": uid,
            "url[0]": url,
            "wp_path_id": cid,
        }
        try:
            plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            encoded, key = _rsa_encode(plaintext)
        except Exception:
            raise OfflineUncertain() from None

        outer = await self._post_lixian(
            _OFF_ENDPOINT,
            {"data": encoded},
            headers={"User-Agent": _OFF_USER_AGENT},
            reject_false_without_code=True,
        )
        encrypted_data = outer.get("data")
        if not isinstance(encrypted_data, str) or not encrypted_data:
            raise OfflineUncertain()

        try:
            decoded_bytes = _rsa_decode(encrypted_data, key)
        except Exception:
            raise OfflineUncertain() from None

        inner = _off_parse_payload(decoded_bytes, reject_false_without_code=True)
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
            if any(code in _OFF_COOKIE_EXPIRED_CODES for code in item_codes):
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
            _OFF_TASK_LISTS_ENDPOINT,
            {"page": str(page)},
            reject_false_without_code=True,
        )
        raw_tasks = payload.get("tasks")
        if raw_tasks is None:
            raw_tasks = []
        if not isinstance(raw_tasks, list) or len(raw_tasks) > 500:
            raise OfflineUncertain()
        tasks = [_off_normalize_task(item, secret=self._cookie) for item in raw_tasks]
        count = _off_safe_nonneg_int(payload.get("count"), default=len(tasks))
        resolved_page = _off_safe_nonneg_int(payload.get("page"), default=page) or page
        default_pages = 1 if (count > 0 or tasks) else 0
        page_count = _off_safe_nonneg_int(payload.get("page_count"), default=default_pages)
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
            if not _OFF_HASH_PATTERN.fullmatch(cleaned):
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
            _OFF_TASK_DEL_ENDPOINT,
            form_data,
            reject_false_without_code=True,
        )
        return {
            "deleted_hashes": normalized,
            "deleted_count": len(normalized),
            "delete_files": delete_files,
        }

    async def clear_tasks(self, *, mode: str = "completed") -> dict:
        if not isinstance(mode, str) or mode not in _OFF_CLEAR_MODE_FLAGS:
            raise OfflineInputError()
        flag = _OFF_CLEAR_MODE_FLAGS[mode]
        await self._post_lixian(
            _OFF_TASK_CLEAR_ENDPOINT,
            {"flag": str(flag)},
            reject_false_without_code=True,
        )
        return {
            "mode": mode,
            "flag": flag,
            "cleared": True,
        }


# ---------------------------------------------------------------------------
# Cloud share CRUD & manual cookie verification
# ---------------------------------------------------------------------------

_CS_MAX_SHARE_RESPONSE_BYTES = 2 * 1024 * 1024
_CS_SHARE_LIST_ENDPOINT = "https://webapi.115.com/share/slist"
_CS_SHARE_SEND_ENDPOINT = "https://webapi.115.com/share/send"
_CS_SHARE_UPDATE_ENDPOINT = "https://webapi.115.com/share/updateshare"
_CS_USER_INFO_ENDPOINT = "https://my.115.com/proapi/3.0/index.php"
_CS_INDEX_INFO_ENDPOINT = "https://webapi.115.com/files/index_info"

_CS_ALLOWED_ENDPOINTS = frozenset({
    _CS_SHARE_LIST_ENDPOINT,
    _CS_SHARE_SEND_ENDPOINT,
    _CS_SHARE_UPDATE_ENDPOINT,
    _CS_USER_INFO_ENDPOINT,
    _CS_INDEX_INFO_ENDPOINT,
})
_CS_TRUSTED_SHARE_HOSTS = frozenset({"115.com", "www.115.com", "115cdn.com", "anxia.com", "share.115.com"})
_CS_VALID_DURATIONS = frozenset({1, 7, -1})
_CS_SHARE_CODE_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
_CS_RECEIVE_CODE_RE = re.compile(r"^[A-Za-z0-9]{4}$")
_CS_FILE_ID_RE = re.compile(r"^[1-9][0-9]{0,24}$")
_CS_COOKIE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CS_UID_VALUE_RE = re.compile(r"^([1-9][0-9]{0,24})(?:_[A-Za-z0-9_.-]{1,128})?$")
_CS_AUTH_KEYS = ("UID", "CID", "SEID", "KID")


def _cs_external_error(message: str = "115 服务响应无效，请稍后重试") -> AppError:
    return AppError(message, 502, "ExternalServiceError")


def _cs_clean_text(value: object, maximum: int = 256, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = "".join(
        ch for ch in value.strip()
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    )[:maximum].strip()
    return cleaned or fallback


def _cs_coerce_nonneg_int(value: object, default: int = 0) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value.strip()):
        return int(value.strip())
    return default


def _cs_normalize_expire_duration(item: dict) -> int:
    for key in ("expire_duration", "share_ex_duration", "share_duration"):
        raw = item.get(key)
        if type(raw) is int and (raw == -1 or raw > 0):
            return raw
        if isinstance(raw, str):
            token = raw.strip()
            if token in {"-1", "长期", "永久", "长期有效", "永久有效"}:
                return -1
            if token in {"1", "1天"}:
                return 1
            if token in {"7", "7天"}:
                return 7
            m = re.fullmatch(r"([1-9][0-9]{0,4})天?", token)
            if m:
                return int(m.group(1))
    ex_time = item.get("share_ex_time")
    if ex_time in (-1, "-1"):
        return -1
    return -1 if ex_time in (None, "", 0, "0") else 0


def _cs_canonical_share_url(raw_url: object, share_code: str, *, with_password: str = "") -> str:
    base = f"https://115cdn.com/s/{share_code}"
    if isinstance(raw_url, str) and raw_url.strip():
        candidate = raw_url.strip()
        try:
            parsed = urlsplit(candidate)
            host = (parsed.hostname or "").lower()
            expected_path = f"/s/{share_code}"
            if (parsed.scheme == "https" and host in _CS_TRUSTED_SHARE_HOSTS
                    and parsed.username is None and parsed.password is None
                    and parsed.path.rstrip("/") == expected_path):
                base = f"https://{host}{expected_path}"
        except ValueError:
            pass
    if with_password:
        return f"{base}?password={with_password}"
    return base


def _cs_validate_share_code(share_code: object) -> str:
    if not isinstance(share_code, str) or not _CS_SHARE_CODE_RE.fullmatch(share_code.strip()):
        raise AppError("分享码格式无效", 400, "ValidationError")
    return share_code.strip()


def _cs_validate_duration(duration: object) -> int | None:
    if duration is None:
        return None
    if type(duration) is not int or duration not in _CS_VALID_DURATIONS:
        raise AppError("分享有效期仅支持 1 天、7 天或长期（-1）", 400, "ValidationError")
    return duration


def _cs_validate_receive_code(receive_code: object) -> str | None:
    if receive_code is None or receive_code == "":
        return None
    if not isinstance(receive_code, str) or not _CS_RECEIVE_CODE_RE.fullmatch(receive_code):
        raise AppError("提取码须为 4 位字母或数字", 400, "ValidationError")
    return receive_code


def parse_and_normalize_p115_cookie(raw_cookie: object) -> tuple[str, str]:
    """Validate UID/CID/SEID presence and return (normalized_cookie, numeric_uid)."""
    if not isinstance(raw_cookie, str):
        raise AppError("115 Cookie 格式无效，须包含有效的 UID、CID、SEID 字段", 400, "ValidationError")
    stripped = raw_cookie.strip()
    if stripped[:7].lower() == "cookie:":
        stripped = stripped[7:].strip()
    if (not stripped or len(stripped) > 16_384
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in stripped)):
        raise AppError("115 Cookie 格式无效，须包含有效的 UID、CID、SEID 字段", 400, "ValidationError")

    auth_fields: dict[str, str] = {}
    segments = [seg.strip() for seg in stripped.split(";") if seg.strip()]
    if not segments or len(segments) > 128:
        raise AppError("115 Cookie 格式无效，须包含有效的 UID、CID、SEID 字段", 400, "ValidationError")

    for segment in segments:
        if "=" not in segment:
            raise AppError("115 Cookie 格式无效，须包含有效的 UID、CID、SEID 字段", 400, "ValidationError")
        key, value = segment.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not _CS_COOKIE_KEY_RE.fullmatch(key) or not value or any(ch.isspace() for ch in value):
            raise AppError("115 Cookie 格式无效，须包含有效的 UID、CID、SEID 字段", 400, "ValidationError")
        if key in _CS_AUTH_KEYS:
            if key in auth_fields and auth_fields[key] != value:
                raise AppError("115 Cookie 包含重复冲突的认证字段", 400, "ValidationError")
            auth_fields[key] = value

    if not {"UID", "CID", "SEID"} <= auth_fields.keys():
        raise AppError("115 Cookie 缺少必要的 UID、CID 或 SEID 字段", 400, "ValidationError")

    uid_match = _CS_UID_VALUE_RE.fullmatch(auth_fields["UID"])
    if not uid_match:
        raise AppError("115 Cookie 中的 UID 字段格式无效", 400, "ValidationError")

    normalized = "; ".join(f"{key}={auth_fields[key]}" for key in _CS_AUTH_KEYS if key in auth_fields)
    return normalized, uid_match.group(1)


async def _cs_send_115_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    cookie: str,
    params: dict | None = None,
    data: dict | None = None,
) -> dict:
    if url not in _CS_ALLOWED_ENDPOINTS:
        raise _cs_external_error()
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Cookie": cookie,
    }
    request = httpx.Request(
        "POST" if data is not None else "GET",
        url,
        params=params,
        data=data,
        headers=headers,
        extensions={"timeout": httpx.Timeout(_P115_REQUEST_TIMEOUT_SECONDS).as_dict()},
    )
    response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    try:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _cs_external_error()
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in {"application/json", "text/html", "text/plain"}:
            raise _cs_external_error()
        declared = response.headers.get("content-length", "")
        if declared and (not declared.isdigit() or int(declared) > _CS_MAX_SHARE_RESPONSE_BYTES):
            raise _cs_external_error()
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            if len(buf) + len(chunk) > _CS_MAX_SHARE_RESPONSE_BYTES:
                raise _cs_external_error()
            buf.extend(chunk)
        payload = json.loads(bytes(buf))
    finally:
        await response.aclose()
    if not isinstance(payload, dict):
        raise _cs_external_error()
    return payload


def _cs_state_ok(payload: dict) -> bool:
    state = payload.get("state")
    return state is True or (type(state) is int and state == 1)


async def verify_p115_cookie_account(
    normalized_cookie: str,
    uid: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Verify Cookie liveness against 115 user_info and index_info without leaking secrets."""
    try:
        async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(client) as active_client:
            user_payload = await _cs_send_115_json(
                active_client,
                _CS_USER_INFO_ENDPOINT,
                cookie=normalized_cookie,
                params={"method": "user_info", "uid": uid},
            )
            if not _cs_state_ok(user_payload):
                raise AppError("115 Cookie 验证未通过或已失效，请检查后重试", 400, "ConfigurationError")
            account = user_payload.get("data")
            if not isinstance(account, dict) or not account:
                raise _cs_external_error()

            space_payload = await _cs_send_115_json(
                active_client,
                _CS_INDEX_INFO_ENDPOINT,
                cookie=normalized_cookie,
                params={"count_space_nums": 0},
            )
            if not _cs_state_ok(space_payload) or not isinstance(space_payload.get("data"), dict):
                raise AppError("115 Cookie 验证未通过或已失效，请检查后重试", 400, "ConfigurationError")

            raw_uid = account.get("user_id")
            resolved_uid = (
                str(raw_uid)
                if type(raw_uid) is int and raw_uid > 0
                or (isinstance(raw_uid, str) and re.fullmatch(r"[1-9][0-9]{0,24}", raw_uid))
                else uid
            )
            username = _cs_clean_text(
                account.get("user_name") or account.get("username") or account.get("nickname"),
                maximum=64,
            )
            return {
                "available": True,
                "uid": resolved_uid,
                "username": username,
            }
    except AppError:
        raise
    except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
        raise _cs_external_error() from None


class P115CloudShareAdapter(_P115ClientOwner):
    """Provider adapter for 115 cloud share CRUD on an authenticated 115 account."""

    def __init__(self, cookie: str, client: httpx.AsyncClient | None = None):
        if (not isinstance(cookie, str) or not cookie or len(cookie) > 16_384
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in cookie)):
            raise AppError("115 Cookie 无效", 400, "ConfigurationError")
        self._cookie = cookie
        super().__init__(client)

    async def list_shares(self, *, offset: int = 0, limit: int = 20) -> dict:
        if type(offset) is not int or not 0 <= offset <= 100_000:
            raise AppError("分页偏移量无效", 400, "ValidationError")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise AppError("每页条数须为 1–100", 400, "ValidationError")
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await _cs_send_115_json(
                    client,
                    _CS_SHARE_LIST_ENDPOINT,
                    cookie=self._cookie,
                    params={"offset": offset, "limit": limit},
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _cs_external_error() from None

        if not _cs_state_ok(payload):
            raise _cs_external_error("读取 115 云端分享列表失败，请稍后重试")

        container = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_list = container.get("list")
        if raw_list is None:
            raw_list = []
        if not isinstance(raw_list, list) or len(raw_list) > 200:
            raise _cs_external_error()

        items: list[dict] = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                raise _cs_external_error()
            code_raw = str(raw.get("share_code") or "").strip()
            if not _CS_SHARE_CODE_RE.fullmatch(code_raw):
                raise _cs_external_error()
            recv_raw = str(raw.get("receive_code") or "").strip()
            receive_code = recv_raw if _CS_RECEIVE_CODE_RE.fullmatch(recv_raw) else ""
            title = _cs_clean_text(
                raw.get("share_title") or raw.get("file_name") or raw.get("title"),
                maximum=512,
                fallback="未命名分享",
            )
            share_state = _cs_coerce_nonneg_int(raw.get("share_state"), default=0)
            create_time = _cs_coerce_nonneg_int(raw.get("create_time"), default=0)
            receive_count = _cs_coerce_nonneg_int(
                raw.get("receive_count") if raw.get("receive_count") is not None else raw.get("recv_count"),
                default=0,
            )
            items.append({
                "share_code": code_raw,
                "share_title": title,
                "share_url": _cs_canonical_share_url(raw.get("share_url"), code_raw),
                "receive_code": receive_code,
                "expire_duration": _cs_normalize_expire_duration(raw),
                "share_state": share_state,
                "create_time": create_time,
                "receive_count": receive_count,
            })

        total = _cs_coerce_nonneg_int(container.get("count"), default=len(items))
        if total < len(items):
            total = len(items)
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
        }

    async def create_share(
        self,
        *,
        file_ids: list[str],
        duration: int | None = None,
        receive_code: str | None = None,
    ) -> dict:
        if not isinstance(file_ids, list) or not 1 <= len(file_ids) <= 100:
            raise AppError("请选择 1–100 个网盘文件或目录进行分享", 400, "ValidationError")
        normalized_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in file_ids:
            if not isinstance(raw_id, str) or not _CS_FILE_ID_RE.fullmatch(raw_id.strip()):
                raise AppError("115 文件或目录 ID 无效", 400, "ValidationError")
            fid = raw_id.strip()
            if fid not in seen:
                seen.add(fid)
                normalized_ids.append(fid)

        checked_duration = _cs_validate_duration(duration)
        checked_code = _cs_validate_receive_code(receive_code)

        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                send_payload = await _cs_send_115_json(
                    client,
                    _CS_SHARE_SEND_ENDPOINT,
                    cookie=self._cookie,
                    data={
                        "file_ids": ",".join(normalized_ids),
                        "ignore_warn": 1,
                        "is_asc": 1,
                        "order": "file_name",
                    },
                )
                if not _cs_state_ok(send_payload):
                    raise _cs_external_error("创建 115 云端分享失败，请稍后重试")

                share_data = send_payload.get("data")
                if not isinstance(share_data, dict):
                    raise _cs_external_error()
                share_code = str(share_data.get("share_code") or "").strip()
                if not _CS_SHARE_CODE_RE.fullmatch(share_code):
                    raise _cs_external_error()

                returned_code_raw = str(share_data.get("receive_code") or "").strip()
                returned_code = returned_code_raw if _CS_RECEIVE_CODE_RE.fullmatch(returned_code_raw) else ""
                final_code = checked_code or returned_code

                if checked_duration is not None or (checked_code is not None and checked_code != returned_code):
                    update_form: dict[str, object] = {"share_code": share_code}
                    if checked_duration is not None:
                        update_form["share_duration"] = checked_duration
                    if checked_code is not None:
                        update_form["receive_code"] = checked_code
                        update_form["is_custom_code"] = 1
                    elif returned_code:
                        update_form["receive_code"] = returned_code
                    update_payload = await _cs_send_115_json(
                        client,
                        _CS_SHARE_UPDATE_ENDPOINT,
                        cookie=self._cookie,
                        data=update_form,
                    )
                    if not _cs_state_ok(update_payload):
                        raise _cs_external_error("115 分享已生成，但应用有效期或访问码失败")
                    update_data = update_payload.get("data")
                    if checked_code is None and isinstance(update_data, dict):
                        maybe_code = str(update_data.get("receive_code") or "").strip()
                        if _CS_RECEIVE_CODE_RE.fullmatch(maybe_code):
                            final_code = maybe_code

                share_url = _cs_canonical_share_url(
                    share_data.get("share_url"),
                    share_code,
                    with_password=final_code,
                )
                return {
                    "share_code": share_code,
                    "share_url": share_url,
                    "receive_code": final_code,
                }
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _cs_external_error() from None

    async def update_share(
        self,
        share_code: str,
        *,
        duration: int | None = None,
        receive_code: str | None = None,
        auto_fill_recv_code: bool | None = None,
    ) -> dict:
        code = _cs_validate_share_code(share_code)
        checked_duration = _cs_validate_duration(duration)
        checked_code = _cs_validate_receive_code(receive_code)
        if auto_fill_recv_code is not None and type(auto_fill_recv_code) is not bool:
            raise AppError("自动填充访问码参数无效", 400, "ValidationError")
        if checked_duration is None and checked_code is None and auto_fill_recv_code is None:
            raise AppError("请至少提供有效期或访问码中的一项更新内容", 400, "ValidationError")

        form: dict[str, object] = {"share_code": code}
        if checked_duration is not None:
            form["share_duration"] = checked_duration
        if checked_code is not None:
            form["receive_code"] = checked_code
            form["is_custom_code"] = 1
        if auto_fill_recv_code is not None:
            form["auto_fill_recvcode"] = 1 if auto_fill_recv_code else 0

        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await _cs_send_115_json(
                    client,
                    _CS_SHARE_UPDATE_ENDPOINT,
                    cookie=self._cookie,
                    data=form,
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _cs_external_error() from None

        if not _cs_state_ok(payload):
            raise _cs_external_error("更新 115 云端分享失败，请稍后重试")

        result: dict[str, object] = {"share_code": code, "updated": True}
        if checked_duration is not None:
            result["expire_duration"] = checked_duration
        if checked_code is not None:
            result["receive_code"] = checked_code
        if auto_fill_recv_code is not None:
            result["auto_fill_recv_code"] = auto_fill_recv_code
        return result

    async def cancel_share(self, share_code: str) -> dict:
        code = _cs_validate_share_code(share_code)
        try:
            async with asyncio.timeout(_P115_REQUEST_TIMEOUT_SECONDS), _p115_client_scope(self._client) as client:
                payload = await _cs_send_115_json(
                    client,
                    _CS_SHARE_UPDATE_ENDPOINT,
                    cookie=self._cookie,
                    data={"share_code": code, "action": "cancel"},
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _cs_external_error() from None

        if not _cs_state_ok(payload):
            raise _cs_external_error("取消 115 云端分享失败，请稍后重试")

        return {"share_code": code, "cancelled": True}


# ---------------------------------------------------------------------------
# Drive write organize adapter (mkdir, move, batch_rename, delete)
# ---------------------------------------------------------------------------

_ORG_ADD_FOLDER_ENDPOINT = "https://webapi.115.com/files/add"
_ORG_MOVE_ITEMS_ENDPOINT = "https://webapi.115.com/files/move"
_ORG_BATCH_RENAME_ENDPOINT = "https://webapi.115.com/files/batch_rename"
_ORG_DELETE_ITEMS_ENDPOINT = "https://webapi.115.com/rb/delete"
_ORG_WRITE_ENDPOINTS = frozenset({
    _ORG_ADD_FOLDER_ENDPOINT,
    _ORG_MOVE_ITEMS_ENDPOINT,
    _ORG_BATCH_RENAME_ENDPOINT,
    _ORG_DELETE_ITEMS_ENDPOINT,
})

_ORG_MAX_RESPONSE_BYTES = 256 * 1024
_ORG_REQUEST_TIMEOUT_SECONDS = 30.0
_ORG_CLOSE_TIMEOUT_SECONDS = 0.5
_ORG_MAX_BATCH_ITEMS = 500
_ORG_MAX_PATH_DEPTH = 16

_ORG_CID_PATTERN = r"0|[1-9][0-9]{0,24}"
_ORG_FID_PATTERN = r"[1-9][0-9]{0,24}"
_ORG_COOKIE_PATTERN = r"[\x20-\x7e]{1,16384}"

_ORG_FOLDER_EXISTS_CODES = frozenset({20003, 20004, 21003, 91002})
_ORG_FOLDER_EXISTS_PHRASES = ("已存在", "已经存在", "同名", "重复", "already exist", "exists")
_ORG_AUTH_CODES = frozenset({99, 990001, 40101000})
_ORG_AUTH_PHRASES = ("请先登录", "未登录", "重新登录", "登录已失效", "cookie")
_ORG_MESSAGE_FIELDS = ("message", "error", "msg", "error_msg", "errMsg")
_ORG_WINDOWS_RESERVED_RE = re.compile(r'[:*?"<>|]+')


class _OrgFolderAlreadyExists(Exception):
    pass


def _org_text(value: Any, pattern: str) -> str:
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise OrganizeInputError()
    return value


def _org_sanitize_drive_name(raw_name: Any) -> str:
    """Normalize a single folder or file name for 115 storage without path separators."""
    if not isinstance(raw_name, str):
        raise OrganizeInputError()
    if "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
        raise OrganizeInputError()
    for ch in raw_name:
        cat = unicodedata.category(ch)
        if ord(ch) < 32 or cat in {"Cc", "Cf", "Cs"}:
            raise OrganizeInputError()
    cleaned = _ORG_WINDOWS_RESERVED_RE.sub(" ", raw_name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    if not cleaned or cleaned in {".", ".."} or len(cleaned) > 255:
        raise OrganizeInputError()
    return cleaned


async def _org_close(resource: Any) -> Any:
    """Bound cleanup, cancel and reap its task, preserving caller cancellation."""
    task = asyncio.create_task(resource.aclose())
    deadline = asyncio.get_running_loop().time() + _ORG_CLOSE_TIMEOUT_SECONDS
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


def _org_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OrganizeUncertain()
        result[key] = value
    return result


def _org_parse_codes(payload: dict[str, Any]) -> list[int]:
    codes: list[int] = []
    for field in ("errno", "errNo", "errcode", "error_code", "code"):
        if field not in payload:
            continue
        value = payload[field]
        if type(value) is int and abs(value) <= 2**31 - 1:
            codes.append(value)
        elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,10}", value) and abs(int(value)) <= 2**31 - 1:
            codes.append(int(value))
        else:
            raise OrganizeUncertain()
    return codes


def _org_extract_id(source: Any, keys: tuple[str, ...]) -> str | None:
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
        if re.fullmatch(_ORG_FID_PATTERN, candidate):
            return candidate
    return None


def _org_parse_outcome(content: bytes, *, allow_folder_exists: bool = False) -> dict[str, Any]:
    try:
        payload = json.loads(
            content,
            object_pairs_hook=_org_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(OrganizeUncertain()),
        )
    except OrganizeUncertain:
        raise
    except Exception:
        raise OrganizeUncertain() from None

    if not isinstance(payload, dict):
        raise OrganizeUncertain()

    codes = _org_parse_codes(payload)
    messages = [
        payload[field]
        for field in _ORG_MESSAGE_FIELDS
        if isinstance(payload.get(field), str)
    ]

    if any(code in _ORG_AUTH_CODES for code in codes):
        raise OrganizeCookieExpired()
    for msg in messages:
        lowered = msg.casefold()
        if any(phrase in lowered for phrase in _ORG_AUTH_PHRASES):
            raise OrganizeCookieExpired()

    if allow_folder_exists:
        if any(code in _ORG_FOLDER_EXISTS_CODES for code in codes):
            raise _OrgFolderAlreadyExists()
        for msg in messages:
            lowered = msg.casefold()
            if any(phrase in lowered for phrase in _ORG_FOLDER_EXISTS_PHRASES):
                raise _OrgFolderAlreadyExists()

    state = payload.get("state")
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
        self._cookie = _org_text(cookie, _ORG_COOKIE_PATTERN)
        self._client = client
        self._owned = False
        self._read_adapter = read_adapter

    async def __aenter__(self) -> P115OrganizeAdapter:
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=_ORG_REQUEST_TIMEOUT_SECONDS,
            )
            self._owned = True
        return self

    async def aclose(self) -> None:
        if self._owned:
            client, self._client, self._owned = self._client, None, False
            await _org_close(client)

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
        cid = _org_text(parent_cid, _ORG_CID_PATTERN)
        if self._read_adapter is not None:
            return list(await self._read_adapter.browse(cid))
        if self._client is None:
            raise OrganizeInputError()
        reader = P115ReadAdapter(self._cookie, client=self._client)
        try:
            return list(await reader.browse(cid))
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
            if bool(is_dir) and name == folder_name and isinstance(file_id, str) and re.fullmatch(_ORG_FID_PATTERN, file_id):
                return file_id
        return None

    async def _create_folder_detail(self, parent_cid: str, folder_name: str) -> tuple[str, bool]:
        pid = _org_text(parent_cid, _ORG_CID_PATTERN)
        sanitized = _org_sanitize_drive_name(folder_name)
        try:
            payload = await self._post(
                _ORG_ADD_FOLDER_ENDPOINT,
                {"pid": pid, "cname": sanitized},
                allow_folder_exists=True,
            )
        except _OrgFolderAlreadyExists:
            existing_cid = await self._find_existing_folder_cid(pid, sanitized)
            if existing_cid is not None:
                return existing_cid, False
            raise OrganizeUncertain() from None

        data_obj = payload.get("data")
        created_cid = (
            _org_extract_id(payload, ("cid", "file_id", "category_id"))
            or _org_extract_id(data_obj, ("cid", "file_id", "category_id"))
            or _org_extract_id(data_obj, ("aid",))
        )
        if created_cid is None:
            browsed_cid = await self._find_existing_folder_cid(pid, sanitized)
            if browsed_cid is not None:
                return browsed_cid, True
            aid_cid = _org_extract_id(payload, ("aid",))
            if aid_cid is not None:
                return aid_cid, True
            raise OrganizeUncertain()
        return created_cid, True

    async def create_folder(self, parent_cid: str, folder_name: str) -> str:
        cid, _created = await self._create_folder_detail(parent_cid, folder_name)
        return cid

    async def ensure_path(self, base_cid: str, relative_segments: list[str]) -> tuple[str, list[str]]:
        current_cid = _org_text(base_cid, _ORG_CID_PATTERN)
        if not isinstance(relative_segments, (list, tuple)) or len(relative_segments) > _ORG_MAX_PATH_DEPTH:
            raise OrganizeInputError()
        normalized_segments = [_org_sanitize_drive_name(seg) for seg in relative_segments]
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
        pid = _org_text(target_cid, _ORG_CID_PATTERN)
        if not isinstance(file_ids, (list, tuple)):
            raise OrganizeInputError()
        if not file_ids:
            return
        if len(file_ids) > _ORG_MAX_BATCH_ITEMS:
            raise OrganizeInputError()

        deduped: list[str] = []
        seen: set[str] = set()
        for raw_id in file_ids:
            fid = _org_text(raw_id, _ORG_FID_PATTERN)
            if fid not in seen:
                seen.add(fid)
                deduped.append(fid)

        if not deduped:
            return

        form_data: dict[str, str] = {"pid": pid}
        for index, fid in enumerate(deduped):
            form_data[f"fid[{index}]"] = fid
        await self._post(_ORG_MOVE_ITEMS_ENDPOINT, form_data)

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
        if len(rename_map) > _ORG_MAX_BATCH_ITEMS:
            raise OrganizeInputError()

        form_data: dict[str, str] = {}
        for raw_fid, raw_new_name in rename_map.items():
            fid = _org_text(raw_fid, _ORG_FID_PATTERN)
            new_name = _org_sanitize_drive_name(raw_new_name)
            if current_names is not None and raw_fid in current_names:
                old_raw = current_names[raw_fid]
                if isinstance(old_raw, str) and old_raw.strip() == new_name:
                    continue
            form_data[f"files_new_name[{fid}]"] = new_name

        if not form_data:
            return

        await self._post(_ORG_BATCH_RENAME_ENDPOINT, form_data)

    async def delete_files(self, file_ids: list[str], parent_cid: str = "") -> None:
        if not isinstance(parent_cid, str):
            raise OrganizeInputError()
        pid = _org_text(parent_cid, _ORG_CID_PATTERN) if parent_cid != "" else ""
        if not isinstance(file_ids, (list, tuple)):
            raise OrganizeInputError()
        if not file_ids:
            return
        if len(file_ids) > _ORG_MAX_BATCH_ITEMS:
            raise OrganizeInputError()

        deduped: list[str] = []
        seen: set[str] = set()
        for raw_id in file_ids:
            fid = _org_text(raw_id, _ORG_FID_PATTERN)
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
        await self._post(_ORG_DELETE_ITEMS_ENDPOINT, form_data)

    async def _post(
        self,
        endpoint: str,
        data: dict[str, str],
        *,
        allow_folder_exists: bool = False,
    ) -> dict[str, Any]:
        if self._client is None or endpoint not in _ORG_WRITE_ENDPOINTS:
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
            extensions={"timeout": httpx.Timeout(_ORG_REQUEST_TIMEOUT_SECONDS).as_dict()},
        )
        try:
            async with asyncio.timeout(_ORG_REQUEST_TIMEOUT_SECONDS):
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
                        not re.fullmatch(r"[0-9]{1,12}", declared) or int(declared) > _ORG_MAX_RESPONSE_BYTES
                    ):
                        raise OrganizeUncertain()
                    content = bytearray()
                    async for chunk in response.stream:
                        if len(content) + len(chunk) > _ORG_MAX_RESPONSE_BYTES:
                            raise OrganizeUncertain()
                        content.extend(chunk)
                    return _org_parse_outcome(bytes(content), allow_folder_exists=allow_folder_exists)
                except BaseException as exc:
                    primary = exc
                    raise
                finally:
                    try:
                        await _org_close(response)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if not isinstance(primary, asyncio.CancelledError):
                            raise OrganizeUncertain() from None
        except asyncio.CancelledError:
            raise
        except (OrganizeCookieExpired, OrganizeRejected, OrganizeUncertain, _OrgFolderAlreadyExists):
            raise
        except Exception:
            raise OrganizeUncertain() from None


# ---------------------------------------------------------------------------
# Link recognizers (115 share, magnet, ed2k)
# ---------------------------------------------------------------------------

_REC_CREDENTIAL_KEYS = frozenset({
    'pwd', 'password', 'passcode', 'receive_code', 'code', '提取码', '访问码', '密码',
})


def _rec_unsafe(value: str, *, prose=False, spaces=False):
    return '\\' in value or any(
        (unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} and not (prose and c in '\n\r\t'))
        or (not prose and not spaces and c.isspace())
        for c in value
    )


def _rec_access_code(pattern: str, values):
    values = tuple(values)
    if not values:
        return ''
    if any(not isinstance(value, str) or not re.fullmatch(pattern, value) for value in values):
        raise LinkRecognitionError(INVALID)
    if len(set(values)) != 1:
        raise LinkRecognitionError(CONFLICT)
    return values[0]


def _rec_query_pairs(parsed):
    if re.search(r'%(?![A-Fa-f0-9]{2})', parsed.query):
        raise LinkRecognitionError(INVALID)
    return parse_qsl(parsed.query, keep_blank_values=True, errors='strict', max_num_fields=64)


def _rec_share_authority(value, hosts):
    parsed = urlsplit(value)
    host = parsed.hostname or ''
    if (parsed.scheme.lower() not in {'http', 'https'}
            or parsed.netloc.lower() != host.lower()
            or host.lower() not in hosts
            or _rec_unsafe(unquote(parsed.path, errors='strict'))):
        return None
    if _rec_unsafe(value) or _rec_unsafe(unquote(value, errors='strict'), spaces=True):
        return None
    return parsed


@dataclass(frozen=True)
class _RecShareRules:
    content_platform: str
    hosts: frozenset[str]
    path_pattern: str
    code_pattern: str
    code_key: str = ''
    allowed_query: frozenset[str] | None = frozenset()
    canonical_scheme: str | None = None
    canonical_host: str | None = None
    canonical_path: str | None = None
    fragment_code: bool = False
    allow_fragment: bool = False
    query_parser: Callable = _rec_query_pairs
    query_value_patterns: tuple[tuple[str, str], ...] = ()


def _rec_recognize_share(value: str, codes: tuple[str, ...], rules: _RecShareRules):
    parsed = _rec_share_authority(value, rules.hosts)
    if parsed is None:
        return None
    match = re.fullmatch(rules.path_pattern, parsed.path)
    if not match:
        return None
    pairs = rules.query_parser(parsed)
    collected = list(codes)
    for key, item in pairs:
        lowered = key.casefold()
        if lowered in _REC_CREDENTIAL_KEYS:
            if rules.allowed_query is not None and lowered not in rules.allowed_query:
                raise LinkRecognitionError(INVALID)
            collected.append(item)
        if rules.allowed_query is not None and lowered not in rules.allowed_query:
            return None
        for query_key, pattern in rules.query_value_patterns:
            if lowered == query_key and not re.fullmatch(pattern, item):
                return None
        if any(marker in key + item for marker in ('://', 'magnet:', 'ed2k:')):
            return None
    fragment = parsed.fragment
    if fragment and rules.fragment_code:
        collected.append(fragment)
        fragment = ''
    elif fragment and not rules.allow_fragment:
        return None
    code = _rec_access_code(rules.code_pattern, collected)
    canonical_pairs = [(key, item) for key, item in pairs if key.casefold() not in _REC_CREDENTIAL_KEYS]
    if code and rules.code_key:
        canonical_pairs.append((rules.code_key, code))
    share_id = match.group(1)
    path = rules.canonical_path.format(share_id=share_id) if rules.canonical_path else parsed.path
    return RecognitionMatch(
        normalized_url=urlunsplit((
            rules.canonical_scheme or parsed.scheme.lower(),
            rules.canonical_host or parsed.hostname.lower(),
            path,
            urlencode(canonical_pairs),
            fragment,
        )),
        content_key=rules.content_platform + ':' + share_id,
        share_code=share_id,
        receive_code=code,
    )


_REC_ED2K_SPAN = re.compile(
    r'''ed2k://\|file\|[^|\r\n<>]+\|[0-9]+\|[A-Fa-f0-9]{32,40}\|/?[^\s<>"'，。；、“”‘’【】（）]*''',
    re.I,
)


def _rec_ed2k_spans(text: str) -> tuple[tuple[int, int], ...]:
    return tuple((match.start(), match.end()) for match in _REC_ED2K_SPAN.finditer(text))


def _rec_recognize_magnet(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
    if not url.lower().startswith('magnet:'):
        return None
    if _rec_unsafe(url) or _rec_unsafe(unquote(url, errors='strict'), spaces=True):
        return None
    parsed = urlsplit(url)
    if parsed.netloc or parsed.path or parsed.fragment:
        return None
    pairs = _rec_query_pairs(parsed)
    hashes = [item for key, item in pairs if key.lower() == 'xt']
    if len(hashes) != 1 or not re.fullmatch(r'urn:btih:[A-Fa-f0-9]{40}', hashes[0], re.I):
        return None
    if access_codes:
        raise LinkRecognitionError(INVALID)
    normalized = 'magnet:?' + parsed.query
    return RecognitionMatch(normalized_url=normalized, content_key='magnet:' + normalized)


def _rec_recognize_ed2k(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
    if not url.lower().startswith('ed2k:'):
        return None
    if _rec_unsafe(url, spaces=True) or _rec_unsafe(unquote(url, errors='strict'), spaces=True):
        return None
    if not re.fullmatch(r'ed2k://\|file\|[^|]+\|[0-9]+\|[A-Fa-f0-9]{32,40}\|/?', url, re.I):
        return None
    if access_codes:
        raise LinkRecognitionError(INVALID)
    normalized = 'ed2k:' + url.split(':', 1)[1]
    return RecognitionMatch(normalized_url=normalized, content_key='ed2k:' + normalized)


_REC_P115_SHARE_RULES = _RecShareRules(
    content_platform='115',
    hosts=frozenset({'115cdn.com', '115.com', 'anxia.com'}),
    path_pattern=r'/s/([A-Za-z0-9]{4,11})/?',
    code_pattern=r'[A-Za-z0-9]{4}',
    code_key='password',
    allowed_query=frozenset({'password'}),
    canonical_scheme='https',
    canonical_host='115cdn.com',
    canonical_path='/s/{share_id}',
    fragment_code=True,
)


def _rec_recognize_p115_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
    return _rec_recognize_share(url, access_codes, _REC_P115_SHARE_RULES)


# ---------------------------------------------------------------------------
# Plugin entry class
# ---------------------------------------------------------------------------

class P115Plugin:
    id = 'p115'
    name = '115网盘'
    kind = 'drive_adapter'
    version = '1.0.0'
    type_contract_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('115', 'magnet', 'ed2k')
    capabilities = (
        'drive_read',
        'drive_index',
        'drive_login',
        'link_recognition',
        'linked_share_read',
        'owned_file_resource',
    )
    config_fields = ()
    login_apps = _LOGIN_APPS
    share_playback_account_mode_key = 'p115.share.account.chrome'
    share_playback_current_mode_key = 'p115.share.current.chrome'

    def __init__(self, config=None):
        self.config = config or {}

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _rec_recognize_p115_share_link(url, access_codes)

    @staticmethod
    def recognize_magnet_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _rec_recognize_magnet(url, access_codes)

    @staticmethod
    def recognize_ed2k_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _rec_recognize_ed2k(url, access_codes)

    @staticmethod
    def extract_ed2k_spans(text: str) -> tuple[tuple[int, int], ...]:
        return _rec_ed2k_spans(text)

    @staticmethod
    def share_read_adapter():
        return P115ShareReader()

    @staticmethod
    def share_scan_adapter(read_budget):
        return P115ShareReader(read_budget=read_budget)

    @staticmethod
    def share_playback_adapter():
        return P115SharePlaybackAdapter()

    @staticmethod
    def registered_share_playback_adapter():
        return P115CurrentSharePlaybackAdapter()

    @staticmethod
    def file_resource_adapter(cookie):
        return P115FileResourceAdapter(cookie)

    @staticmethod
    def transfer_adapter(cookie):
        return P115TransferAdapter(cookie)

    @staticmethod
    def offline_adapter(cookie):
        return P115OfflineAdapter(cookie)

    @staticmethod
    def cloud_share_adapter(cookie):
        return P115CloudShareAdapter(cookie)

    @staticmethod
    def organize_adapter(cookie):
        return P115OrganizeAdapter(cookie)

    @staticmethod
    def parse_and_normalize_cookie(cookie):
        return parse_and_normalize_p115_cookie(cookie)

    async def verify_cookie(self, cookie: str) -> dict:
        normalized_cookie, parsed_uid = parse_and_normalize_p115_cookie(cookie)
        return await verify_p115_cookie_account(normalized_cookie, parsed_uid)

    def drive_adapters(self):
        return [{'key': '115', 'name': self.name, 'plugin_id': self.id}]

    def read_adapter(self, cookie):
        return P115ReadAdapter(cookie)

    def index_read_adapter(self, cookie, read_budget):
        """Explicit metered opt-in; ordinary readers are never an index fallback."""
        return P115ReadAdapter(cookie, read_budget=read_budget, include_index_meta=True)

    def login_adapter(self):
        return P115LoginAdapter()
