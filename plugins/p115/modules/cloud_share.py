"""115 cloud share CRUD & manual Cookie verification adapter."""
from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from urllib.parse import urlsplit

import httpx

from hms.sdk.v1.errors import AppError

from . import client as p115

MAX_SHARE_RESPONSE_BYTES = 2 * 1024 * 1024
SHARE_LIST_ENDPOINT = "https://webapi.115.com/share/slist"
SHARE_SEND_ENDPOINT = "https://webapi.115.com/share/send"
SHARE_UPDATE_ENDPOINT = "https://webapi.115.com/share/updateshare"
USER_INFO_ENDPOINT = "https://my.115.com/proapi/3.0/index.php"
INDEX_INFO_ENDPOINT = "https://webapi.115.com/files/index_info"

_ALLOWED_ENDPOINTS = frozenset({
    SHARE_LIST_ENDPOINT,
    SHARE_SEND_ENDPOINT,
    SHARE_UPDATE_ENDPOINT,
    USER_INFO_ENDPOINT,
    INDEX_INFO_ENDPOINT,
})
_TRUSTED_SHARE_HOSTS = frozenset({"115.com", "www.115.com", "115cdn.com", "anxia.com", "share.115.com"})
_VALID_DURATIONS = frozenset({1, 7, -1})
_SHARE_CODE_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
_RECEIVE_CODE_RE = re.compile(r"^[A-Za-z0-9]{4}$")
_FILE_ID_RE = re.compile(r"^[1-9][0-9]{0,24}$")
_COOKIE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_UID_VALUE_RE = re.compile(r"^([1-9][0-9]{0,24})(?:_[A-Za-z0-9_.-]{1,128})?$")
_AUTH_KEYS = ("UID", "CID", "SEID", "KID")


def _external_error(message: str = "115 服务响应无效，请稍后重试") -> AppError:
    return AppError(message, 502, "ExternalServiceError")


def _clean_text(value: object, maximum: int = 256, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = "".join(
        ch for ch in value.strip()
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    )[:maximum].strip()
    return cleaned or fallback


def _coerce_nonneg_int(value: object, default: int = 0) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value.strip()):
        return int(value.strip())
    return default


def _normalize_expire_duration(item: dict) -> int:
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


def _canonical_share_url(raw_url: object, share_code: str, *, with_password: str = "") -> str:
    base = f"https://115cdn.com/s/{share_code}"
    if isinstance(raw_url, str) and raw_url.strip():
        candidate = raw_url.strip()
        try:
            parsed = urlsplit(candidate)
            host = (parsed.hostname or "").lower()
            expected_path = f"/s/{share_code}"
            if (parsed.scheme == "https" and host in _TRUSTED_SHARE_HOSTS
                    and parsed.username is None and parsed.password is None
                    and parsed.path.rstrip("/") == expected_path):
                base = f"https://{host}{expected_path}"
        except ValueError:
            pass
    if with_password:
        return f"{base}?password={with_password}"
    return base


def validate_share_code(share_code: object) -> str:
    if not isinstance(share_code, str) or not _SHARE_CODE_RE.fullmatch(share_code.strip()):
        raise AppError("分享码格式无效", 400, "ValidationError")
    return share_code.strip()


def validate_duration(duration: object) -> int | None:
    if duration is None:
        return None
    if type(duration) is not int or duration not in _VALID_DURATIONS:
        raise AppError("分享有效期仅支持 1 天、7 天或长期（-1）", 400, "ValidationError")
    return duration


def validate_receive_code(receive_code: object) -> str | None:
    if receive_code is None or receive_code == "":
        return None
    if not isinstance(receive_code, str) or not _RECEIVE_CODE_RE.fullmatch(receive_code):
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
        if not _COOKIE_KEY_RE.fullmatch(key) or not value or any(ch.isspace() for ch in value):
            raise AppError("115 Cookie 格式无效，须包含有效的 UID、CID、SEID 字段", 400, "ValidationError")
        if key in _AUTH_KEYS:
            if key in auth_fields and auth_fields[key] != value:
                raise AppError("115 Cookie 包含重复冲突的认证字段", 400, "ValidationError")
            auth_fields[key] = value

    if not {"UID", "CID", "SEID"} <= auth_fields.keys():
        raise AppError("115 Cookie 缺少必要的 UID、CID 或 SEID 字段", 400, "ValidationError")

    uid_match = _UID_VALUE_RE.fullmatch(auth_fields["UID"])
    if not uid_match:
        raise AppError("115 Cookie 中的 UID 字段格式无效", 400, "ValidationError")

    normalized = "; ".join(f"{key}={auth_fields[key]}" for key in _AUTH_KEYS if key in auth_fields)
    return normalized, uid_match.group(1)


