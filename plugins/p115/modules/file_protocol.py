"""Resolve an owned 115 file after validating its complete current directory."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from time import time
from urllib.parse import parse_qsl, urlsplit

import httpx

from hms.sdk.v1.drives import FileResource
from hms.sdk.v1.errors import AppError

from . import client as p115
from . import rsa as p115_rsa

_ENDPOINT = 'https://proapi.115.com/app/chrome/downurl'
USER_AGENT = 'Mozilla/5.0 HyperMS/1.0'
_MAX_USER_AGENT_LENGTH = 512


def playback_user_agent(value, *, optional=False):
    """Preserve exact printable ASCII bytes, without echoing rejected input."""
    if value is None and optional:
        return None
    if (type(value) is not str or not 1 <= len(value) <= _MAX_USER_AGENT_LENGTH
            or not value.strip() or value != value.strip()
            or any(ord(char) < 32 or ord(char) > 126 for char in value)):
        raise ValueError('Invalid playback User-Agent')
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Invalid 115 protocol data')
        result[key] = value
    return result


def _download_policy(
    url: str,
    now: int,
    user_agent: str = USER_AGENT,
) -> tuple[dict[str, str], int | None]:
    user_agent = playback_user_agent(user_agent)
    if (type(url) is not str or not url or len(url) > 8192
            or any(ord(c) < 33 or ord(c) > 126 for c in url) or '\\' in url
            or re.search(r'%(?![0-9A-Fa-f]{2})', url)):
        raise p115._error()
    parsed = urlsplit(url)
    host = parsed.hostname
    if (parsed.scheme != 'https' or not parsed.netloc or not host
            or parsed.username is not None or parsed.password is not None or parsed.fragment
            or parsed.port is not None and not 1 <= parsed.port <= 65535):
        raise p115._error()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        if (len(host) > 253 or len(labels) < 2
                or any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) for label in labels)
                or not re.fullmatch(r'[A-Za-z]{2,63}', labels[-1])
                or labels[-1].lower() in {'localhost', 'local', 'internal', 'invalid', 'test', 'example'}):
            raise p115._error()
    else:
        if not address.is_global:
            raise p115._error()
    query = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=256, errors='strict')
    flags = [value for name, value in query if name == 'f']
    if len(flags) != 1 or flags[0] not in ('', '1'):
        raise p115._error()
    expiry = [value for name, value in query if name == 't']
    expires_at = None
    if expiry:
        if len(expiry) != 1 or not re.fullmatch(r'[1-9][0-9]{0,11}', expiry[0]):
            raise p115._error()
        expires_at = int(expiry[0])
        if expires_at <= now or expires_at > 253_402_300_799:
            raise p115._error()
    return ({'User-Agent': user_agent} if flags[0] == '1' else {}), expires_at


class P115FileResourceAdapter(p115.P115ReadAdapter):
    async def _resolve_by_pickcode(
        self,
        client: httpx.AsyncClient,
        *,
        parent_id: str,
        file_id: str,
        pickcode: str | None,
        user_agent: str,
        expected_name: str | None = None,
        expected_size_bytes: int | None = None,
    ) -> FileResource:
        if type(pickcode) is not str or not re.fullmatch(r'[A-Za-z0-9]{1,128}', pickcode):
            raise p115._error()
        encoded, key = p115_rsa.encode(json.dumps({'pickcode': pickcode}, separators=(',', ':')).encode('utf-8'))
        outer = await p115._json(
            client,
            _ENDPOINT,
            params={'t': int(time())},
            data={'data': encoded},
            cookie=self._cookie,
            user_agent=user_agent,
            object_pairs_hook=_unique_object,
        )
        encrypted = outer.get('data')
        if type(encrypted) is not str:
            raise p115._error()
        payload = json.loads(p115_rsa.decode(encrypted, key), object_pairs_hook=_unique_object)
        if type(payload) is not dict or set(payload) != {file_id}:
            raise p115._error()
        info = payload[file_id]
        if type(info) is not dict or info.get('pick_code') != pickcode:
            raise p115._error()
        file_name = p115._name(info.get('file_name'))
        file_size = p115._number(info.get('file_size'))
        if expected_name is not None and file_name != expected_name:
            raise p115._error()
        if expected_size_bytes is not None and file_size != expected_size_bytes:
            raise p115._error()
        meta: dict[str, str] = {'pickcode': pickcode}
        sha_raw = info.get('sha1') if info.get('sha1') is not None else info.get('sha')
        if isinstance(sha_raw, str) and re.fullmatch(r'[0-9A-Fa-f]{40}', sha_raw):
            meta['sha1'] = sha_raw.upper()
        self.file_meta[file_id] = meta
        target = info.get('url')
        if type(target) is not dict:
            raise p115._error()
        url = target.get('url')
        headers, expires_at = _download_policy(url, int(time()), user_agent)
        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name=file_name,
            size_bytes=file_size,
            url=url,
            headers=headers,
            expires_at=expires_at,
        )

    async def resolve(
        self,
        *,
        parent_id: str,
        file_id: str,
        user_agent: str | None = None,
        pickcode: str | None = None,
    ) -> FileResource:
        user_agent = playback_user_agent(user_agent) if user_agent is not None else USER_AGENT
        parent_id, file_id = p115._identifier(parent_id), p115._identifier(file_id)
        if pickcode is not None and (type(pickcode) is not str or not re.fullmatch(r'[A-Za-z0-9]{1,128}', pickcode)):
            raise p115._error()
        try:
            async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(self._client) as client:
                if pickcode:
                    return await self._resolve_by_pickcode(
                        client,
                        parent_id=parent_id,
                        file_id=file_id,
                        pickcode=pickcode,
                        user_agent=user_agent,
                    )
                rows = await self._browse_rows(client, parent_id, raw_file_id=file_id)
                matches = [(node, raw) for node, raw in rows if node['file_id'] == file_id and not node['is_dir']]
                if len(matches) != 1:
                    raise AppError('115 文件不存在', 404, 'NotFoundError')
                node, raw = matches[0]
                resolved_pc = raw.get('pc') if isinstance(raw, dict) else None
                return await self._resolve_by_pickcode(
                    client,
                    parent_id=parent_id,
                    file_id=file_id,
                    pickcode=resolved_pc,
                    user_agent=user_agent,
                    expected_name=node['name'],
                    expected_size_bytes=node['size_bytes'],
                )
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TimeoutError, OverflowError):
            raise p115._error() from None
