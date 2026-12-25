"""Emby media server plugin package. Self-contained single-module implementation."""
from __future__ import annotations

import asyncio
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
    LibraryRefreshResult,
    SeriesEpisodesQuery,
    SeriesEpisodesResult,
    ServerCounts,
    candidate_matches_item,
    candidate_type_kind,
    close_resource as _close,
    coerce_optional_int,
    coerce_series_episodes_query,
    extract_candidate_tmdb_id,
    normalize_and_dedupe_episodes,
    parse_counts,
    parse_json_payload as _parse,
    safe_identifier,
    search_terms_for_item,
    select_matching_series_candidate,
    series_search_terms,
    validate_base_url as _validate_base_url,
    validate_refresh_library_id,
)

MAX_RESPONSE_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 10.0
SERIES_EPISODE_PAGE_LIMIT = 200
MAX_SERIES_EPISODE_PAGES = 5
SERIES_EPISODE_FIELDS = (
    'ProviderIds,PremiereDate,IndexNumber,ParentIndexNumber,IndexNumberEnd,'
    'SeasonNumber,EpisodeNumber,Path,FileName,SeriesId,SeriesName,SeasonId'
)


def validate_base_url(value: str, *, allow_empty: bool = False) -> None:
    _validate_base_url(value, allow_empty=allow_empty, platform='Emby')


def validate_api_key(value: str, *, allow_empty: bool = False) -> None:
    if (not isinstance(value, str) or len(value) > 512
            or (not value and not allow_empty)
            or any(not 32 <= ord(char) <= 126 for char in value)):
        raise ValueError('Invalid Emby API key')


def _failure(state):
    return ConnectionStatus(state=state, server_name=None, version=None)


def _counts_failure(state):
    return ServerCounts(state=state, movie_count=None, series_count=None, episode_count=None)


