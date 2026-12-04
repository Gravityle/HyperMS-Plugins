"""Original offline fixture content for reviewed HMS interfaces; no external I/O."""
from dataclasses import dataclass
import re
import unicodedata

from hms.auth import AppError
from hms.metadata import MetadataItem
from hms.plugins.contracts import select_filter


@dataclass(frozen=True)
class Entry:
    external_id: str
    title: str
    media_type: str
    year: int
    category: str
    overview: str


# Original invented titles and summaries. No media files, site data or URLs.
ENTRIES = (
    Entry('demo-movie-001', '云帆镇的第七封信', 'movie', 2026, 'family', '虚构故事：邮递员和孩子们为小镇修复一座旧信箱。'),
    Entry('demo-movie-002', '星港慢车与纸风筝', 'movie', 2025, 'scifi', '虚构故事：太空站的慢车司机准备一场纸风筝展览。'),
    Entry('demo-movie-003', '会唱歌的山谷地图', 'movie', 2026, 'adventure', '虚构故事：两位旅行者循着鸟鸣绘制山谷地图。'),
    Entry('demo-movie-004', '星期八的面包工坊', 'movie', 2024, 'family', '虚构故事：邻居们用想象中的一天举办面包交流会。'),
    Entry('demo-movie-005', '月背温室观察日记', 'movie', 2025, 'scifi', '虚构故事：园艺学徒在月背温室记录第一朵花。'),
    Entry('demo-movie-006', '风灯岛的蓝色罗盘', 'movie', 2026, 'adventure', '虚构故事：修灯人沿着海岸寻找罗盘的制作者。'),
    Entry('demo-tv-001', '枫叶巷邮局值班簿', 'tv', 2026, 'family', '虚构剧集：街坊用一份值班簿记录互相帮助的小事。'),
    Entry('demo-tv-002', '晨星站天气播报员', 'tv', 2025, 'scifi', '虚构剧集：远方空间站每天播报从未出现过的天气。'),
    Entry('demo-tv-003', '环岛寻声小分队', 'tv', 2026, 'adventure', '虚构剧集：伙伴们收集各地自然声音制作旅行手册。'),
    Entry('demo-tv-004', '橙色屋顶周末课堂', 'tv', 2024, 'family', '虚构剧集：小镇居民轮流分享一项生活技能。'),
    Entry('demo-tv-005', '云端机器人花房', 'tv', 2025, 'scifi', '虚构剧集：机器人学习辨认花房里四季的变化。'),
    Entry('demo-tv-006', '山间书屋巡游计划', 'tv', 2026, 'adventure', '虚构剧集：流动书屋把书带到六个想象中的村落。'),
)
CATEGORIES = (('all', '全部'), ('family', '温馨日常'), ('scifi', '科幻想象'), ('adventure', '旅途探索'))
SOURCES = {'offline-demo-movie': ('movie', '离线演示 · 电影'), 'offline-demo-tv': ('tv', '离线演示 · 剧集')}
PAGE_SIZE = 3


def invalid():
    # Never echo arbitrary input into errors.
    raise AppError('离线演示参数无效，请检查来源、类型或筛选范围。', 400, 'ValidationError')


def valid_year(value):
    return value is None or type(value) is int and 1 <= value <= 9999


class OfflineHomeDemoPlugin:
    id, name, kind = 'offline-home-demo', '纯虚拟影视首页演示', 'poster_source'
    version, type_contract_version = '1.0.0', 1
    content_types, resource_types = ('video',), ()
    capabilities = ('recommendation', 'image_request', 'metadata_search')
    default_source = 'offline-demo-movie'
    config_fields = ()

    def __init__(self, config: dict | None = None):
        self.validate_config({} if config is None else config)

    @staticmethod
    def validate_config(config):
        if type(config) is not dict or config:
            raise AppError('离线演示不接受配置或凭据。', 400, 'ConfigurationError')

    def sources(self):
        return [{'key': key, 'label': label, 'plugin_id': self.id, 'media_type': media_type,
                 'content_types': ['video'], 'filters': [
                     select_filter('category', '分类', CATEGORIES, 'all'),
                     {'key': 'year', 'label': '年份', 'type': 'number', 'min': 1, 'max': 9999, 'step': 1}],
                 'filter_note': '全量虚拟数据先筛选再分页，每页3项；无图片或媒体文件。'}
                for key, (media_type, label) in SOURCES.items()]

    def provider_for(self, source_key):
        if type(source_key) is not str or source_key not in SOURCES:
            raise AppError('离线推荐来源不存在。', 404, 'NotFoundError')
        return _BoundRecommendations(source_key)

    def resource_request(self, url):
        # Required interface, deliberately deny every image request. Blank cards
        # use the existing frontend placeholder without a remote image policy.
        raise AppError('离线演示不提供图片请求。', 403, 'PermissionDeniedError')

    def metadata_sources(self):
        return [{'schema_version': 1, 'key': self.id, 'plugin_id': self.id, 'label': self.name,
                 'namespace': 'offline-demo', 'supported_media_types': ['movie', 'tv'],
                 'capabilities': ['search', 'details'],
                 'configured': True, 'default_limit': 20, 'max_limit': 20}]

    def metadata_provider_for(self, source_key):
        if source_key != self.id:
            raise AppError('离线元数据来源不存在。', 404, 'NotFoundError')
        return _Metadata()


