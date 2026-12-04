"""Jellyfin media server plugin package. Self-contained single-module implementation."""
from __future__ import annotations

import asyncio
import re
import sys
from urllib.parse import quote

import httpx

from hms.sdk.v1.errors import AppError
from hms.sdk.v1.media_servers import (
    ConnectionStatus,
    LibraryItem,
    LibraryItemCount,
    LibraryPage,
    LibraryRefreshResult,
    SeriesEpisodesQuery,
    SeriesEpisodesResult,
    ServerCounts,
    close_resource as _close,
    coerce_series_episodes_query,
    extract_candidate_tmdb_id,
    normalize_and_dedupe_episodes,
    parse_counts,
    parse_json_payload as _parse,
    select_matching_series_candidate,
    series_search_terms,
    validate_base_url as _validate_base_url,
    validate_refresh_library_id,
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


def validate_base_url(value: str, *, allow_empty: bool = False) -> None:
    _validate_base_url(value, allow_empty=allow_empty, platform='Jellyfin')


def validate_api_key(value: str, *, allow_empty: bool = False) -> None:
    # Official API keys are Guid.ToString("N"): exactly 32 lowercase hex digits.
    if not isinstance(value, str) or not (
            (allow_empty and value == '') or re.fullmatch(r'[0-9a-f]{32}', value)):
        raise ValueError('Invalid Jellyfin API key')


def _failure(state):
    return ConnectionStatus(state=state, server_name=None, version=None)


def _counts_failure(state):
    return ServerCounts(state=state, movie_count=None, series_count=None, episode_count=None)


class JellyfinConnectionAdapter:
    """Bounded Jellyfin connection checks and setup-gated library/count/refresh operations."""

    def __init__(self, base_url: str, api_key: str, *, client: httpx.AsyncClient | None = None):
        validate_base_url(base_url)
        validate_api_key(api_key)
        self._base_url = base_url.rstrip('/')
        self._api_key = api_key
        self._client = client
        self._closed = False

    async def __aenter__(self):
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()

    async def aclose(self):
        # Injected clients always remain caller-owned. Owned clients are scoped
        # to each operation and closed before that call returns.
        self._closed = True

    async def status(self) -> ConnectionStatus:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._fetch(self._client)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._fetch(client)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return _failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return _failure('invalid_response')

    async def counts(self) -> ServerCounts:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._read_counts(self._client)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._read_counts(client)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return _counts_failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return _counts_failure('invalid_response')

    async def libraries(self, *, offset: int = 0, limit: int = 20) -> LibraryPage:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        if (type(offset) is not int or not 0 <= offset <= 1000000
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError('Invalid library pagination')
        try:
            # One budget and one client cover all three fixed observations.
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._read_libraries(self._client, offset, limit)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._read_libraries(client, offset, limit)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return self._library_failure('unreachable', offset, limit)
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return self._library_failure('invalid_response', offset, limit)

    @staticmethod
    def _library_failure(state, offset, limit):
        return LibraryPage(state=state, items=[], offset=offset, limit=limit,
                           total=None, total_kind='observed')

    @staticmethod
    def _library_item_count_failure(state, library_id, offset, limit):
        return LibraryItemCount(state=state, library_id=library_id, offset=offset, limit=limit,
                                collection_type=None, item_type=None, count=None)

    async def library_item_count(self, *, library_id: str, offset: int = 0,
                                 limit: int = 20) -> LibraryItemCount:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        if (not isinstance(library_id, str) or not 1 <= len(library_id) <= 256
                or not library_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in library_id)
                or self._api_key in library_id
                or self._api_key.casefold() in library_id.casefold()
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

    async def _read_library_item_count(self, client, library_id, offset, limit):
        before = await self._fetch(client)
        if before.state != 'connected':
            return self._library_item_count_failure(before.state, library_id, offset, limit)
        page = await self._fetch(client, library_page=(offset, limit))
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
        counted = await self._fetch(client, library_count=query)
        if counted.state != 'ok':
            return counted
        after = await self._fetch(client)
        if after.state != 'connected':
            return self._library_item_count_failure(after.state, library_id, offset, limit)
        if (before.server_name, before.version) != (after.server_name, after.version):
            return self._library_item_count_failure('invalid_response', library_id, offset, limit)
        return counted

    @staticmethod
    def _library_count_payload(payload, query):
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

    async def _read_counts(self, client):
        before = await self._fetch(client)
        if before.state != 'connected':
            return _counts_failure(before.state)
        counts = await self._fetch(client, counts=True)
        if counts.state != 'ok':
            return counts
        after = await self._fetch(client)
        if after.state != 'connected':
            return _counts_failure(after.state)
        if (before.server_name, before.version) != (after.server_name, after.version):
            return _counts_failure('invalid_response')
        # The setup gate is observed twice; these GETs cannot establish an
        # atomic remote authentication or statistics snapshot guarantee.
        return counts

    async def _read_libraries(self, client, offset, limit):
        before = await self._fetch(client)
        if before.state != 'connected':
            return self._library_failure(before.state, offset, limit)
        page = await self._fetch(client, library_page=(offset, limit))
        if page.state != 'ok':
            return page
        after = await self._fetch(client)
        if after.state != 'connected':
            return self._library_failure(after.state, offset, limit)
        if (before.server_name, before.version) != (after.server_name, after.version):
            return self._library_failure('invalid_response', offset, limit)
        # This is a setup gate observed before and after reading, not an atomic
        # remote authentication or library snapshot guarantee.
        return page

    def _library_payload(self, payload, offset, limit):
        if len(payload) > MAX_LIBRARY_ITEMS:
            raise ValueError('Invalid library array budget')
        projected, identifiers = [], set()
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError('Invalid library item')
            identifier, name = item.get('ItemId'), item.get('Name')
            collection_type = item.get('CollectionType')
            if collection_type == '':
                collection_type = None
            for value in (identifier, name, collection_type):
                if value is not None and (not isinstance(value, str)
                        or self._api_key in value
                        or self._base_url.casefold() in value.casefold()):
                    raise ValueError('Invalid library text')
            projected_item = LibraryItem(id=identifier, name=name, collection_type=collection_type)
            if projected_item.id in identifiers:
                raise ValueError('Duplicate library identifier')
            identifiers.add(projected_item.id)
            projected.append(projected_item)
        return LibraryPage(state='ok', items=projected[offset:offset + limit],
                           offset=offset, limit=limit, total=len(projected), total_kind='observed')

    async def _fetch(self, client, *, library_page=None, counts=False, library_count=None):
        failure = _counts_failure if counts else (_failure if library_page is None else (
            lambda state: self._library_failure(state, *library_page)))
        if library_count is not None:
            failure = lambda state: self._library_item_count_failure(
                state, library_count.library_id, library_count.offset, library_count.limit)
        endpoint = self._base_url + ('/Items' if library_count is not None else (
            '/Items/Counts' if counts else (
                '/System/Info' if library_page is None else '/Library/VirtualFolders')))
        params = ({'ParentId': library_count.library_id, 'Recursive': 'true',
                   'IncludeItemTypes': library_count.item_type, 'Limit': 0}
                  if library_count is not None else None)
        request = httpx.Request('GET', endpoint, params=params, headers={
            'Authorization': f'MediaBrowser Token="{self._api_key}"',
            'Accept': 'application/json', 'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/JellyfinConnection',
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
            # Identity encoding lets us consume the raw stream directly. HTTPX's
            # convenience iterators auto-close at EOF without cancellation
            # shielding; centralize that close in the awaited finally below.
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    return failure('invalid_response')
                content.extend(chunk)
            payload = _parse(content, root='object' if library_page is None else 'array')
            if library_count is not None:
                return self._library_count_payload(payload, library_count)
            if counts:
                return parse_counts(payload)
            if library_page is not None:
                return self._library_payload(payload, *library_page)
            if payload.get('StartupWizardCompleted') is not True:
                return failure('invalid_response')
            name, version = payload.get('ServerName'), payload.get('Version')
            for value in (name, version):
                if (not isinstance(value, str) or self._api_key in value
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
            if (self._api_key in library_id
                    or self._api_key.casefold() in library_id.casefold()
                    or self._base_url.casefold() in library_id.casefold()):
                raise ValueError('Invalid library identity')
        scope = 'all' if library_id is None else 'library'
        failure = lambda state: LibraryRefreshResult(state=state, scope=scope, library_id=library_id)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._post_refresh(self._client, library_id, scope, failure)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._post_refresh(client, library_id, scope, failure)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return failure('invalid_response')

    async def _post_refresh(self, client, library_id: str | None, scope: str, failure):
        if library_id is None:
            endpoint = self._base_url + '/Library/Refresh'
        else:
            endpoint = f"{self._base_url}/Items/{quote(library_id, safe=':-_.~')}/Refresh"
        request = httpx.Request('POST', endpoint, headers={
            'Authorization': f'MediaBrowser Token="{self._api_key}"',
            'Accept': 'application/json', 'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/JellyfinConnection',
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
        url: str,
        *,
        params: dict | None = None,
        allow_404: bool = False,
    ) -> dict | None:
        request = httpx.Request('GET', url, params=params, headers={
            'Authorization': f'MediaBrowser Token="{self._api_key}"',
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/JellyfinConnection',
        }, extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()})
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if allow_404 and response.status_code == 404:
                return None
            if response.status_code == 401:
                raise RuntimeError('Jellyfin authentication failed')
            if response.status_code == 403:
                raise RuntimeError('Jellyfin access forbidden')
            if response.status_code != 200:
                raise RuntimeError(f'Jellyfin upstream HTTP {response.status_code}')
            if (response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json'
                    or response.headers.get('content-encoding', 'identity').strip().lower() != 'identity'):
                raise ValueError('Invalid Jellyfin content header')
            declared = response.headers.get('content-length')
            if declared is not None and (not declared.isascii() or not declared.isdigit()
                                          or len(declared) > 12 or int(declared) > MAX_RESPONSE_BYTES):
                raise ValueError('Invalid Jellyfin content length')
            content = bytearray()
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError('Jellyfin response exceeded budget')
                content.extend(chunk)
            if not content:
                raise ValueError('Empty Jellyfin JSON response')
            parsed = _parse(content)
            if not isinstance(parsed, dict):
                raise ValueError('Invalid Jellyfin JSON object')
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
        items_url = f'{self._base_url}/Items'

        candidates: list[dict] = []
        seen_ids: set[str] = set()
        for term in terms:
            payload = await self._get_json_dict(
                client,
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
        series_id = str(matched.get('Id') or matched.get('id') or '').strip()
        if (not series_id or len(series_id) > 256
                or any(ord(c) < 32 or ord(c) == 127 or c in {'/', '\\', '?', '#'} for c in series_id)
                or self._api_key in series_id
                or self._api_key.casefold() in series_id.casefold()
                or self._base_url.casefold() in series_id.casefold()):
            return SeriesEpisodesResult(matched=False)

        raw_episodes: list[dict] = []
        reported_total: int | None = None
        shows_url = f"{self._base_url}/Shows/{quote(series_id, safe=':-_.~')}/Episodes"
        start_index = 0
        for _page in range(MAX_SERIES_EPISODE_PAGES):
            page = await self._get_json_dict(
                client,
                shows_url,
                params={
                    'StartIndex': start_index,
                    'Limit': SERIES_EPISODE_PAGE_LIMIT,
                    'Fields': SERIES_EPISODE_FIELDS,
                },
                allow_404=True,
            )
            if not isinstance(page, dict):
                break
            if reported_total is None and type(page.get('TotalRecordCount')) is int and page['TotalRecordCount'] >= 0:
                reported_total = page['TotalRecordCount']
            page_items = page.get('Items') if isinstance(page.get('Items'), list) else page.get('items')
            if not isinstance(page_items, list) or not page_items:
                break
            raw_episodes.extend(item for item in page_items if isinstance(item, dict))
            fetched = len(page_items)
            start_index += fetched
            if (reported_total is not None and start_index >= reported_total) or fetched < SERIES_EPISODE_PAGE_LIMIT:
                break

        if not raw_episodes:
            fallback_page = await self._get_json_dict(
                client,
                items_url,
                params={
                    'ParentId': series_id,
                    'Recursive': 'true',
                    'IncludeItemTypes': 'Episode',
                    'StartIndex': 0,
                    'Limit': SERIES_EPISODE_PAGE_LIMIT,
                    'Fields': SERIES_EPISODE_FIELDS,
                },
                allow_404=True,
            )
            if isinstance(fallback_page, dict):
                if reported_total is None and type(fallback_page.get('TotalRecordCount')) is int and fallback_page['TotalRecordCount'] >= 0:
                    reported_total = fallback_page['TotalRecordCount']
                fb_items = fallback_page.get('Items') if isinstance(fallback_page.get('Items'), list) else fallback_page.get('items')
                if isinstance(fb_items, list):
                    raw_episodes.extend(item for item in fb_items if isinstance(item, dict))

        episodes = normalize_and_dedupe_episodes(
            raw_episodes,
            season_number=query.season_number,
            secrets=(self._api_key, self._base_url),
        )
        ep_count = len(episodes)
        if ep_count == 0 and query.season_number is None:
            if reported_total is not None and reported_total > 0:
                ep_count = reported_total
            elif type(matched.get('RecursiveItemCount')) is int and matched['RecursiveItemCount'] > 0:
                ep_count = matched['RecursiveItemCount']

        cand_tmdb = extract_candidate_tmdb_id(matched) or query.tmdb_id
        if (self._api_key in cand_tmdb
                or self._api_key.casefold() in cand_tmdb.casefold()
                or self._base_url.casefold() in cand_tmdb.casefold()):
            cand_tmdb = ''

        return SeriesEpisodesResult(
            matched=True,
            series_id=series_id,
            tmdb_id=cand_tmdb,
            episode_count=ep_count,
            episodes=episodes,
        )


async def refresh_library(config: dict[str, str], library_id: str | None = None, *,
                          client: httpx.AsyncClient | None = None) -> LibraryRefreshResult:
    if not isinstance(config, dict):
        raise ValueError('Invalid Jellyfin configuration')
    async with JellyfinConnectionAdapter(config.get('base_url', ''), config.get('api_key', ''), client=client) as adapter:
        return await adapter.refresh_library(library_id=library_id)


class JellyfinPlugin:
    """Jellyfin configuration metadata and capability facade; credentials are resolved by the core."""

    id = 'jellyfin'
    name = 'Jellyfin'
    kind = 'media_server'
    version = '1.0.2'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music')
    resource_types = ()
    capabilities = ('media_server_connection',)
    encrypted_config_fields = ('api_key',)
    config_fields = (
        {'key': 'base_url', 'label': 'Jellyfin 服务地址', 'type': 'text', 'default': '', 'sensitive': False,
         'help': '以 Jellyfin v12.2 接口为校验基线；旧版缺少初始化完成信息时无法确认连接。'},
        {'key': 'api_key', 'label': 'API Key', 'type': 'password', 'default': '', 'sensitive': True,
         'help': '使用服务端生成的 32 位小写十六进制 API Key；仅在点击检查时读取系统信息。'},
    )
    library_total_kind = 'observed'

    @staticmethod
    def validate_config(config):
        try:
            if not isinstance(config, dict) or set(config) - {'base_url', 'api_key', '_hms_revision'}:
                raise ValueError('Invalid configuration')
            if '_hms_revision' in config and (type(config['_hms_revision']) is not int or config['_hms_revision'] < 0):
                raise ValueError('Invalid revision')
            validate_base_url(config.get('base_url', ''), allow_empty=True)
            key = config.get('api_key', '')
            if isinstance(key, dict):
                if (set(key) != {'_hms_secret', 'ciphertext'} or key['_hms_secret'] != 'fernet-v1'
                        or not isinstance(key['ciphertext'], str) or not 1 <= len(key['ciphertext']) <= 4096
                        or any(not 33 <= ord(char) <= 126 for char in key['ciphertext'])):
                    raise ValueError('Invalid internal secret')
            else:
                validate_api_key(key, allow_empty=True)
        except ValueError:
            raise AppError('Jellyfin 配置无效', 400, 'ConfigurationError') from None

    def __init__(self, config=None):
        self.validate_config(config if config is not None else {})

    @staticmethod
    def connection_adapter(base_url, api_key):
        return JellyfinConnectionAdapter(base_url, api_key)

    @staticmethod
    def library_adapter(base_url, api_key):
        return JellyfinConnectionAdapter(base_url, api_key)

    @staticmethod
    def counts_adapter(base_url, api_key):
        return JellyfinConnectionAdapter(base_url, api_key)

    @staticmethod
    def library_count_adapter(base_url, api_key):
        return JellyfinConnectionAdapter(base_url, api_key)

    @staticmethod
    def refresh_adapter(base_url, api_key):
        return JellyfinConnectionAdapter(base_url, api_key)

    @staticmethod
    def series_episodes_adapter(base_url, api_key):
        return JellyfinConnectionAdapter(base_url, api_key)
