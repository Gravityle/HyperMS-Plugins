"""Bounded 115 share transfer adapter (single file, directory, whole share)."""
from __future__ import annotations

import asyncio
import json
import re

import httpx

from hms.sdk.v1.drives import (
    ReadBudget,
    TransferAlreadyReceived,
    TransferInputError,
    TransferRejected,
    TransferUncertain,
)

from .share import P115ShareReader

ENDPOINT = "https://webapi.115.com/share/receive"
MAX_RESPONSE_BYTES = 256 * 1024
REQUEST_TIMEOUT_SECONDS = 30.0
CLOSE_TIMEOUT_SECONDS = 0.5
_DUPLICATE_CODES = frozenset({4100024})
_DUPLICATE_PHRASES = ('已接收过', '重复接收', '已经转存过')
_MESSAGE_FIELDS = ('message', 'error', 'msg', 'error_msg', 'errMsg')
_P115_ITEM_ID_RE = re.compile(r'[1-9][0-9]{0,24}')
_EXPLICIT_LIST_KEYS = ('new_file_ids', 'saved_file_ids', 'target_file_ids', 'dest_file_ids')
_EXPLICIT_SINGLE_KEYS = ('new_file_id', 'saved_file_id', 'target_file_id', 'dest_file_id')
_GENERIC_LIST_KEYS = ('file_ids', 'fids')
_GENERIC_SINGLE_KEYS = ('file_id', 'fid', 'id')
_CONTAINER_LIST_KEYS = ('list', 'files', 'items', 'records')


def _parse_p115_item_id(value, *, exclude_ids=frozenset()) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not _P115_ITEM_ID_RE.fullmatch(text):
        return None
    if text in exclude_ids:
        return None
    return text


def _collect_new_ids_from_mapping(
    mapping: dict,
    *,
    explicit_exclude: frozenset[str],
    generic_exclude: frozenset[str],
    allow_cid: bool,
    out: list[str],
    seen: set[str],
) -> None:
    def _add(val: object, exclude: frozenset[str]) -> None:
        parsed = _parse_p115_item_id(val, exclude_ids=exclude)
        if parsed is not None and parsed not in seen:
            seen.add(parsed)
            out.append(parsed)

    for key in _EXPLICIT_LIST_KEYS:
        raw = mapping.get(key)
        if isinstance(raw, list):
            for entry in raw:
                _add(entry, explicit_exclude)
    for key in _EXPLICIT_SINGLE_KEYS:
        if key in mapping:
            _add(mapping.get(key), explicit_exclude)
    for key in _GENERIC_LIST_KEYS:
        raw = mapping.get(key)
        if isinstance(raw, list):
            for entry in raw:
                _add(entry, generic_exclude)
    for key in _GENERIC_SINGLE_KEYS:
        if key in mapping:
            _add(mapping.get(key), generic_exclude)
    if allow_cid and 'cid' in mapping:
        _add(mapping.get('cid'), generic_exclude)


def _extract_new_file_ids(
    payload: dict,
    *,
    source_file_ids: frozenset[str] = frozenset(),
    directory_id: str = '',
    allow_cid: bool = False,
) -> dict[str, object] | None:
    explicit_exclude = frozenset({directory_id}) if directory_id else frozenset()
    generic_exclude = explicit_exclude | source_file_ids
    ids: list[str] = []
    seen: set[str] = set()

    _collect_new_ids_from_mapping(
        payload,
        explicit_exclude=explicit_exclude,
        generic_exclude=generic_exclude,
        allow_cid=allow_cid,
        out=ids,
        seen=seen,
    )

    data = payload.get('data')
    if isinstance(data, dict):
        _collect_new_ids_from_mapping(
            data,
            explicit_exclude=explicit_exclude,
            generic_exclude=generic_exclude,
            allow_cid=allow_cid,
            out=ids,
            seen=seen,
        )
        for container_key in _CONTAINER_LIST_KEYS:
            entries = data.get(container_key)
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        _collect_new_ids_from_mapping(
                            entry,
                            explicit_exclude=explicit_exclude,
                            generic_exclude=generic_exclude,
                            allow_cid=allow_cid,
                            out=ids,
                            seen=seen,
                        )
                    else:
                        parsed = _parse_p115_item_id(entry, exclude_ids=generic_exclude)
                        if parsed is not None and parsed not in seen:
                            seen.add(parsed)
                            ids.append(parsed)
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict):
                _collect_new_ids_from_mapping(
                    entry,
                    explicit_exclude=explicit_exclude,
                    generic_exclude=generic_exclude,
                    allow_cid=allow_cid,
                    out=ids,
                    seen=seen,
                )
            else:
                parsed = _parse_p115_item_id(entry, exclude_ids=generic_exclude)
                if parsed is not None and parsed not in seen:
                    seen.add(parsed)
                    ids.append(parsed)

    if not ids:
        return None
    result: dict[str, object] = {'new_file_ids': ids}
    if len(ids) == 1:
        result['new_file_id'] = ids[0]
    return result


