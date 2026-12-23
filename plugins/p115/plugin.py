"""Standalone 115 drive plugin package for HyperMS.

Thin entrypoint assembling the modular 115 subpackage (``plugins/p115/modules``)
into ``P115Plugin`` plus owned-resource/gateway/peer-move re-exports without
importing ``hms.plugins.builtin_*`` or ``hms.drives.p115*``.
"""
from __future__ import annotations

import re
from time import time

from hms.sdk.v1.drives import RecognitionMatch

from .modules.rsa import decode as _rsa_decode, encode as _rsa_encode
from .modules.client import (
    P115IndexChangeAdapter,
    P115ReadAdapter,
    _error as _p115_error,
    _identifier as _p115_identifier,
    _json as _p115_json,
    _name as _p115_name,
    _number as _p115_number,
    _request_bytes as _p115_request_bytes,
)
from .modules.login import APPS as _LOGIN_APPS, P115LoginAdapter
from .modules.share import P115ShareReader
from .modules.file_protocol import (
    P115FileResourceAdapter,
    USER_AGENT as _FILE_USER_AGENT,
    _ENDPOINT as _FILE_ENDPOINT,
    _download_policy as _file_download_policy,
    _unique_object as _file_unique_object,
)
from .modules.share_playback import (
    P115CurrentSharePlaybackAdapter,
    P115SharePlaybackAdapter,
    _resolve_resource as _sp_resolve_resource,
)
from .modules.transfer import P115TransferAdapter
from .modules.offline import P115OfflineAdapter
from .modules.cloud_share import (
    P115CloudShareAdapter,
    parse_and_normalize_p115_cookie,
    verify_p115_cookie_account,
)
from .modules.organize import P115OrganizeAdapter
from .modules.recognizer import (
    extract_ed2k_spans as _rec_ed2k_spans,
    recognize_ed2k_link as _rec_recognize_ed2k,
    recognize_magnet_link as _rec_recognize_magnet,
    recognize_share_link as _rec_recognize_p115_share_link,
)
from .modules.gateway import (
    P115CompanionAdapter,
    P115GatewayAdapter,
    _gateway_lz4_blocks,
    _strm_dec_field,
    _strm_enc_field,
)
from .modules.peer_move import (
    P115PeerFileAdapter,
    P115PeerMoveAdapter,
    P115ResourceActionAdapter,
    _IN_MEMORY_BUF_LIMIT,
    _MAX_RANGE_SIGN_BYTES,
    _OSS_BUCKET_RE,
    _OSS_PART_SIZE,
    _RANGE_RE,
    _UPLOAD_STS_UA,
    _build_oss_v1_headers,
    _extract_oss_callback_headers,
    _has_oss_target,
    _parse_oss_receipt,
    _parse_oss_upload_id,
    _validate_oss_target,
    _validate_source_url,
)


# ---------------------------------------------------------------------------
# Plugin entry class
# ---------------------------------------------------------------------------