async def _send_115_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    cookie: str,
    params: dict | None = None,
    data: dict | None = None,
) -> dict:
    if url not in _ALLOWED_ENDPOINTS:
        raise _external_error()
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
        extensions={"timeout": httpx.Timeout(p115.REQUEST_TIMEOUT_SECONDS).as_dict()},
    )
    response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    try:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _external_error()
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in {"application/json", "text/html", "text/plain"}:
            raise _external_error()
        declared = response.headers.get("content-length", "")
        if declared and (not declared.isdigit() or int(declared) > MAX_SHARE_RESPONSE_BYTES):
            raise _external_error()
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            if len(buf) + len(chunk) > MAX_SHARE_RESPONSE_BYTES:
                raise _external_error()
            buf.extend(chunk)
        payload = json.loads(bytes(buf))
    finally:
        await response.aclose()
    if not isinstance(payload, dict):
        raise _external_error()
    return payload


def _state_ok(payload: dict) -> bool:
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
        async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(client) as active_client:
            user_payload = await _send_115_json(
                active_client,
                USER_INFO_ENDPOINT,
                cookie=normalized_cookie,
                params={"method": "user_info", "uid": uid},
            )
            if not _state_ok(user_payload):
                raise AppError("115 Cookie 验证未通过或已失效，请检查后重试", 400, "ConfigurationError")
            account = user_payload.get("data")
            if not isinstance(account, dict) or not account:
                raise _external_error()

            space_payload = await _send_115_json(
                active_client,
                INDEX_INFO_ENDPOINT,
                cookie=normalized_cookie,
                params={"count_space_nums": 0},
            )
            if not _state_ok(space_payload) or not isinstance(space_payload.get("data"), dict):
                raise AppError("115 Cookie 验证未通过或已失效，请检查后重试", 400, "ConfigurationError")

            raw_uid = account.get("user_id")
            resolved_uid = (
                str(raw_uid)
                if type(raw_uid) is int and raw_uid > 0
                or (isinstance(raw_uid, str) and re.fullmatch(r"[1-9][0-9]{0,24}", raw_uid))
                else uid
            )
            username = _clean_text(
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
        raise _external_error() from None


class P115CloudShareAdapter(p115._ClientOwner):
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
            async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(self._client) as client:
                payload = await _send_115_json(
                    client,
                    SHARE_LIST_ENDPOINT,
                    cookie=self._cookie,
                    params={"offset": offset, "limit": limit},
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _external_error() from None

        if not _state_ok(payload):
            raise _external_error("读取 115 云端分享列表失败，请稍后重试")

        container = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_list = container.get("list")
        if raw_list is None:
            raw_list = []
        if not isinstance(raw_list, list) or len(raw_list) > 200:
            raise _external_error()

        items: list[dict] = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                raise _external_error()
            code_raw = str(raw.get("share_code") or "").strip()
            if not _SHARE_CODE_RE.fullmatch(code_raw):
                raise _external_error()
            recv_raw = str(raw.get("receive_code") or "").strip()
            receive_code = recv_raw if _RECEIVE_CODE_RE.fullmatch(recv_raw) else ""
            title = _clean_text(
                raw.get("share_title") or raw.get("file_name") or raw.get("title"),
                maximum=512,
                fallback="未命名分享",
            )
            share_state = _coerce_nonneg_int(raw.get("share_state"), default=0)
            create_time = _coerce_nonneg_int(raw.get("create_time"), default=0)
            receive_count = _coerce_nonneg_int(
                raw.get("receive_count") if raw.get("receive_count") is not None else raw.get("recv_count"),
                default=0,
            )
            items.append({
                "share_code": code_raw,
                "share_title": title,
                "share_url": _canonical_share_url(raw.get("share_url"), code_raw),
                "receive_code": receive_code,
                "expire_duration": _normalize_expire_duration(raw),
                "share_state": share_state,
                "create_time": create_time,
                "receive_count": receive_count,
            })

        total = _coerce_nonneg_int(container.get("count"), default=len(items))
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
            if not isinstance(raw_id, str) or not _FILE_ID_RE.fullmatch(raw_id.strip()):
                raise AppError("115 文件或目录 ID 无效", 400, "ValidationError")
            fid = raw_id.strip()
            if fid not in seen:
                seen.add(fid)
                normalized_ids.append(fid)

        checked_duration = validate_duration(duration)
        checked_code = validate_receive_code(receive_code)

        try:
            async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(self._client) as client:
                send_payload = await _send_115_json(
                    client,
                    SHARE_SEND_ENDPOINT,
                    cookie=self._cookie,
                    data={
                        "file_ids": ",".join(normalized_ids),
                        "ignore_warn": 1,
                        "is_asc": 1,
                        "order": "file_name",
                    },
                )
                if not _state_ok(send_payload):
                    raise _external_error("创建 115 云端分享失败，请稍后重试")

                share_data = send_payload.get("data")
                if not isinstance(share_data, dict):
                    raise _external_error()
                share_code = str(share_data.get("share_code") or "").strip()
                if not _SHARE_CODE_RE.fullmatch(share_code):
                    raise _external_error()

                returned_code_raw = str(share_data.get("receive_code") or "").strip()
                returned_code = returned_code_raw if _RECEIVE_CODE_RE.fullmatch(returned_code_raw) else ""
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
                    try:
                        update_payload = await _send_115_json(
                            client,
                            SHARE_UPDATE_ENDPOINT,
                            cookie=self._cookie,
                            data=update_form,
                        )
                        if not _state_ok(update_payload):
                            raise _external_error("115 分享已生成，但应用有效期或访问码失败")
                    except AppError as exc:
                        exc.created_share_id = share_code
                        exc.outcome_unknown = True
                        raise
                    except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
                        err = _external_error("115 分享已生成，但应用有效期或访问码结果未知")
                        err.created_share_id = share_code
                        err.outcome_unknown = True
                        raise err from None
                    update_data = update_payload.get("data")
                    if checked_code is None and isinstance(update_data, dict):
                        maybe_code = str(update_data.get("receive_code") or "").strip()
                        if _RECEIVE_CODE_RE.fullmatch(maybe_code):
                            final_code = maybe_code

                share_url = _canonical_share_url(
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
            raise _external_error() from None

    async def update_share(
        self,
        share_code: str,
        *,
        duration: int | None = None,
        receive_code: str | None = None,
        auto_fill_recv_code: bool | None = None,
    ) -> dict:
        code = validate_share_code(share_code)
        checked_duration = validate_duration(duration)
        checked_code = validate_receive_code(receive_code)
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
            async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(self._client) as client:
                payload = await _send_115_json(
                    client,
                    SHARE_UPDATE_ENDPOINT,
                    cookie=self._cookie,
                    data=form,
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _external_error() from None

        if not _state_ok(payload):
            raise _external_error("更新 115 云端分享失败，请稍后重试")

        result: dict[str, object] = {"share_code": code, "updated": True}
        if checked_duration is not None:
            result["expire_duration"] = checked_duration
        if checked_code is not None:
            result["receive_code"] = checked_code
        if auto_fill_recv_code is not None:
            result["auto_fill_recv_code"] = auto_fill_recv_code
        return result

    async def cancel_share(self, share_code: str) -> dict:
        code = validate_share_code(share_code)
        try:
            async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(self._client) as client:
                payload = await _send_115_json(
                    client,
                    SHARE_UPDATE_ENDPOINT,
                    cookie=self._cookie,
                    data={"share_code": code, "action": "cancel"},
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _external_error() from None

        if not _state_ok(payload):
            raise _external_error("取消 115 云端分享失败，请稍后重试")

        return {"share_code": code, "cancelled": True}
