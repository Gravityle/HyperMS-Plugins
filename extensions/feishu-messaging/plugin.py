from __future__ import annotations

import asyncio, base64, hashlib, hmac, json, re, secrets, threading, time

from types import SimpleNamespace
from json import JSONDecodeError

from urllib.parse import urlsplit

from dataclasses import fields

from fastapi.responses import PlainTextResponse, Response

from hms.sdk.v1.messaging import (
    clean_str as _clean_str,
    compose_message as _compose_message,
    open_http_client as _open_http_client,
    rich_text_fallback,
    sanitize_error_text,
    validate_http_url as _validate_http_url,
)

DEFAULT_TELEGRAM_API_BASE='https://api.telegram.org'

DEFAULT_WECHAT_API_BASE='https://qyapi.weixin.qq.com'

DEFAULT_FEISHU_API_BASE='https://open.feishu.cn'

VALID_FEISHU_RECEIVE_ID_TYPES=frozenset({'open_id','chat_id','user_id','union_id','email'})

import asyncio

import json

import secrets

import threading

from types import SimpleNamespace
from json import JSONDecodeError

from hms.sdk.v1.errors import AppError

async def run_feishu(runtime):
    """The pinned Lark SDK owns a thread loop; callbacks execute on the app loop."""
    app_loop = asyncio.get_running_loop()
    stopping = threading.Event()
    ready = threading.Event()
    state = {}

    def worker():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        import lark_oapi as lark
        import lark_oapi.ws.client as ws_module
        original_loop = ws_module.loop
        original_requests = ws_module.requests
        ws_module.requests = SimpleNamespace(post=lambda *a, **k: original_requests.post(*a, **k | {'timeout': 15}))
        ws_module.loop = loop
        client = None
        try:

            def received(event):
                if stopping.is_set():
                    return
                future = asyncio.run_coroutine_threadsafe(runtime.process_event(json.loads(lark.JSON.marshal(event))), app_loop)
                try:
                    future.result(timeout=20)
                except Exception:
                    future.cancel()
                    runtime.last_error = '飞书消息处理失败'
            handler = lark.EventDispatcherHandler.builder('', '').register_p2_im_message_receive_v1(received).build()
            client = lark.ws.Client(runtime.config.app_id, runtime.config.app_secret, event_handler=handler, domain=runtime.config.api_base, auto_reconnect=True, log_level=lark.LogLevel.ERROR)
            state.update(loop=loop, client=client)
            ready.set()
            if not stopping.is_set():
                client.start()
        except Exception:
            if not stopping.is_set():
                runtime.last_error = '飞书长连接断开，正在重连'
        finally:
            try:
                if client is not None:
                    client._auto_reconnect = False
                tasks = asyncio.all_tasks(loop)
                for task in tasks:
                    task.cancel()
                if tasks:
                    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                if client is not None:
                    loop.run_until_complete(client._disconnect())
            finally:
                loop.close()
                ws_module.loop = original_loop
                ws_module.requests = original_requests
    job = asyncio.create_task(asyncio.to_thread(worker))
    try:
        await asyncio.shield(job)
    finally:
        stopping.set()
        if ready.is_set() and (not job.done()):
            state['client']._auto_reconnect = False
            state['loop'].call_soon_threadsafe(state['loop'].stop)
        if not job.done():
            await asyncio.shield(job)

import base64

from dataclasses import dataclass

import hashlib

import hmac

from typing import Any, Callable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import httpx

import websockets

from hms.sdk.v1.bot import BotInteractionEngine, BoundedDeduplicator, strip_bot_mentions

@dataclass(slots=True)
class FeishuBotConfig:
    enabled: bool = False
    mode: str = 'webhook'
    app_id: str = ''
    app_secret: str = ''
    verification_token: str = ''
    encrypt_key: str = ''
    webhook_url: str = ''
    ws_url: str = ''
    allowed_user_ids: tuple[str, ...] = ()
    allowed_chat_ids: tuple[str, ...] = ()
    api_base: str = 'https://open.feishu.cn'
    proxy_url: str = ''