class EmbyConnectionAdapter:
    """Bounded Emby connection, library pages, explicit counts, and refresh."""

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
                    return await self._fetch(self._client, counts=True)
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._fetch(client, counts=True)
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return _counts_failure('unreachable')
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return _counts_failure('invalid_response')

    async def libraries(self, *, offset: int = 0, limit: int = 20) -> LibraryPage:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        # Validate caller pagination before constructing a request. In particular,
        # bool and coercible strings are not integer pagination values.
        if (type(offset) is not int or not 0 <= offset <= 1000000
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError('Invalid library pagination')
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                if self._client is not None:
                    return await self._fetch(self._client, library_page=(offset, limit))
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                           timeout=REQUEST_TIMEOUT_SECONDS)
                try:
                    return await self._fetch(client, library_page=(offset, limit))
                finally:
                    await _close(client, sys.exception())
        except (httpx.RequestError, TimeoutError):
            return self._library_failure('unreachable', offset, limit)
        except (ValueError, UnicodeError, RecursionError, httpx.HTTPError):
            return self._library_failure('invalid_response', offset, limit)

    async def library_item_count(self, *, library_id: str, offset: int = 0,
                                 limit: int = 20) -> LibraryItemCount:
        if self._closed:
            raise RuntimeError('Connection adapter is closed')
        # Validate the bound identity and page before any request. The opaque
        # identity is used only as a query value, never as an endpoint path.
        if (not isinstance(library_id, str) or not 1 <= len(library_id) <= 256
                or not library_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in library_id)
                or self._api_key in library_id or self._base_url.casefold() in library_id.casefold()):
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
    def _library_item_count_failure(state, library_id, offset, limit):
        return LibraryItemCount(state=state, library_id=library_id, offset=offset, limit=limit,
                                collection_type=None, item_type=None, count=None)

    async def _read_library_item_count(self, client, library_id, offset, limit):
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
        return await self._fetch(client, library_count=query)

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

    @staticmethod
    def _library_failure(state, offset, limit):
        return LibraryPage(state=state, items=[], offset=offset, limit=limit, total=None)

    def _library_payload(self, payload, offset, limit):
        items, total = payload.get('Items'), payload.get('TotalRecordCount')
        if (not isinstance(items, list) or len(items) > limit
                or type(total) is not int or not 0 <= total <= 1000000):
            raise ValueError('Invalid library page')
        if 'StartIndex' in payload and (type(payload['StartIndex']) is not int
                                        or payload['StartIndex'] != offset):
            raise ValueError('Invalid library offset')
        projected = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('Invalid library item')
            identifier = item['ItemId'] if 'ItemId' in item else item.get('Id')
            name, collection_type = item.get('Name'), item.get('CollectionType')
            if collection_type == '':
                collection_type = None
            for value in (identifier, name, collection_type):
                if value is not None and (not isinstance(value, str)
                        or self._api_key in value
                        or self._base_url.casefold() in value.casefold()):
                    raise ValueError('Invalid library text')
            projected.append(LibraryItem(id=identifier, name=name, collection_type=collection_type))
        return LibraryPage(state='ok', items=projected, offset=offset, limit=limit, total=total)

    async def _fetch(self, client, *, library_page=None, counts=False, library_count=None):
        # Only these fixed read operations are supported; callers cannot
        # provide an arbitrary URL, path, method, or query parameters.
        failure = _counts_failure if counts else (_failure if library_page is None else (
            lambda state: self._library_failure(state, *library_page)))
        if library_count is not None:
            failure = lambda state: self._library_item_count_failure(
                state, library_count.library_id, library_count.offset, library_count.limit)
        endpoint = self._base_url
        if not endpoint.endswith('/emby'):
            endpoint += '/emby'
        endpoint += ('/Items' if library_count is not None else (
            '/Items/Counts' if counts else (
                '/System/Info' if library_page is None else '/Library/VirtualFolders/Query')))
        params = None if library_page is None else {'StartIndex': library_page[0], 'Limit': library_page[1]}
        if library_count is not None:
            params = {'ParentId': library_count.library_id, 'Recursive': 'true',
                      'IncludeItemTypes': library_count.item_type, 'StartIndex': 0, 'Limit': 1}
        request = httpx.Request('GET', endpoint, params=params, headers={
            'X-Emby-Token': self._api_key,
            'Accept': 'application/json', 'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/EmbyConnection',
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
            payload = _parse(content)
            if library_count is not None:
                return self._library_count_payload(payload, library_count)
            if counts:
                return parse_counts(payload)
            if library_page is not None:
                return self._library_payload(payload, *library_page)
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
        endpoint = self._base_url
        if not endpoint.endswith('/emby'):
            endpoint += '/emby'
        if library_id is None:
            endpoint += '/Library/Refresh'
        else:
            endpoint += f"/Items/{quote(library_id, safe=':-_.~')}/Refresh"
        request = httpx.Request('POST', endpoint, headers={
            'X-Emby-Token': self._api_key,
            'Accept': 'application/json', 'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/EmbyConnection',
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
            'X-Emby-Token': self._api_key,
            'Accept': 'application/json',
            'Accept-Encoding': 'identity',
            'User-Agent': 'HyperMS/EmbyConnection',
        }, extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()})
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if allow_404 and response.status_code == 404:
                return None
            if response.status_code == 401:
                raise RuntimeError('Emby authentication failed')
            if response.status_code == 403:
                raise RuntimeError('Emby access forbidden')
            if response.status_code != 200:
                raise RuntimeError(f'Emby upstream HTTP {response.status_code}')
            if (response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json'
                    or response.headers.get('content-encoding', 'identity').strip().lower() != 'identity'):
                raise ValueError('Invalid Emby content header')
            declared = response.headers.get('content-length')
            if declared is not None and (not declared.isascii() or not declared.isdigit()
                                          or len(declared) > 12 or int(declared) > MAX_RESPONSE_BYTES):
                raise ValueError('Invalid Emby content length')
            content = bytearray()
            async for chunk in response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError('Emby response exceeded budget')
                content.extend(chunk)
            if not content:
                raise ValueError('Empty Emby JSON response')
            parsed = _parse(content)
            if not isinstance(parsed, dict):
                raise ValueError('Invalid Emby JSON object')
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
        prefix = self._base_url if self._base_url.endswith('/emby') else f'{self._base_url}/emby'
        items_url = f'{prefix}/Items'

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
                or self._base_url.casefold() in series_id.casefold()):
            return SeriesEpisodesResult(matched=False)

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
        shows_url = f"{prefix}/Shows/{quote(series_id, safe=':-_.~')}/Episodes"
        start_index = 0
        shows_got_valid = False
        shows_complete = False
        shows_seen_ids: set[str] = set()
        for _page in range(MAX_SERIES_EPISODE_PAGES):
            shows_params: dict = {
                'StartIndex': start_index,
                'Limit': SERIES_EPISODE_PAGE_LIMIT,
                'Fields': SERIES_EPISODE_FIELDS,
            }
            if query.season_number is not None:
                shows_params['Season'] = query.season_number
            page = await self._get_json_dict(
                client,
                shows_url,
                params=shows_params,
                allow_404=True,
            )
            if not isinstance(page, dict):
                break
            shows_got_valid = True
            resp_start = page.get('StartIndex') if 'StartIndex' in page else page.get('startIndex')
            if type(resp_start) is int and resp_start < start_index:
                shows_complete = False
                break
            raw_total = page.get('TotalRecordCount')
            if type(raw_total) is int and raw_total >= 0:
                reported_total = max(reported_total, raw_total) if reported_total is not None else raw_total
            page_items = page.get('Items') if isinstance(page.get('Items'), list) else page.get('items')
            if not isinstance(page_items, list):
                break
            if not page_items:
                shows_complete = (reported_total is None or len(shows_seen_ids) >= reported_total)
                break
            page_new = 0
            for item in page_items:
                if not isinstance(item, dict):
                    continue
                raw_episodes.append(item)
                key = _ep_page_key(item)
                if key not in shows_seen_ids:
                    shows_seen_ids.add(key)
                    page_new += 1
            if page_new == 0 and (reported_total is None or len(shows_seen_ids) < reported_total):
                shows_complete = False
                break
            fetched = len(page_items)
            start_index += fetched
            if reported_total is not None and len(shows_seen_ids) >= reported_total:
                shows_complete = True
                break
            if fetched < SERIES_EPISODE_PAGE_LIMIT and page_new > 0 and (reported_total is None or len(shows_seen_ids) >= reported_total):
                shows_complete = True
                break
            if page_new == 0:
                shows_complete = (reported_total is not None and len(shows_seen_ids) >= reported_total)
                break

        incomplete = not shows_got_valid or not shows_complete

        if not raw_episodes:
            fb_episodes: list[dict] = []
            fb_total: int | None = None
            fb_start = 0
            fb_got_valid = False
            fb_complete = False
            fb_seen_ids: set[str] = set()
            for _page in range(MAX_SERIES_EPISODE_PAGES):
                fallback_page = await self._get_json_dict(
                    client,
                    items_url,
                    params={
                        'ParentId': series_id,
                        'Recursive': 'true',
                        'IncludeItemTypes': 'Episode',
                        'StartIndex': fb_start,
                        'Limit': SERIES_EPISODE_PAGE_LIMIT,
                        'Fields': SERIES_EPISODE_FIELDS,
                    },
                    allow_404=True,
                )
                if not isinstance(fallback_page, dict):
                    break
                fb_got_valid = True
                fb_resp_start = fallback_page.get('StartIndex') if 'StartIndex' in fallback_page else fallback_page.get('startIndex')
                if type(fb_resp_start) is int and fb_resp_start < fb_start:
                    fb_complete = False
                    break
                raw_fb_total = fallback_page.get('TotalRecordCount')
                if type(raw_fb_total) is int and raw_fb_total >= 0:
                    fb_total = max(fb_total, raw_fb_total) if fb_total is not None else raw_fb_total
                fb_items = fallback_page.get('Items') if isinstance(fallback_page.get('Items'), list) else fallback_page.get('items')
                if not isinstance(fb_items, list):
                    break
                if not fb_items:
                    fb_complete = (fb_total is None or len(fb_seen_ids) >= fb_total)
                    break
                fb_page_new = 0
                for item in fb_items:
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
                fb_fetched = len(fb_items)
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
            secrets=(self._api_key, self._base_url),
        )
        ep_count = len(episodes)
        if ep_count == 0 and query.season_number is None:
            if reported_total is not None and reported_total > 0:
                ep_count = reported_total
            elif type(matched.get('RecursiveItemCount')) is int and matched['RecursiveItemCount'] > 0:
                ep_count = matched['RecursiveItemCount']

        cand_tmdb = extract_candidate_tmdb_id(matched) or query.tmdb_id
        if self._api_key in cand_tmdb or self._base_url.casefold() in cand_tmdb.casefold():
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
        url: str,
        *,
        params: dict | None = None,
    ) -> dict | None:
        try:
            return await self._get_json_dict(client, url, params=params, allow_404=True)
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
        prefix = self._base_url if self._base_url.endswith('/emby') else f'{self._base_url}/emby'
        items_url = f'{prefix}/Items'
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
                count: int | None = None
                shows_payload = await self._try_json_dict(
                    client,
                    f"{prefix}/Shows/{quote(series_id, safe=':-_.~')}/Episodes",
                    params={'StartIndex': 0, 'Limit': 1},
                )
                if isinstance(shows_payload, dict):
                    total = coerce_optional_int(shows_payload.get('TotalRecordCount'))
                    if total is not None and total >= 0:
                        count = total
                if count is None:
                    fallback_payload = await self._try_json_dict(
                        client,
                        items_url,
                        params={
                            'ParentId': series_id,
                            'Recursive': 'true',
                            'IncludeItemTypes': 'Episode',
                            'StartIndex': 0,
                            'Limit': 1,
                        },
                    )
                    if isinstance(fallback_payload, dict):
                        total = coerce_optional_int(fallback_payload.get('TotalRecordCount'))
                        if total is not None and total >= 0:
                            count = total
                if count is None:
                    fb = coerce_optional_int(candidate.get('RecursiveItemCount'))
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


