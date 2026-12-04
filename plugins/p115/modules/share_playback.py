"""115 share playback resolution adapters (account chrome and current-session chrome)."""

import asyncio
import json
from time import time
import unicodedata

import httpx

from hms.sdk.v1.drives import (
    FileResource,
    RegisteredSharePlaybackContext,
    RegisteredShareResolution,
    SharePlaybackContext,
    SharePlaybackResolution,
    rebuild_context as _rebuild,
    rebuild_share_playback_context,
)

from . import client as p115
from . import rsa as p115_rsa
from . import share as p115_share
from .file_protocol import USER_AGENT, _download_policy, _unique_object

PLAYBACK_MODE_KEY = 'p115.share.account.chrome'
SHARE_READER_KEY = 'p115.share'
ENDPOINT = 'https://proapi.115.com/app/share/downurl'
_BIGINT_MAX = 9_223_372_036_854_775_807


def _timeout():
    return p115.AppError('115 分享播放解析超时，请稍后重试', 504, 'ExternalServiceError')


def _name(value):
    if (type(value) is not str or not value.strip() or len(value) > 4096
            or '/' in value or '\\' in value
            or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in value)):
        raise p115._error()
    return value


class P115SharePlaybackAdapter(p115._ClientOwner):
    """Consume core's current private context; never retain its credential."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        super().__init__(client)

    async def __aenter__(self) -> 'P115SharePlaybackAdapter':
        return await super().__aenter__()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await super().__aexit__(exc_type, exc, tb)

    async def resolve(self, *, context: SharePlaybackContext) -> SharePlaybackResolution:
        try:
            context = rebuild_share_playback_context(context)
            user_agent = context.user_agent.get_secret_value() if context.user_agent is not None else USER_AGENT
            snapshot = context.snapshot
            target = snapshot.target
            reference = target.reference
            if (target.playback_mode_key != PLAYBACK_MODE_KEY
                    or target.credential_mode != 'account'
                    or reference.platform != '115'
                    or snapshot.share_reader_key != SHARE_READER_KEY
                    or context.credential is None):
                raise p115._error()
            resource, resolved_at = await _resolve_resource(
                self._client,
                parent_id=reference.parent_id,
                file_id=reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                credential=context.credential.get_secret_value(),
                user_agent=user_agent,
            )
            return SharePlaybackResolution(snapshot=snapshot, resource=resource, resolved_at=resolved_at)
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout() from None
        except Exception:
            raise p115._error() from None


async def _resolve_resource(client, *, parent_id, file_id, share_code, receive_code, credential, user_agent):
    """One reviewed wire protocol shared by fixed-account and plugin-current modes."""
    parent_id = p115._identifier(parent_id)
    file_id = p115._identifier(file_id)
    if file_id == '0':
        raise p115._error()
    share_code, receive_code, _ = p115_share._context(share_code, receive_code, parent_id)
    cookie = p115._cookie(credential)
    encoded, key = p115_rsa.encode(
        json.dumps(
            {'share_code': share_code, 'receive_code': receive_code, 'file_id': file_id},
            separators=(',', ':'),
        ).encode('utf-8')
    )
    async with asyncio.timeout(p115.REQUEST_TIMEOUT_SECONDS), p115._client_scope(client) as active_client:
        outer = await p115._json(
            active_client,
            ENDPOINT,
            data={'data': encoded},
            cookie=cookie,
            user_agent=user_agent,
            object_pairs_hook=_unique_object,
        )
        encrypted = outer.get('data')
        if type(encrypted) is not str:
            raise p115._error()
        data = json.loads(p115_rsa.decode(encrypted, key), object_pairs_hook=_unique_object)
        if type(data) is not dict:
            raise p115._error()
        wire_id = data.get('fid')
        if type(wire_id) is int:
            wire_id = str(wire_id)
        if type(wire_id) is not str or wire_id != file_id:
            raise p115._error()
        size = p115._number(data.get('fs'))
        if size > _BIGINT_MAX:
            raise p115._error()
        name = _name(data.get('fn'))
        url_info = data.get('url')
        if type(url_info) is not dict:
            raise p115._error()
        url = url_info.get('url')
        resolved_at = int(time())
        headers, expires_at = _download_policy(url, resolved_at, user_agent)
        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name=name,
            size_bytes=size,
            url=url,
            headers=headers,
            expires_at=expires_at,
        ), resolved_at


class P115CurrentSharePlaybackAdapter(p115._ClientOwner):
    """No persistent account binding; core provides this request's current credential."""

    async def resolve(self, *, context):
        try:
            context = _rebuild(context, RegisteredSharePlaybackContext)
            if (context.mode_key != 'p115.share.current.chrome'
                    or context.reader_key != SHARE_READER_KEY
                    or context.reference.platform != '115'):
                raise ValueError
            resource, resolved_at = await _resolve_resource(
                self._client,
                parent_id=context.reference.parent_id,
                file_id=context.reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                credential=context.credential.get_secret_value(),
                user_agent=context.user_agent.get_secret_value(),
            )
            return RegisteredShareResolution(
                reference=context.reference,
                request_id=context.request_id,
                resource=resource,
                resolved_at=resolved_at,
            )
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout() from None
        except Exception:
            raise p115._error() from None
