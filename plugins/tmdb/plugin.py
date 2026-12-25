"""Self-contained TMDB poster source and metadata plugin."""
from __future__ import annotations

from datetime import date
from html import unescape
import json
import math
import re

import httpx
from pydantic import ValidationError

from hms.sdk.v1.discovery import select_filter as _select
from hms.sdk.v1.errors import AppError
from hms.sdk.v1.metadata import MetadataItem

LISTINGS = {
    "tmdb-editor-picks": ("TMDB 编辑精选", "all", "trending/all/week", "/tv/on-the-air"),
    "tmdb-movie-hot": ("TMDB 热门电影", "movie", "movie/popular", "/movie"),
    "tmdb-tv-hot": ("TMDB 热门剧集", "tv", "tv/popular", "/tv"),
    "tmdb-movie-top": ("TMDB 高分电影", "movie", "movie/top_rated", "/movie/top-rated"),
    "tmdb-tv-top": ("TMDB 高分剧集", "tv", "tv/top_rated", "/tv/top-rated"),
}
GENRES = {
    "movie": {
        12: "冒险",
        14: "奇幻",
        16: "动画",
        18: "剧情",
        27: "恐怖",
        28: "动作",
        35: "喜剧",
        36: "历史",
        37: "西部",
        53: "惊悚",
        80: "犯罪",
        99: "纪录",
        878: "科幻",
        9648: "悬疑",
        10402: "音乐",
        10749: "爱情",
        10751: "家庭",
        10752: "战争",
        10770: "电视电影",
    },
    "tv": {
        16: "动画",
        18: "剧情",
        35: "喜剧",
        37: "西部",
        80: "犯罪",
        99: "纪录",
        9648: "悬疑",
        10751: "家庭",
        10759: "动作冒险",
        10762: "儿童",
        10763: "新闻",
        10764: "真人秀",
        10765: "科幻奇幻",
        10766: "肥皂剧",
        10767: "脱口秀",
        10768: "战争政治",
    },
}
DISCOVER_KEYS = {"media_type", "genre", "region", "year", "min_rating", "sort_by"}
DISCOVERY_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

METADATA_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_BASE_URL = "https://api.themoviedb.org/3/"
_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_IMAGE = re.compile(r"/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)\Z")
DEFAULT_TMDB_LANGUAGE = "zh-CN"
TMDB_LANGUAGE_OPTIONS = (
    {"value": "zh-CN", "label": "简体中文 (zh-CN)"},
    {"value": "zh-TW", "label": "繁體中文 (zh-TW)"},
    {"value": "en-US", "label": "English (en-US)"},
    {"value": "ja-JP", "label": "日本語 (ja-JP)"},
    {"value": "ko-KR", "label": "한국어 (ko-KR)"},
)
_TMDB_LANGUAGE_ALIASES = {
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh_cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zh_hans": "zh-CN",
    "zh-tw": "zh-TW",
    "zh_tw": "zh-TW",
    "zh-hant": "zh-TW",
    "zh_hant": "zh-TW",
    "zh-hk": "zh-HK",
    "zh_hk": "zh-HK",
    "en": "en-US",
    "en-us": "en-US",
    "en_us": "en-US",
    "ja": "ja-JP",
    "ja-jp": "ja-JP",
    "ja_jp": "ja-JP",
    "ko": "ko-KR",
    "ko-kr": "ko-KR",
    "ko_kr": "ko-KR",
}
_BCP47_LANGUAGE_RE = re.compile(
    r"^[A-Za-z]{2}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))\Z"
)
_CREW_ROLES = {
    "Director": "director",
    "Writer": "writer",
    "Screenplay": "screenplay",
    "Story": "story",
    "Producer": "producer",
    "Executive Producer": "executive_producer",
    "Original Music Composer": "composer",
    "Director of Photography": "cinematographer",
    "Editor": "editor",
    "Creator": "creator",
}


def normalize_tmdb_language(value, *, strict: bool = False) -> str:
    if value is None:
        if strict:
            raise AppError("TMDB 语言配置无效", 400, "ConfigurationError")
        return DEFAULT_TMDB_LANGUAGE
    if not isinstance(value, str):
        raise AppError("TMDB 语言配置无效", 400, "ConfigurationError")
    raw = value.strip()
    if not raw:
        return DEFAULT_TMDB_LANGUAGE
    if len(raw) > 32 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise AppError("TMDB 语言配置无效", 400, "ConfigurationError")
    alias_key = raw.replace("_", "-").lower()
    if alias_key in _TMDB_LANGUAGE_ALIASES:
        return _TMDB_LANGUAGE_ALIASES[alias_key]
    candidate = raw.replace("_", "-")
    if not _BCP47_LANGUAGE_RE.fullmatch(candidate):
        raise AppError("TMDB 语言配置无效", 400, "ConfigurationError")
    parts = candidate.split("-")
    normalized = [parts[0].lower()]
    for part in parts[1:]:
        normalized.append(part.title() if len(part) == 4 else part.upper())
    return "-".join(normalized)


def _accept_language_header(language: str) -> str:
    primary = language.split("-", 1)[0].lower() or "zh"
    return f"{language},{primary};q=0.9"


def _number(value, integer=False):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = int(value) if integer else float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _year(value):
    return int(value[:4]) if isinstance(value, str) and re.match(r"\d{4}", value) else None


def _upstream_error(message="TMDB 返回的数据格式无效"):
    return AppError(message, 502, "ExternalServiceError")


def _meta_text(value, maximum=512, *, multiline=False):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any((ord(c) < 32 and not (multiline and c in "\n\r\t")) or ord(c) == 127 for c in value):
        return None
    return value[:maximum]


def _meta_number(value, maximum=1000000):
    return value if type(value) is int and 0 <= value <= maximum else None