def decrypt_feishu_payload(encrypt_b64: str, encrypt_key: str) -> dict[str, Any]:
    """Decrypt Feishu AES-256-CBC encrypted event (`key = sha256(encrypt_key)`)."""
    try:
        raw = base64.b64decode((encrypt_b64 or '').strip(), validate=True)
    except Exception:
        raise AppError('飞书加密事件 Base64 解码失败', 401, 'AuthenticationError') from None
    if len(raw) < 32 or len(raw) % 16 != 0:
        raise AppError('飞书加密事件长度非法', 401, 'AuthenticationError')
    key = hashlib.sha256(encrypt_key.encode('utf-8')).digest()
    iv, ciphertext = (raw[:16], raw[16:])
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    pad_len = padded[-1]
    if pad_len < 1 or pad_len > 32 or pad_len > len(padded):
        raise AppError('飞书加密事件填充长度非法', 401, 'AuthenticationError')
    if not hmac.compare_digest(padded[-pad_len:], bytes([pad_len]) * pad_len):
        raise AppError('飞书加密事件解密校验失败', 401, 'AuthenticationError')
    try:
        parsed = json.loads(padded[:-pad_len].decode('utf-8'))
    except Exception:
        raise AppError('飞书解密后 JSON 格式无效', 401, 'AuthenticationError') from None
    if not isinstance(parsed, dict):
        raise AppError('飞书事件载荷必须为对象', 400, 'ValidationError')
    return parsed

def compute_feishu_signature(timestamp: str, nonce: str, encrypt_key: str, raw_body: bytes) -> str:
    content = (timestamp + nonce + encrypt_key).encode('utf-8') + raw_body
    return hashlib.sha256(content).hexdigest()