def _text(value, pattern):
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise TransferInputError()
    return value


async def _close(resource):
    """Bound cleanup, cancel and reap its task, preserving caller cancellation."""
    task = asyncio.create_task(resource.aclose())
    deadline = asyncio.get_running_loop().time() + CLOSE_TIMEOUT_SECONDS
    cancelled = None
    expired = False
    while not task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            expired = True
            task.cancel()
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            cancelled = exc
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if not task.cancelled():
                cancelled = exc
        except Exception:
            break
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    if expired:
        if not task.cancelled():
            task.exception()
        raise TransferUncertain()
    return task.result()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TransferUncertain()
        result[key] = value
    return result


def _outcome(content):
    payload = json.loads(
        content,
        object_pairs_hook=_pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(TransferUncertain()),
    )
    if not isinstance(payload, dict):
        raise TransferUncertain()
    codes = []
    for field in ('errno', 'errNo', 'errcode', 'error_code', 'code'):
        if field not in payload:
            continue
        value = payload[field]
        if type(value) is int and abs(value) <= 2**31 - 1:
            codes.append(value)
        elif isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,10}', value) and abs(int(value)) <= 2**31 - 1:
            codes.append(int(value))
        else:
            raise TransferUncertain()
    if any(code in _DUPLICATE_CODES for code in codes):
        raise TransferAlreadyReceived()
    for field in _MESSAGE_FIELDS:
        value = payload.get(field)
        if isinstance(value, str) and any(phrase in value for phrase in _DUPLICATE_PHRASES):
            raise TransferAlreadyReceived()
    state = payload.get('state')
    if (state is True or type(state) is int and state == 1) and all(code == 0 for code in codes):
        return payload
    if state is False and codes and all(code != 0 for code in codes) and len(set(codes)) == 1:
        raise TransferRejected()
    raise TransferUncertain()


