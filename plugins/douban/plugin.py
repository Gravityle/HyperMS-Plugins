"""Self-contained Douban poster source plugin, including discovery and public image policy."""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from hms.sdk.v1.discovery import select_filter as _select
from hms.sdk.v1.errors import AppError

SOURCE_NAMES = {"douban-tv": "豆瓣热门剧集", "douban-movie": "豆瓣热门电影"}
BASE_URL = "https://m.douban.com/rexxar/api/v2/subject/recent_hot/"
SEARCH_URL = "https://m.douban.com/rexxar/api/v2/search/movie"
PAGE_SIZE = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://movie.douban.com/explore",
}
MOVIE_CATEGORIES = {"热门", "最新", "豆瓣高分", "冷门佳片"}
MOVIE_REGIONS = {"全部", "华语", "欧美", "韩国", "日本"}
TV_CATEGORIES = {"tv", "show"}
TV_TYPES = {
    "tv",
    "tv_domestic",
    "tv_american",
    "tv_japanese",
    "tv_korean",
    "tv_animation",
    "tv_documentary",
    "show",
    "show_domestic",
    "show_foreign",
}


class DiscoveryResponseError(ValueError):
    """Upstream contract failure; HTTP boundary must return its own safe message."""


def _number(value: Any, *, integer: bool = False) -> int | float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = int(value) if integer else float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _image_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return ""
        parsed.port  # Validate malformed ports without fetching the URL.
    except ValueError:
        return ""
    return value