class FeishuBotRuntime:
    """Manages Feishu event callbacks, outbound replies, and optional WebSocket mode."""

    def __init__(self, config: FeishuBotConfig, interaction: BotInteractionEngine, *, http_client: httpx.AsyncClient | None=None, ws_connect: Callable[..., Any] | None=None, deduplicator: BoundedDeduplicator | None=None) -> None:
        self.config = config
        self.interaction = interaction
        self._injected_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._ws_connect = ws_connect if ws_connect is not None else websockets.connect
        self.deduplicator = deduplicator if deduplicator is not None else BoundedDeduplicator()
        self._ws_task: asyncio.Task[None] | None = None
        self._closing = False
        self.last_error: str = ''

    @property
    def ws_active(self) -> bool:
        return self._ws_task is not None and (not self._ws_task.done())

    def start(self) -> None:
        self._closing = False
        if not self.config.enabled or self.config.mode not in {'websocket', 'ws'} or (not (self.config.ws_url.strip() or (self.config.app_id.strip() and self.config.app_secret.strip()))):
            return
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.create_task(self._ws_loop(), name='hms-feishu-bot-ws')

    async def aclose(self) -> None:
        self._closing = True
        task = self._ws_task
        self._ws_task = None
        if task is not None and (not task.done()):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        owned = self._owned_client
        self._owned_client = None
        if owned is not None:
            await owned.aclose()

    def _get_client(self) -> httpx.AsyncClient:
        if self._injected_client is not None:
            return self._injected_client
        if self._owned_client is None:
            proxy = self.config.proxy_url.strip() or None
            self._owned_client = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), proxy=proxy, follow_redirects=False)
        return self._owned_client

    def _verify_token_if_configured(self, payload: dict[str, Any]) -> None:
        expected = self.config.verification_token.strip()
        if not expected:
            return
        header = payload.get('header') if isinstance(payload.get('header'), dict) else {}
        provided = str(header.get('token') or payload.get('token') or '').strip()
        if not provided or not hmac.compare_digest(provided, expected):
            raise AppError('飞书 Verification Token 校验失败', 401, 'AuthenticationError')

    def _is_authorized(self, chat_id: str, user_id: str) -> bool:
        if self.config.allowed_chat_ids and chat_id not in self.config.allowed_chat_ids:
            return False
        if self.config.allowed_user_ids and user_id not in self.config.allowed_user_ids:
            return False
        return True

    async def handle_webhook(self, raw_body: bytes, *, lark_timestamp: str='', lark_nonce: str='', lark_signature: str='') -> dict[str, Any]:
        if not self.config.enabled:
            raise AppError('飞书机器人尚未启用', 403, 'BotDisabledError')
        if len(raw_body) > 262144:
            raise AppError('飞书回调载荷超出限制', 400, 'ValidationError')
        try:
            outer = json.loads(raw_body.decode('utf-8'))
        except Exception:
            raise AppError('飞书回调 JSON 格式无效', 400, 'ValidationError') from None
        if not isinstance(outer, dict):
            raise AppError('飞书回调载荷必须为对象', 400, 'ValidationError')
        encrypt_key = self.config.encrypt_key.strip()
        if encrypt_key and lark_signature:
            expected_sig = compute_feishu_signature(lark_timestamp, lark_nonce, encrypt_key, raw_body)
            if not hmac.compare_digest(expected_sig, lark_signature.strip().lower()):
                raise AppError('飞书回调签名校验失败', 401, 'AuthenticationError')
        if 'encrypt' in outer:
            if not encrypt_key:
                raise AppError('收到加密事件但尚未配置飞书 Encrypt Key', 400, 'ConfigurationError')
            payload = decrypt_feishu_payload(str(outer.get('encrypt') or ''), encrypt_key)
        else:
            if encrypt_key and lark_signature == '' and (outer.get('type') != 'url_verification'):
                raise AppError('已启用飞书加密校验但收到未加密请求', 401, 'AuthenticationError')
            payload = outer
        self._verify_token_if_configured(payload)
        if payload.get('type') == 'url_verification' or ('challenge' in payload and 'event' not in payload):
            return {'challenge': str(payload.get('challenge') or '')}
        return await self.process_event(payload)

    async def process_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        header = payload.get('header') if isinstance(payload.get('header'), dict) else {}
        event = payload.get('event') if isinstance(payload.get('event'), dict) else payload
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        event_id = str(header.get('event_id') or payload.get('uuid') or message.get('message_id') or '').strip()
        if event_id and self.deduplicator.seen_or_add(f'feishu:{event_id}'):
            return {'code': 0, 'msg': 'duplicate'}
        sender = event.get('sender') if isinstance(event.get('sender'), dict) else {}
        if sender.get('sender_type') in ('app', 'bot') or sender.get('type') in ('app', 'bot'):
            return {'code': 0, 'msg': 'ignored_bot'}
        sender_id_obj = sender.get('sender_id') if isinstance(sender.get('sender_id'), dict) else {}
        user_id = str(sender_id_obj.get('open_id') or sender_id_obj.get('user_id') or event.get('open_id') or event.get('user_id') or '').strip()
        chat_id = str(message.get('chat_id') or event.get('open_chat_id') or event.get('chat_id') or user_id).strip()
        message_id = str(message.get('message_id') or '').strip()
        if not self._is_authorized(chat_id, user_id):
            return {'code': 0, 'msg': 'ignored_unauthorized'}
        raw_content = message.get('content')
        text_content = ''
        if isinstance(raw_content, str) and raw_content.strip():
            try:
                parsed_content = json.loads(raw_content)
                if isinstance(parsed_content, dict):
                    text_content = str(parsed_content.get('text') or '')
                else:
                    text_content = raw_content
            except Exception:
                text_content = raw_content
        elif isinstance(event.get('text'), str):
            text_content = event['text']
        cleaned = strip_bot_mentions(text_content) if message.get('message_type', 'text') == 'text' else '/help'
        if not cleaned:
            return {'code': 0, 'msg': 'ignored_empty'}
        if chat_id:
            from hms.sdk.v1.storage import write_scoped_setting
            write_scoped_setting(self.interaction.sessions, 'hms.bot.feishu.last_target', {'chat_id': chat_id, 'app_id': self.config.app_id})
        reply = await self.interaction.handle_message('feishu', chat_id=chat_id or user_id or 'default', user_id=user_id, text=cleaned)
        await self._send_outbound_reply(chat_id=chat_id, message_id=message_id, text=reply.text)
        return {'code': 0, 'msg': 'ok', 'reply': {'text': reply.text}}

    async def _send_outbound_reply(self, *, chat_id: str, message_id: str, text: str) -> None:
        webhook_url = self.config.webhook_url.strip()
        if webhook_url:
            try:
                client = self._get_client()
                await client.post(webhook_url, json={'msg_type': 'text', 'content': {'text': text}})
            except Exception:
                self.last_error = '飞书自定义机器人 Webhook 回复失败'
            return
        app_id = self.config.app_id.strip()
        app_secret = self.config.app_secret.strip()
        if not app_id or not app_secret:
            return
        base = (self.config.api_base or 'https://open.feishu.cn').rstrip('/')
        try:
            client = self._get_client()
            token_resp = await client.post(f'{base}/open-apis/auth/v3/tenant_access_token/internal', json={'app_id': app_id, 'app_secret': app_secret})
            token_json = token_resp.json()
            tenant_token = str(token_json.get('tenant_access_token') or '').strip()
            if not tenant_token:
                self.last_error = '飞书获取 tenant_access_token 失败'
                return
            headers = {'Authorization': f'Bearer {tenant_token}'}
            content_json = json.dumps({'text': text}, ensure_ascii=False)
            if message_id:
                await client.post(f'{base}/open-apis/im/v1/messages/{message_id}/reply', headers=headers, json={'msg_type': 'text', 'content': content_json})
            elif chat_id:
                await client.post(f'{base}/open-apis/im/v1/messages', params={'receive_id_type': 'chat_id'}, headers=headers, json={'receive_id': chat_id, 'msg_type': 'text', 'content': content_json})
        except Exception:
            self.last_error = '飞书自建应用消息发送失败'

    async def run_ws_session_once(self) -> int:
        ws_url = self.config.ws_url.strip()
        if not ws_url:
            await run_feishu(self)
            return 0
        handled = 0
        async with self._ws_connect(ws_url) as ws:
            async for raw_frame in ws:
                if self._closing:
                    break
                text_frame = raw_frame.decode('utf-8') if isinstance(raw_frame, (bytes, bytearray)) else str(raw_frame)
                try:
                    frame = json.loads(text_frame)
                except Exception:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get('type') == 'ping':
                    await ws.send(json.dumps({'type': 'pong'}))
                    continue
                res = await self.process_event(frame)
                reply_text = res.get('reply', {}).get('text') if isinstance(res.get('reply'), dict) else None
                if reply_text:
                    await ws.send(json.dumps({'code': 0, 'msg': 'ok', 'reply': {'msg_type': 'text', 'text': reply_text}}, ensure_ascii=False))
                handled += 1
        self.last_error = ''
        return handled

    async def _ws_loop(self) -> None:
        backoff = 1.0
        while not self._closing:
            try:
                await self.run_ws_session_once()
                backoff = 1.0
                if not self._closing:
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.last_error = '飞书机器人长连接已断开，稍后自动重连'
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    raise
                backoff = min(30.0, backoff * 2.0)

