"""Stateless 115 QR login protocol; the core owns sessions and credentials."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import struct
import zlib

import httpx

from hms.sdk.v1.errors import AppError

from . import client as p115
from .client import _ClientOwner, _cookie, _error, _json, _request_bytes

REQUEST_TIMEOUT_SECONDS = p115.REQUEST_TIMEOUT_SECONDS
MAX_RESPONSE_BYTES = p115.MAX_RESPONSE_BYTES
APPS = frozenset({"web", "android", "ios", "tv", "alipaymini", "wechatmini"})
MAX_QRCODE_BYTES = 256 * 1024
_ORIGIN = "https://qrcodeapi.115.com"
_STATES = {0: "waiting", 1: "scanned", 2: "confirmed", -1: "expired", -2: "cancelled"}


def _app(app):
    if not isinstance(app, str) or app not in APPS:
        raise AppError("115 登录设备类型无效")
    return app


def _token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise AppError("115 二维码参数无效")
    return value


def _token_data(data):
    if not isinstance(data, dict) or set(data) != {"uid", "sign", "time"}:
        raise AppError("115 二维码参数无效")
    if type(data["time"]) is not int or not 0 < data["time"] < 10**13:
        raise AppError("115 二维码参数无效")
    return {"uid": _token(data["uid"]), "sign": _token(data["sign"]), "time": data["time"]}


async def _close_login_response(response):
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
        url = f"{_ORIGIN}/api/1.0/{_app(app)}/1.0/token/"
        params, compatible_mime = None, "text/html"
    elif endpoint == "poll":
        url = f"{_ORIGIN}/get/status/"
        params, compatible_mime = _token_data(token_data), "text/plain"
    else:
        raise _error()
    request = httpx.Request(
        "GET",
        url,
        params=params,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        extensions={"timeout": httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()},
    )
    response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    primary = None
    try:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _error()
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in {"application/json", compatible_mime}:
            raise _error()
        declared = response.headers.get("content-length")
        if declared is not None and (
            not re.fullmatch(r"[0-9]+", declared) or int(declared) > MAX_RESPONSE_BYTES
        ):
            raise _error()
        content = bytearray()
        async for chunk in response.stream:
            if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                raise _error()
            content.extend(chunk)
        if declared is not None and len(content) != int(declared):
            raise _error()
        payload = json.loads(content)
        if not isinstance(payload, dict) or not (
            payload.get("state") is True or type(payload.get("state")) is int and payload["state"] == 1
        ):
            raise _error()
        return payload
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            await _close_login_response(response)
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError) or primary is None:
                raise


def _png(content):
    """Check bounded PNG framing, dimensions, chunk CRCs, and terminator."""
    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise _error()
    offset, chunks, image_data = 8, 0, False
    while offset + 12 <= len(content):
        length = struct.unpack_from(">I", content, offset)[0]
        kind = content[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(content) or not re.fullmatch(b"[A-Za-z]{4}", kind):
            raise _error()
        data = content[offset + 8:offset + 8 + length]
        crc = struct.unpack_from(">I", content, offset + 8 + length)[0]
        if zlib.crc32(kind + data) & 0xffffffff != crc:
            raise _error()
        if chunks == 0:
            if kind != b"IHDR" or length != 13:
                raise _error()
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", data)
            if not (
                0 < width <= 2048
                and 0 < height <= 2048
                and depth in {1, 2, 4, 8, 16}
                and color in {0, 2, 3, 4, 6}
                and compression == filtering == 0
                and interlace in {0, 1}
            ):
                raise _error()
        elif kind == b"IHDR":
            raise _error()
        if kind == b"IDAT":
            image_data = True
        if kind == b"IEND":
            if length or not image_data or end != len(content):
                raise _error()
            return content
        offset, chunks = end, chunks + 1
    raise _error()


class P115LoginAdapter(_ClientOwner):
    async def start(self, app="android") -> dict:
        app = _app(app)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), p115._client_scope(
                self._client, timeout=REQUEST_TIMEOUT_SECONDS
            ) as client:
                payload = await _login_json(client, "token", app=app)
                data = payload.get("data")
                if not isinstance(data, dict):
                    raise _error()
                try:
                    token = _token_data({key: data.get(key) for key in ("uid", "sign", "time")})
                except AppError:
                    raise _error() from None
                content = await _request_bytes(
                    client,
                    f"{_ORIGIN}/api/1.0/web/1.0/qrcode",
                    params={"uid": token["uid"]},
                    png=True,
                    maximum=MAX_QRCODE_BYTES,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                return {"token_data": token, "qrcode": base64.b64encode(_png(content)).decode("ascii")}
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _error() from None

    async def poll(self, token_data) -> str:
        token = _token_data(token_data)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), p115._client_scope(
                self._client, timeout=REQUEST_TIMEOUT_SECONDS
            ) as client:
                payload = await _login_json(client, "poll", token_data=token)
                data = payload.get("data")
                status = data.get("status") if isinstance(data, dict) else None
                if type(status) is not int or status not in _STATES:
                    raise _error()
                return _STATES[status]
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _error() from None

    async def result(self, uid, app="android") -> dict:
        uid, app = _token(uid), _app(app)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), p115._client_scope(
                self._client, timeout=REQUEST_TIMEOUT_SECONDS
            ) as client:
                payload = await _json(
                    client,
                    f"{_ORIGIN}/app/1.0/{app}/1.0/login/qrcode/",
                    data={"account": uid},
                    user_agent="UPhone/1.0.0" if app == "ios" else None,
                    maximum=MAX_RESPONSE_BYTES,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                data = payload.get("data")
                if not isinstance(data, dict):
                    raise _error()
                cookies = data.get("cookie")
                if isinstance(cookies, dict):
                    selected = {key: cookies[key] for key in ("UID", "CID", "SEID", "KID") if key in cookies}
                    if not {"UID", "CID", "SEID"} <= selected.keys() or any(
                        not isinstance(value, str) or not value or re.search(r"[;\s]", value)
                        for value in selected.values()
                    ):
                        raise _error()
                    cookies = "; ".join(f"{key}={value}" for key, value in selected.items())
                try:
                    cookie = _cookie(cookies)
                except AppError:
                    raise _error() from None
                parts = [part.strip().split("=", 1) for part in cookie.split(";") if part.strip()]
                if any(len(part) != 2 or not re.fullmatch(r"[A-Za-z0-9_]+", part[0]) or not part[1] for part in parts):
                    raise _error()
                names = [part[0] for part in parts]
                if len(names) != len(set(names)) or not {"UID", "CID", "SEID"} <= set(names):
                    raise _error()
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
            raise _error() from None
