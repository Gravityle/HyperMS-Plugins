"""HyperMS SDK v1 downloader_adapter plugin for qBittorrent WebUI v2."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import httpx

from hms.sdk.v1.delivery import DeliveryPayload, TaskQueueItem, TaskQueuePage, validate_delivery_payload
from hms.sdk.v1.drives import DriveNode, RecognitionMatch, recognize_magnet as sdk_recognize_magnet
from hms.sdk.v1.errors import AppError

_VIDEO_EXTS = frozenset({'.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.webm', '.iso'})
_QBPATH_PREFIX = 'qbpath:'
_DELETE_BATCH_SIZE = 100
_BTIH_HEX_RE = re.compile(r'urn:btih:([0-9a-fA-F]{40})', re.IGNORECASE)
_BTIH_B32_RE = re.compile(r'urn:btih:([A-Za-z2-7]{32})', re.IGNORECASE)
_SAFE_ADD_REASON_RE = re.compile(r'^[A-Za-z0-9._ -]{1,32}$')
_INFO_POLL_DELAYS = (0.0, 0.4, 1.0)


def _extract_magnet_btih(url: str) -> str | None:
    """Validate magnet btih is non-zero and return lowercase 40-char hex hash when available."""
    parsed = urlsplit(str(url or '').strip())
    hex_hash: str | None = None
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() != 'xt':
            continue
        cleaned = value.strip()
        hex_match = _BTIH_HEX_RE.fullmatch(cleaned)
        if hex_match:
            candidate = hex_match.group(1).lower()
            if candidate == '0' * 40:
                raise AppError('磁力链接 infohash 无效（全零哈希）', 400, 'ValidationError')
            if hex_hash is not None and candidate != hex_hash:
                raise AppError('磁力链接包含多个不同的 infohash', 400, 'ValidationError')
            hex_hash = candidate
            continue
        b32_match = _BTIH_B32_RE.fullmatch(cleaned)
        if b32_match:
            try:
                decoded = base64.b32decode(b32_match.group(1).upper())
            except Exception:
                continue
            if decoded == b'\x00' * 20:
                raise AppError('磁力链接 infohash 无效（全零哈希）', 400, 'ValidationError')
            candidate = decoded.hex().lower()
            if hex_hash is not None and candidate != hex_hash:
                raise AppError('磁力链接包含多个不同的 infohash', 400, 'ValidationError')
            hex_hash = candidate
    return hex_hash


def _safe_add_failure_reason(status_code: int, body_text: str) -> str:
    if status_code != 200:
        return f'HTTP {status_code}'
    cleaned = body_text.strip()
    if not cleaned:
        return '空响应'
    if 'Fails' in cleaned:
        return '下载器返回 Fails.'
    if _SAFE_ADD_REASON_RE.fullmatch(cleaned):
        return cleaned
    return '非 Ok. 响应'


def _encode_qb_node_id(rel_path: str) -> str:
    if not rel_path:
        return '0'
    return f'{_QBPATH_PREFIX}{quote(rel_path, safe="/")}'


def _validate_base_url(raw: str) -> str:
    cleaned = str(raw or '').strip().rstrip('/')
    if not cleaned:
        raise AppError('请先配置 qBittorrent WebUI 地址', 409, 'ConfigurationError')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise AppError('qBittorrent WebUI 地址包含非法控制字符', 400, 'ValidationError')
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise AppError('qBittorrent WebUI 地址须为有效的 http/https URL', 400, 'ValidationError')
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise AppError('qBittorrent WebUI 地址不得包含用户名、密码、查询参数或片段', 400, 'ValidationError')
    return cleaned


def _map_qb_state(raw_state: str, progress_ratio: float) -> str:
    state = (raw_state or '').strip().lower()
    if state in {'error', 'missingfiles'}:
        return 'failed'
    if state in {'pauseddl', 'pausedup', 'stoppeddl', 'stoppedup'}:
        return 'completed' if state in {'pausedup', 'stoppedup'} and progress_ratio >= 1.0 else 'paused'
    if state in {'queueddl', 'queuedup', 'checkingdl', 'checkingup', 'checkingresumedata', 'allocating', 'metadl', 'forcedmetadl'}:
        return 'pending'
    if state in {'downloading', 'forceddl', 'stalleddl'}:
        return 'downloading'
    if state in {'uploading', 'stalledup', 'forcedup'} or progress_ratio >= 1.0:
        return 'completed'
    return 'unknown'


class _QBittorrentClientBase:
    def __init__(self, config: dict, *, client: httpx.AsyncClient | None = None) -> None:
        self._config = dict(config or {})
        self._base_url = _validate_base_url(self._config.get('base_url', ''))
        self._username = str(self._config.get('username') or '').strip()
        self._password = str(self._config.get('password') or '')
        self._default_category = str(self._config.get('default_category') or '').strip()
        self._default_tags = str(self._config.get('default_tags') or '').strip()
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._owns_client = client is None

    async def __aenter__(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=False)
            self._owns_client = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _login(self) -> httpx.AsyncClient:
        if self._client is None:
            await self.__aenter__()
        assert self._client is not None
        if not self._username and not self._password:
            return self._client
        resp = await self._client.post(
            f'{self._base_url}/api/v2/auth/login',
            data={'username': self._username, 'password': self._password},
            headers={'Referer': self._base_url},
        )
        if resp.status_code != 200 or 'Ok' not in resp.text:
            raise AppError('qBittorrent 登录失败，请检查用户名与密码', 401, 'AuthenticationError')
        return self._client


class QBittorrentConnectionAdapter(_QBittorrentClientBase):
    async def test(self) -> dict:
        client = await self._login()
        resp = await client.get(f'{self._base_url}/api/v2/app/version')
        if resp.status_code != 200:
            raise AppError(f'qBittorrent 连接测试失败（HTTP {resp.status_code}）', 502, 'ExternalServiceError')
        version = resp.text.strip()
        return {'ok': True, 'version': version, 'message': f'连接成功（qBittorrent {version}）'}


class QBittorrentActionAdapter(_QBittorrentClientBase):
    async def execute(self, *, action: str, payload: DeliveryPayload | None = None, resource: dict | None = None, target: dict | None = None, checkpoint=None):
        if action not in ('download', 'offline'):
            raise AppError('qBittorrent 仅支持下载动作', 400, 'ValidationError')
        if payload is None:
            url = str((resource or {}).get('normalized_url') or '').strip()
            res_type = str((resource or {}).get('platform') or 'magnet')
            payload = validate_delivery_payload(DeliveryPayload(kind='uri', resource_type=res_type, url=url))
        else:
            payload = validate_delivery_payload(payload)
        btih_hex: str | None = None
        if payload.kind == 'uri' and (payload.resource_type == 'magnet' or payload.url.lower().startswith('magnet:')):
            btih_hex = _extract_magnet_btih(payload.url)
        if checkpoint:
            checkpoint()
        client = await self._login()
        if checkpoint:
            checkpoint()

        target_info = dict(target or {})
        save_path = str(target_info.get('save_path') or target_info.get('directory_path') or '').strip()
        category = str(target_info.get('category') or self._default_category).strip()
        tags = str(target_info.get('tags') or self._default_tags).strip()

        form_data: dict[str, str] = {}
        if save_path:
            form_data['savepath'] = save_path
            form_data['autoTMM'] = 'false'
        if category:
            form_data['category'] = category
        if tags:
            form_data['tags'] = tags

        if payload.kind == 'blob':
            files = {'torrents': (payload.filename, payload.content_bytes, payload.mime_type or 'application/x-bittorrent')}
            resp = await client.post(f'{self._base_url}/api/v2/torrents/add', data=form_data, files=files)
        else:
            form_data['urls'] = payload.url
            resp = await client.post(f'{self._base_url}/api/v2/torrents/add', data=form_data)

        if resp.status_code != 200 or resp.text.strip() != 'Ok.':
            reason = _safe_add_failure_reason(resp.status_code, resp.text)
            raise AppError(f'qBittorrent 拒绝接收该种子/磁力任务（{reason}）', 502, 'ExternalServiceError')

        verified = False
        verification_note = ''
        if btih_hex is not None:
            verified, verification_note = await self._verify_magnet_enqueued(client, btih_hex)
        if checkpoint:
            checkpoint()
        result = {
            'submitted_count': 1,
            'directory_path': save_path,
            'items': [{'resource_type': payload.resource_type, 'filename': payload.filename, 'url': payload.url}],
        }
        if btih_hex is not None:
            result['verified'] = verified
            if verification_note:
                result['verification_note'] = verification_note
        return result

    async def _verify_magnet_enqueued(self, client: httpx.AsyncClient, btih_hex: str) -> tuple[bool, str]:
        for delay in _INFO_POLL_DELAYS:
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                info_resp = await client.get(
                    f'{self._base_url}/api/v2/torrents/info',
                    params={'hashes': btih_hex},
                    timeout=2.0,
                )
            except httpx.RequestError:
                return False, '未能向下载器二次核实入列状态，已按 Ok. 响应放行'
            if info_resp.status_code in (403, 404, 405, 501):
                return False, f'下载器未提供任务核实接口（HTTP {info_resp.status_code}），已按 Ok. 响应放行'
            if info_resp.status_code != 200:
                return False, f'任务入列核实接口异常（HTTP {info_resp.status_code}），已按 Ok. 响应放行'
            try:
                rows = info_resp.json()
            except ValueError:
                return False, '任务入列核实响应格式异常，已按 Ok. 响应放行'
            if not isinstance(rows, list):
                return False, '任务入列核实响应格式异常，已按 Ok. 响应放行'
            if any(
                isinstance(row, dict) and str(row.get('hash') or '').strip().lower() == btih_hex
                for row in rows
            ):
                return True, ''
        err = AppError(
            '下载器可能未接收该磁力任务（已返回 Ok. 但核实未命中，请先检查任务列表勿重复提交）',
            502,
            'ExternalServiceError',
        )
        err.outcome_unknown = True
        raise err


class QBittorrentTaskQueueAdapter(_QBittorrentClientBase):
    async def _fetch_all_rows(self) -> list[dict]:
        client = await self._login()
        resp = await client.get(f'{self._base_url}/api/v2/torrents/info', params={'sort': 'added_on', 'reverse': 'true'})
        if resp.status_code != 200:
            raise AppError('读取 qBittorrent 任务列表失败', 502, 'ExternalServiceError')
        rows = resp.json()
        if not isinstance(rows, list):
            raise AppError('qBittorrent 返回的任务列表格式无效', 502, 'ExternalServiceError')
        return rows

    async def list_tasks(self, *, page: int = 1, page_size: int = 50) -> TaskQueuePage:
        rows = await self._fetch_all_rows()
        total = len(rows)
        page_count = max(1, (total + page_size - 1) // page_size)
        safe_page = min(max(1, int(page)), page_count)
        start = (safe_page - 1) * page_size
        sliced = rows[start:start + page_size]
        items: list[TaskQueueItem] = []
        for row in sliced:
            ratio = float(row.get('progress') or 0.0)
            status = _map_qb_state(str(row.get('state') or ''), ratio)
            caps = ['delete']
            if status in ('downloading', 'pending'):
                caps.insert(0, 'pause')
            elif status == 'paused':
                caps.insert(0, 'resume')
            items.append(TaskQueueItem(
                task_id=str(row.get('hash') or ''),
                name=str(row.get('name') or row.get('hash') or ''),
                size_bytes=max(0, int(row.get('total_size') or row.get('size') or 0)),
                status=status,
                progress=round(min(100.0, max(0.0, ratio * 100.0)), 2),
                download_speed=max(0, int(row.get('dlspeed') or 0)),
                upload_speed=max(0, int(row.get('upspeed') or 0)),
                save_path=str(row.get('save_path') or ''),
                category=str(row.get('category') or ''),
                add_time=max(0, int(row.get('added_on') or 0)),
                url=str(row.get('magnet_uri') or ''),
                capabilities=tuple(caps),
            ))
        return TaskQueuePage(
            items=items,
            page=safe_page,
            page_count=page_count,
            total_count=total,
            supported_operations=('pause', 'resume', 'delete', 'clear'),
        )

    async def _post_with_fallback(self, paths: tuple[str, ...], data: dict[str, str]) -> None:
        client = await self._login()
        last_status = 502
        for path in paths:
            resp = await client.post(f'{self._base_url}{path}', data=data)
            if resp.status_code == 200:
                return
            last_status = resp.status_code
            if resp.status_code != 404:
                break
        raise AppError(f'qBittorrent 任务控制失败（HTTP {last_status}）', 502, 'ExternalServiceError')

    async def pause_tasks(self, *, task_ids: list[str]) -> dict:
        hashes = '|'.join(h.strip() for h in task_ids if h.strip())
        await self._post_with_fallback(('/api/v2/torrents/stop', '/api/v2/torrents/pause'), {'hashes': hashes})
        return {'paused_count': len(task_ids)}

    async def resume_tasks(self, *, task_ids: list[str]) -> dict:
        hashes = '|'.join(h.strip() for h in task_ids if h.strip())
        await self._post_with_fallback(('/api/v2/torrents/start', '/api/v2/torrents/resume'), {'hashes': hashes})
        return {'resumed_count': len(task_ids)}

    async def delete_tasks(self, *, task_ids: list[str], delete_files: bool = False) -> dict:
        cleaned = [h.strip() for h in task_ids if isinstance(h, str) and h.strip()]
        if not cleaned:
            return {'deleted_count': 0, 'delete_files': bool(delete_files)}
        hashes = '|'.join(cleaned)
        await self._post_with_fallback(
            ('/api/v2/torrents/delete',),
            {'hashes': hashes, 'deleteFiles': 'true' if delete_files else 'false'},
        )
        return {'deleted_count': len(cleaned), 'delete_files': bool(delete_files)}

    @staticmethod
    def _matching_task_hashes(rows: list[dict], mode: str) -> list[str]:
        matched: dict[str, None] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            task_hash = str(row.get('hash') or '').strip()
            if not task_hash:
                continue
            if mode == 'all':
                matched[task_hash] = None
                continue
            ratio = float(row.get('progress') or 0.0)
            status = _map_qb_state(str(row.get('state') or ''), ratio)
            if status == mode:
                matched[task_hash] = None
        return list(matched.keys())

    async def clear_tasks(self, *, mode: str = 'completed') -> dict:
        initial_rows = await self._fetch_all_rows()
        targets = self._matching_task_hashes(initial_rows, mode)
        if not targets:
            return {
                'mode': mode,
                'matched_count': 0,
                'cleared_count': 0,
                'deleted_count': 0,
                'remaining_count': 0,
                'cleared': True,
            }
        for start in range(0, len(targets), _DELETE_BATCH_SIZE):
            batch = targets[start:start + _DELETE_BATCH_SIZE]
            await self.delete_tasks(task_ids=batch, delete_files=False)
        after_rows = await self._fetch_all_rows()
        remaining_hashes = self._matching_task_hashes(after_rows, mode)
        remaining_set = set(remaining_hashes)
        deleted_count = sum(1 for h in targets if h not in remaining_set)
        remaining_count = len(remaining_hashes)
        return {
            'mode': mode,
            'matched_count': len(targets),
            'cleared_count': deleted_count,
            'deleted_count': deleted_count,
            'remaining_count': remaining_count,
            'cleared': remaining_count == 0,
        }


class QBittorrentLocalMountReader:
    """Bounded read-only directory browser over the configured container-mapped download directory."""

    def __init__(self, root_path: str) -> None:
        self._raw_root = str(root_path or '').strip()
        self._root = Path(self._raw_root).resolve() if self._raw_root else None
        self.last_browse_meta: dict[str, int | bool] | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    def _resolve_node_path(self, node_id: str) -> tuple[Path, str]:
        if self._root is None or not self._root.is_dir():
            raise AppError('未配置有效的本地下载根目录', 409, 'ConfigurationError')
        raw_id = node_id if isinstance(node_id, str) else ''
        if raw_id.startswith(_QBPATH_PREFIX):
            decoded = unquote(raw_id[len(_QBPATH_PREFIX):])
            if not decoded or decoded.startswith('/') or '\x00' in decoded or '\\' in decoded:
                raise AppError('目录路径包含不安全字符', 403, 'PermissionDeniedError')
            parts = decoded.split('/')
            if any(p in ('', '.', '..') for p in parts):
                raise AppError('目录路径包含不安全字符', 403, 'PermissionDeniedError')
        else:
            if raw_id in ('', '0'):
                return self._root, ''
            if '\x00' in raw_id or '\\' in raw_id:
                raise AppError('目录路径包含不安全字符', 403, 'PermissionDeniedError')
            trimmed = raw_id[1:] if raw_id.startswith('/') else raw_id
            parts = [p for p in trimmed.split('/') if p]
            if not parts or any(p in {'.', '..'} for p in parts):
                raise AppError('目录路径包含不安全字符', 403, 'PermissionDeniedError')
        candidate = self._root.joinpath(*parts)
        cur = self._root
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                raise AppError('禁止访问符号链接路径', 403, 'PermissionDeniedError')
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._root):
            raise AppError('目录路径越界', 403, 'PermissionDeniedError')
        return resolved, '/'.join(parts)

    async def status(self) -> dict:
        available = bool(self._root and self._root.is_dir())
        return {
            'available': available,
            'message': '' if available else '未配置容器映射根目录或目录不存在',
        }

    def _to_node(self, target: Path, rel_path: str, parent_rel: str) -> DriveNode:
        stat_info = target.stat()
        is_dir = target.is_dir()
        ext = target.suffix.lower()
        return DriveNode(
            file_id=_encode_qb_node_id(rel_path),
            parent_id=_encode_qb_node_id(parent_rel),
            name=target.name or '/',
            path='/' + rel_path if rel_path else '/',
            is_dir=is_dir,
            size_bytes=0 if is_dir else int(stat_info.st_size),
            modified_at=datetime.fromtimestamp(stat_info.st_mtime, tz=timezone.utc).isoformat(),
            is_video=not is_dir and ext in _VIDEO_EXTS,
        )

    async def browse(self, parent_id: str = '0') -> list[DriveNode]:
        folder, parent_rel = self._resolve_node_path(parent_id)
        if not folder.is_dir():
            raise AppError('目标不是文件夹', 400, 'ValidationError')
        with os.scandir(folder) as scandir_it:
            raw_entries = [entry for entry in scandir_it if not entry.is_symlink()]
        raw_entries.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        total = len(raw_entries)
        nodes: list[DriveNode] = []
        for entry in raw_entries[:500]:
            rel = f'{parent_rel}/{entry.name}' if parent_rel else entry.name
            nodes.append(self._to_node(Path(entry.path), rel, parent_rel))
        self.last_browse_meta = {
            'truncated': total > len(nodes),
            'total_count': total,
            'returned_count': len(nodes),
        }
        return nodes

    async def item(self, item_id: str) -> DriveNode:
        target, rel_path = self._resolve_node_path(item_id)
        if not target.exists():
            raise AppError('目标文件或目录不存在', 404, 'NotFoundError')
        parent_rel = '/'.join(rel_path.split('/')[:-1]) if '/' in rel_path else ''
        return self._to_node(target, rel_path, parent_rel)

    async def validate_directory(self, directory_id: str) -> DriveNode:
        node = await self.item(directory_id)
        if not node['is_dir']:
            raise AppError('目标不是有效目录', 400, 'ValidationError')
        return node


class QBittorrentPlugin:
    id = 'qbittorrent'
    name = 'qBittorrent'
    kind = 'downloader_adapter'
    version = '1.0.1'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('magnet', 'torrent')
    capabilities = (
        'link_recognition',
        'resource_actions',
        'task_queue',
        'downloader_connection',
        'drive_read',
        'host_http',
    )
    config_fields = [
        {'key': 'base_url', 'label': 'WebUI 地址', 'type': 'text', 'sensitive': False, 'default': 'http://127.0.0.1:8080'},
        {'key': 'username', 'label': '用户名', 'type': 'text', 'sensitive': False, 'default': 'admin'},
        {'key': 'password', 'label': '密码', 'type': 'password', 'sensitive': True},
        {'key': 'default_category', 'label': '默认分类', 'type': 'text', 'sensitive': False, 'default': ''},
        {'key': 'default_tags', 'label': '默认标签', 'type': 'text', 'sensitive': False, 'default': ''},
        {'key': 'local_mount_root', 'label': '容器映射根目录（可选，用于媒体库浏览）', 'type': 'text', 'sensitive': False, 'default': ''},
    ]
    encrypted_config_fields = ('password',)

    def __init__(self, config=None):
        self.config = dict(config or {})
        self._hms_context = None

    def set_context(self, context):
        self._hms_context = context

    @staticmethod
    def validate_config(config):
        if config is None:
            return
        if not isinstance(config, dict):
            raise AppError('qBittorrent 配置必须为对象', 400, 'ValidationError')
        if 'base_url' in config and config['base_url'] is not None and not isinstance(config['base_url'], str):
            raise AppError('qBittorrent WebUI 地址必须为字符串', 400, 'ValidationError')
        raw_url = str(config.get('base_url') or '').strip()
        if raw_url:
            _validate_base_url(raw_url)
        for field_key in ('username', 'password', 'default_category', 'default_tags', 'local_mount_root'):
            if field_key in config and config[field_key] is not None:
                val = config[field_key]
                if not isinstance(val, str):
                    raise AppError(f'qBittorrent 配置项 {field_key} 必须为字符串', 400, 'ValidationError')
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
                    raise AppError(f'qBittorrent 配置项 {field_key} 包含非法控制字符', 400, 'ValidationError')

    def is_configured(self) -> bool:
        return bool(str(self.config.get('base_url') or '').strip())

    @staticmethod
    def recognize_magnet_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return sdk_recognize_magnet(url, access_codes)

    @staticmethod
    def recognize_deliverable_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        raw = str(url or '').strip()
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            return None
        path_lower = unquote(parsed.path or '').lower()
        query_lower = (parsed.query or '').lower()
        if not (path_lower.endswith('.torrent') or 'download.php' in path_lower or 'format=torrent' in query_lower):
            return None
        digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]
        return RecognitionMatch(normalized_url=raw, content_key=f'torrent:{digest}')

    def resource_actions(self, resource):
        platform = str((resource or {}).get('platform') or (resource or {}).get('resource_type') or '')
        if platform in ('magnet', 'torrent'):
            return [{'action': 'download', 'label': 'qBittorrent 下载', 'requires_directory': False}]
        return []

    def resource_action_adapter(self):
        return QBittorrentActionAdapter(self.config)

    def task_queue_adapter(self):
        return QBittorrentTaskQueueAdapter(self.config)

    def connection_adapter(self):
        return QBittorrentConnectionAdapter(self.config)

    def drive_adapters(self):
        return [{'key': 'qbittorrent', 'name': 'qBittorrent 下载目录', 'plugin_id': self.id}]

    def read_adapter(self, _cookie=None):
        return QBittorrentLocalMountReader(str(self.config.get('local_mount_root') or ''))
