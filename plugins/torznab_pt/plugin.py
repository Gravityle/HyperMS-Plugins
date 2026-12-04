"""HyperMS SDK v1 Torznab / Private Tracker resource_source plugin with deferred blob delivery."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import re
import threading
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import httpx

from hms.sdk.v1.delivery import DeliveryPayload, validate_delivery_payload
from hms.sdk.v1.errors import AppError
from hms.sdk.v1.resources import ResourceCandidate, ResourceSearchPage

_TORZNAB_NS = 'http://torznab.com/schemas/2015/database'
_SAFE_FILENAME_RE = re.compile(r'[\\/\x00-\x1f\x7f<>:"|?*]+')


def _format_size(raw: str | int | None) -> str:
    try:
        size = int(raw or 0)
    except (TypeError, ValueError):
        return ''
    if size <= 0:
        return ''
    units = ('B', 'KB', 'MB', 'GB', 'TB')
    idx = 0
    val = float(size)
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f'{val:.1f} {units[idx]}' if idx else f'{int(val)} B'


def _extract_filename(content_disp: str, title: str, ext: str = '.torrent') -> str:
    if content_disp:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', content_disp, re.IGNORECASE)
        if m:
            candidate = _SAFE_FILENAME_RE.sub('_', m.group(1).strip())[:200]
            if candidate:
                return candidate if candidate.lower().endswith(ext) else f'{candidate}{ext}'
    base = _SAFE_FILENAME_RE.sub('_', (title or 'download').strip())[:180].strip('.') or 'download'
    return base if base.lower().endswith(ext) else f'{base}{ext}'


class _TorznabItemStore:
    def __init__(self, max_items: int = 2048) -> None:
        self._max = max_items
        self._lock = threading.Lock()
        self._map: OrderedDict[str, dict] = OrderedDict()

    def put(self, key: str, value: dict) -> None:
        with self._lock:
            self._map[key] = value
            self._map.move_to_end(key)
            while len(self._map) > self._max:
                self._map.popitem(last=False)

    def get(self, key: str) -> dict | None:
        with self._lock:
            item = self._map.get(key)
            if item is not None:
                self._map.move_to_end(key)
            return dict(item) if item is not None else None


_ITEM_STORE = _TorznabItemStore()


class TorznabProvider:
    def __init__(self, plugin: 'TorznabPTPlugin', source_key: str) -> None:
        self._plugin = plugin
        self._source_key = source_key

    async def search(
        self,
        *,
        keyword: str,
        cloud_types: list[str] | None = None,
        limit: int = 50,
        page: int | None = None,
        cursor: str | None = None,
    ) -> ResourceSearchPage:
        api_url = str(self._plugin.config.get('api_url') or '').strip()
        if not api_url:
            raise AppError('请先配置 PT/Torznab 接口地址', 400, 'ConfigurationError')
        api_key = str(self._plugin.config.get('api_key') or '').strip()
        cookie = str(self._plugin.config.get('cookie') or '').strip()
        page_num = max(1, int(page or 1))
        capped_limit = min(max(1, int(limit or 50)), 100)
        offset = (page_num - 1) * capped_limit

        params = {'t': 'search', 'q': keyword, 'limit': str(capped_limit), 'offset': str(offset)}
        if api_key:
            params['apikey'] = api_key
        headers = {'Cookie': cookie} if cookie else {}

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            resp = await client.get(api_url, params=params, headers=headers)
            if resp.status_code in (401, 403):
                raise AppError('PT 站点鉴权失败，请检查 API Key 或 Cookie', 401, 'AuthenticationError')
            if resp.status_code != 200:
                raise AppError(f'PT 站点搜索请求失败（HTTP {resp.status_code}）', 502, 'ExternalServiceError')
            xml_text = resp.text

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            raise AppError('PT 站点返回的 XML 格式无效', 502, 'ExternalServiceError') from None

        channel = root.find('channel')
        raw_items = channel.findall('item') if channel is not None else root.findall('.//item')
        candidates: list[ResourceCandidate] = []
        for idx, elem in enumerate(raw_items[:capped_limit]):
            title = (elem.findtext('title') or '').strip()
            link_url = (elem.findtext('link') or '').strip()
            enclosure = elem.find('enclosure')
            enclosure_url = (enclosure.attrib.get('url', '') if enclosure is not None else '').strip()
            enclosure_len = enclosure.attrib.get('length', '') if enclosure is not None else ''
            pub_date = (elem.findtext('pubDate') or '').strip()
            size_val = (elem.findtext('size') or enclosure_len or '').strip()
            magnet_url = ''
            seeders = ''
            for attr in elem.findall(f'{{{_TORZNAB_NS}}}attr'):
                name = attr.attrib.get('name', '').lower()
                val = attr.attrib.get('value', '').strip()
                if name == 'magneturl' and val.startswith('magnet:'):
                    magnet_url = val
                elif name == 'size' and not size_val:
                    size_val = val
                elif name == 'seeders':
                    seeders = val

            fetch_url = enclosure_url or link_url or magnet_url
            if not title or not fetch_url:
                continue
            is_magnet = fetch_url.startswith('magnet:')
            res_type = 'magnet' if is_magnet else 'torrent'
            item_hash = hashlib.sha256(f'{self._source_key}:{fetch_url}:{idx}'.encode('utf-8')).hexdigest()[:32]
            self._plugin._store.put(item_hash, {
                'fetch_url': fetch_url,
                'resource_type': res_type,
                'title': title,
            })
            candidates.append(ResourceCandidate(
                source_key=self._source_key,
                title=title,
                resource_url='',
                cloud_type_hint=res_type,
                size_text=_format_size(size_val),
                published_at=pub_date[:32],
                source_item_id=item_hash,
                source_user=f'做种 {seeders}' if seeders else '',
                source_instance=str(self._plugin.config.get('site_name') or 'PT'),
                resource_kind='magnet' if is_magnet else 'deliverable',
                resource_key=f'torznab:{item_hash}',
                resource_type=res_type,
                requires_resolution=True,
            ))

        has_more = len(raw_items) >= capped_limit
        return ResourceSearchPage(
            items=candidates,
            pagination='page',
            total=len(candidates) if not has_more else None,
            total_kind='returned',
            has_more=has_more,
            page=page_num,
        )

    async def resolve_payload(self, source_item_id: str) -> DeliveryPayload:
        entry = self._plugin._store.get(str(source_item_id or '').strip())
        if entry is None:
            raise AppError('种子解析缓存已过期，请重新搜索后推送', 409, 'ConflictError')
        fetch_url = entry['fetch_url']
        title = entry.get('title') or ''
        res_type = entry.get('resource_type') or 'torrent'
        if fetch_url.startswith('magnet:'):
            return validate_delivery_payload(DeliveryPayload(
                kind='uri',
                resource_type='magnet',
                url=fetch_url,
                title=title,
            ))

        download_mode = str(self._plugin.config.get('download_mode') or 'blob').strip().lower()
        cookie = str(self._plugin.config.get('cookie') or '').strip()
        if download_mode == 'uri':
            return validate_delivery_payload(DeliveryPayload(
                kind='uri',
                resource_type=res_type,
                url=fetch_url,
                headers={'Cookie': cookie} if cookie else {},
                title=title,
            ))

        headers = {'Cookie': cookie} if cookie else {}
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            resp = await client.get(fetch_url, headers=headers)
            if resp.status_code in (401, 403):
                raise AppError('拉取种子文件鉴权失败，请检查站点凭据', 401, 'AuthenticationError')
            if resp.status_code != 200 or not resp.content:
                raise AppError(f'下载种子文件失败（HTTP {resp.status_code}）', 502, 'ExternalServiceError')
            filename = _extract_filename(resp.headers.get('content-disposition', ''), title)
            content_type = (resp.headers.get('content-type') or 'application/x-bittorrent').split(';', 1)[0].strip()
            return validate_delivery_payload(DeliveryPayload(
                kind='blob',
                resource_type=res_type,
                filename=filename,
                mime_type=content_type or 'application/x-bittorrent',
                content_bytes=resp.content,
                title=title,
            ))


class TorznabPTPlugin:
    id = 'torznab_pt'
    name = 'Torznab / PT 站点'
    kind = 'resource_source'
    version = '1.0.0'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'book')
    resource_types = ('torrent', 'magnet')
    capabilities = ('resource_search', 'host_http')
    config_fields = [
        {'key': 'site_name', 'label': '站点名称', 'type': 'text', 'sensitive': False, 'default': 'PT 站点'},
        {'key': 'api_url', 'label': 'Torznab / 搜索接口地址', 'type': 'text', 'sensitive': False, 'default': ''},
        {'key': 'api_key', 'label': 'API Key / Passkey', 'type': 'password', 'sensitive': True},
        {'key': 'cookie', 'label': '站点 Cookie（可选）', 'type': 'password', 'sensitive': True},
        {'key': 'download_mode', 'label': '载荷交付模式（blob 或 uri）', 'type': 'text', 'sensitive': False, 'default': 'blob'},
    ]
    encrypted_config_fields = ('api_key', 'cookie')

    def __init__(self, config=None):
        self.config = dict(config or {})
        self._store = _ITEM_STORE
        self._hms_context = None

    def set_context(self, context):
        self._hms_context = context

    @staticmethod
    def validate_config(config):
        cfg = dict(config or {})
        api_url = str(cfg.get('api_url') or '').strip()
        if api_url:
            parsed = urlsplit(api_url)
            if parsed.scheme not in ('http', 'https') or not parsed.netloc:
                raise AppError('Torznab 接口地址须为有效的 http/https URL', 400, 'ValidationError')
        mode = str(cfg.get('download_mode') or 'blob').strip().lower()
        if mode not in ('blob', 'uri'):
            raise AppError('载荷交付模式仅支持 blob 或 uri', 400, 'ValidationError')

    def resource_sources(self):
        site = str(self.config.get('site_name') or 'PT 站点').strip() or 'PT 站点'
        return [{
            'key': f'{self.id}.feed',
            'label': site,
            'plugin_id': self.id,
            'configured': bool(str(self.config.get('api_url') or '').strip()),
            'pagination': 'page',
            'supports_cloud_types': False,
            'supports_resolve': True,
            'default_limit': 50,
            'max_limit': 100,
        }]

    def resource_provider_for(self, source_key: str):
        if source_key != f'{self.id}.feed':
            raise AppError('未知的 PT 资源来源', 404, 'NotFoundError')
        return TorznabProvider(self, source_key)
