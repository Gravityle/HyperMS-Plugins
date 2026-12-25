"""Feiniu (飞牛影视) media server plugin package. Self-contained single-module implementation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import sys
from urllib.parse import quote

import httpx

from hms.sdk.v1.errors import AppError
from hms.sdk.v1.media_servers import (
    AnnotationMatch,
    AnnotationQueryItem,
    ConnectionStatus,
    LibraryItem,
    LibraryItemCount,
    LibraryPage,
    SeriesEpisodesQuery,
    SeriesEpisodesResult,
    ServerCounts,
    candidate_matches_item,
    candidate_type_kind,
    close_resource as _close,
    coerce_optional_int,
    coerce_series_episodes_query,
    episode_dedupe_key,
    extract_candidate_tmdb_id,
    normalize_and_dedupe_episodes,
    normalize_compare_text,
    parse_counts,
    parse_json_payload as _parse,
    safe_identifier,
    search_terms_for_item,
    select_matching_series_candidate,
    series_search_terms,
    validate_base_url as _validate_base_url,
)

MAX_RESPONSE_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 10.0
MAX_LIBRARY_ITEMS = 10000
SERIES_EPISODE_PAGE_LIMIT = 200
MAX_SERIES_EPISODE_PAGES = 5
SERIES_EPISODE_FIELDS = (
    'ProviderIds,PremiereDate,IndexNumber,ParentIndexNumber,IndexNumberEnd,'
    'SeasonNumber,EpisodeNumber,Path,FileName,SeriesId,SeriesName,SeasonId'
)
AUTH_HEADER = (
    'MediaBrowser Client="HyperMS", Device="HyperMS", '
    'DeviceId="hyperms-feiniu", Version="0.1.0"'
)


def validate_base_url(value: str, *, allow_empty: bool = False) -> None:
    _validate_base_url(value, allow_empty=allow_empty, platform='Feiniu')


def validate_username(value: str, *, allow_empty: bool = False) -> None:
    if (not isinstance(value, str) or len(value) > 256
            or (not value.strip() and not (allow_empty and value == ''))
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError('Invalid Feiniu username')


def validate_password(value: str, *, allow_empty: bool = False) -> None:
    if (not isinstance(value, str) or len(value) > 512
            or (not value and not allow_empty)
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError('Invalid Feiniu password')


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
        raise ValueError('Invalid Feiniu credentials')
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


class FeiniuConnectionAdapter:
    """Bounded Feiniu (飞牛影视) connection, observed library pages, and server/library counts."""

    def __init__(self, base_url: str, credentials: str | tuple[str, str] | dict[str, str],
                 password: str | None = None, *, client: httpx.AsyncClient | None = None):
        validate_base_url(base_url)
        username, resolved_password = parse_credentials(credentials, password)
        self._base_url = base_url.rstrip('/')
        self._username = username
        self._password = resolved_password
        self._client = client
        self._closed = False

    async def __aenter__(self):
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()

    async def aclose(self):
        self._closed = True

    async def _authenticate(self, client: httpx.AsyncClient) -> _AuthSession:
        endpoint = f'{self._base_url}/Users/AuthenticateByName'
        body = json.dumps({'Username': self._username, 'Pw': self._password}, ensure_ascii=False).encode('utf-8')
        request = httpx.Request('POST', endpoint, content=body, headers={
            'Content-Type': 'application/json',
            'X-Emby-Authorization': AUTH_HEADER,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/FeiniuConnection',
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

    @staticmethod
    def _library_failure(state: str, offset: int, limit: int) -> LibraryPage:
        return LibraryPage(state=state, items=[], offset=offset, limit=limit,
                           total=None, total_kind='observed')

    @staticmethod
    def _library_item_count_failure(state: str, library_id: str, offset: int, limit: int) -> LibraryItemCount:
        return LibraryItemCount(state=state, library_id=library_id, offset=offset, limit=limit,
                                collection_type=None, item_type=None, count=None)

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

    def _library_payload(self, payload: list | dict, session: _AuthSession,
                         offset: int, limit: int) -> LibraryPage:
        raw_items = payload if isinstance(payload, list) else (
            payload.get('Items') if isinstance(payload, dict) else None
        )
        if not isinstance(raw_items, list) or len(raw_items) > MAX_LIBRARY_ITEMS:
            raise ValueError('Invalid library array budget')
        projected, identifiers = [], set()
        for item in raw_items:
            if not isinstance(item, dict):
                raise ValueError('Invalid library item')
            identifier = item['ItemId'] if 'ItemId' in item else item.get('Id')
            name = item.get('Name')
            collection_type = item.get('CollectionType')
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
        return LibraryPage(state='ok', items=projected[offset:offset + limit],
                           offset=offset, limit=limit, total=len(projected), total_kind='observed')

    async def _fetch(self, client: httpx.AsyncClient, session: _AuthSession, *,
                     library_page: tuple[int, int] | None = None, counts: bool = False,
                     library_count: LibraryItemCount | None = None):
        failure = _counts_failure if counts else (_failure if library_page is None else (
            lambda state: self._library_failure(state, *library_page)))
        if library_count is not None:
            failure = lambda state: self._library_item_count_failure(
                state, library_count.library_id, library_count.offset, library_count.limit)

        if library_count is not None:
            items_path = f"/Users/{quote(session.user_id, safe=':-_.~')}/Items" if session.user_id else '/Items'
            endpoint = self._base_url + items_path
            params = {'ParentId': library_count.library_id, 'Recursive': 'true',
                      'IncludeItemTypes': library_count.item_type, 'StartIndex': 0, 'Limit': 1}
        elif counts:
            endpoint = self._base_url + '/Items/Counts'
            params = None
        elif library_page is not None:
            endpoint = self._base_url + '/Library/VirtualFolders'
            params = None
        else:
            endpoint = self._base_url + '/System/Info'
            params = None

        request = httpx.Request('GET', endpoint, params=params, headers={
            'X-Emby-Token': session.access_token,
            'X-Emby-Authorization': AUTH_HEADER,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/FeiniuConnection',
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
            if payload.get('StartupWizardCompleted') is False:
                return failure('invalid_response')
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

    async def series_episodes(
        self,
        query: SeriesEpisodesQuery | dict,
        *,
        season_number: int | None = None,
    ) -> SeriesEpisodesResult:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        parsed_query = coerce_series_episodes_query(query, season_number=season_number)
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            if self._client is not None:
                return await self._read_series_episodes(self._client, parsed_query)
            client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                       timeout=REQUEST_TIMEOUT_SECONDS)
            try:
                return await self._read_series_episodes(client, parsed_query)
            finally:
                await _close(client, sys.exception())

    async def _get_json_dict(
        self,
        client: httpx.AsyncClient,
        session: _AuthSession,
        url: str,
        *,
        params: dict | None = None,
        allow_404: bool = False,
    ) -> dict | None:
        request = httpx.Request('GET', url, params=params, headers={
            'X-Emby-Token': session.access_token,
            'X-Emby-Authorization': AUTH_HEADER,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/FeiniuConnection',
        }, extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()})
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if allow_404 and response.status_code == 404:
                return None
            if response.status_code == 401:
                raise RuntimeError('Feiniu authentication failed')
            if response.status_code == 403:
                raise RuntimeError('Feiniu access forbidden')
            if response.status_code != 200:
                raise RuntimeError(f'Feiniu upstream HTTP {response.status_code}')
            if (response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json'
                    or response.headers.get('content-encoding', 'identity').strip().lower() != 'identity'):
                raise ValueError('Invalid Feiniu content header')
            declared = response.headers.get('content-length')
            if declared is not None and (not declared.isascii() or not declared.isdigit()
                                          or len(declared) > 12 or int(declared) > MAX_RESPONSE_BYTES):
                raise ValueError('Invalid Feiniu content length')
            content = bytearray()
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError('Feiniu response exceeded budget')
                content.extend(chunk)
            if not content:
                raise ValueError('Empty Feiniu JSON response')
            parsed = _parse(content)
            if not isinstance(parsed, dict):
                raise ValueError('Invalid Feiniu JSON object')
            return parsed
        finally:
            await _close(response, sys.exception())

    async def _read_series_episodes(
        self,
        client: httpx.AsyncClient,
        query: SeriesEpisodesQuery,
    ) -> SeriesEpisodesResult:
        terms = series_search_terms(query)
        if not terms:
            return SeriesEpisodesResult(matched=False)
        session = await self._authenticate(client)
        if session.state != 'ok':
            raise RuntimeError(f'Feiniu authentication failed: {session.state}')

        items_url = (
            f"{self._base_url}/Users/{quote(session.user_id, safe=':-_.~')}/Items"
            if session.user_id else f'{self._base_url}/Items'
        )
        candidates: list[dict] = []
        seen_ids: set[str] = set()
        for term in terms:
            payload = await self._get_json_dict(
                client,
                session,
                items_url,
                params={
                    'Recursive': 'true',
                    'SearchTerm': term,
                    'IncludeItemTypes': 'Series',
                    'Fields': 'ProviderIds,OriginalTitle,ProductionYear,ParentId,ChildCount,RecursiveItemCount',
                    'Limit': 20,
                },
            )
            raw_list = (payload.get('Items') or payload.get('items')) if isinstance(payload, dict) else None
            if isinstance(raw_list, list):
                for entry in raw_list:
                    if not isinstance(entry, dict):
                        continue
                    cid = str(entry.get('Id') or entry.get('id') or extract_candidate_tmdb_id(entry) or len(candidates)).strip()
                    if cid not in seen_ids:
                        seen_ids.add(cid)
                        candidates.append(entry)

        matched = select_matching_series_candidate(candidates, query)
        if matched is None:
            return SeriesEpisodesResult(matched=False)
        series_id = _safe_user_id(matched.get('Id') or matched.get('id'))
        if (not series_id
                or self._password in series_id
                or self._password.casefold() in series_id.casefold()
                or session.access_token in series_id
                or self._base_url.casefold() in series_id.casefold()):
            return SeriesEpisodesResult(matched=False)

        series_name = str(matched.get('Name') or matched.get('name') or '').strip()
        norm_series_name = normalize_compare_text(series_name)
        library_id = _safe_user_id(matched.get('ParentId') or matched.get('parentId'))
        if not library_id and session.user_id:
            views = await self._get_json_dict(
                client,
                session,
                f"{self._base_url}/Users/{quote(session.user_id, safe=':-_.~')}/Views",
                allow_404=True,
            )
            raw_views = (views.get('Items') or views.get('items')) if isinstance(views, dict) else None
            if isinstance(raw_views, list):
                for view in raw_views[:20]:
                    if not isinstance(view, dict):
                        continue
                    view_id = _safe_user_id(view.get('Id') or view.get('id'))
                    if not view_id:
                        continue
                    v_params: dict = {
                        'ParentId': view_id,
                        'Recursive': 'true',
                        'IncludeItemTypes': 'Series',
                        'Fields': 'ProviderIds,OriginalTitle,ProductionYear',
                        'Limit': 50,
                    }
                    if series_name:
                        v_params['SearchTerm'] = series_name
                    series_page = await self._get_json_dict(
                        client,
                        session,
                        items_url,
                        params=v_params,
                        allow_404=True,
                    )
                    series_items = (
                        (series_page.get('Items') or series_page.get('items'))
                        if isinstance(series_page, dict) else None
                    )
                    if not isinstance(series_items, list):
                        continue
                    for entry in series_items:
                        if not isinstance(entry, dict):
                            continue
                        entry_id = _safe_user_id(entry.get('Id') or entry.get('id'))
                        if entry_id == series_id or (
                            norm_series_name and normalize_compare_text(entry.get('Name') or entry.get('name')) == norm_series_name
                        ):
                            library_id = view_id
                            break
                    if library_id:
                        break

        def _ep_page_key(item: dict) -> str:
            raw_id = str(item.get('Id') or item.get('guid') or item.get('id') or '').strip()
            if raw_id:
                return f'id:{raw_id}'
            return (
                f"meta:{item.get('ParentIndexNumber')!r}:{item.get('IndexNumber')!r}:"
                f"{str(item.get('Name') or item.get('name') or '').strip()}:"
                f"{str(item.get('Path') or item.get('path') or '').strip()}"
            )

        raw_episodes: list[dict] = []
        reported_total: int | None = None
        primary_got_valid = False
        primary_complete = False
        primary_total: int | None = None
        seen_raw_ids: set[str] = set()
        seen_ep_ids: set[str] = set()
        if library_id:
            start_index = 0
            for _page in range(MAX_SERIES_EPISODE_PAGES):
                ep_page = await self._get_json_dict(
                    client,
                    session,
                    items_url,
                    params={
                        'ParentId': library_id,
                        'Recursive': 'true',
                        'StartIndex': start_index,
                        'Limit': SERIES_EPISODE_PAGE_LIMIT,
                        'IncludeItemTypes': 'Episode',
                        'Fields': SERIES_EPISODE_FIELDS,
                    },
                    allow_404=True,
                )
                if not isinstance(ep_page, dict):
                    break
                primary_got_valid = True
                resp_start = ep_page.get('StartIndex') if 'StartIndex' in ep_page else ep_page.get('startIndex')
                if type(resp_start) is int and resp_start < start_index:
                    primary_complete = False
                    break
                raw_primary_total = ep_page.get('TotalRecordCount')
                if type(raw_primary_total) is int and raw_primary_total >= 0:
                    primary_total = max(primary_total, raw_primary_total) if primary_total is not None else raw_primary_total
                page_eps = ep_page.get('Items') if isinstance(ep_page.get('Items'), list) else ep_page.get('items')
                if not isinstance(page_eps, list):
                    break
                if not page_eps:
                    primary_complete = (primary_total is None or len(seen_raw_ids) >= primary_total)
                    break
                raw_page_new = 0
                for raw_ep in page_eps:
                    if not isinstance(raw_ep, dict):
                        continue
                    raw_key = _ep_page_key(raw_ep)
                    if raw_key not in seen_raw_ids:
                        seen_raw_ids.add(raw_key)
                        raw_page_new += 1
                    ep_series_id = str(raw_ep.get('SeriesId') or raw_ep.get('seriesId') or '').strip()
                    ep_series_name = normalize_compare_text(raw_ep.get('SeriesName') or raw_ep.get('seriesName'))
                    if ep_series_id == series_id or (norm_series_name and ep_series_name == norm_series_name):
                        raw_episodes.append(raw_ep)
                        if raw_key not in seen_ep_ids:
                            seen_ep_ids.add(raw_key)
                if raw_page_new == 0 and (primary_total is None or len(seen_raw_ids) < primary_total):
                    primary_complete = False
                    break
                fetched = len(page_eps)
                start_index += fetched
                if primary_total is not None and len(seen_raw_ids) >= primary_total:
                    primary_complete = True
                    break
                if fetched < SERIES_EPISODE_PAGE_LIMIT and raw_page_new > 0 and (primary_total is None or len(seen_raw_ids) >= primary_total):
                    primary_complete = True
                    break
                if raw_page_new == 0:
                    primary_complete = (primary_total is not None and len(seen_raw_ids) >= primary_total)
                    break

        incomplete = not primary_got_valid or not primary_complete

        if not raw_episodes:
            shows_url = f"{self._base_url}/Shows/{quote(series_id, safe=':-_.~')}/Episodes"
            fb_episodes: list[dict] = []
            fb_total: int | None = None
            fb_start = 0
            fb_got_valid = False
            fb_complete = False
            fb_seen_ids: set[str] = set()
            for _page in range(MAX_SERIES_EPISODE_PAGES):
                shows_params: dict = {
                    'StartIndex': fb_start,
                    'Limit': SERIES_EPISODE_PAGE_LIMIT,
                    'Fields': SERIES_EPISODE_FIELDS,
                }
                if session.user_id:
                    shows_params['UserId'] = session.user_id
                if query.season_number is not None:
                    shows_params['Season'] = query.season_number
                shows_page = await self._get_json_dict(
                    client,
                    session,
                    shows_url,
                    params=shows_params,
                    allow_404=True,
                )
                if not isinstance(shows_page, dict):
                    break
                fb_got_valid = True
                fb_resp_start = shows_page.get('StartIndex') if 'StartIndex' in shows_page else shows_page.get('startIndex')
                if type(fb_resp_start) is int and fb_resp_start < fb_start:
                    fb_complete = False
                    break
                raw_fb_total = shows_page.get('TotalRecordCount')
                if type(raw_fb_total) is int and raw_fb_total >= 0:
                    fb_total = max(fb_total, raw_fb_total) if fb_total is not None else raw_fb_total
                s_items = shows_page.get('Items') if isinstance(shows_page.get('Items'), list) else shows_page.get('items')
                if not isinstance(s_items, list):
                    break
                if not s_items:
                    fb_complete = (fb_total is None or len(fb_seen_ids) >= fb_total)
                    break
                fb_page_new = 0
                for item in s_items:
                    if not isinstance(item, dict):
                        continue
                    fb_episodes.append(item)
                    key = _ep_page_key(item)
                    if key not in fb_seen_ids:
                        fb_seen_ids.add(key)
                        fb_page_new += 1
                if fb_page_new == 0 and (fb_total is None or len(fb_seen_ids) < fb_total):
                    fb_complete = False
                    break
                fb_fetched = len(s_items)
                fb_start += fb_fetched
                if fb_total is not None and len(fb_seen_ids) >= fb_total:
                    fb_complete = True
                    break
                if fb_fetched < SERIES_EPISODE_PAGE_LIMIT and fb_page_new > 0 and (fb_total is None or len(fb_seen_ids) >= fb_total):
                    fb_complete = True
                    break
                if fb_page_new == 0:
                    fb_complete = (fb_total is not None and len(fb_seen_ids) >= fb_total)
                    break
            if fb_got_valid:
                raw_episodes = fb_episodes
                if fb_total is not None:
                    reported_total = fb_total
                incomplete = not fb_complete

        episodes = normalize_and_dedupe_episodes(
            raw_episodes,
            season_number=query.season_number,
            secrets=(self._password, session.access_token, self._base_url),
        )
        ep_count = len(episodes)
        if ep_count == 0 and query.season_number is None:
            if reported_total is not None and reported_total > 0:
                ep_count = reported_total
            else:
                for fallback_field in ('RecursiveItemCount', 'ChildCount'):
                    fb_val = matched.get(fallback_field)
                    if type(fb_val) is int and fb_val > 0:
                        ep_count = fb_val
                        break

        cand_tmdb = extract_candidate_tmdb_id(matched) or query.tmdb_id
        if (self._password in cand_tmdb
                or self._password.casefold() in cand_tmdb.casefold()
                or session.access_token in cand_tmdb
                or self._base_url.casefold() in cand_tmdb.casefold()):
            cand_tmdb = ''

        return SeriesEpisodesResult(
            matched=True,
            series_id=series_id,
            tmdb_id=cand_tmdb,
            episode_count=ep_count,
            episodes=episodes,
            incomplete=incomplete,
        )

    async def _try_json_dict(
        self,
        client: httpx.AsyncClient,
        session: _AuthSession,
        url: str,
        *,
        params: dict | None = None,
    ) -> dict | None:
        try:
            return await self._get_json_dict(client, session, url, params=params, allow_404=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def annotate_items(
        self,
        items: list[AnnotationQueryItem],
    ) -> dict[str, AnnotationMatch]:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        if not items:
            return {}
        if self._client is not None:
            return await self._annotate_with_client(self._client, items)
        client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                   timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            return await self._annotate_with_client(client, items)
        finally:
            await _close(client, sys.exception())

    async def _annotate_with_client(
        self,
        client: httpx.AsyncClient,
        items: list[AnnotationQueryItem],
    ) -> dict[str, AnnotationMatch]:
        session = await self._authenticate(client)
        if session.state != 'ok':
            return {}
        items_url = (
            f"{self._base_url}/Users/{quote(session.user_id, safe=':-_.~')}/Items"
            if session.user_id else f'{self._base_url}/Items'
        )
        search_cache: dict[tuple[str, str], list[dict]] = {}
        search_locks: dict[tuple[str, str], asyncio.Lock] = {}
        episode_cache: dict[str, int | None] = {}
        episode_locks: dict[str, asyncio.Lock] = {}
        semaphore = asyncio.Semaphore(6)

        async def cached_search(include_types: str, term: str) -> list[dict]:
            cache_key = (include_types, term)
            if cache_key in search_cache:
                return search_cache[cache_key]
            lock = search_locks.setdefault(cache_key, asyncio.Lock())
            async with lock:
                if cache_key in search_cache:
                    return search_cache[cache_key]
                payload = await self._try_json_dict(
                    client,
                    session,
                    items_url,
                    params={
                        'Recursive': 'true',
                        'SearchTerm': term,
                        'IncludeItemTypes': include_types,
                        'Fields': 'ProviderIds,OriginalTitle,ProductionYear,ParentId,ChildCount,RecursiveItemCount',
                        'Limit': 20,
                    },
                )
                raw_list = (payload.get('Items') or payload.get('items')) if isinstance(payload, dict) else None
                entries = [entry for entry in raw_list if isinstance(entry, dict)] if isinstance(raw_list, list) else []
                search_cache[cache_key] = entries
                return entries

        async def cached_episode_count(candidate: dict) -> int | None:
            series_id = safe_identifier(candidate.get('Id') or candidate.get('id'))
            if not series_id:
                return None
            if series_id in episode_cache:
                return episode_cache[series_id]
            lock = episode_locks.setdefault(series_id, asyncio.Lock())
            async with lock:
                if series_id in episode_cache:
                    return episode_cache[series_id]
                series_name = str(candidate.get('Name') or candidate.get('name') or '').strip()
                normalized_series_name = normalize_compare_text(series_name)
                library_id = safe_identifier(candidate.get('ParentId') or candidate.get('parentId'))
                if not library_id and session.user_id:
                    views = await self._try_json_dict(
                        client,
                        session,
                        f"{self._base_url}/Users/{quote(session.user_id, safe=':-_.~')}/Views",
                    )
                    raw_views = (views.get('Items') or views.get('items')) if isinstance(views, dict) else None
                    if isinstance(raw_views, list):
                        for view in raw_views[:20]:
                            if not isinstance(view, dict):
                                continue
                            view_id = safe_identifier(view.get('Id') or view.get('id'))
                            if not view_id:
                                continue
                            v_params: dict = {
                                'ParentId': view_id,
                                'Recursive': 'true',
                                'IncludeItemTypes': 'Series',
                                'Fields': 'ProviderIds,OriginalTitle,ProductionYear',
                                'Limit': 50,
                            }
                            if series_name:
                                v_params['SearchTerm'] = series_name
                            series_page = await self._try_json_dict(client, session, items_url, params=v_params)
                            series_items = (
                                (series_page.get('Items') or series_page.get('items'))
                                if isinstance(series_page, dict) else None
                            )
                            if not isinstance(series_items, list):
                                continue
                            for entry in series_items:
                                if not isinstance(entry, dict):
                                    continue
                                entry_id = safe_identifier(entry.get('Id') or entry.get('id'))
                                if entry_id == series_id or (
                                    normalized_series_name
                                    and normalize_compare_text(entry.get('Name') or entry.get('name')) == normalized_series_name
                                ):
                                    library_id = view_id
                                    break
                            if library_id:
                                break

                count: int | None = None
                if library_id:
                    seen_eps: set[str] = set()
                    start_index = 0
                    for _page in range(MAX_SERIES_EPISODE_PAGES):
                        ep_page = await self._try_json_dict(
                            client,
                            session,
                            items_url,
                            params={
                                'ParentId': library_id,
                                'Recursive': 'true',
                                'StartIndex': start_index,
                                'Limit': SERIES_EPISODE_PAGE_LIMIT,
                                'IncludeItemTypes': 'Episode',
                                'Fields': 'IndexNumber,ParentIndexNumber,IndexNumberEnd,SeasonNumber,EpisodeNumber,Path,FileName,SeriesId,SeriesName',
                            },
                        )
                        if not isinstance(ep_page, dict):
                            break
                        raw_eps = ep_page.get('Items') if isinstance(ep_page.get('Items'), list) else ep_page.get('items')
                        if not isinstance(raw_eps, list) or not raw_eps:
                            break
                        for raw_ep in raw_eps:
                            if not isinstance(raw_ep, dict):
                                continue
                            ep_series_id = str(raw_ep.get('SeriesId') or raw_ep.get('seriesId') or '').strip()
                            ep_series_name = normalize_compare_text(raw_ep.get('SeriesName') or raw_ep.get('seriesName'))
                            if ep_series_id == series_id or (normalized_series_name and ep_series_name == normalized_series_name):
                                dedupe = episode_dedupe_key(raw_ep)
                                if dedupe is not None:
                                    seen_eps.add(dedupe)
                        fetched = len(raw_eps)
                        total = coerce_optional_int(ep_page.get('TotalRecordCount'))
                        start_index += fetched
                        if (total is not None and start_index >= total) or fetched < SERIES_EPISODE_PAGE_LIMIT:
                            break
                    if seen_eps:
                        count = len(seen_eps)

                if count is None:
                    shows_params: dict = {'StartIndex': 0, 'Limit': 1}
                    if session.user_id:
                        shows_params['UserId'] = session.user_id
                    shows_payload = await self._try_json_dict(
                        client,
                        session,
                        f"{self._base_url}/Shows/{quote(series_id, safe=':-_.~')}/Episodes",
                        params=shows_params,
                    )
                    if isinstance(shows_payload, dict):
                        total = coerce_optional_int(shows_payload.get('TotalRecordCount'))
                        if total is not None and total >= 0:
                            count = total

                if count is None:
                    fb = coerce_optional_int(candidate.get('RecursiveItemCount') or candidate.get('ChildCount'))
                    if fb is not None and fb > 0:
                        count = fb
                episode_cache[series_id] = count
                return count

        async def inspect_one(item: AnnotationQueryItem) -> tuple[str, AnnotationMatch]:
            terms = search_terms_for_item(item)
            if not terms:
                return item.match_key, AnnotationMatch(matched=False, episode_count=None)
            include_types = (
                'Movie' if item.media_type == 'movie'
                else ('Series' if item.media_type == 'tv' else 'Movie,Series')
            )
            async with semaphore:
                candidates: list[dict] = []
                seen_ids: set[str] = set()
                for term in terms:
                    for cand in await cached_search(include_types, term):
                        cid = str(cand.get('Id') or cand.get('id') or extract_candidate_tmdb_id(cand) or len(candidates))
                        if cid not in seen_ids:
                            seen_ids.add(cid)
                            candidates.append(cand)
                matched_cand = None
                if item.tmdb_id:
                    for cand in candidates:
                        if extract_candidate_tmdb_id(cand) == item.tmdb_id and candidate_matches_item(cand, item):
                            matched_cand = cand
                            break
                if matched_cand is None:
                    for cand in candidates:
                        if candidate_matches_item(cand, item):
                            matched_cand = cand
                            break
                if matched_cand is None:
                    return item.match_key, AnnotationMatch(matched=False, episode_count=None)
                effective_kind = item.media_type or candidate_type_kind(matched_cand)
                ep_count = await cached_episode_count(matched_cand) if effective_kind == 'tv' else None
                return item.match_key, AnnotationMatch(matched=True, episode_count=ep_count)

        outcomes = await asyncio.gather(*(inspect_one(item) for item in items), return_exceptions=True)
        results: dict[str, AnnotationMatch] = {}
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                continue
            key, match = outcome
            results[key] = match
        return results


class FeiniuPlugin:
    """Feiniu (飞牛影视) configuration metadata and capability facade; credentials are resolved by the core."""

    id = 'feiniu'
    name = '飞牛影视'
    kind = 'media_server'
    version = '1.0.3'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime')
    resource_types = ()
    capabilities = ('media_server_connection',)
    encrypted_config_fields = ('password',)
    config_fields = (
        {'key': 'base_url', 'label': '飞牛影视服务地址', 'type': 'text', 'default': '', 'sensitive': False},
        {'key': 'username', 'label': '用户名', 'type': 'text', 'default': '', 'sensitive': False},
        {'key': 'password', 'label': '密码', 'type': 'password', 'default': '', 'sensitive': True},
    )
    library_total_kind = 'observed'
    annotation_legacy_group = 'feiniu'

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
            raise AppError('飞牛影视配置无效', 400, 'ConfigurationError') from None

    def __init__(self, config=None):
        self.validate_config(config if config is not None else {})

    @staticmethod
    def connection_adapter(base_url, credentials, password=None):
        return FeiniuConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def library_adapter(base_url, credentials, password=None):
        return FeiniuConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def counts_adapter(base_url, credentials, password=None):
        return FeiniuConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def library_count_adapter(base_url, credentials, password=None):
        return FeiniuConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def series_episodes_adapter(base_url, credentials, password=None):
        return FeiniuConnectionAdapter(base_url, credentials, password)

    @staticmethod
    def annotation_adapter(base_url, credentials, password=None, *, client=None):
        return FeiniuConnectionAdapter(base_url, credentials, password, client=client)