def feishu_card(title, body, link_url=None, image_key=None):
    elements = []
    if image_key:
        elements.append({'tag': 'img', 'img_key': image_key, 'alt': {'tag': 'plain_text', 'content': title or '海报'}})
    elements.append({'tag': 'div', 'text': {'tag': 'plain_text', 'content': body[:4096]}})
    if link_url:
        elements.append({'tag': 'action', 'actions': [{'tag': 'button', 'text': {'tag': 'plain_text', 'content': '查看详情'}, 'url': link_url, 'type': 'primary'}]})
    return {'config': {'wide_screen_mode': True}, 'header': {'title': {'tag': 'plain_text', 'content': title[:128]}}, 'elements': elements}

def _classify_http_send_failure(err: AppError, status_code: int, *, uncertain_on_200: bool = False) -> AppError:
    err.upstream_status = status_code
    if status_code >= 500 or (200 <= status_code < 300 and status_code != 200) or (300 <= status_code < 400):
        err.delivery_uncertain = True
    elif 400 <= status_code < 500:
        if status_code in {401, 403, 404, 429}:
            err.allow_text_fallback = False
        else:
            err.delivery_uncertain = False
            err.allow_text_fallback = True
    elif uncertain_on_200:
        err.delivery_uncertain = True
    else:
        err.delivery_uncertain = False
        err.allow_text_fallback = True
    return err


