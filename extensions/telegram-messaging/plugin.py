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

from dataclasses import dataclass

import hmac

from typing import Any, Callable

import httpx

from hms.sdk.v1.bot import BotInteractionEngine, BotReply, BoundedDeduplicator
from hms.sdk.v1.errors import AppError

@dataclass(slots=True)
class TelegramBotConfig:
    enabled: bool = False
    mode: str = 'webhook'
    bot_token: str = ''
    webhook_secret: str = ''
    allowed_chat_ids: tuple[str, ...] = ()
    allowed_user_ids: tuple[str, ...] = ()
    api_base: str = 'https://api.telegram.org'
    proxy_url: str = ''
    poll_timeout_seconds: int = 15

class TelegramBotRuntime:
    """Manages Telegram webhook dispatch, outbound Bot API calls, and optional polling."""

    def __init__(self, config: TelegramBotConfig, interaction: BotInteractionEngine, *, http_client: httpx.AsyncClient | None=None, client_factory: Callable[[], httpx.AsyncClient] | None=None, deduplicator: BoundedDeduplicator | None=None) -> None:
        self.config = config
        self.interaction = interaction
        self._injected_client = http_client
        self._client_factory = client_factory
        self._owned_client: httpx.AsyncClient | None = None
        self.deduplicator = deduplicator if deduplicator is not None else BoundedDeduplicator()
        self._poll_task: asyncio.Task[None] | None = None
        self._closing = False
        self._offset: int | None = None
        self.last_error: str = ''
        self._commands_task = None

    @property
    def polling_active(self) -> bool:
        return self._poll_task is not None and (not self._poll_task.done())

    def start(self) -> None:
        """Start background polling ONLY when explicitly enabled in polling mode with a token."""
        self._closing = False
        if self.config.enabled and self.config.bot_token.strip():
            if self._commands_task is None or self._commands_task.done():
                self._commands_task = asyncio.create_task(self.register_commands())
        if not self.config.enabled or self.config.mode != 'polling' or (not self.config.bot_token.strip()):
            return
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._polling_loop(), name='hms-telegram-bot-polling')

    async def aclose(self) -> None:
        self._closing = True
        if self._commands_task:
            self._commands_task.cancel()
            await asyncio.gather(self._commands_task, return_exceptions=True)
        task = self._poll_task
        self._poll_task = None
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
            if self._client_factory is not None:
                self._owned_client = self._client_factory()
            else:
                proxy = self.config.proxy_url.strip() or None
                self._owned_client = httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=10.0), proxy=proxy, follow_redirects=False)
        return self._owned_client

    def _api_url(self, method: str) -> str:
        base = (self.config.api_base or 'https://api.telegram.org').rstrip('/')
        return f'{base}/bot{self.config.bot_token.strip()}/{method}'

    def _is_authorized(self, chat_id: str, user_id: str) -> bool:
        if self.config.allowed_chat_ids and chat_id not in self.config.allowed_chat_ids:
            return False
        if self.config.allowed_user_ids and user_id not in self.config.allowed_user_ids:
            return False
        return True

    async def handle_webhook(self, update: dict[str, Any], *, secret_header: str | None=None) -> dict[str, Any]:
        if not self.config.enabled:
            raise AppError('Telegram 机器人尚未启用', 403, 'BotDisabledError')
        expected_secret = self.config.webhook_secret.strip()
        if expected_secret:
            provided = (secret_header or '').strip()
            if not provided or not hmac.compare_digest(provided, expected_secret):
                raise AppError('Telegram Webhook 密钥校验失败', 401, 'AuthenticationError')
        return await self.process_update(update)

    async def process_update(self, update: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(update, dict):
            raise AppError('Telegram Update 格式无效', 400, 'ValidationError')
        update_id = update.get('update_id')
        if update_id is not None:
            if self.deduplicator.seen_or_add(f'tg:{update_id}'):
                return {'ok': True, 'duplicate': True}
        callback_query = update.get('callback_query')
        if isinstance(callback_query, dict):
            return await self._process_callback_query(callback_query)
        message = update.get('message') or update.get('edited_message')
        if isinstance(message, dict):
            return await self._process_message(message)
        return {'ok': True, 'ignored': 'unsupported_update'}

    async def _process_message(self, message: dict[str, Any]) -> dict[str, Any]:
        chat = message.get('chat') if isinstance(message.get('chat'), dict) else {}
        sender = message.get('from') if isinstance(message.get('from'), dict) else {}
        chat_id = str(chat.get('id', '')).strip()
        user_id = str(sender.get('id', '')).strip()
        if not chat_id:
            return {'ok': True, 'ignored': 'missing_chat_id'}
        if not self._is_authorized(chat_id, user_id):
            return {'ok': True, 'ignored': 'unauthorized_actor'}
        text = str(message.get('text') or message.get('caption') or '').strip()
        if not text:
            return {'ok': True, 'ignored': 'empty_text'}
        reply = await self.interaction.handle_message('telegram', chat_id=chat_id, user_id=user_id, text=text)
        await self._send_reply_message(chat_id=chat_id, reply=reply)
        out: dict[str, Any] = {'ok': True, 'reply': {'text': reply.text}}
        if reply.inline_keyboard is not None:
            out['reply']['reply_markup'] = {'inline_keyboard': reply.inline_keyboard}
        return out

    async def _process_callback_query(self, callback_query: dict[str, Any]) -> dict[str, Any]:
        cb_id = str(callback_query.get('id') or '').strip()
        sender = callback_query.get('from') if isinstance(callback_query.get('from'), dict) else {}
        msg = callback_query.get('message') if isinstance(callback_query.get('message'), dict) else {}
        chat = msg.get('chat') if isinstance(msg.get('chat'), dict) else {}
        user_id = str(sender.get('id', '')).strip()
        chat_id = str(chat.get('id') or user_id).strip()
        message_id = msg.get('message_id')
        data = str(callback_query.get('data') or '').strip()
        if not self._is_authorized(chat_id, user_id):
            if cb_id and self.config.bot_token.strip():
                await self._answer_callback_query(cb_id, '当前会话不在允许的白名单中')
            return {'ok': True, 'ignored': 'unauthorized_actor'}
        reply = await self.interaction.handle_callback('telegram', chat_id=chat_id, user_id=user_id, data=data)
        if cb_id and self.config.bot_token.strip():
            await self._answer_callback_query(cb_id, reply.callback_toast or '已处理')
        if chat_id and self.config.bot_token.strip():
            if reply.edit_message and isinstance(message_id, int):
                edited = await self._edit_reply_message(chat_id=chat_id, message_id=message_id, reply=reply)
                if not edited:
                    await self._send_reply_message(chat_id=chat_id, reply=reply)
            else:
                await self._send_reply_message(chat_id=chat_id, reply=reply)
        out: dict[str, Any] = {'ok': True, 'callback_answered': bool(cb_id), 'reply': {'text': reply.text}}
        if reply.inline_keyboard is not None:
            out['reply']['reply_markup'] = {'inline_keyboard': reply.inline_keyboard}
        return out

    async def register_commands(self):
        from hms.sdk.v1.bot import BOT_COMMANDS_METADATA
        try:
            response = await self._get_client().post(self._api_url('setMyCommands'), json={'commands': [{'command': item['command'].lstrip('/'), 'description': item['description'][:256]} for item in BOT_COMMANDS_METADATA]})
            if response.status_code >= 400 or not response.json().get('ok'):
                self.last_error = 'Telegram 指令菜单注册失败'
        except Exception:
            self.last_error = 'Telegram 指令菜单注册失败'

    async def _send_reply_message(self, *, chat_id: str, reply: BotReply) -> None:
        if not self.config.bot_token.strip():
            return
        payload: dict[str, Any] = {'chat_id': int(chat_id) if chat_id.lstrip('-').isdigit() else chat_id, 'text': reply.text}
        if reply.inline_keyboard is not None:
            payload['reply_markup'] = {'inline_keyboard': reply.inline_keyboard}
        try:
            client = self._get_client()
            if reply.image_url:
                try:
                    rich = {'chat_id': payload['chat_id'], 'photo': reply.image_url, 'caption': reply.text[:1024]}
                    if 'reply_markup' in payload:
                        rich['reply_markup'] = payload['reply_markup']
                    response = await client.post(self._api_url('sendPhoto'), json=rich)
                    if response.status_code < 400 and response.json().get('ok'):
                        return
                except Exception:
                    pass
            resp = await client.post(self._api_url('sendMessage'), json=payload)
            if resp.status_code >= 400:
                self.last_error = f'Telegram sendMessage HTTP {resp.status_code}'
        except Exception:
            self.last_error = 'Telegram sendMessage 请求失败'

    async def _edit_reply_message(self, *, chat_id: str, message_id: int, reply: BotReply) -> bool:
        if not self.config.bot_token.strip():
            return False
        payload: dict[str, Any] = {'chat_id': int(chat_id) if chat_id.lstrip('-').isdigit() else chat_id, 'message_id': message_id, 'text': reply.text}
        if reply.inline_keyboard is not None:
            payload['reply_markup'] = {'inline_keyboard': reply.inline_keyboard}
        try:
            client = self._get_client()
            resp = await client.post(self._api_url('editMessageText'), json=payload)
            return resp.status_code < 400
        except Exception:
            return False

    async def _answer_callback_query(self, callback_query_id: str, text: str) -> None:
        if not self.config.bot_token.strip():
            return
        payload = {'callback_query_id': callback_query_id, 'text': text[:180]}
        try:
            client = self._get_client()
            await client.post(self._api_url('answerCallbackQuery'), json=payload)
        except Exception:
            self.last_error = 'Telegram answerCallbackQuery 请求失败'

    async def poll_once(self) -> int:
        """Fetch and process one batch of updates via `getUpdates`; returns count processed."""
        if not self.config.bot_token.strip():
            return 0
        params: dict[str, Any] = {'timeout': max(0, min(50, int(self.config.poll_timeout_seconds))), 'allowed_updates': ['message', 'edited_message', 'callback_query']}
        if self._offset is not None:
            params['offset'] = self._offset
        client = self._get_client()
        resp = await client.get(self._api_url('getUpdates'), params=params)
        if resp.status_code >= 400:
            self.last_error = f'Telegram getUpdates HTTP {resp.status_code}'
            return 0
        data = resp.json()
        if not isinstance(data, dict) or not data.get('ok'):
            self.last_error = 'Telegram getUpdates 返回非成功状态'
            return 0
        results = data.get('result')
        if not isinstance(results, list):
            return 0
        processed = 0
        for item in results:
            if not isinstance(item, dict):
                continue
            uid = item.get('update_id')
            if isinstance(uid, int):
                self._offset = max(self._offset or 0, uid + 1)
            await self.process_update(item)
            processed += 1
        self.last_error = ''
        return processed

    async def _polling_loop(self) -> None:
        backoff = 1.0
        while not self._closing:
            try:
                processed = await self.poll_once()
                backoff = 1.0
                if not self._closing:
                    await asyncio.sleep(0.05 if processed == 0 else 0)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.last_error = 'Telegram 长轮询连接异常，稍后自动重试'
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    raise
                backoff = min(30.0, backoff * 2.0)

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
async def send_telegram_message(*, bot_token: str, chat_id: str, title: str='HyperMS 通知测试', body: str='这是一条来自 HyperMS 的 Telegram 通道测试消息。', image_url: str | None=None, link_url: str | None=None, api_base: str=DEFAULT_TELEGRAM_API_BASE, proxy_url: str | None=None, client: httpx.AsyncClient | None=None, transport: httpx.AsyncBaseTransport | None=None) -> dict[str, Any]:
    token = _clean_str(bot_token, field_name='bot_token', max_len=256)
    target_chat = _clean_str(str(chat_id or ''), field_name='chat_id', max_len=128)
    if not token:
        raise AppError('Telegram Bot Token 未配置', 400, 'ValidationError')
    if not target_chat:
        raise AppError('Telegram Chat ID 未配置', 400, 'ValidationError')
    base = _validate_http_url(api_base or DEFAULT_TELEGRAM_API_BASE, field_name='telegram.api_base').rstrip('/')
    full_text = _compose_message(title, body)
    secrets = (token, proxy_url or '')
    if image_url and image_url.strip().lower().startswith(('http://', 'https://')):
        endpoint = f'{base}/bot{token}/sendPhoto'
        req_json: dict[str, Any] = {'chat_id': target_chat, 'photo': image_url.strip(), 'caption': full_text[:1024]}
    else:
        endpoint = f'{base}/bot{token}/sendMessage'
        req_json = {'chat_id': target_chat, 'text': full_text[:4096], 'disable_web_page_preview': True}
    if link_url:
        req_json['reply_markup'] = {'inline_keyboard': [[{'text': '查看详情', 'url': link_url}]]}
    async with _open_http_client(timeout=20.0, proxy_url=proxy_url, client=client, transport=transport, secrets=secrets) as http:
        last_exc: Exception | None = None
        resp: httpx.Response | None = None
        for attempt in range(2):
            try:
                resp = await http.post(endpoint, json=req_json)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.05)
                    continue
            except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError, httpx.ReadError) as exc:
                detail = sanitize_error_text(exc, secrets=secrets)
                err = AppError(f'Telegram 请求发送后结果未知，已停止重试以避免重复发送：{detail}', 502, 'ExternalServiceError')
                err.delivery_uncertain = True
                raise err from None
            except httpx.TransportError as exc:
                detail = sanitize_error_text(exc, secrets=secrets)
                err = AppError(f'Telegram 请求发送后传输异常，结果未知，已停止重试：{detail}', 502, 'ExternalServiceError')
                err.delivery_uncertain = True
                raise err from None
        if resp is None:
            detail = sanitize_error_text(last_exc, secrets=secrets)
            raise AppError(f'Telegram 请求网络失败：{detail}', 502, 'ExternalServiceError')
    if resp.status_code != 200:
        detail = ''
        try:
            err_data = resp.json()
            if isinstance(err_data, dict):
                detail = str(err_data.get('description') or '')
        except ValueError:
            detail = ''
        desc = sanitize_error_text(detail or f'HTTP {resp.status_code}', secrets=secrets)
        err = AppError(f"Telegram 消息发送失败：{desc or f'HTTP {resp.status_code}'}", 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code)
    try:
        data = resp.json()
    except ValueError:
        err = AppError('Telegram 响应不是有效 JSON，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=True) from None
    if not isinstance(data, dict):
        err = AppError('Telegram 响应格式无效，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=True)
    ok_val = data.get('ok')
    if ok_val is not True:
        is_uncertain = type(ok_val) is not bool
        raw_desc = data.get('description') or ('缺少业务成功码 ok' if is_uncertain else f'ok={ok_val!r}')
        desc = sanitize_error_text(raw_desc, secrets=secrets)
        err = AppError(f"Telegram 消息发送失败：{desc or f'HTTP {resp.status_code}'}", 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=is_uncertain)
    result_obj = data.get('result') if isinstance(data.get('result'), dict) else {}
    return {'channel': 'telegram', 'ok': True, 'sent': True, 'chat_id': target_chat, 'message_id': result_obj.get('message_id'), 'message': 'Telegram 测试消息发送成功'}

class Transport:
    def __init__(self, context, config):
        self.context, self.config = context, config

    def create_runtime(self):
        values = self.context.bot_config()
        allowed = {f.name for f in fields(TelegramBotConfig)}
        config = TelegramBotConfig(**{k:v for k,v in values.items() if k in allowed})
        return TelegramBotRuntime(config, self.context.interaction, http_client=self.context.hook('http_client'),
            deduplicator=self.context.deduplicator)

    async def send(self, **options):
        self.context.fresh()
        return await send_telegram_message(**options)

    def validate(self, values):
        pass

    async def webhook(self, request, runtime):
        self.context.fresh()
        raw = await request.body()
        if len(raw)>262144:raise AppError('消息回调请求体超限',400)
        try:payload=json.loads(raw)
        except ValueError:raise AppError('消息回调 JSON 无效',400) from None
        return await runtime.handle_webhook(payload,secret_header=request.headers.get('X-Telegram-Bot-Api-Secret-Token'))

    async def send_event(self, *, title, body, image_url=None, link_url=None):
        from hms.sdk.v1.messaging import decrypt_optional_secret, read_notification_state, resolve_effective_proxy_url
        app=self.context.app
        with app.state.sessions() as db:state=read_notification_state(db)
        vault=app.state.credential_vault
        values=state['telegram']
        if not values.get('enabled'):return None
        options={k:v for k,v in values.items() if k!='enabled' and not k.endswith('_ciphertext')}
        for field,cipher in values.items():
            if field.endswith('_ciphertext'):
                name=field[:-11]
                options[name]=decrypt_optional_secret(vault,'telegram'+'.'+name,cipher)
        options.update(title=title,body=body,image_url=image_url,link_url=link_url,proxy_url=resolve_effective_proxy_url(state,vault),
            client=self.context.http_client or getattr(app.state,'notification_http_client',None),transport=self.context.http_transport or getattr(app.state,'notification_http_transport',None))
        return await self.send(**options)


class MessagingPlugin:
    id = 'telegram-messaging'
    name = 'Telegram 消息接入'
    kind = 'messaging_adapter'
    version = '1.0.0'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ()
    capabilities = ('message_transport',)
    config_fields = ()
    def __init__(self, config=None):self.config=config or {}
    def message_transports(self):return [{'key': 'telegram', 'name': 'Telegram 消息接入', 'capabilities': ['bot', 'notification'], 'webhook_key': 'telegram', 'dependencies': []}]
    def message_adapter(self, key, context):
        if key!='telegram':raise AppError('消息通道不存在',404)
        return Transport(context,self.config)