def _external_id(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _release(value):
    if not isinstance(value, str):
        return None, None
    year = int(value[:4]) if re.match(r"[0-9]{4}", value) else None
    year = year if year and 1 <= year <= 9999 else None
    try:
        valid = date.fromisoformat(value).isoformat() if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) else None
    except ValueError:
        valid = None
    return year, valid


def _image(value, size):
    return f"https://image.tmdb.org/t/p/{size}{value}" if isinstance(value, str) and _IMAGE.fullmatch(value) else None


def _reject_json_constant(_):
    raise ValueError("Invalid JSON constant")


class TMDBPlugin:
    id = "tmdb"
    name = "TMDB"
    kind = "poster_source"
    version = "1.0.5"
    type_contract_version = 1
    sdk_version = 1
    content_types = ("video",)
    resource_types = ()
    capabilities = ("recommendation", "image_request", "metadata_search", "host_http")
    default_source = "tmdb-editor-picks"
    encrypted_config_fields = ("api_key",)
    proxy_probe_targets = (
        ("TMDB Web", "https://www.themoviedb.org"),
        ("TMDB API", "https://api.themoviedb.org/3/configuration"),
    )
    image_url_upgrades = {
        "poster": {
            "prefixes": (
                "https://image.tmdb.org/t/p/w92/",
                "https://image.tmdb.org/t/p/w154/",
                "https://image.tmdb.org/t/p/w185/",
                "https://image.tmdb.org/t/p/w342/",
                "https://image.tmdb.org/t/p/w500/",
            ),
            "target": "https://image.tmdb.org/t/p/w780/",
        },
        "backdrop": {
            "prefixes": (
                "https://image.tmdb.org/t/p/w300/",
                "https://image.tmdb.org/t/p/w500/",
                "https://image.tmdb.org/t/p/w780/",
                "https://image.tmdb.org/t/p/w1280/",
            ),
            "target": "https://image.tmdb.org/t/p/original/",
        },
    }
    config_fields = (
        {"key": "api_key", "label": "TMDB API Key（可选）", "type": "password", "sensitive": True},
        {
            "key": "language",
            "label": "元数据语言",
            "type": "text",
            "default": "zh-CN",
            "sensitive": False,
            "options": [
                {"value": "zh-CN", "label": "简体中文 (zh-CN)"},
                {"value": "zh-TW", "label": "繁體中文 (zh-TW)"},
                {"value": "en-US", "label": "English (en-US)"},
                {"value": "ja-JP", "label": "日本語 (ja-JP)"},
                {"value": "ko-KR", "label": "한국어 (ko-KR)"},
            ],
        },
    )

    @staticmethod
    def validate_config(config):
        if not isinstance(config, dict) or set(config) - {"api_key", "language", "_hms_revision"}:
            raise AppError("TMDB 配置无效", 400, "ConfigurationError")
        if "_hms_revision" in config and (type(config["_hms_revision"]) is not int or config["_hms_revision"] < 0):
            raise AppError("TMDB 配置版本无效", 400, "ConfigurationError")
        api_key = config.get("api_key", "")
        if isinstance(api_key, dict):
            if (
                set(api_key) != {"_hms_secret", "ciphertext"}
                or api_key.get("_hms_secret") != "fernet-v1"
                or not isinstance(api_key.get("ciphertext"), str)
                or not 1 <= len(api_key["ciphertext"]) <= 4096
                or any(not 33 <= ord(char) <= 126 for char in api_key["ciphertext"])
            ):
                raise AppError("TMDB 加密凭据无效", 400, "ConfigurationError")
        elif (
            not isinstance(api_key, str)
            or len(api_key) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in api_key)
        ):
            raise AppError("TMDB API Key 无效", 400, "ConfigurationError")
        if "language" in config:
            normalize_tmdb_language(config.get("language"), strict=True)

    def __init__(self, config: dict | None = None, *, client: httpx.Client | None = None):
        raw = config if config is not None else {}
        self.validate_config(raw)
        self._api_key = raw.get("api_key", "")
        self._language = normalize_tmdb_language(raw.get("language", ""))
        self._client = client
        self._context = None

    def set_context(self, context) -> None:
        self._context = context

    def _proxy_url(self) -> str | None:
        ctx = self._context
        if ctx is None:
            return None
        try:
            return ctx.http.resolve_proxy_url()
        except Exception:
            return None

    def sources(self) -> list[dict]:
        filters = [
            _select("media_type", "内容", [("", "默认"), ("movie", "电影"), ("tv", "剧集")]),
            {"key": "genre", "label": "TMDB 类型 ID", "type": "text", "default": ""},
            {"key": "region", "label": "出品国家代码", "type": "text", "default": ""},
            {"key": "year", "label": "年份", "type": "number", "min": 1888, "max": 2100, "step": 1},
            {"key": "min_rating", "label": "最低评分", "type": "number", "min": 0, "max": 10, "step": 0.1},
            _select(
                "sort_by",
                "排序",
                [
                    ("", "默认"),
                    ("popularity.desc", "热度"),
                    ("vote_average.desc", "评分"),
                    ("vote_count.desc", "评分人数"),
                    ("latest", "最新"),
                ],
            ),
        ] if self._api_key else []
        note = (
            "筛选使用 TMDB Discover API。类型填数字 ID，国家填 ISO 两位代码。"
            if self._api_key
            else "未配置 API Key，使用公开列表，暂不支持筛选。编辑精选使用正在播出的剧集列表。"
        )
        return [
            {
                "key": key,
                "label": listing[0],
                "plugin_id": self.id,
                "media_type": listing[1],
                "filters": filters,
                "filter_note": note,
            }
            for key, listing in LISTINGS.items()
        ]

    def provider_for(self, source_key: str):
        if source_key not in LISTINGS:
            raise AppError("推荐源不存在", 404, "NotFoundError")
        if isinstance(self._api_key, dict):
            raise AppError("保存的 TMDB 凭据未解密，请重新配置", 503, "ConfigurationError")
        return TMDBDiscoveryProvider(
            source_key,
            api_key=self._api_key,
            language=self._language,
            client=self._client,
            proxy_url=self._proxy_url(),
        )

    def metadata_sources(self) -> list[dict]:
        return [
            {
                "schema_version": 1,
                "key": "tmdb",
                "plugin_id": self.id,
                "label": "TMDB",
                "namespace": "tmdb",
                "supported_media_types": ["movie", "tv"],
                "capabilities": ["search", "details"],
                "configured": bool(self._api_key),
                "default_limit": 20,
                "max_limit": 100,
            }
        ]

    def metadata_provider_for(self, source_key: str):
        if source_key != "tmdb":
            raise AppError("元数据源不存在", 404, "NotFoundError")
        if isinstance(self._api_key, dict):
            raise AppError("保存的 TMDB 凭据未解密，请重新配置", 503, "ConfigurationError")
        return TMDBMetadataProvider(api_key=self._api_key, language=self._language, proxy_url=self._proxy_url())

    def resource_request(self, url: str) -> dict:
        if not isinstance(url, str) or not re.fullmatch(
            r"https://image\.tmdb\.org/t/p/(?:w[0-9]+|h[0-9]+|original)/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)",
            url,
        ):
            raise AppError("资源地址不符合插件策略", 403, "PermissionDeniedError")
        return {
            "url": url,
            "headers": {},
            "mode": "direct",
            "allowed_hosts": ("image.tmdb.org",),
            "allow_web_fallback": True,
        }