@rich_text_fallback
async def send_feishu_bot_message(*, webhook_url: str='', sign_secret: str='', app_id: str='', app_secret: str='', receive_id: str='', receive_id_type: str='open_id', title: str='HyperMS 通知测试', body: str='这是一条来自 HyperMS 的飞书机器人测试消息。', image_url: str | None=None, link_url: str | None=None, api_base: str=DEFAULT_FEISHU_API_BASE, prefer_app_api: bool=False, proxy_url: str | None=None, client: httpx.AsyncClient | None=None, transport: httpx.AsyncBaseTransport | None=None) -> dict[str, Any]:
    clean_webhook = _clean_str(webhook_url, field_name='webhook_url', max_len=2048)
    clean_app_id = _clean_str(app_id, field_name='app_id', max_len=128)
    clean_app_secret = _clean_str(app_secret, field_name='app_secret', max_len=256)
    clean_receive_id = _clean_str(receive_id, field_name='receive_id', max_len=128)
    clean_rid_type = _clean_str(receive_id_type or 'open_id', field_name='receive_id_type', max_len=32) or 'open_id'
    if clean_rid_type not in VALID_FEISHU_RECEIVE_ID_TYPES:
        raise AppError('飞书 receive_id_type 无效', 400, 'ValidationError')
    secrets_list = [s for s in (clean_webhook, clean_app_secret, sign_secret, proxy_url or '') if s]
    full_text = _compose_message(title, body)
    use_webhook = bool(clean_webhook) and (not (prefer_app_api and clean_app_id and clean_app_secret))
    if use_webhook:
        target_url = _validate_http_url(clean_webhook, field_name='feishu.webhook_url')
        webhook_body: dict[str, Any] = {'msg_type': 'text', 'content': {'text': full_text[:4096]}}
        if image_url or link_url:
            webhook_body = {'msg_type': 'interactive', 'card': feishu_card(title, body, link_url)}
        if sign_secret:
            ts = str(int(time.time()))
            string_to_sign = f'{ts}\n{sign_secret}'.encode('utf-8')
            digest = hmac.new(string_to_sign, b'', digestmod=hashlib.sha256).digest()
            webhook_body['timestamp'] = ts
            webhook_body['sign'] = base64.b64encode(digest).decode('ascii')
        async with _open_http_client(timeout=15.0, proxy_url=proxy_url, client=client, transport=transport, secrets=secrets_list) as http:
            try:
                resp = await http.post(target_url, json=webhook_body)
            except httpx.HTTPError as exc:
                detail = sanitize_error_text(exc, secrets=secrets_list)
                err = AppError(f'飞书 Webhook 请求失败：{detail}', 502, 'ExternalServiceError')
                err.delivery_uncertain = True
                raise err from None
        if resp.status_code != 200:
            detail = ''
            try:
                err_data = resp.json()
                if isinstance(err_data, dict):
                    detail = str(err_data.get('msg') or err_data.get('StatusMessage') or '')
            except ValueError:
                detail = ''
            msg = sanitize_error_text(detail or f'HTTP {resp.status_code}', secrets=secrets_list)
            err = AppError(f'飞书 Webhook 发送失败：{msg}', 502, 'ExternalServiceError')
            raise _classify_http_send_failure(err, resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            err = AppError('飞书 Webhook 响应不是有效 JSON，无法确认发送成功', 502, 'ExternalServiceError')
            raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=True) from None
        if not isinstance(data, dict):
            err = AppError('飞书 Webhook 响应格式无效，无法确认发送成功', 502, 'ExternalServiceError')
            raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=True)
        if 'code' in data:
            raw_code = data['code']
        elif 'StatusCode' in data:
            raw_code = data['StatusCode']
        else:
            raw_code = None
        if type(raw_code) is not int or raw_code != 0:
            is_uncertain = type(raw_code) is not int
            err_text = data.get('msg') or data.get('StatusMessage') or (
                f'异常响应码 {raw_code!r}' if raw_code is not None else '缺少业务成功码'
            )
            msg = sanitize_error_text(err_text, secrets=secrets_list)
            err = AppError(f'飞书 Webhook 发送失败：{msg}', 502, 'ExternalServiceError')
            raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=is_uncertain)
        return {'channel': 'feishu_bot', 'ok': True, 'sent': True, 'mode': 'webhook', 'message': '飞书机器人 Webhook 测试消息发送成功'}
    if not clean_app_id or not clean_app_secret:
        raise AppError('飞书机器人未配置自定义 Webhook 或自建应用 App ID / App Secret', 400, 'ValidationError')
    if not clean_receive_id:
        err = AppError('飞书自建应用发送测试需配置 receive_id（如 open_id 或 chat_id）', 400, 'ValidationError')
        err.reason_code = 'missing_chat_id'
        raise err
    base = _validate_http_url(api_base or DEFAULT_FEISHU_API_BASE, field_name='feishu.api_base').rstrip('/')
    async with _open_http_client(timeout=15.0, proxy_url=proxy_url, client=client, transport=transport, secrets=secrets_list) as http:
        try:
            token_resp = await http.post(f'{base}/open-apis/auth/v3/tenant_access_token/internal', json={'app_id': clean_app_id, 'app_secret': clean_app_secret})
        except httpx.HTTPError as exc:
            detail = sanitize_error_text(exc, secrets=secrets_list)
            err = AppError(f'飞书获取 tenant_access_token 网络异常：{detail}', 502, 'ExternalServiceError')
            err.allow_text_fallback = False
            raise err from None
        try:
            token_data = token_resp.json()
        except ValueError:
            token_data = {}
        tenant_token = token_data.get('tenant_access_token') if isinstance(token_data, dict) else None
        t_code = token_data.get('code') if isinstance(token_data, dict) else None
        if token_resp.status_code != 200 or type(t_code) is not int or t_code != 0 or (not isinstance(tenant_token, str)) or (not tenant_token):
            t_msg = sanitize_error_text(token_data.get('msg') if isinstance(token_data, dict) else f'HTTP {token_resp.status_code}', secrets=secrets_list)
            err = AppError(f'飞书获取 tenant_access_token 失败：{t_msg or f"HTTP {token_resp.status_code}"}', 502, 'ExternalServiceError')
            err.upstream_status = token_resp.status_code
            err.allow_text_fallback = False
            raise err
        secrets_list.append(tenant_token)
        card = None
        if image_url or link_url:
            image_key = None
            if image_url:
                content = bytearray()
                try:
                    async with http.stream('GET', image_url, follow_redirects=False) as picture:
                        if picture.status_code != 200:
                            raise ValueError('cover_unavailable')
                        mime = picture.headers.get('content-type', '').split(';')[0]
                        if mime not in ('image/jpeg', 'image/png', 'image/webp'):
                            raise ValueError('cover_type')
                        async for chunk in picture.aiter_bytes():
                            content.extend(chunk)
                            if len(content) > 8 * 1024 * 1024:
                                raise ValueError('cover_limit')
                    uploaded = await http.post(f'{base}/open-apis/im/v1/images', headers={'Authorization': f'Bearer {tenant_token}'}, data={'image_type': 'message'}, files={'image': ('cover', bytes(content), mime)})
                    image_key = uploaded.json().get('data', {}).get('image_key')
                except Exception:
                    image_key = None
            card = feishu_card(title, body, link_url, image_key)
        try:
            msg_resp = await http.post(f'{base}/open-apis/im/v1/messages', params={'receive_id_type': clean_rid_type}, headers={'Authorization': f'Bearer {tenant_token}'}, json={'receive_id': clean_receive_id, 'msg_type': 'interactive' if card else 'text', 'content': json.dumps(card or {'text': full_text[:4096]}, ensure_ascii=False)})
        except httpx.HTTPError as exc:
            detail = sanitize_error_text(exc, secrets=secrets_list)
            err = AppError(f'飞书发送应用消息网络异常：{detail}', 502, 'ExternalServiceError')
            err.delivery_uncertain = True
            raise err from None
    if msg_resp.status_code != 200:
        detail = ''
        try:
            err_data = msg_resp.json()
            if isinstance(err_data, dict):
                detail = str(err_data.get('msg') or err_data.get('StatusMessage') or '')
        except ValueError:
            detail = ''
        m_msg = sanitize_error_text(detail or f'HTTP {msg_resp.status_code}', secrets=secrets_list)
        err = AppError(f'飞书应用消息发送失败：{m_msg}', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, msg_resp.status_code)
    try:
        msg_data = msg_resp.json()
    except ValueError:
        err = AppError('飞书应用消息响应不是有效 JSON，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, msg_resp.status_code, uncertain_on_200=True) from None
    if not isinstance(msg_data, dict):
        err = AppError('飞书应用消息响应格式无效，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, msg_resp.status_code, uncertain_on_200=True)
    if 'code' in msg_data:
        m_code = msg_data['code']
    elif 'StatusCode' in msg_data:
        m_code = msg_data['StatusCode']
    else:
        m_code = None
    if type(m_code) is not int or m_code != 0:
        is_uncertain = type(m_code) is not int
        raw_msg = msg_data.get('msg') or msg_data.get('StatusMessage') or (
            f'异常响应码 {m_code!r}' if m_code is not None else '缺少业务成功码'
        )
        m_msg = sanitize_error_text(raw_msg, secrets=secrets_list)
        err = AppError(f'飞书应用消息发送失败：{m_msg}', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, msg_resp.status_code, uncertain_on_200=is_uncertain)
    inner = msg_data.get('data') if isinstance(msg_data.get('data'), dict) else {}
    return {'channel': 'feishu_bot', 'ok': True, 'sent': True, 'mode': 'app', 'message_id': inner.get('message_id', ''), 'message': '飞书应用机器人测试消息发送成功'}

class Transport:
    def __init__(self, context, config):
        self.context, self.config = context, config

    def create_runtime(self):
        values = self.context.bot_config()
        if values.get('enabled') and values.get('mode') in ('ws','websocket') and not values.get('ws_url'):
            from importlib.util import find_spec
            if find_spec('lark_oapi') is None:
                raise AppError('此消息插件的长连接依赖未安装：lark-oapi==1.8.0',409)
        allowed = {f.name for f in fields(FeishuBotConfig)}
        config = FeishuBotConfig(**{k:v for k,v in values.items() if k in allowed})
        return FeishuBotRuntime(config, self.context.interaction, http_client=self.context.hook('http_client'),
            deduplicator=self.context.deduplicator, ws_connect=self.context.hook('ws_connect'))

    async def send(self, **options):
        self.context.fresh()
        return await send_feishu_bot_message(**options)

    def validate(self, values):
        pass

    async def webhook(self, request, runtime):
        self.context.fresh()
        raw = await request.body()
        if len(raw)>262144:raise AppError('消息回调请求体超限',400)
        return await runtime.handle_webhook(raw,lark_timestamp=request.headers.get('X-Lark-Request-Timestamp',''),lark_nonce=request.headers.get('X-Lark-Request-Nonce',''),lark_signature=request.headers.get('X-Lark-Signature',''))

    async def send_event(self, *, title, body, image_url=None, link_url=None):
        from hms.sdk.v1.messaging import decrypt_optional_secret, read_notification_state, resolve_effective_proxy_url
        from hms.sdk.v1.storage import read_scoped_setting
        app=self.context.app
        with app.state.sessions() as db:state=read_notification_state(db)
        vault=app.state.credential_vault
        values=state['feishu']
        if not values.get('enabled'):return None
        options={k:v for k,v in values.items() if k!='enabled' and not k.endswith('_ciphertext')}
        for field,cipher in values.items():
            if field.endswith('_ciphertext'):
                name=field[:-11]
                options[name]=decrypt_optional_secret(vault,'feishu'+'.'+name,cipher)
        if not options.get('receive_id'):
            remembered=read_scoped_setting(app.state.sessions,'hms.bot.feishu.last_target')
            if isinstance(remembered,dict) and remembered.get('app_id')==options.get('app_id'):
                options['receive_id']=remembered.get('chat_id','');options['receive_id_type']='chat_id'
        options.update(title=title,body=body,image_url=image_url,link_url=link_url,proxy_url=resolve_effective_proxy_url(state,vault),
            client=self.context.http_client or getattr(app.state,'notification_http_client',None),transport=self.context.http_transport or getattr(app.state,'notification_http_transport',None))
        return await self.send(**options)


class MessagingPlugin:
    id = 'feishu-messaging'
    name = '飞书消息接入'
    kind = 'messaging_adapter'
    version = '1.0.0'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ()
    capabilities = ('message_transport',)
    config_fields = ()
    def __init__(self, config=None):self.config=config or {}
    def message_transports(self):return [{'key': 'feishu', 'name': '飞书消息接入', 'capabilities': ['bot', 'notification'], 'webhook_key': 'feishu', 'dependencies': [{'module': 'lark_oapi', 'requirement': 'lark-oapi==1.8.0'}]}]
    def message_adapter(self, key, context):
        if key!='feishu':raise AppError('消息通道不存在',404)
        return Transport(context,self.config)

