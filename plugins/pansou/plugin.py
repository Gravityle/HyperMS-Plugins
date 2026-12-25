"""Self-contained bounded PanSou resource search plugin with optional HTTP BasicAuth."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import replace
from datetime import datetime
import json
import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from hms.sdk.v1.errors import AppError
from hms.sdk.v1.resources import ResourceCandidate

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_UPSTREAM_ITEMS = 2000
MAX_TOTAL_UPSTREAM_ITEMS = 20000
REQUEST_TIMEOUT_SECONDS = 30.0


def normalize_candidate(candidate: ResourceCandidate) -> ResourceCandidate | None:
    raw_value = candidate.resource_url
    if not isinstance(raw_value, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_value):
        return None
    value = raw_value.strip()
    if not value or len(value) > 8192 or "\\" in value or any(ord(c) <= 32 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() == "magnet":
            # Keep tracker/query distinctions: old search deduped magnets by URI,
            # never by a cloud share ID. This is data, not a download operation.
            if parsed.netloc or parsed.path or not parse_qs(parsed.query).get("xt"):
                return None
            return replace(candidate, resource_kind="magnet", cloud_type_hint="magnet", resource_key=f"magnet:{value}")
        if parsed.scheme.lower() == "ed2k":
            if not re.fullmatch(r"ed2k://\|file\|[^|]+\|\d+\|[A-Fa-f0-9]{32,40}\|/?", value, re.I):
                return None
            return replace(candidate, resource_kind="ed2k", cloud_type_hint="ed2k", resource_key=f"ed2k:{value}")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return None
        parsed.port  # Reject malformed ports; returned URLs are never fetched here.
        query = parse_qs(parsed.query)
        host, path = parsed.hostname.lower(), parsed.path
        code, password, key = "", "", value
        cloud = candidate.cloud_type_hint.strip().lower()
        if host in {"115cdn.com", "115.com", "anxia.com"}:
            match = re.fullmatch(r"/s/([A-Za-z0-9]{4,11})/?", path)
            if match:
                code = match.group(1)
                password = next((values[0] for name, values in query.items() if name.lower() == "password" and values), parsed.fragment)
                if password and not re.fullmatch(r"\w{4}", password):
                    return None
                cloud, key = "115", f"115:{code}"
                # Legacy canonicalized 115 only when an access code was present.
                if password:
                    value = f"https://115cdn.com/s/{code}?{urlencode({'password': password})}"
        elif host == "pan.quark.cn":
            match = re.fullmatch(r"/(?:s|share)/([A-Za-z0-9]+)/?", path)
            if match:
                code = match.group(1)
                password = (query.get("pwd") or query.get("password") or [""])[0]
                if password and not re.fullmatch(r"[A-Za-z0-9]{4,}", password):
                    return None
                cloud, key = "quark", f"quark:{code}"
                value = f"https://pan.quark.cn/s/{code}" + (f"?{urlencode({'pwd': password})}" if password else "")
        return replace(
            candidate,
            resource_url=value,
            resource_kind="share",
            resource_key=f"share:{key}",
            cloud_type_hint=cloud,
            share_code=code,
            has_access_code=bool(password) or bool(query.get("pwd") or query.get("password")),
        )
    except (ValueError, UnicodeError):
        return None


def _upstream_error():
    return AppError("盘搜服务响应无效，请稍后重试", 502, "ExternalServiceError")


def _text(value, maximum=100):
    return value.strip()[:maximum] if isinstance(value, str) else ""


class PanSouPlugin:
    id = "pansou"
    name = "盘搜"
    kind = "resource_source"
    version = "1.0.2"
    type_contract_version = 1
    sdk_version = 1
    content_types = ("video", "anime", "music", "novel", "book")
    resource_types = (
        "115",
        "quark",
        "alipan",
        "baidu",
        "tianyi",
        "uc",
        "123",
        "xunlei",
        "mobile",
        "pikpak",
        "guangya",
        "magnet",
        "ed2k",
    )
    capabilities = ("resource_search",)
    encrypted_config_fields = ("password",)
    config_fields = (
        {"key": "api_url", "label": "PanSou API 地址", "type": "text", "default": "", "sensitive": False},
        {"key": "username", "label": "BasicAuth 用户名", "type": "text", "default": "", "sensitive": False},
        {"key": "password", "label": "BasicAuth 密码", "type": "password", "default": "", "sensitive": True},
    )

    @staticmethod
    def validate_config(config):
        if not isinstance(config, dict) or set(config) - {"api_url", "username", "password", "_hms_revision"}:
            raise AppError("盘搜配置无效", 400, "ConfigurationError")
        if "_hms_revision" in config and (type(config["_hms_revision"]) is not int or config["_hms_revision"] < 0):
            raise AppError("盘搜配置无效", 400, "ConfigurationError")
        username = config.get("username", "")
        password = config.get("password", "")
        if (
            not isinstance(username, str)
            or len(username) > 512
            or username != username.strip()
            or ":" in username
            or any(ord(c) < 32 or ord(c) == 127 for c in username)
        ):
            raise AppError("盘搜 BasicAuth 用户名无效", 400, "ConfigurationError")
        if isinstance(password, dict):
            if (
                set(password) != {"_hms_secret", "ciphertext"}
                or password.get("_hms_secret") != "fernet-v1"
                or not isinstance(password.get("ciphertext"), str)
                or not 1 <= len(password["ciphertext"]) <= 4096
                or any(not 33 <= ord(c) <= 126 for c in password["ciphertext"])
            ):
                raise AppError("盘搜 BasicAuth 密码无效", 400, "ConfigurationError")
        elif not isinstance(password, str) or len(password) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in password):
            raise AppError("盘搜 BasicAuth 密码无效", 400, "ConfigurationError")
        value = config.get("api_url", "")
        if not isinstance(value, str) or len(value) > 2048:
            raise AppError("盘搜 API 地址无效", 400, "ConfigurationError")
        if not value:
            return
        try:
            parsed = urlsplit(value)
            valid = (
                value == value.strip()
                and not re.search(r"[\s\x00-\x1f\x7f\\]", value)
                and parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and "?" not in value
                and "#" not in value
                and parsed.port != 0
            )
            # httpx must agree that this is an absolute HTTP target.
            target = httpx.URL(value)
            valid = valid and target.is_absolute_url and bool(target.host)
        except (ValueError, httpx.InvalidURL):
            valid = False
        if not valid:
            raise AppError("盘搜 API 地址无效", 400, "ConfigurationError")

    def __init__(self, config: dict | None = None, *, client: httpx.AsyncClient | None = None):
        self.validate_config(config if config is not None else {})
        raw = config or {}
        self._api_url = raw.get("api_url", "")
        self._username = raw.get("username", "")
        self._password = raw.get("password", "")
        self._client = client

    def resource_sources(self):
        return [
            {
                "key": "pansou",
                "label": "盘搜",
                "plugin_id": self.id,
                "configured": bool(self._api_url),
                "pagination": "none",
                "supports_cloud_types": True,
                "drop_unrecognized_noise": True,
                "default_limit": 50,
                "max_limit": 300,
            }
        ]

    def resource_provider_for(self, source_key):
        if source_key != self.id:
            raise AppError("资源来源不存在", 404, "NotFoundError")
        return self

    async def search(
        self,
        *,
        keyword: str,
        cloud_types: list[str] | None = None,
        limit: int = 50,
        page: int | None = None,
        cursor: str | None = None,
    ) -> list[ResourceCandidate]:
        if page is not None or cursor is not None:
            raise AppError("此来源不支持分页")
        if isinstance(self._password, dict):
            raise AppError("保存的 PanSou 凭据未解密，请重新配置", 503, "ConfigurationError")
        self.validate_config({"api_url": self._api_url, "username": self._username, "password": self._password})
        if not self._api_url:
            raise AppError("请先配置 PanSou API 地址", 400, "ConfigurationError")
        if not isinstance(keyword, str) or len(keyword) > 500:
            raise AppError("搜索关键词无效")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 300:
            raise AppError("搜索数量须为 1–300")
        if cloud_types is not None and (
            not isinstance(cloud_types, list)
            or len(cloud_types) > 100
            or any(
                not isinstance(v, str) or (v.strip() and not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", v.strip()))
                for v in cloud_types
            )
        ):
            raise AppError("网盘类型无效")
        requested = list(dict.fromkeys(v.strip().lower() for v in (cloud_types or []) if v.strip()))
        if not keyword.strip() or (cloud_types is not None and not requested):
            return []
        params = {"kw": keyword.strip()}
        if requested:
            upstream_cloud_types = []
            for c in requested:
                upstream_cloud_types.append(c)
                if c == "alipan" and "aliyun" not in requested:
                    upstream_cloud_types.append("aliyun")
            params["cloud_types"] = ",".join(upstream_cloud_types)
        payload = await self._fetch(params)
        if (
            not isinstance(payload, dict)
            or type(payload.get("code")) is not int
            or payload["code"] != 0
            or not isinstance(payload.get("data"), dict)
        ):
            raise _upstream_error()
        data = payload["data"]
        merged = data.get("merged_by_type")
        if merged is None:
            if type(data.get("total")) is int and data["total"] == 0:
                return []
            raise _upstream_error()
        if not isinstance(merged, dict):
            raise _upstream_error()
        if len(merged) > 100:
            raise _upstream_error()
        total = 0
        normalized = {}
        for cloud, resources in merged.items():
            if not isinstance(cloud, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", cloud) or not isinstance(resources, list):
                raise _upstream_error()
            if len(resources) > MAX_UPSTREAM_ITEMS:
                raise _upstream_error()
            total += len(resources)
            if total > MAX_TOTAL_UPSTREAM_ITEMS or any(not isinstance(item, dict) for item in resources):
                raise _upstream_error()
            cloud_key = "alipan" if cloud.lower() == "aliyun" else cloud.lower()
            if cloud_key == "others" and "others" not in requested:
                continue
            normalized.setdefault(cloud_key, []).extend(resources)
        order = [v for v in requested if v in normalized] if requested else [v for v in ("115", "quark") if v in normalized]
        if not requested:
            order += sorted(set(normalized) - set(order))
        queues = {}
        for cloud in order:
            pairs = [
                (candidate, _text(raw.get("note"), 4096))
                for raw in normalized[cloud]
                if (candidate := self._candidate(raw, cloud)) is not None
            ]
            pairs.sort(key=lambda pair: self._sort_key(pair[0], pair[1] or pair[0].title, keyword), reverse=True)
            queues[cloud] = deque(item for item, _ in pairs)
        result = []
        while len(result) < limit and any(queues.values()):
            for cloud in order:
                if queues[cloud]:
                    result.append(queues[cloud].popleft())
                    if len(result) == limit:
                        break
        return [
            normalized_item
            for candidate in result
            if (normalized_item := normalize_candidate(candidate)) is not None
            and (not requested or normalized_item.cloud_type_hint in requested)
        ]

    async def _fetch(self, params):
        endpoint = self._api_url.rstrip("/")
        if not endpoint.endswith("/api/search"):
            endpoint += "/api/search"

        async def fetch(client):
            # A fresh Request deliberately bypasses injected client defaults (including
            # cookies, credentials and parameters). Never follow upstream redirects.
            headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
            if self._username and self._password:
                token = base64.b64encode(f"{self._username}:{self._password}".encode("utf-8")).decode("ascii")
                headers["Authorization"] = f"Basic {token}"
            request = httpx.Request(
                "GET",
                endpoint,
                params=params,
                headers=headers,
                extensions={"timeout": httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()},
            )
            response = await client.send(request, stream=True, auth=None, follow_redirects=False)
            try:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                    raise _upstream_error()
                if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise _upstream_error()
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                    raise _upstream_error()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise _upstream_error()
                    content.extend(chunk)
                return json.loads(content)
            finally:
                await response.aclose()

        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await fetch(self._client)
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS) as client:
                    return await fetch(client)
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError):
            raise _upstream_error() from None

    def _candidate(self, resource, cloud):
        url = _text(resource.get("url"), 8192) or _text(resource.get("share_link"), 8192)
        if not url or len(url) > 4096 or re.search(r"[\x00-\x20\x7f\\]", url):
            return None
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https", "magnet", "ed2k"}:
                return None
            if parsed.scheme in {"http", "https"} and (not parsed.hostname or parsed.username is not None or parsed.password is not None):
                return None
            password = _text(resource.get("password"), 128)
            key = {"115": "password", "quark": "pwd"}.get(cloud)
            has_fragment_code = cloud == "115" and re.fullmatch(r"\w{4}", parsed.fragment)
            if password and key and not has_fragment_code and key not in {k.lower() for k, _ in parse_qsl(parsed.query)}:
                query = parsed.query + ("&" if parsed.query else "") + urlencode({key: password})
                url = urlunsplit(parsed._replace(query=query))
        except ValueError:
            return None
        source = _text(resource.get("source")).lower()
        title = _text(resource.get("note")) or f"{cloud.upper()} 分享链接"
        if source:
            title += f" ({source})"
        origin = urlsplit(self._api_url)
        host = origin.hostname
        if ":" in host:
            host = f"[{host}]"
        instance = host + (f":{origin.port}" if origin.port else "")
        source_id = str(resource["id"]) if type(resource.get("id")) is int else _text(resource.get("id"), 4096)
        return ResourceCandidate(
            source_key=self.id,
            title=title[:100],
            resource_url=url,
            cloud_type_hint=cloud,
            size_text=_text(resource.get("size")),
            published_at=_text(resource.get("datetime")),
            source_item_id=source_id or url,
            source_user=source,
            source_instance=instance,
            quality_hint=len(resource),
        )

    @staticmethod
    def _sort_key(candidate, title, keyword):
        normalize = lambda value: re.sub(r"[\W_]+", "", value.strip().lower())
        text, query = normalize(title), normalize(keyword)
        relevance = 0
        if query:
            relevance = 4 if text == query else 3 if text.startswith(query) else 2 if query in text else 1 if text in query else 0
        try:
            date = (
                int(datetime.fromisoformat(candidate.published_at.replace("Z", "+00:00")).timestamp())
                if candidate.published_at and not candidate.published_at.startswith("0001-01-01")
                else 0
            )
        except (ValueError, OverflowError, OSError):
            date = 0
        return relevance, date, int(bool(candidate.size_text)), len(title)