class TMDBDiscoveryProvider:
    _card_pattern = re.compile(
        r'<div class="card style_1">\s*(?P<body>.*?)(?=<div class="card style_1(?:\s|")|<div id="pagination_page_|<div class="pagination|$)',
        re.S,
    )
    _href_pattern = re.compile(
        r'<a class="image" href="(?P<href>/(?P<media_type>movie|tv)/(?P<external_id>\d+)[^"]*)" title="(?P<title>[^"]+)"',
        re.S,
    )
    _poster_pattern = re.compile(r'<img[^>]+class="poster w-full"[^>]+src="(?P<poster_url>[^"]+)"', re.S)
    _poster_upgrade_pattern = re.compile(
        r"^https://(?:image\.tmdb\.org|media\.themoviedb\.org)/t/p/(?:w\d+(?:_and_h\d+[^/]*)?|h\d+)(/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp))\Z"
    )
    _rating_pattern = re.compile(r'data-percent="(?P<percent>\d+)"')
    _date_pattern = re.compile(r'<h2>.*?</h2>\s*<p>(?P<date>\d{4}(?:-\d{2}-\d{2})?)</p>', re.S)
    _next_page_pattern = re.compile(r'<div id="pagination_page_\d+"[^>]*data-next-page="(?P<next_page>\d+)"')

    def __init__(
        self,
        source_key: str,
        *,
        api_key: str = "",
        language: str = DEFAULT_TMDB_LANGUAGE,
        client: httpx.Client | None = None,
        proxy_url: str | None = None,
    ):
        if source_key not in LISTINGS:
            raise AppError("推荐源不存在", 404, "NotFoundError")
        self.source_key = source_key
        self._api_key = api_key
        self._language = normalize_tmdb_language(language, strict=True)
        self._client = client
        self._proxy_url = (proxy_url or "").strip() or None

    def recommendations(self, *, source_key: str, page: int, filters: dict) -> dict:
        if source_key and source_key != self.source_key:
            raise AppError("推荐源与适配器不匹配", 400)
        page = max(1, int(page or 1))
        filters = dict(filters or {})
        filtered = any(filters.get(key) not in (None, "") for key in DISCOVER_KEYS)
        if not self._api_key and filtered:
            raise AppError("TMDB 筛选需要先配置 API Key", 400)
        if self._api_key:
            endpoint, params, media = self._api_request(page, filters, filtered)
            data = self._request(
                "https://api.themoviedb.org/3/" + endpoint,
                {"api_key": self._api_key, "language": self._language, **params},
                api=True,
            )
            try:
                payload = json.loads(data)
            except (ValueError, UnicodeError, RecursionError):
                raise AppError("TMDB 返回的数据格式无效", 502, "ExternalServiceError") from None
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list) or len(payload["results"]) > 100:
                raise AppError("TMDB 返回的数据格式无效", 502, "ExternalServiceError")
            items = [card for raw in payload["results"] if isinstance(raw, dict) and (card := self._api_card(raw, media))]
            total = _number(payload.get("total_results"), True) or 0
            total_pages = _number(payload.get("total_pages"), True) or 0
            has_more = page < total_pages
        else:
            html = self._request(
                "https://www.themoviedb.org" + LISTINGS[self.source_key][3],
                {"language": self._language, "page": page},
                api=False,
            ).decode("utf-8", errors="replace")
            items = self._html_cards(html)
            next_page = self._next_page_pattern.search(html)
            total, has_more = 0, bool(next_page and int(next_page.group("next_page")) > page)
        return {
            "items": items,
            "total": max(0, total),
            "has_more": has_more,
            "page": page,
            "source_key": self.source_key,
            "source_name": LISTINGS[self.source_key][0],
        }

    def search(self, *, source_key: str, keyword: str, page: int = 1, filters: dict | None = None) -> dict:
        if source_key and source_key != self.source_key:
            raise AppError("推荐源与适配器不匹配", 400)
        if not self._api_key:
            raise AppError("TMDB 搜索需要先配置 API Key", 400)
        cleaned = _text(keyword)
        if not cleaned:
            raise AppError("搜索关键词不能为空", 400)
        if len(cleaned) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
            raise AppError("搜索关键词格式无效", 400)
        page = max(1, int(page or 1))
        filters = dict(filters or {})
        media = _text(filters.get("media_type")).lower()
        if media not in {"movie", "tv"}:
            media = "multi"
        params = {
            "api_key": self._api_key,
            "language": self._language,
            "query": cleaned,
            "page": page,
            "include_adult": "false",
        }
        year_val = _number(filters.get("year"), True)
        if year_val is not None and media in {"movie", "tv"}:
            params["year" if media == "movie" else "first_air_date_year"] = year_val
        data = self._request("https://api.themoviedb.org/3/search/" + media, params, api=True)
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            raise AppError("TMDB 返回的数据格式无效", 502, "ExternalServiceError") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list) or len(payload["results"]) > 100:
            raise AppError("TMDB 返回的数据格式无效", 502, "ExternalServiceError")
        items = [
            card
            for raw in payload["results"]
            if isinstance(raw, dict) and (card := self._api_card(raw, "movie" if media == "multi" else media))
        ]
        total = _number(payload.get("total_results"), True) or 0
        total_pages = _number(payload.get("total_pages"), True) or 0
        return {
            "items": items,
            "total": max(0, total),
            "has_more": page < total_pages,
            "page": page,
            "source_key": self.source_key,
            "source_name": LISTINGS[self.source_key][0],
        }

    def _request(self, url, params, *, api):
        def fetch(client):
            with client.stream(
                "GET",
                url,
                params=params,
                timeout=15.0,
                follow_redirects=False,
                headers={
                    "User-Agent": "Mozilla/5.0 HyperMS/1.0",
                    "Accept-Language": _accept_language_header(self._language),
                    "Accept": "application/json" if api else "text/html",
                },
            ) as response:
                response.raise_for_status()
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > DISCOVERY_MAX_RESPONSE_BYTES:
                    raise AppError("TMDB 响应超过大小限制", 502, "ExternalServiceError")
                content = bytearray()
                for chunk in response.iter_bytes():
                    if len(content) + len(chunk) > DISCOVERY_MAX_RESPONSE_BYTES:
                        raise AppError("TMDB 响应超过大小限制", 502, "ExternalServiceError")
                    content.extend(chunk)
                return bytes(content)

        try:
            if self._client is not None:
                return fetch(self._client)
            client_kwargs: dict[str, object] = {"trust_env": False, "follow_redirects": False, "timeout": 15.0}
            if self._proxy_url:
                client_kwargs["proxy"] = self._proxy_url
            with httpx.Client(**client_kwargs) as client:
                return fetch(client)
        except httpx.HTTPError:
            # HTTP exceptions contain the query URL, including the API key.
            raise AppError("TMDB 请求失败，请稍后重试", 502, "ExternalServiceError") from None

    def _api_request(self, page, filters, filtered):
        listing = LISTINGS[self.source_key]
        media = _text(filters.get("media_type")) or listing[1]
        if media not in {"movie", "tv", "all"}:
            raise AppError("TMDB 内容类型无效", 400)
        top = self.source_key in {"tmdb-movie-top", "tmdb-tv-top"}
        if not filtered and not top:
            return listing[2], {"page": page}, media
        media = "movie" if media == "all" else media
        sort = _text(filters.get("sort_by")) or ("vote_average.desc" if top else "popularity.desc")
        if sort == "latest":
            sort = "primary_release_date.desc" if media == "movie" else "first_air_date.desc"
        elif sort in {"primary_release_date.desc", "first_air_date.desc"}:
            sort = "primary_release_date.desc" if media == "movie" else "first_air_date.desc"
        if sort not in {"popularity.desc", "vote_average.desc", "vote_count.desc", "primary_release_date.desc", "first_air_date.desc"}:
            raise AppError("TMDB 排序方式无效", 400)
        params = {"page": page, "include_adult": "false", "sort_by": sort}
        if top:
            params["vote_count.gte"] = 200 if media == "movie" else 100
            if media == "movie":
                params["without_genres"] = "99"
        genre, region = _text(filters.get("genre")), _text(filters.get("region")).upper()
        if genre:
            if not re.fullmatch(r"[0-9]+(?:[,|][0-9]+)*", genre):
                raise AppError("TMDB 类型须填写数字 ID", 400)
            params["with_genres"] = genre
        if region:
            if not re.fullmatch(r"[A-Z]{2}", region):
                raise AppError("TMDB 国家须填写两位代码", 400)
            params["with_origin_country"] = region
        for key, integer in (("year", True), ("min_rating", False)):
            value = filters.get(key)
            if value in (None, ""):
                continue
            number = _number(value, integer)
            if number is None or (key == "min_rating" and not 0 <= number <= 10):
                raise AppError("TMDB 筛选数值无效", 400)
            parameter = ("primary_release_year" if media == "movie" else "first_air_date_year") if key == "year" else "vote_average.gte"
            params[parameter] = number
            if key == "min_rating":
                params.setdefault("vote_count.gte", 50 if media == "movie" else 20)
        if sort == "vote_average.desc":
            params.setdefault("vote_count.gte", 100 if media == "movie" else 50)
        if media == "movie":
            params["include_video"] = "false"
        return "discover/" + media, params, media

    def _card(self, external_id, title, media, **fields):
        return {
            "source_key": self.source_key,
            "external_id": external_id,
            "tmdb_id": external_id,
            "title": title,
            "media_type": media,
            "content_type": "video",
            "poster_url": "",
            "backdrop_url": "",
            "original_title": "",
            "year": None,
            "rating": None,
            "overview": "",
            "genres": [],
            **fields,
        }

    @staticmethod
    def _image(path, size):
        return (
            f"https://image.tmdb.org/t/p/{size}{path}"
            if isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)", path)
            else ""
        )

    def _api_card(self, raw, default_media):
        media = _text(raw.get("media_type")) or default_media
        external_id = raw.get("id")
        title = _text(raw.get("title")) or _text(raw.get("name"))
        if (
            media not in {"movie", "tv"}
            or isinstance(external_id, bool)
            or not isinstance(external_id, (str, int))
            or not str(external_id).isdigit()
            or not title
        ):
            return None
        names = GENRES[media]
        genre_ids = raw.get("genre_ids") if isinstance(raw.get("genre_ids"), list) else []
        genres = list(dict.fromkeys(names[number] for value in genre_ids if (number := _number(value, True)) in names))
        return self._card(
            str(external_id),
            title,
            media,
            poster_url=self._image(raw.get("poster_path"), "w780"),
            backdrop_url=self._image(raw.get("backdrop_path"), "w1280"),
            original_title=_text(raw.get("original_title")) or _text(raw.get("original_name")),
            year=_year(raw.get("release_date") or raw.get("first_air_date")),
            rating=_number(raw.get("vote_average")),
            overview=_text(raw.get("overview")),
            genres=genres,
        )

    def _html_cards(self, html):
        cards = []
        for match in self._card_pattern.finditer(html):
            body = match.group("body")
            href = self._href_pattern.search(body)
            if not href:
                continue
            title = unescape(href.group("title")).strip()
            if not title:
                continue
            poster, rating, date = self._poster_pattern.search(body), self._rating_pattern.search(body), self._date_pattern.search(body)
            poster_url = unescape(poster.group("poster_url")) if poster else ""
            if poster_url and (upgraded := self._poster_upgrade_pattern.match(poster_url)):
                poster_url = f"https://image.tmdb.org/t/p/w780{upgraded.group(1)}"
            try:
                TMDBPlugin().resource_request(poster_url)
            except AppError:
                poster_url = ""
            cards.append(
                self._card(
                    href.group("external_id"),
                    title,
                    href.group("media_type"),
                    poster_url=poster_url,
                    rating=int(rating.group("percent")) / 10 if rating else None,
                    year=_year(date.group("date")) if date else None,
                )
            )
        return cards