class P115TransferAdapter:
    def __init__(self, cookie, client=None):
        self._cookie = _text(cookie, r'[\x20-\x7e]{1,16384}')
        self._client = client
        self._owned = False

    async def __aenter__(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            self._owned = True
        return self

    async def aclose(self):
        if self._owned:
            client, self._client, self._owned = self._client, None, False
            await _close(client)

    async def __aexit__(self, exc_type, primary, traceback):
        try:
            await self.aclose()
        except BaseException as cleanup:
            if isinstance(primary, asyncio.CancelledError):
                return False
            if isinstance(cleanup, asyncio.CancelledError):
                raise
            if isinstance(primary, (TransferRejected, TransferAlreadyReceived, TransferUncertain)):
                return False
            if not isinstance(cleanup, Exception):
                raise
            raise TransferUncertain() from None

    async def transfer_file(self, *, share_code, receive_code, file_id, directory_id) -> dict[str, object] | None:
        clean_file_id = _text(file_id, r'[1-9][0-9]{0,24}')
        clean_dir_id = _text(directory_id, r'0|[1-9][0-9]{0,24}')
        return await self._post(
            {
                'share_code': _text(share_code, r'[A-Za-z0-9]{1,64}'),
                'receive_code': _text(receive_code, r'(?:[A-Za-z0-9]{4})?'),
                'file_id': clean_file_id,
                'cid': clean_dir_id,
            },
            source_file_ids=frozenset({clean_file_id}),
            directory_id=clean_dir_id,
            allow_cid=False,
        )

    async def transfer_directory(self, *, share_code, receive_code, file_id, directory_id) -> dict[str, object] | None:
        # The platform saves a directory by its original item ID, including its subtree.
        clean_file_id = _text(file_id, r'[1-9][0-9]{0,24}')
        clean_dir_id = _text(directory_id, r'0|[1-9][0-9]{0,24}')
        return await self._post(
            {
                'share_code': _text(share_code, r'[A-Za-z0-9]{1,64}'),
                'receive_code': _text(receive_code, r'(?:[A-Za-z0-9]{4})?'),
                'file_id': clean_file_id,
                'cid': clean_dir_id,
            },
            source_file_ids=frozenset({clean_file_id}),
            directory_id=clean_dir_id,
            allow_cid=True,
        )

    async def transfer_share(self, *, share_code, receive_code, directory_id) -> dict[str, object] | None:
        share_code = _text(share_code, r'[A-Za-z0-9]{1,64}')
        receive_code = _text(receive_code, r'(?:[A-Za-z0-9]{4})?')
        directory_id = _text(directory_id, r'0|[1-9][0-9]{0,24}')
        budget = ReadBudget(
            20,
            4 * 1024 * 1024,
            8 * 1024 * 1024,
            asyncio.get_running_loop().time() + 25,
        )
        async with P115ShareReader(client=self._client, read_budget=budget) as reader:
            nodes = await reader.browse(share_code=share_code, receive_code=receive_code, parent_id='0')
        ids = [_text(node.file_id, r'[1-9][0-9]{0,24}') for node in nodes]
        if not ids or len(ids) != len(set(ids)):
            raise TransferInputError()
        return await self._post(
            {
                'share_code': share_code,
                'receive_code': receive_code,
                'file_id': ','.join(ids),
                'cid': directory_id,
            },
            source_file_ids=frozenset(ids),
            directory_id=directory_id,
            allow_cid=True,
        )

    async def _post(
        self,
        data,
        *,
        source_file_ids: frozenset[str] = frozenset(),
        directory_id: str = '',
        allow_cid: bool = False,
    ) -> dict[str, object] | None:
        if self._client is None:
            raise TransferInputError()
        request = httpx.Request(
            'POST',
            ENDPOINT,
            data=data,
            headers={
                'Cookie': self._cookie,
                'Accept': 'application/json',
                'Accept-Encoding': 'identity',
            },
            extensions={'timeout': httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()},
        )
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                response = await self._client.send(request, stream=True, auth=None, follow_redirects=False)
                primary = None
                try:
                    if not 200 <= response.status_code < 300:
                        raise TransferUncertain()
                    if response.headers.get('content-encoding', 'identity').strip().lower() != 'identity':
                        raise TransferUncertain()
                    if response.headers.get('content-type', '').split(';', 1)[0].strip().lower() not in {
                        'application/json', 'text/html', 'text/plain',
                    }:
                        raise TransferUncertain()
                    declared = response.headers.get('content-length')
                    if declared is not None and (
                        not re.fullmatch(r'[0-9]{1,12}', declared) or int(declared) > MAX_RESPONSE_BYTES
                    ):
                        raise TransferUncertain()
                    content = bytearray()
                    async for chunk in response.stream:
                        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise TransferUncertain()
                        content.extend(chunk)
                    payload = _outcome(bytes(content))
                except BaseException as exc:
                    primary = exc
                    raise
                finally:
                    try:
                        await _close(response)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if not isinstance(primary, asyncio.CancelledError):
                            raise TransferUncertain() from None
        except asyncio.CancelledError:
            raise
        except (TransferRejected, TransferAlreadyReceived, TransferUncertain):
            raise
        except Exception:
            raise TransferUncertain() from None
        return _extract_new_file_ids(
            payload,
            source_file_ids=source_file_ids,
            directory_id=directory_id,
            allow_cid=allow_cid,
        )