class _BoundRecommendations:
    def __init__(self, source_key):
        self.source_key = source_key

    def recommendations(self, *, source_key, page, filters):
        media_type, label = SOURCES[self.source_key]
        if (type(source_key) is not str or source_key not in ('', self.source_key)
                or type(page) is not int or not 1 <= page <= 10000 or type(filters) is not dict):
            invalid()
        allowed = {'media_type', 'category', 'year', 'type_name', 'genre', 'region', 'min_rating', 'sort_by'}
        if set(filters) - allowed:
            invalid()
        for key in ('type_name', 'genre', 'region', 'sort_by', 'min_rating'):
            value = filters.get(key)
            if value is not None and value != '':
                invalid()
        category, year = filters.get('category', ''), filters.get('year')
        if (type(category) is not str or category not in {'', *(key for key, _ in CATEGORIES)}
                or filters.get('media_type', '') not in ('', media_type) or not valid_year(year)):
            invalid()
        rows = [entry for entry in ENTRIES if entry.media_type == media_type
                and (category in ('', 'all') or entry.category == category)
                and (year is None or entry.year == year)]
        start = (page - 1) * PAGE_SIZE
        items = [{'source_key': self.source_key, 'external_id': entry.external_id, 'title': entry.title,
                  'media_type': entry.media_type, 'content_type': 'video', 'year': entry.year,
                  'overview': entry.overview, 'genres': [dict(CATEGORIES)[entry.category]],
                  'poster_url': '', 'backdrop_url': ''} for entry in rows[start:start + PAGE_SIZE]]
        return {'source_key': self.source_key, 'source_name': label, 'page': page, 'total': len(rows),
                'has_more': start + PAGE_SIZE < len(rows), 'items': items}


class _Metadata:
    @staticmethod
    def validate_type(media_type):
        if type(media_type) is not str or media_type not in ('movie', 'tv'):
            invalid()

    @staticmethod
    def item(entry):
        identity = {'source_key': OfflineHomeDemoPlugin.id, 'namespace': 'offline-demo',
                    'media_type': entry.media_type, 'external_id': entry.external_id}
        return MetadataItem.model_validate({**identity, 'title': entry.title, 'year': entry.year,
            'overview': entry.overview, 'genres': [dict(CATEGORIES)[entry.category]],
            'cover_url': '', 'backdrop_url': '',
            'external_ids': [{'namespace': identity['namespace'], 'external_id': entry.external_id}],
            'field_sources': {key: identity for key in ('title', 'year', 'overview', 'genres', 'cover_url', 'backdrop_url')}})

    async def search(self, *, title, media_type, year=None, limit=20):
        self.validate_type(media_type)
        if (type(title) is not str or not title.strip() or len(title) > 200
                or any(unicodedata.category(c) == 'Cc' for c in title)
                or not valid_year(year) or type(limit) is not int or not 1 <= limit <= 20):
            invalid()
        return [self.item(entry) for entry in ENTRIES if entry.media_type == media_type
                and title.strip().casefold() in entry.title.casefold()
                and (year is None or entry.year == year)][:limit]

    async def get_details(self, *, external_id, media_type):
        self.validate_type(media_type)
        if type(external_id) is not str or not re.fullmatch(r'demo-(?:movie|tv)-[0-9]{3}', external_id):
            invalid()
        return next((self.item(entry) for entry in ENTRIES
                     if entry.external_id == external_id and entry.media_type == media_type), None)