class DoubanDiscoveryProvider:
    metadata = {
        "supported_source_keys": tuple(SOURCE_NAMES),
        "supported_filters": ("media_type", "category", "type_name", "genre", "region", "year", "min_rating"),
        "unsupported_filters": ("sort_by",),
        "sorting_supported": False,
    }

    def __init__(self, source_key: str, client: httpx.Client | None = None):
        if source_key not in SOURCE_NAMES:
            raise ValueError("Unsupported discovery source")
        self.source_key = source_key
        self._client = client

    def recommendations(self, *, source_key: str, page: int, filters: dict) -> dict:
        key = source_key or self.source_key
        if key not in SOURCE_NAMES:
            raise ValueError("Unsupported discovery source")
        page = max(1, int(page or 1))
        filters = dict(filters or {})
        query = str(filters.get("media_type") or "").strip().lower()
        if query not in {"tv", "movie"}:
            query = "tv" if key == "douban-tv" else "movie"
        category = str(filters.get("category") or "").strip()
        type_name = str(filters.get("type_name") or "").strip()
        region = str(filters.get("region") or "").strip()
        if query == "tv":
            category = category if category in TV_CATEGORIES else "tv"
            type_name = type_name if type_name in TV_TYPES else category
        else:
            category = category if category in MOVIE_CATEGORIES else "热门"
            type_name = type_name if type_name in MOVIE_REGIONS else region if region in MOVIE_REGIONS else "全部"
        params = {"start": (page - 1) * PAGE_SIZE, "limit": PAGE_SIZE, "category": category, "type": type_name}
        if self._client is None:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=15.0) as client:
                payload = self._page(client, query, params, page)
        else:
            payload = self._page(self._client, query, params, page)
        upstream_items = payload["items"]
        # Local filtering never changes upstream pagination, including an empty result page.
        total = _number(payload.get("total"), integer=True)
        if total is not None and total < 0:
            raise DiscoveryResponseError("Invalid discovery total")
        if total is None:
            total = len(upstream_items) if page == 1 else max(page * PAGE_SIZE, len(upstream_items))
        has_more = next((payload[k] for k in ("has_more", "hasMore") if isinstance(payload.get(k), bool)), None)
        if has_more is None:
            has_more = page * PAGE_SIZE < total if total > 0 else len(upstream_items) >= PAGE_SIZE
        items = []
        for raw in upstream_items:
            if not isinstance(raw, dict):
                continue
            external_id, title = self._validate_card(raw)
            card = self._card(raw, key, query, external_id, title)
            if self._matches(card, raw, filters):
                items.append(card)
        return {
            "source_key": key,
            "source_name": SOURCE_NAMES[key],
            "page": page,
            "total": total,
            "has_more": has_more,
            "items": items,
        }

    def search(self, *, source_key: str, keyword: str, page: int = 1, filters: dict | None = None) -> dict:
        key = source_key or self.source_key
        if key not in SOURCE_NAMES:
            raise ValueError("Unsupported discovery source")
        cleaned = str(keyword or "").strip()
        if not cleaned:
            raise AppError("搜索关键词不能为空", 400)
        if len(cleaned) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
            raise AppError("搜索关键词格式无效", 400)
        page = max(1, int(page or 1))
        filters = dict(filters or {})
        media_filter = str(filters.get("media_type") or "").strip().lower()
        if media_filter not in {"", "all", "movie", "tv"}:
            media_filter = ""
        start = (page - 1) * PAGE_SIZE
        params = {"q": cleaned, "start": start, "count": PAGE_SIZE}
        if self._client is None:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=15.0) as client:
                payload = self._request_search(client, params)
        else:
            payload = self._request_search(self._client, params)
        rows = payload.get("items") or []
        total = _number(payload.get("total"), integer=True)
        if total is None or total < 0:
            total = len(rows) if page == 1 else max(start + len(rows), 0)
        has_more = (start + len(rows)) < total if rows else False
        items = []
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            target = entry.get("target") if entry.get("layout") == "subject" and isinstance(entry.get("target"), dict) else None
            if target is None:
                continue
            external_id = target.get("id")
            title = target.get("title")
            if (
                isinstance(external_id, bool)
                or not isinstance(external_id, (str, int))
                or not str(external_id).strip()
                or not isinstance(title, str)
                or not title.strip()
            ):
                continue
            uri = str(target.get("uri") or "").strip().lower()
            item_type = "tv" if "/tv/" in uri else "movie"
            if media_filter in {"movie", "tv"} and item_type != media_filter:
                continue
            raw_cover = str(target.get("cover_url") or "").strip()
            poster_match = re.search(r"/public/(p[0-9]+\.(?:jpg|jpeg|png|webp))", raw_cover)
            if poster_match:
                poster_url = f"https://img3.doubanio.com/view/photo/m_ratio_poster/public/{poster_match.group(1)}"
            else:
                poster_url = _image_url(raw_cover.split("?", 1)[0])
            subtitle = str(target.get("card_subtitle") or "").strip()
            parts = [part.strip() for part in subtitle.split("/") if part.strip()]
            genres: list[str] = []
            for value in parts[1:2]:
                if re.search(r"\d", value):
                    continue
                for genre in value.split():
                    if genre not in genres:
                        genres.append(genre)
            year_raw = str(target.get("year") or "").strip()
            year = int(year_raw) if re.fullmatch(r"(19|20)\d{2}", year_raw) else None
            rating_val = target.get("rating")
            if isinstance(rating_val, dict):
                rating_val = rating_val.get("value")
            rating = _number(rating_val)
            if rating is not None and rating <= 0:
                rating = None
            items.append({
                "source_key": key,
                "external_id": str(external_id).strip(),
                "tmdb_id": "",
                "title": title.strip(),
                "media_type": item_type,
                "poster_url": poster_url,
                "original_title": "",
                "year": year,
                "rating": rating,
                "overview": subtitle,
                "genres": genres[:5],
            })
        return {
            "source_key": key,
            "source_name": SOURCE_NAMES[key],
            "page": page,
            "total": total,
            "has_more": has_more,
            "items": items,
        }

    @staticmethod
    def _request_search(client: httpx.Client, params: dict) -> dict:
        headers = {**HEADERS, "Referer": "https://m.douban.com/search/"}
        with client.stream(
            "GET",
            SEARCH_URL,
            params=params,
            headers=headers,
            timeout=15.0,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                raise DiscoveryResponseError("Discovery response exceeds size limit")
            content = bytearray()
            for chunk in response.iter_bytes():
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise DiscoveryResponseError("Discovery response exceeds size limit")
                content.extend(chunk)
            try:
                payload = json.loads(content)
            except (ValueError, UnicodeError, RecursionError):
                raise DiscoveryResponseError("Invalid discovery JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise DiscoveryResponseError("Invalid discovery search items")
        return payload

    def _page(self, client: httpx.Client, query: str, params: dict, page: int) -> dict:
        payload = self._request(client, query, params)
        if page == 1 and not payload["items"]:
            time.sleep(0.35)
            payload = self._request(client, query, params)
        return payload

    @staticmethod
    def _request(client: httpx.Client, query: str, params: dict) -> dict:
        with client.stream(
            "GET",
            BASE_URL + query,
            params=params,
            headers=HEADERS,
            timeout=15.0,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                raise DiscoveryResponseError("Discovery response exceeds size limit")
            content = bytearray()
            for chunk in response.iter_bytes():
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise DiscoveryResponseError("Discovery response exceeds size limit")
                content.extend(chunk)
            try:
                payload = json.loads(content)
            except (ValueError, UnicodeError, RecursionError):
                raise DiscoveryResponseError("Invalid discovery JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise DiscoveryResponseError("Invalid discovery items")
        if len(payload["items"]) > PAGE_SIZE:
            raise DiscoveryResponseError("Discovery item limit exceeded")
        return payload

    @staticmethod
    def _validate_card(raw: dict) -> tuple[str, str]:
        external_id = ""
        for field in ("id", "uri"):
            value = raw.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise DiscoveryResponseError("Invalid discovery identity")
            external_id = str(value).strip()
            break
        title = raw.get("title")
        if not external_id or not isinstance(title, str) or not title.strip():
            raise DiscoveryResponseError("Missing discovery identity or title")
        # Validate even optional fields masked by another fallback. Never stringify
        # nested upstream objects into user-facing text or exception messages.
        for field in ("original_title", "description", "comment", "card_subtitle"):
            if isinstance(raw.get(field), (dict, list)):
                raise DiscoveryResponseError("Invalid discovery text field")
        genres = raw.get("genres")
        if isinstance(genres, dict) or (isinstance(genres, list) and any(isinstance(value, (dict, list)) for value in genres)):
            raise DiscoveryResponseError("Invalid discovery genres")
        return external_id, title.strip()

    @staticmethod
    def _card(raw: dict, key: str, query: str, external_id: str, title: str) -> dict:
        subtitle = str(raw.get("card_subtitle") or "").strip()
        picture = raw.get("pic") if isinstance(raw.get("pic"), dict) else {}
        genres = raw.get("genres")
        if isinstance(genres, list):
            genres = [str(value).strip() for value in genres if str(value).strip()]
        else:
            parts = [part.strip() for part in subtitle.split("/") if part.strip()]
            genres = []
            for value in parts[2:] if len(parts) >= 3 else []:
                if re.search(r"\d", value) or (len(value) > 20 and " " in value):
                    continue
                for genre in value.split():
                    if genre not in genres:
                        genres.append(genre)
            genres = genres[:5]
        overview = str(raw.get("description") or raw.get("comment") or "").strip()
        if overview == subtitle or (overview.count("/") >= 2 and len(overview) <= 120):
            overview = ""
        year = re.search(r"(19|20)\d{2}", subtitle)
        rating = raw.get("rating")
        if isinstance(rating, dict):
            rating = rating.get("value")
        media_type = str(raw.get("type") or query).strip().lower()
        return {
            "source_key": key,
            "external_id": external_id,
            "tmdb_id": "",
            "title": title,
            "media_type": "tv" if media_type == "tv" else "movie",
            "poster_url": _image_url(picture.get("large") or picture.get("normal") or ""),
            "original_title": str(raw.get("original_title") or "").strip(),
            "year": int(year.group()) if year else None,
            "rating": _number(rating),
            "overview": overview,
            "genres": genres,
        }

    @staticmethod
    def _matches(card: dict, raw: dict, filters: dict) -> bool:
        genre = str(filters.get("genre") or "").strip()
        region = str(filters.get("region") or "").strip()
        year = _number(filters.get("year"), integer=True)
        min_rating = _number(filters.get("min_rating"))
        if year is not None and card["year"] != year:
            return False
        if min_rating is not None and (card["rating"] is None or card["rating"] < min_rating):
            return False
        if genre and not any(genre == value or genre in value for value in card["genres"]):
            return False
        # All other region values retain legacy literal subtitle matching.
        return region in {"", "全部"} or region in str(raw.get("card_subtitle") or "").strip()


class BoundDoubanDiscoveryProvider(DoubanDiscoveryProvider):
    def recommendations(self, *, source_key: str, page: int, filters: dict) -> dict:
        if source_key and source_key != self.source_key:
            raise AppError("推荐源与适配器不匹配", 400)
        result = super().recommendations(source_key=source_key, page=page, filters=filters)
        # This source treats its film/TV catalog as video. Site genre
        # tags are not a core-level conversion to anime or music.
        for item in result.get("items", []):
            item["content_type"] = "video"
        return result

    def search(self, *, source_key: str, keyword: str, page: int = 1, filters: dict | None = None) -> dict:
        if source_key and source_key != self.source_key:
            raise AppError("推荐源与适配器不匹配", 400)
        result = super().search(source_key=source_key, keyword=keyword, page=page, filters=filters)
        for item in result.get("items", []):
            item["content_type"] = "video"
        return result


class DoubanPlugin:
    id = "douban"
    name = "豆瓣"
    kind = "poster_source"
    version = "1.0.2"
    type_contract_version = 1
    sdk_version = 1
    content_types = ("video",)
    resource_types = ()
    capabilities = ("recommendation", "image_request")
    default_source = "douban-tv"
    config_fields = ()

    def __init__(self, config: dict | None = None, *, client: httpx.Client | None = None):
        self._client = client

    def sources(self) -> list[dict]:
        tv_types = [
            ("tv", "综合剧集"),
            ("tv_domestic", "国产剧"),
            ("tv_american", "欧美剧"),
            ("tv_japanese", "日剧"),
            ("tv_korean", "韩剧"),
            ("tv_animation", "动画"),
            ("tv_documentary", "纪录片"),
        ]
        show_types = [("show", "综合综艺"), ("show_domestic", "国内综艺"), ("show_foreign", "国外综艺")]
        types = _select("type_name", "范围", tv_types, "tv")
        types["options_by"] = {
            "field": "category",
            "values": {
                "tv": _select("", "", tv_types)["options"],
                "show": _select("", "", show_types)["options"],
            },
        }
        common = [
            {"key": "genre", "label": "类型关键词", "type": "text", "default": ""},
            {"key": "year", "label": "年份", "type": "number", "min": 1888, "max": 2100, "step": 1},
            {"key": "min_rating", "label": "最低评分", "type": "number", "min": 0, "max": 10, "step": 0.1},
            {"key": "region", "label": "地区关键词", "type": "text", "default": ""},
        ]
        note = "分类与范围由豆瓣加载；类型关键词、年份、最低评分及地区关键词仅筛选当前页，可能出现空页。不支持排序。"
        return [
            {
                "key": "douban-tv",
                "label": "豆瓣热门剧集",
                "plugin_id": self.id,
                "media_type": "tv",
                "filters": [
                    _select("category", "分类", [("tv", "剧集"), ("show", "综艺")], "tv"),
                    types,
                    *common,
                ],
                "filter_note": note,
            },
            {
                "key": "douban-movie",
                "label": "豆瓣热门电影",
                "plugin_id": self.id,
                "media_type": "movie",
                "filters": [
                    _select("category", "分类", [(x, x) for x in ("热门", "最新", "豆瓣高分", "冷门佳片")], "热门"),
                    _select("type_name", "范围", [(x, x) for x in ("全部", "华语", "欧美", "韩国", "日本")], "全部"),
                    *common,
                ],
                "filter_note": note,
            },
        ]

    def provider_for(self, source_key: str) -> DoubanDiscoveryProvider:
        if source_key not in {source["key"] for source in self.sources()}:
            raise AppError("推荐源不存在", 404, "NotFoundError")
        return BoundDoubanDiscoveryProvider(source_key, client=self._client)

    def resource_request(self, url: str) -> dict:
        # Exact public poster shape: no credentials, ports, query, fragment,
        # escaping, redirects, or alternative hostnames can enter this policy.
        if not isinstance(url, str) or not re.fullmatch(
            r"https://img[0-9]+\.doubanio\.com/view/photo/[a-zA-Z0-9_]+/public/p[0-9]+\.(?:jpg|jpeg|png|webp)",
            url,
        ):
            raise AppError("资源地址不符合插件策略", 403, "PermissionDeniedError")
        return {
            "url": url,
            "headers": {"Referer": "https://movie.douban.com/", "User-Agent": HEADERS["User-Agent"]},
            "allowed_hosts": (urlsplit(url).hostname,),
            "allow_web_fallback": True,
            "mode": "requires_headers",
        }
