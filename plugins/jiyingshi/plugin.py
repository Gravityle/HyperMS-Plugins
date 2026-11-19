"""Jiyingshi (极影视) media server plugin package. Self-contained single-module implementation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import sys
from urllib.parse import quote

import httpx

from hms.auth import AppError
from hms.media_servers.contracts import ConnectionStatus
from hms.media_servers.count_contracts import ServerCounts, parse_counts
from hms.media_servers.library_contracts import LibraryItem, LibraryPage
from hms.media_servers.library_count_contracts import LibraryItemCount
from hms.media_servers.refresh_contracts import LibraryRefreshResult, validate_refresh_library_id
from hms.media_servers.wire import _close, _parse, validate_base_url as _validate_base_url

MAX_RESPONSE_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 10.0
MAX_LIBRARY_ITEMS = 10000
AUTH_HEADER = (
    'MediaBrowser Client="HyperMS", Device="HyperMS", '
    'DeviceId="hyperms-jiyingshi", Version="0.1.0"'
)


def validate_base_url(value: str, *, allow_empty: bool = False) -> None:
    _validate_base_url(value, allow_empty=allow_empty, platform='Jiyingshi')


def validate_username(value: str, *, allow_empty: bool = False) -> None:
    if (not isinstance(value, str) or len(value) > 256
            or (not value.strip() and not (allow_empty and value == ''))
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError('Invalid Jiyingshi username')


def validate_password(value: str, *, allow_empty: bool = False) -> None:
    if (not isinstance(value, str) or len(value) > 512
            or (not value and not allow_empty)
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError('Invalid Jiyingshi password')


def encode_credentials(username: str, password: str) -> str:
    validate_username(username)
    validate_password(password)
    return f'{username}\n{password}'


def parse_credentials(credentials: str | tuple[str, str] | dict[str, str],
                      password: str | None = None) -> tuple[str, str]:
    if password is not None:
        raw_user, raw_pass = credentials, password
    elif isinstance(credentials, tuple) and len(credentials) == 2:
        raw_user, raw_pass = credentials
    elif isinstance(credentials, dict):
        raw_user, raw_pass = credentials.get('username', ''), credentials.get('password', '')
    elif isinstance(credentials, str) and '\n' in credentials:
        raw_user, raw_pass = credentials.split('\n', 1)
    else:
        raise ValueError('Invalid Jiyingshi credentials')
    validate_username(raw_user)
    validate_password(raw_pass)
    return raw_user, raw_pass


@dataclass(frozen=True)
class _AuthSession:
    state: str
    access_token: str = ''
    user_id: str = ''


def _failure(state: str) -> ConnectionStatus:
    return ConnectionStatus(state=state, server_name=None, version=None)


def _counts_failure(state: str) -> ServerCounts:
    return ServerCounts(state=state, movie_count=None, series_count=None, episode_count=None)


def _parse_json(content: bytearray | bytes, *, allow_array: bool = False):
    if allow_array:
        stripped = bytes(content).lstrip()
        if stripped.startswith(b'['):
            return _parse(content, root='array')
    return _parse(content, root='object')


def _safe_user_id(raw_value: object) -> str:
    if not isinstance(raw_value, str):
        return ''
    cleaned = raw_value.strip()
    if (not 1 <= len(cleaned) <= 256
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in {'/', '\\', '?', '#'} for ch in cleaned)
            or cleaned in {'.', '..'}):
        return ''
    return cleaned


class JiyingshiConnectionAdapter:
    """Bounded Jiyingshi (极影视) connection, library pages, counts, and refresh."""

    def __init__(self, base_url: str, credentials: str | tuple[str, str] | dict[str, str],
                 password: str | None = None, *, client: httpx.AsyncClient | None = None):
        validate_base_url(base_url)
        username, resolved_password = parse_credentials(credentials, password)
        self._base_url = base_url.rstrip('/')
        self._username = username
        self._password = resolved_password
        self._client = client
        self._closed = False

    def _prefix(self) -> str:
        if self._base_url.endswith('/emby'):
            return self._base_url
        return f'{self._base_url}/emby'

    async def __aenter__(self):
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()

    async def aclose(self):
        self._closed = True

    async def _authenticate(self, client: httpx.AsyncClient) -> _AuthSession:
        endpoint = f'{self._prefix()}/Users/AuthenticateByName'
        body = json.dumps({'Username': self._username, 'Pw': self._password}, ensure_ascii=False).encode('utf-8')
        request = httpx.Request('POST', endpoint, content=body, headers={
            'Content-Type': 'application/json',
            'X-Emby-Authorization': AUTH_HEADER,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/JiyingshiConnection',
        }, extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()})
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if response.status_code == 401:
                return _AuthSession(state='authentication_failed')
            if response.status_code == 403:
                return _AuthSession(state='forbidden')
            if 500 <= response.status_code <= 599:
                return _AuthSession(state='unreachable')
            if response.status_code != 200:
                return _AuthSession(state='invalid_response')
            if (response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json'
                    or response.headers.get('content-encoding', 'identity').strip().lower() != 'identity'):
                return _AuthSession(state='invalid_response')
            declared = response.headers.get('content-length')
            if declared is not None and (not declared.isascii() or not declared.isdigit()
                                          or len(declared) > 12 or int(declared) > MAX_RESPONSE_BYTES):
                return _AuthSession(state='invalid_response')
            content = bytearray()
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    return _AuthSession(state='invalid_response')
                content.extend(chunk)
            payload = _parse(content)
            raw_token = (payload.get('AccessToken') or payload.get('accessToken')
                         or payload.get('Token') or payload.get('token'))
            if (not isinstance(raw_token, str) or not 1 <= len(raw_token.strip()) <= 2048
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_token)):
                return _AuthSession(state='invalid_response')
            token = raw_token.strip()
            user_obj = payload.get('User') if isinstance(payload.get('User'), dict) else payload.get('user')
            user_id = _safe_user_id(user_obj.get('Id') or user_obj.get('id')) if isinstance(user_obj, dict) else ''
            return _AuthSession(state='ok', access_token=token, user_id=user_id)
        finally:
            await _close(response, sys.exception())

    async def status(self) -> ConnectionStatus:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._run_status(self._client)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._run_status(client)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return _failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return _failure('invalid_response')

    async def _run_status(self, client: httpx.AsyncClient) -> ConnectionStatus:
        session = await self._authenticate(client)
        if session.state != 'ok':
            return _failure(session.state)
        return await self._fetch(client, session)

    async def counts(self) -> ServerCounts:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._run_counts(self._client)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._run_counts(client)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return _counts_failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return _counts_failure('invalid_response')

    async def _run_counts(self, client: httpx.AsyncClient) -> ServerCounts:
        session = await self._authenticate(client)
        if session.state != 'ok':
            return _counts_failure(session.state)
        return await self._fetch(client, session, counts=True)

    async def libraries(self, *, offset: int = 0, limit: int = 20) -> LibraryPage:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        if (type(offset) is not int or not 0 <= offset <= 1000000
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError('Invalid library pagination')
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._run_libraries(self._client, offset, limit)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._run_libraries(client, offset, limit)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return self._library_failure('unreachable', offset, limit)
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return self._library_failure('invalid_response', offset, limit)

    async def _run_libraries(self, client: httpx.AsyncClient, offset: int, limit: int) -> LibraryPage:
        session = await self._authenticate(client)
        if session.state != 'ok':
            return self._library_failure(session.state, offset, limit)
        return await self._fetch(client, session, library_page=(offset, limit))

    async def library_item_count(self, *, library_id: str, offset: int = 0,
                                 limit: int = 20) -> LibraryItemCount:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        if (not isinstance(library_id, str) or not 1 <= len(library_id) <= 256
                or not library_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in library_id)
                or self._password in library_id
                or self._password.casefold() in library_id.casefold()
                or self._base_url.casefold() in library_id.casefold()):
            raise ValueError('Invalid library identity')
        if (type(offset) is not int or not 0 <= offset <= 1000000
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError('Invalid library pagination')
        invalid = self._library_item_count_failure('invalid_response', library_id, offset, limit)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._read_library_item_count(self._client, library_id, offset, limit)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._read_library_item_count(client, library_id, offset, limit)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return self._library_item_count_failure('unreachable', library_id, offset, limit)
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return invalid

    @staticmethod
    def _library_item_count_failure(state: str, library_id: str, offset: int, limit: int) -> LibraryItemCount:
        return LibraryItemCount(state=state, library_id=library_id, offset=offset, limit=limit,
                                collection_type=None, item_type=None, count=None)

    async def _read_library_item_count(self, client: httpx.AsyncClient, library_id: str,
                                       offset: int, limit: int) -> LibraryItemCount:
        session = await self._authenticate(client)
        if session.state != 'ok':
            return self._library_item_count_failure(session.state, library_id, offset, limit)
        page = await self._fetch(client, session, library_page=(offset, limit))
        if page.state != 'ok':
            return self._library_item_count_failure(page.state, library_id, offset, limit)
        selected = next((item for item in page.items if item.id == library_id), None)
        if selected is None:
            return self._library_item_count_failure('not_observed', library_id, offset, limit)
        item_type = {'movies': 'Movie', 'tvshows': 'Series'}.get(selected.collection_type)
        if item_type is None:
            return self._library_item_count_failure('unsupported', library_id, offset, limit)
        query = LibraryItemCount(state='ok', library_id=library_id, offset=offset, limit=limit,
                                 collection_type=selected.collection_type, item_type=item_type, count=None)
        return await self._fetch(client, session, library_count=query)

    @staticmethod
    def _library_count_payload(payload: dict, query: LibraryItemCount) -> LibraryItemCount:
        items = payload.get('Items')
        if not isinstance(items, list) or len(items) > 1 or any(not isinstance(item, dict) for item in items):
            raise ValueError('Invalid counted items')
        if 'StartIndex' in payload and (type(payload['StartIndex']) is not int or payload['StartIndex'] != 0):
            raise ValueError('Invalid counted item offset')
        total = payload.get('TotalRecordCount')
        if total == 0 and items:
            raise ValueError('Inconsistent counted items')
        return LibraryItemCount(state='ok', library_id=query.library_id, offset=query.offset,
                                limit=query.limit, collection_type=query.collection_type,
                                item_type=query.item_type, count=total)

    @staticmethod
    def _library_failure(state: str, offset: int, limit: int) -> LibraryPage:
        return LibraryPage(state=state, items=[], offset=offset, limit=limit, total=None, total_kind='reported')

    def _library_payload(self, payload: list | dict, session: _AuthSession,
                         offset: int, limit: int) -> LibraryPage:
        if isinstance(payload, list):
            raw_items = payload
            reported_total = None
            pre_sliced = False
        elif isinstance(payload, dict):
            raw_items = payload.get('Items')
            reported_total = payload.get('TotalRecordCount')
            if 'StartIndex' in payload and (type(payload['StartIndex']) is not int
                                            or payload['StartIndex'] != offset):
                raise ValueError('Invalid library offset')
            pre_sliced = 'StartIndex' in payload
        else:
            raise ValueError('Invalid library page')

        if not isinstance(raw_items, list) or len(raw_items) > MAX_LIBRARY_ITEMS:
            raise ValueError('Invalid library page')
        if reported_total is not None and (type(reported_total) is not int or not 0 <= reported_total <= 1000000):
            raise ValueError('Invalid library total')

        projected = []
        identifiers = set()
        for item in raw_items:
            if not isinstance(item, dict):
                raise ValueError('Invalid library item')
            identifier = item['ItemId'] if 'ItemId' in item else item.get('Id')
            name, collection_type = item.get('Name'), item.get('CollectionType')
            if collection_type == '':
                collection_type = None
            for value in (identifier, name, collection_type):
                if value is not None and (not isinstance(value, str)
                        or self._password in value
                        or session.access_token in value
                        or self._base_url.casefold() in value.casefold()):
                    raise ValueError('Invalid library text')
            projected_item = LibraryItem(id=identifier, name=name, collection_type=collection_type)
            if projected_item.id in identifiers:
                raise ValueError('Duplicate library identifier')
            identifiers.add(projected_item.id)
            projected.append(projected_item)

        if pre_sliced:
            if len(projected) > limit or reported_total is None:
                raise ValueError('Invalid library page')
            return LibraryPage(state='ok', items=projected, offset=offset, limit=limit,
                               total=reported_total, total_kind='reported')

        sliced = projected[offset:offset + limit]
        total = reported_total if (reported_total is not None and reported_total >= len(projected)) else len(projected)
        return LibraryPage(state='ok', items=sliced, offset=offset, limit=limit,
                           total=total, total_kind='reported')

    async def _fetch(self, client: httpx.AsyncClient, session: _AuthSession, *,
                     library_page: tuple[int, int] | None = None, counts: bool = False,
                     library_count: LibraryItemCount | None = None):
        failure = _counts_failure if counts else (_failure if library_page is None else (
            lambda state: self._library_failure(state, *library_page)))
        if library_count is not None:
            failure = lambda state: self._library_item_count_failure(
                state, library_count.library_id, library_count.offset, library_count.limit)

        prefix = self._prefix()
        if library_count is not None:
            items_path = f"/Users/{quote(session.user_id, safe=':-_.~')}/Items" if session.user_id else '/Items'
            endpoint = prefix + items_path
            params = {'ParentId': library_count.library_id, 'Recursive': 'true',
                      'IncludeItemTypes': library_count.item_type, 'StartIndex': 0, 'Limit': 1}
        elif counts:
            endpoint = prefix + '/Items/Counts'
            params = None
        elif library_page is not None:
            endpoint = prefix + '/Library/VirtualFolders'
            params = None
        else:
            endpoint = prefix + '/System/Info'
            params = None

        request = httpx.Request('GET', endpoint, params=params, headers={
            'X-Emby-Token': session.access_token,
            'X-Emby-Authorization': AUTH_HEADER,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/JiyingshiConnection',
        }, extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()})
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if response.status_code == 401:
                return failure('authentication_failed')
            if response.status_code == 403:
                return failure('forbidden')
            if (counts or library_page is not None or library_count is not None) and response.status_code == 404:
                return failure('unsupported')
            if 500 <= response.status_code <= 599:
                return failure('unreachable')
            if response.status_code != 200:
                return failure('invalid_response')
            if (response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json'
                    or response.headers.get('content-encoding', 'identity').strip().lower() != 'identity'):
                return failure('invalid_response')
            declared = response.headers.get('content-length')
            if declared is not None and (not declared.isascii() or not declared.isdigit()
                                          or len(declared) > 12 or int(declared) > MAX_RESPONSE_BYTES):
                return failure('invalid_response')
            content = bytearray()
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    return failure('invalid_response')
                content.extend(chunk)
            payload = _parse_json(content, allow_array=library_page is not None)
            if library_count is not None:
                return self._library_count_payload(payload, library_count)
            if counts:
                return parse_counts(payload)
            if library_page is not None:
                return self._library_payload(payload, session, *library_page)
            name, version = payload.get('ServerName'), payload.get('Version')
            for value in (name, version):
                if (not isinstance(value, str)
                        or self._password in value
                        or session.access_token in value
                        or self._base_url.casefold() in value.casefold()):
                    return failure('invalid_response')
            return ConnectionStatus(state='connected', server_name=name, version=version)
        finally:
            await _close(response, sys.exception())

    async def refresh_library(self, library_id: str | None = None) -> LibraryRefreshResult:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        if library_id is not None:
            validate_refresh_library_id(library_id)
            if (self._password in library_id
                    or self._password.casefold() in library_id.casefold()
                    or self._base_url.casefold() in library_id.casefold()):
                raise ValueError('Invalid library identity')
        scope = 'all' if library_id is None else 'library'
        failure = lambda state: LibraryRefreshResult(state=state, scope=scope, library_id=library_id)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._run_refresh(self._client, library_id, scope, failure)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._run_refresh(client, library_id, scope, failure)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return failure('invalid_response')

    async def _run_refresh(self, client: httpx.AsyncClient, library_id: str | None,
                           scope: str, failure) -> LibraryRefreshResult:
        session = await self._authenticate(client)
        if session.state != 'ok':
            return failure(session.state)
        endpoint = self._prefix()
        if library_id is None:
            endpoint += '/Library/Refresh'
        else:
            endpoint += f"/Items/{quote(library_id, safe=':-_.~')}/Refresh"
        request = httpx.Request('POST', endpoint, headers={
            'X-Emby-Token': session.access_token,
            'X-Emby-Authorization': AUTH_HEADER,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/JiyingshiConnection',
        }, extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()})
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if response.status_code == 401:
                return failure('authentication_failed')
            if response.status_code == 403:
                return failure('forbidden')
            if response.status_code == 404:
                return failure('not_found' if library_id is not None else 'unsupported')
            if 500 <= response.status_code <= 599:
                return failure('unreachable')
            if response.status_code not in {200, 204}:
                return failure('invalid_response')
            if response.headers.get('content-encoding', 'identity').strip().lower() != 'identity':
                return failure('invalid_response')
            declared = response.headers.get('content-length')
            if declared is not None and (not declared.isascii() or not declared.isdigit()
                                          or len(declared) > 12 or int(declared) > MAX_RESPONSE_BYTES
                                          or (response.status_code == 204 and int(declared) != 0)):
                return failure('invalid_response')
            content = bytearray()
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    return failure('invalid_response')
                content.extend(chunk)
            if response.status_code == 204:
                if content:
                    return failure('invalid_response')
                return LibraryRefreshResult(state='ok', scope=scope, library_id=library_id)
            if content:
                if response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                    return failure('invalid_response')
                _parse(content)
            return LibraryRefreshResult(state='ok', scope=scope, library_id=library_id)
        finally:
            await _close(response, sys.exception())


async def refresh_library(config: dict[str, str], library_id: str | None = None, *,
                          client: httpx.AsyncClient | None = None) -> LibraryRefreshResult:
    if not isinstance(config, dict):
        raise ValueError('Invalid Jiyingshi configuration')
    async with JiyingshiConnectionAdapter(
        config.get('base_url', ''),
        config.get('username', ''),
        config.get('password', ''),
        client=client,
    ) as adapter:
        return await adapter.refresh_library(library_id=library_id)


class JiyingshiPlugin:
    """Jiyingshi (极影视) configuration metadata and capability facade; credentials are resolved by the core."""

    id = 'jiyingshi'
    name = '极影视'
    kind = 'media_server'
    version = '1.0.0'
    type_contract_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ()
    capabilities = ('media_server_connection',)
    encrypted_config_fields = ('password',)
    config_fields = (
        {'key': 'base_url', 'label': '极影视服务地址', 'type': 'text', 'default': '', 'sensitive': False},
        {'key': 'username', 'label': '用户名', 'type': 'text', 'default': '', 'sensitive': False},
        {'key': 'password', 'label': '密码', 'type': 'password', 'default': '', 'sensitive': True},
    )
    library_total_kind = 'reported'

    @staticmethod
    def validate_config(config):
        try:
            if not isinstance(config, dict) or set(config) - {'base_url', 'username', 'password', '_hms_revision'}:
                raise ValueError('Invalid configuration')
            if '_hms_revision' in config and (type(config['_hms_revision']) is not int or config['_hms_revision'] < 0):
                raise ValueError('Invalid revision')
            validate_base_url(config.get('base_url', ''), allow_empty=True)
            validate_username(config.get('username', ''), allow_empty=True)
            pwd = config.get('password', '')
            if isinstance(pwd, dict):
                if (set(pwd) != {'_hms_secret', 'ciphertext'} or pwd['_hms_secret'] != 'fernet-v1'
                        or not isinstance(pwd['ciphertext'], str) or not 1 <= len(pwd['ciphertext']) <= 4096
                        or any(not 33 <= ord(char) <= 126 for char in pwd['ciphertext'])):
                    raise ValueError('Invalid internal secret')
            else:
                validate_password(pwd, allow_empty=True)
        except ValueError:
            raise AppError('极影视配置无效', 400, 'ConfigurationError') from None

    def __init__(self, config=None):
        self.validate_config(config if config is not None else {})

    @staticmethod
    def connection_adapter(base_url, credentials, password=None):
        return JiyingshiConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def library_adapter(base_url, credentials, password=None):
        return JiyingshiConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def counts_adapter(base_url, credentials, password=None):
        return JiyingshiConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def library_count_adapter(base_url, credentials, password=None):
        return JiyingshiConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def refresh_adapter(base_url, credentials, password=None):
        return JiyingshiConnectionAdapter(base_url, credentials, password)