class TMDBMetadataProvider:
    source_key = "tmdb"

    def __init__(
        self,
        *,
        api_key: str = "",
        language: str = DEFAULT_TMDB_LANGUAGE,
        client: httpx.AsyncClient | None = None,
        proxy_url: str | None = None,
    ):
        self._api_key = api_key.strip() if isinstance(api_key, str) else ""
        self._language = normalize_tmdb_language(language, strict=True)
        self._client = client
        self._proxy_url = (proxy_url or "").strip() or None

    def _validate(self, media_type):
        if media_type not in ("movie", "tv"):
            raise AppError("TMDB 元数据内容类型无效", 400)
        if not self._api_key:
            raise AppError("TMDB 元数据需要先配置 API Key", 400, "ConfigurationError")

    async def search(self, *, title: str, media_type: str, year: int | None = None, limit: int = 20) -> list[MetadataItem]:
        self._validate(media_type)
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 512 or _meta_text(title) is None:
            raise AppError("搜索标题无效", 400)
        if year is not None and (type(year) is not int or not 1 <= year <= 9999):
            raise AppError("搜索年份无效", 400)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise AppError("搜索数量无效", 400)
        base_params = {"query": title.strip(), "page": 1, "include_adult": "false"}
        endpoint = f"search/{media_type}"
        year_param_key = "year" if media_type == "movie" else "first_air_date_year"

        def _collect(payload: dict) -> list[MetadataItem]:
            results = payload.get("results")
            if not isinstance(results, list) or len(results) > 100:
                raise _upstream_error()
            collected = []
            for raw in results:
                if not isinstance(raw, dict):
                    continue
                raw_mt = raw.get("media_type")
                if raw_mt is not None and raw_mt != media_type:
                    continue
                item = self._map(raw, media_type, details=False)
                if item is None or (year is not None and item.year is not None and abs(item.year - year) > 1):
                    continue
                collected.append(item)
                if len(collected) >= limit:
                    break
            return collected

        if year is not None:
            payload = await self._request(endpoint, {**base_params, year_param_key: str(year)})
            items = _collect(payload)
            if items:
                return items
        payload = await self._request(endpoint, base_params)
        return _collect(payload)

    async def get_details(self, *, external_id: str, media_type: str) -> MetadataItem | None:
        self._validate(media_type)
        if not isinstance(external_id, str) or not _ID.fullmatch(external_id):
            raise AppError("TMDB 元数据 ID 无效", 400)
        payload = await self._request(
            f"{media_type}/{external_id}",
            {"append_to_response": "credits,external_ids"},
            allow_not_found=True,
        )
        if payload is None:
            return None
        item = self._map(payload, media_type, details=True)
        if item is None or item.external_id != external_id:
            raise _upstream_error()
        return item

    @staticmethod
    def _parse_season_air_payload(raw: dict, season: int) -> dict:
        episodes = raw.get("episodes")
        if not isinstance(episodes, list) or len(episodes) > 10000:
            raise _upstream_error()
        today = date.today().isoformat()
        aired = set()
        upcoming = []
        seen = set()
        for item in episodes:
            number = item.get("episode_number") if isinstance(item, dict) else None
            if type(number) is not int or not 1 <= number <= 10000 or number in seen:
                raise _upstream_error()
            seen.add(number)
            air = item.get("air_date")
            if air:
                try:
                    date.fromisoformat(air)
                except (ValueError, TypeError):
                    raise _upstream_error() from None
                if air <= today:
                    aired.add(number)
                else:
                    upcoming.append(air)
        season_year, season_air_date = _release(raw.get("air_date"))
        if raw.get("air_date") not in (None, "") and season_air_date is None:
            raise _upstream_error()
        # Track the highest aired number for standard seasons so a gap in supplied
        # dates is still a missing episode; for specials (season 0) count aired episodes.
        aired_count = len(aired) if season == 0 else max(aired, default=0)
        total_count = len(seen) if season == 0 else max(seen, default=0)
        raw_status = _meta_text(raw.get("status"), 64)
        if raw_status:
            status = raw_status
        elif total_count > 0 and aired_count >= total_count and not upcoming:
            status = "ended"
        elif aired_count > 0:
            status = "airing"
        else:
            status = "upcoming"
        return {
            "season_number": season,
            "season_air_date": season_air_date,
            "season_year": season_year,
            "status": status,
            "aired_episodes": aired_count,
            "total_episodes": total_count,
            "next_air_date": min(upcoming) if upcoming else None,
        }

    async def get_season_air_info(self, *, external_id, season):
        self._validate("tv")
        if (
            not isinstance(external_id, str)
            or not _ID.fullmatch(external_id)
            or type(season) is not int
            or not 0 <= season <= 999
        ):
            raise AppError("剧集季参数无效", 400)
        raw = await self._request(f"tv/{external_id}/season/{season}", {}, allow_not_found=True)
        if raw is None:
            return {
                "season_number": season,
                "season_air_date": None,
                "season_year": None,
                "status": None,
                "aired_episodes": None,
                "total_episodes": None,
                "next_air_date": None,
            }
        return self._parse_season_air_payload(raw, season)

    async def get_series_air_info(self, *, external_id: str) -> dict:
        self._validate("tv")
        if not isinstance(external_id, str) or not _ID.fullmatch(external_id):
            raise AppError("TMDB 元数据 ID 无效", 400)
        raw = await self._request(f"tv/{external_id}", {}, allow_not_found=True)
        if raw is None:
            return {
                "aired_episodes": None,
                "total_episodes": None,
                "next_air_date": None,
                "status": None,
                "specials_total": 0,
                "specials_aired": 0,
                "seasons": [],
            }
        seasons_raw = raw.get("seasons")
        if seasons_raw is None:
            seasons_raw = []
        if not isinstance(seasons_raw, list) or len(seasons_raw) > 1000:
            raise _upstream_error()
        today = date.today().isoformat()
        series_status = _meta_text(raw.get("status"), 64) or ""
        next_ep_raw = raw.get("next_episode_to_air")
        last_ep_raw = raw.get("last_episode_to_air")
        series_upcoming = []
        next_ep_season = None
        next_ep_number = None
        if isinstance(next_ep_raw, dict):
            next_air = next_ep_raw.get("air_date")
            if next_air:
                try:
                    date.fromisoformat(next_air)
                except (ValueError, TypeError):
                    raise _upstream_error() from None
                if next_air > today:
                    series_upcoming.append(next_air)
            if type(next_ep_raw.get("season_number")) is int:
                next_ep_season = next_ep_raw["season_number"]
            if type(next_ep_raw.get("episode_number")) is int:
                next_ep_number = next_ep_raw["episode_number"]
        last_ep_season = None
        last_ep_number = None
        if isinstance(last_ep_raw, dict):
            last_air = last_ep_raw.get("air_date")
            if last_air:
                try:
                    date.fromisoformat(last_air)
                except (ValueError, TypeError):
                    raise _upstream_error() from None
            if type(last_ep_raw.get("season_number")) is int:
                last_ep_season = last_ep_raw["season_number"]
            if type(last_ep_raw.get("episode_number")) is int:
                last_ep_number = last_ep_raw["episode_number"]

        seen_seasons = set()
        parsed_seasons = []
        for s_item in seasons_raw:
            if not isinstance(s_item, dict):
                raise _upstream_error()
            s_num = s_item.get("season_number")
            if type(s_num) is not int or not 0 <= s_num <= 999 or s_num in seen_seasons:
                raise _upstream_error()
            seen_seasons.add(s_num)
            ep_count = s_item.get("episode_count")
            if ep_count is not None and (type(ep_count) is not int or not 0 <= ep_count <= 10000):
                raise _upstream_error()
            s_year, s_air_date = _release(s_item.get("air_date"))
            if s_item.get("air_date") not in (None, "") and s_air_date is None:
                raise _upstream_error()
            parsed_seasons.append((s_num, ep_count, s_year, s_air_date, s_item))

        parsed_seasons.sort(key=lambda x: x[0])
        season_items = []
        regular_aired = 0
        regular_total = 0
        specials_total = 0
        specials_aired = 0

        for s_num, ep_count, s_year, s_air_date, s_item in parsed_seasons:
            if isinstance(s_item.get("episodes"), list):
                s_info = self._parse_season_air_payload(s_item, s_num)
                if s_info["season_air_date"] is None and s_air_date is not None:
                    s_info["season_air_date"] = s_air_date
                    s_info["season_year"] = s_year
                if ep_count is not None and ep_count > s_info["total_episodes"]:
                    s_info["total_episodes"] = ep_count
            else:
                season_payload = await self._request(
                    f"tv/{external_id}/season/{s_num}", {}, allow_not_found=True
                )
                if season_payload is not None and isinstance(season_payload.get("episodes"), list):
                    s_info = self._parse_season_air_payload(season_payload, s_num)
                    if s_info["season_air_date"] is None and s_air_date is not None:
                        s_info["season_air_date"] = s_air_date
                        s_info["season_year"] = s_year
                    if ep_count is not None and ep_count > s_info["total_episodes"]:
                        s_info["total_episodes"] = ep_count
                else:
                    total_eps = ep_count if ep_count is not None else 0
                    explicit_aired = s_item.get("aired_episodes")
                    s_next = None
                    if type(explicit_aired) is int and 0 <= explicit_aired <= total_eps:
                        aired_eps = explicit_aired
                    elif s_air_date is not None and s_air_date > today:
                        aired_eps = 0
                        s_next = s_air_date
                    elif last_ep_season == s_num and last_ep_number is not None:
                        aired_eps = min(total_eps, max(0, last_ep_number))
                    elif next_ep_season == s_num and next_ep_number is not None:
                        aired_eps = min(total_eps, max(0, next_ep_number - 1))
                    elif s_air_date is not None and s_air_date <= today:
                        if next_ep_season is not None and s_num > next_ep_season:
                            aired_eps = 0
                        else:
                            aired_eps = total_eps
                    elif last_ep_season is not None and 0 < s_num < last_ep_season:
                        aired_eps = total_eps
                    else:
                        aired_eps = 0
                    if next_ep_season == s_num and series_upcoming:
                        s_next = min(series_upcoming)
                    if total_eps > 0 and aired_eps >= total_eps and not s_next:
                        st = "ended"
                    elif aired_eps > 0:
                        st = "airing"
                    else:
                        st = "upcoming"
                    s_info = {
                        "season_number": s_num,
                        "season_air_date": s_air_date,
                        "season_year": s_year,
                        "status": _meta_text(s_item.get("status"), 64) or st,
                        "aired_episodes": aired_eps,
                        "total_episodes": total_eps,
                        "next_air_date": s_next,
                    }
            season_items.append(s_info)
            if s_num == 0:
                specials_total += s_info["total_episodes"] or 0
                specials_aired += s_info["aired_episodes"] or 0
            else:
                regular_total += s_info["total_episodes"] or 0
                regular_aired += s_info["aired_episodes"] or 0
                if s_info["next_air_date"]:
                    series_upcoming.append(s_info["next_air_date"])

        if not any(s["season_number"] >= 1 for s in season_items):
            declared_total = _meta_number(raw.get("number_of_episodes"), 100000)
            if declared_total is not None:
                regular_total = declared_total

        return {
            "aired_episodes": regular_aired,
            "total_episodes": regular_total,
            "next_air_date": min(series_upcoming) if series_upcoming else None,
            "status": series_status,
            "specials_total": specials_total,
            "specials_aired": specials_aired,
            "seasons": season_items,
        }

    @staticmethod
    def _map_episode_payload(raw: dict, *, season: int, episode_number: int) -> dict:
        air = raw.get("air_date")
        if air not in (None, ""):
            if not isinstance(air, str):
                raise _upstream_error()
            try:
                date.fromisoformat(air)
            except (ValueError, TypeError):
                raise _upstream_error() from None
        else:
            air = ""
        rating = raw.get("vote_average")
        rating_val = (
            float(rating)
            if type(rating) in (int, float) and math.isfinite(rating) and 0 <= rating <= 10
            else None
        )
        runtime_raw = raw.get("runtime")
        runtime_val = runtime_raw if type(runtime_raw) is int and 1 <= runtime_raw <= 100000 else None
        return {
            "episode_number": episode_number,
            "season_number": season,
            "title": _text(raw.get("name")),
            "overview": _text(raw.get("overview")),
            "air_date": air,
            "rating": rating_val,
            "still_url": _image(raw.get("still_path"), "original"),
            "runtime": runtime_val,
        }

    async def get_season_episodes(self, *, external_id: str, season: int) -> list[dict]:
        self._validate("tv")
        if (
            not isinstance(external_id, str)
            or not _ID.fullmatch(external_id)
            or type(season) is not int
            or not 0 <= season <= 999
        ):
            raise AppError("剧集季参数无效", 400)
        raw = await self._request(f"tv/{external_id}/season/{season}", {}, allow_not_found=True)
        if raw is None:
            return []
        episodes = raw.get("episodes")
        if not isinstance(episodes, list) or len(episodes) > 10000:
            raise _upstream_error()
        seen = set()
        items = []
        for item in episodes:
            number = item.get("episode_number") if isinstance(item, dict) else None
            if type(number) is not int or not 1 <= number <= 10000 or number in seen:
                raise _upstream_error()
            seen.add(number)
            items.append(self._map_episode_payload(item, season=season, episode_number=number))
        items.sort(key=lambda ep: ep["episode_number"])
        return items

    async def get_episode(self, *, external_id, season, episode):
        self._validate("tv")
        if (
            not isinstance(external_id, str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", external_id)
            or type(season) is not int
            or type(episode) is not int
            or not 0 <= season <= 999
            or not 1 <= episode <= 9999
        ):
            raise AppError("剧集元数据参数无效", 400)
        raw = await self._request(f"tv/{external_id}/season/{season}/episode/{episode}", {}, allow_not_found=True)
        if not raw:
            return {}
        runtime_raw = raw.get("runtime")
        runtime_val = runtime_raw if type(runtime_raw) is int and 1 <= runtime_raw <= 100000 else None
        return {
            "title": raw.get("name") or "",
            "air_date": raw.get("air_date") or "",
            "overview": raw.get("overview") or "",
            "rating": raw.get("vote_average"),
            "still_url": _image(raw.get("still_path"), "original"),
            "runtime": runtime_val,
        }

    async def _request(self, endpoint, params, *, allow_not_found=False):
        # Callers cannot supply URLs; even a future internal caller must use one
        # of these exact read-only paths.
        if not re.fullmatch(r"search/(?:multi|movie|tv)|(?:movie|tv)/[1-9][0-9]{0,19}|tv/[1-9][0-9]{0,19}/season/[0-9]{1,3}(?:/episode/[1-9][0-9]{0,3})?", endpoint):
            raise AppError("TMDB 请求路径无效", 400)

        async def fetch(client):
            async with client.stream(
                "GET",
                _BASE_URL + endpoint,
                params={"api_key": self._api_key, "language": self._language, **params},
                timeout=15.0,
                follow_redirects=False,
                headers={
                    "Accept": "application/json",
                    "Accept-Language": _accept_language_header(self._language),
                },
            ) as response:
                if allow_not_found and response.status_code == 404:
                    return None
                if not 200 <= response.status_code < 300:
                    raise _upstream_error("TMDB 请求失败，请稍后重试")
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > METADATA_MAX_RESPONSE_BYTES:
                    raise _upstream_error("TMDB 响应超过大小限制")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > METADATA_MAX_RESPONSE_BYTES:
                        raise _upstream_error("TMDB 响应超过大小限制")
                    body.extend(chunk)
                payload = json.loads(body, parse_constant=_reject_json_constant)
                if not isinstance(payload, dict):
                    raise _upstream_error()
                return payload

        try:
            if self._client is not None:
                return await fetch(self._client)
            client_kwargs: dict[str, object] = {"trust_env": False, "follow_redirects": False, "timeout": 15.0}
            if self._proxy_url:
                client_kwargs["proxy"] = self._proxy_url
            async with httpx.AsyncClient(**client_kwargs) as client:
                return await fetch(client)
        except AppError:
            raise
        except httpx.TimeoutException:
            raise AppError("TMDB 请求超时，请稍后重试", 504, "ExternalServiceError") from None
        except Exception:
            # Exception includes parser/transport errors that may embed secret
            # URLs. asyncio cancellation is BaseException and remains intact.
            raise _upstream_error("TMDB 请求失败，请稍后重试") from None

    def _map(self, raw, media_type, *, details):
        external_id = _external_id(raw.get("id"))
        title = _meta_text(raw.get("title") if media_type == "movie" else raw.get("name"))
        if external_id is None or title is None:
            return None
        identity = {"source_key": "tmdb", "namespace": "tmdb", "external_id": external_id, "media_type": media_type}
        year, release_date = _release(raw.get("release_date") if media_type == "movie" else raw.get("first_air_date"))
        languages = []
        spoken = raw.get("spoken_languages")
        for entry in spoken if isinstance(spoken, list) else []:
            value = (
                _meta_text(entry.get("iso_639_1"), 64)
                or _meta_text(entry.get("english_name"), 64)
                or _meta_text(entry.get("name"), 64)
            ) if isinstance(entry, dict) else None
            if value and value not in languages:
                languages.append(value)
            if len(languages) == 32:
                break
        if not languages and (language := _meta_text(raw.get("original_language"), 64)):
            languages.append(language)
        genres = []
        entries = raw.get("genres")
        for entry in entries if isinstance(entries, list) else []:
            value = _meta_text(entry.get("name")) if isinstance(entry, dict) else None
            if value and value not in genres:
                genres.append(value)
            if len(genres) == 100:
                break
        external_ids = [{"namespace": "tmdb", "external_id": external_id}]
        upstream_ids = raw.get("external_ids")
        upstream_ids = upstream_ids if isinstance(upstream_ids, dict) else {}
        for field, namespace, pattern in (
            ("imdb_id", "imdb", r"tt[0-9]{1,30}"),
            ("tvdb_id", "tvdb", r"[1-9][0-9]{0,19}"),
            ("wikidata_id", "wikidata", r"Q[1-9][0-9]{0,19}"),
        ):
            value = upstream_ids.get(field)
            if field == "imdb_id" and value is None:
                value = raw.get(field)
            if type(value) is int:
                value = str(value)
            if isinstance(value, str) and re.fullmatch(pattern, value):
                external_ids.append({"namespace": namespace, "external_id": value})
        values = {
            **identity,
            "schema_version": 1,
            "title": title,
            "year": year,
            "original_title": _meta_text(raw.get("original_title") if media_type == "movie" else raw.get("original_name")),
            "release_date": release_date,
            "languages": languages if languages or isinstance(spoken, list) else None,
            "overview": _meta_text(raw.get("overview"), 20000, multiline=True),
            "genres": genres if isinstance(entries, list) else None,
            "cover_url": _image(raw.get("poster_path"), "w780"),
            "backdrop_url": _image(raw.get("backdrop_path"), "original"),
            "external_ids": external_ids,
        }
        rating=raw.get('vote_average')
        if type(rating) in (int,float) and 0<=rating<=10:values['rating']=float(rating)
        collection=raw.get('belongs_to_collection')
        if isinstance(collection,dict) and isinstance(collection.get('name'),str):values['collections']=[collection['name'][:512]]
        sources = {key: identity for key, value in values.items() if value is not None and key != "schema_version"}
        if details:
            extension = {"type": media_type, "version": 1}
            if media_type == "movie":
                extension["runtime_minutes"] = _meta_number(raw.get("runtime"), 100000)
            else:
                extension["status"] = _meta_text(raw.get("status"))
                extension["season_count"] = _meta_number(raw.get("number_of_seasons"))
                extension["episode_count"] = _meta_number(raw.get("number_of_episodes"))
            extension["credits"], extension["credits_truncated"] = self._credits(raw.get("credits"))
            values["extension"] = extension
            sources.update(
                {
                    "extension." + key: identity
                    for key, value in extension.items()
                    if value is not None
                    and key not in ("type", "version")
                    and (key != "credits_truncated" or extension["credits"] is not None)
                }
            )
        values["field_sources"] = sources
        try:
            return MetadataItem.model_validate(values)
        except (ValidationError, ValueError, TypeError):
            raise _upstream_error() from None

    @staticmethod
    def _credits(raw):
        if not isinstance(raw, dict) or not any(isinstance(raw.get(kind), list) for kind in ("cast", "crew")):
            return None, False
        credits = []
        for kind in ("cast", "crew"):
            entries = raw.get(kind)
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict) or not (name := _meta_text(entry.get("name"))):
                    continue
                job = entry.get("job")
                role = "cast" if kind == "cast" else _CREW_ROLES.get(job) if isinstance(job, str) else None
                if role is None:
                    continue
                if len(credits) == 100:
                    return credits, True
                credits.append(
                    {
                        "name": name,
                        "role": role,
                        "character": _meta_text(entry.get("character")) if kind == "cast" else None,
                        "profile_url": _image(entry.get("profile_path"), "w185"),
                    }
                )
        return credits, False