class P115Plugin:
    id = 'p115'
    name = '115网盘'
    kind = 'drive_adapter'
    version = '1.1.10'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('115', 'magnet', 'ed2k')
    capabilities = (
        'drive_read',
        'drive_index',
        'drive_login',
        'link_recognition',
        'linked_share_read',
        'share_update_watch',
        'owned_file_resource',
        'peer_files', 'peer_move', 'resource_actions', 'task_queue',
    )
    config_fields = ()
    login_apps = _LOGIN_APPS
    supports_cloud_share_edit = True
    login_devices = (
        {'value': 'android', 'label': 'Android（推荐）'},
        {'value': 'ios', 'label': 'iOS'},
        {'value': 'web', 'label': 'Web'},
        {'value': 'tv', 'label': 'TV'},
    )
    cookie_hint = '粘贴包含 UID=...; CID=...; SEID=... 的完整 Cookie'
    node_id_pattern = '^[0-9]{1,25}$'
    share_code_pattern = r'^[A-Za-z0-9]{1,64}$'
    numeric_uid_only = True
    share_url_template = 'https://115.com/s/{share_code}'
    share_code_query_param = 'password'
    share_durations = (-1, 7, 1)
    share_receive_code_pattern = r'^[A-Za-z0-9]{4}$'
    share_playback_account_mode_key = 'p115.share.account.chrome'
    share_playback_account_mode_label = '115 分享直连（Chrome）'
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
    def companion_adapter(cookie):
        return P115CompanionAdapter(cookie)

    @staticmethod
    def playback_adapter(cookie):
        return P115GatewayAdapter(cookie)

    @staticmethod
    def encode_strm_locator(target):
        if not isinstance(target, dict):
            return None
        kind = str(target.get('kind') or '').strip().lower()
        try:
            if kind == 'file':
                file_meta = target.get('file_meta') if isinstance(target.get('file_meta'), dict) else {}
                pickcode = file_meta.get('pickcode')
                if isinstance(pickcode, str) and re.fullmatch(r'[A-Za-z0-9]{17,18}', pickcode):
                    return f'p:{pickcode}'
                parent = _strm_enc_field(str(target.get('parent_id') or '0'))
                fid = _strm_enc_field(str(target.get('file_id') or ''))
                return f'f:{parent}:{fid}'
            if kind == 'share':
                sc = _strm_enc_field(str(target.get('share_code') or ''))
                rc = _strm_enc_field(str(target.get('receive_code') or ''), allow_empty=True)
                parent = _strm_enc_field(str(target.get('parent_id') or '0'))
                fid = _strm_enc_field(str(target.get('file_id') or ''))
                return f's:{sc}:{rc}:{parent}:{fid}'
        except ValueError:
            return None
        return None

    @staticmethod
    def decode_strm_locator(prefix, locator):
        if prefix not in {'s', 'd'} or type(locator) is not str or not locator or len(locator) > 4096:
            return None
        match = re.fullmatch(r'p:([A-Za-z0-9]{1,128})', locator)
        if match:
            return {'kind': 'pickcode', 'pickcode': match.group(1)}
        parts = locator.split(':')
        try:
            if parts[0] == 'f' and len(parts) == 3:
                return {
                    'kind': 'file',
                    'parent_id': _strm_dec_field(parts[1]),
                    'file_id': _strm_dec_field(parts[2]),
                }
            if parts[0] == 's' and len(parts) == 5:
                return {
                    'kind': 'share',
                    'share_code': _strm_dec_field(parts[1]),
                    'receive_code': _strm_dec_field(parts[2], allow_empty=True),
                    'parent_id': _strm_dec_field(parts[3]),
                    'file_id': _strm_dec_field(parts[4]),
                }
        except ValueError:
            return None
        return P115GatewayAdapter.decode_legacy(prefix, locator)

    @staticmethod
    def playback_profile(raw_cookie, *, user_agent=None):
        cleaned = (raw_cookie or '').strip()
        ua = (
            user_agent
            or 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
        )
        return {
            'cookie': cleaned,
            'full_cookie': cleaned,
            'user_agent': ua,
            'referer': 'https://115.com/',
        }

    @staticmethod
    def transfer_capabilities():
        return ('file', 'directory', 'share')

    @staticmethod
    def transfer_adapter(cookie):
        return P115TransferAdapter(cookie)

    @staticmethod
    def offline_adapter(cookie):
        return P115OfflineAdapter(cookie)

    @staticmethod
    def task_queue_adapter(cookie):
        return P115OfflineAdapter(cookie)

    @staticmethod
    def cloud_share_adapter(cookie):
        return P115CloudShareAdapter(cookie)

    @staticmethod
    def organize_adapter(cookie):
        return P115OrganizeAdapter(cookie)

    @staticmethod
    def peer_file_adapter(cookie):
        return P115PeerFileAdapter(cookie)

    @staticmethod
    def peer_move_adapter(cookie):
        return P115PeerMoveAdapter(cookie)

    @staticmethod
    def parse_and_normalize_cookie(cookie):
        return parse_and_normalize_p115_cookie(cookie)

    async def verify_cookie(self, cookie: str) -> dict:
        normalized_cookie, parsed_uid = parse_and_normalize_p115_cookie(cookie)
        return await verify_p115_cookie_account(normalized_cookie, parsed_uid)

    def resource_actions(self, resource):
        if resource.get('platform') == '115' and resource.get('resource_kind') == 'share' and (not resource.get('plugin_id') or resource.get('plugin_id') == self.id):
            return [{'action': a, 'drive_type': '115'} for a in ('transfer', 'strm', 'organize')]
        if resource.get('platform') in ('magnet', 'ed2k'):
            actions = [{'action': 'download', 'label': '115 离线下载', 'drive_type': '115', 'requires_directory': True}]
            if resource['platform'] == 'ed2k':
                actions.append({'action': 'strm', 'drive_type': '115'})
            return actions
        return []

    @staticmethod
    def resource_action_adapter(cookie):
        return P115ResourceActionAdapter(cookie)

    def drive_adapters(self):
        return [{'key': '115', 'name': self.name, 'plugin_id': self.id, 'root_id': '0'}]

    def read_adapter(self, cookie):
        return P115ReadAdapter(cookie)

    def index_read_adapter(self, cookie, read_budget):
        """Explicit metered opt-in; ordinary readers are never an index fallback."""
        return P115ReadAdapter(cookie, read_budget=read_budget, include_index_meta=True)

    def index_change_adapter(self, cookie, read_budget):
        return P115IndexChangeAdapter(cookie, read_budget=read_budget, include_index_meta=True)

    def login_adapter(self):
        return P115LoginAdapter()