async def refresh_library(config: dict[str, str], library_id: str | None = None, *,
                          client: httpx.AsyncClient | None = None) -> LibraryRefreshResult:
    if not isinstance(config, dict):
        raise ValueError('Invalid Emby configuration')
    async with EmbyConnectionAdapter(config.get('base_url', ''), config.get('api_key', ''), client=client) as adapter:
        return await adapter.refresh_library(library_id=library_id)


class EmbyPlugin:
    """Emby configuration metadata and capability facade; credentials are resolved by the core."""

    id = 'emby'
    name = 'Emby'
    kind = 'media_server'
    version = '1.0.3'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music')
    resource_types = ()
    capabilities = ('media_server_connection',)
    encrypted_config_fields = ('api_key',)
    config_fields = (
        {'key': 'base_url', 'label': 'Emby 服务地址', 'type': 'text', 'default': '', 'sensitive': False},
        {'key': 'api_key', 'label': 'API Key', 'type': 'password', 'default': '', 'sensitive': True},
    )
    library_total_kind = 'reported'
    annotation_legacy_group = 'emby'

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
            raise AppError('Emby 配置无效', 400, 'ConfigurationError') from None

    def __init__(self, config=None):
        self.validate_config(config if config is not None else {})

    @staticmethod
    def connection_adapter(base_url, api_key):
        return EmbyConnectionAdapter(base_url, api_key)

    @staticmethod
    def library_adapter(base_url, api_key):
        return EmbyConnectionAdapter(base_url, api_key)

    @staticmethod
    def counts_adapter(base_url, api_key):
        return EmbyConnectionAdapter(base_url, api_key)

    @staticmethod
    def library_count_adapter(base_url, api_key):
        return EmbyConnectionAdapter(base_url, api_key)

    @staticmethod
    def refresh_adapter(base_url, api_key):
        return EmbyConnectionAdapter(base_url, api_key)

    @staticmethod
    def series_episodes_adapter(base_url, api_key):
        return EmbyConnectionAdapter(base_url, api_key)

    @staticmethod
    def annotation_adapter(base_url, api_key, *, client=None):
        return EmbyConnectionAdapter(base_url, api_key, client=client)
