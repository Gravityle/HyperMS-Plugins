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

import base64

import hashlib

import hmac

import json

import os

import re

import secrets

import struct

import time

import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAX_WECHAT_XML_BYTES = 65536

PKCS7_BLOCK_SIZE = 32

_FORBIDDEN_XML_DECLARATION_RE = re.compile('<!\\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\\b|<\\?\\s*xml-stylesheet\\b', re.IGNORECASE)

class WeComCryptoError(ValueError):
    """Raised on WeCom signature, cipher, padding, or receive_id verification failure."""

class WeComXmlSecurityError(WeComCryptoError):
    """Raised when incoming XML contains forbidden DTD/ENTITY (XXE) constructs or exceeds bounds."""

def parse_safe_xml_dict(raw_xml: str | bytes) -> dict[str, str]:
    """Parse flat `<xml>...</xml>` payload safely after rejecting any DTD/XXE declarations."""
    if isinstance(raw_xml, bytes):
        if len(raw_xml) > MAX_WECHAT_XML_BYTES:
            raise WeComXmlSecurityError('XML 载荷超出安全大小上限')
        try:
            xml_text = raw_xml.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise WeComXmlSecurityError('XML 编码不是合法的 UTF-8') from exc
    elif isinstance(raw_xml, str):
        if len(raw_xml.encode('utf-8')) > MAX_WECHAT_XML_BYTES:
            raise WeComXmlSecurityError('XML 载荷超出安全大小上限')
        xml_text = raw_xml
    else:
        raise WeComXmlSecurityError('XML 输入类型无效')
    stripped = xml_text.strip()
    if not stripped:
        raise WeComXmlSecurityError('XML 内容为空')
    if _FORBIDDEN_XML_DECLARATION_RE.search(stripped):
        raise WeComXmlSecurityError('安全策略拦截：禁止包含 DOCTYPE 或 ENTITY 外部实体声明')
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError as exc:
        raise WeComCryptoError('XML 语法格式无效') from exc
    if root.tag != 'xml':
        raise WeComCryptoError('XML 根节点必须为 <xml>')
    result: dict[str, str] = {}
    for child in root:
        if isinstance(child.tag, str):
            result[child.tag] = child.text or ''
    return result

def escape_cdata(value: str) -> str:
    return (value or '').replace(']]>', ']]]]><![CDATA[>')

def build_text_reply_xml(*, to_user: str, from_user: str, content: str, create_time: int | None=None) -> str:
    ts = int(time.time()) if create_time is None else int(create_time)
    return f'<xml><ToUserName><![CDATA[{escape_cdata(to_user)}]]></ToUserName><FromUserName><![CDATA[{escape_cdata(from_user)}]]></FromUserName><CreateTime>{ts}</CreateTime><MsgType><![CDATA[text]]></MsgType><Content><![CDATA[{escape_cdata(content)}]]></Content></xml>'

def compute_wecom_signature(token: str, timestamp: str, nonce: str, encrypt_msg: str) -> str:
    parts = [str(token), str(timestamp), str(nonce), str(encrypt_msg)]
    parts.sort()
    joined = ''.join(parts).encode('utf-8')
    return hashlib.sha1(joined).hexdigest()

def pkcs7_pad(data: bytes, block_size: int=PKCS7_BLOCK_SIZE) -> bytes:
    pad_len = block_size - len(data) % block_size
    if pad_len == 0:
        pad_len = block_size
    return data + bytes([pad_len]) * pad_len

def pkcs7_unpad(data: bytes, block_size: int=PKCS7_BLOCK_SIZE) -> bytes:
    if not data:
        raise WeComCryptoError('解密数据为空')
    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_size or pad_len > len(data):
        raise WeComCryptoError('PKCS#7 填充长度非法')
    expected_tail = bytes([pad_len]) * pad_len
    if not hmac.compare_digest(data[-pad_len:], expected_tail):
        raise WeComCryptoError('PKCS#7 填充字节校验失败')
    return data[:-pad_len]

def decode_encoding_aes_key(encoding_aes_key: str) -> bytes:
    cleaned = (encoding_aes_key or '').strip()
    if len(cleaned) != 43 or not re.fullmatch('[A-Za-z0-9+/]{43}', cleaned):
        raise WeComCryptoError('EncodingAESKey 必须为 43 位 Base64 字符')
    try:
        key = base64.b64decode(cleaned + '=')
    except Exception as exc:
        raise WeComCryptoError('EncodingAESKey Base64 解码失败') from exc
    if len(key) != 32:
        raise WeComCryptoError('EncodingAESKey 解码后必须为 32 字节')
    return key

class WeComCrypto:
    """Official Enterprise WeChat WXBizMsgCrypt implementation over `cryptography`."""

    def __init__(self, *, token: str, encoding_aes_key: str, receive_id: str, allow_empty_receive_id: bool=False) -> None:
        clean_token = (token or '').strip()
        if not clean_token:
            raise WeComCryptoError('企业微信回调 Token 不能为空')
        clean_receive_id = (receive_id or '').strip()
        if not clean_receive_id and (not allow_empty_receive_id):
            raise WeComCryptoError('企业微信 CorpID / ReceiveID 不能为空')
        self.token = clean_token
        self.aes_key = decode_encoding_aes_key(encoding_aes_key)
        self.iv = self.aes_key[:16]
        self.receive_id = clean_receive_id
        self.allow_empty_receive_id = allow_empty_receive_id

    def verify_signature(self, msg_signature: str, timestamp: str, nonce: str, encrypt_msg: str) -> None:
        expected = compute_wecom_signature(self.token, timestamp, nonce, encrypt_msg)
        if not hmac.compare_digest(expected, (msg_signature or '').strip().lower()):
            raise WeComCryptoError('企业微信消息签名校验失败')

    def encrypt_plaintext(self, plaintext: str | bytes, *, random_prefix: bytes | None=None) -> str:
        raw_bytes = plaintext.encode('utf-8') if isinstance(plaintext, str) else bytes(plaintext)
        prefix = os.urandom(16) if random_prefix is None else bytes(random_prefix)
        if len(prefix) != 16:
            raise WeComCryptoError('随机前缀必须为 16 字节')
        receive_bytes = self.receive_id.encode('utf-8')
        packed = prefix + struct.pack('>I', len(raw_bytes)) + raw_bytes + receive_bytes
        padded = pkcs7_pad(packed, PKCS7_BLOCK_SIZE)
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.iv))
        encryptor = cipher.encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(ciphertext).decode('ascii')

    def decrypt_ciphertext(self, encrypt_msg: str) -> str:
        try:
            ciphertext = base64.b64decode((encrypt_msg or '').strip(), validate=True)
        except Exception as exc:
            raise WeComCryptoError('密文不是合法的 Base64 编码') from exc
        if not ciphertext or len(ciphertext) % 16 != 0:
            raise WeComCryptoError('密文长度不符合 AES 块大小要求')
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.iv))
        decryptor = cipher.decryptor()
        decrypted = decryptor.update(ciphertext) + decryptor.finalize()
        unpadded = pkcs7_unpad(decrypted, PKCS7_BLOCK_SIZE)
        if len(unpadded) < 20:
            raise WeComCryptoError('解密载荷结构不完整')
        msg_len = struct.unpack('>I', unpadded[16:20])[0]
        if 20 + msg_len > len(unpadded):
            raise WeComCryptoError('解密消息长度字段越界')
        msg_bytes = unpadded[20:20 + msg_len]
        from_receive_id_bytes = unpadded[20 + msg_len:]
        try:
            plaintext = msg_bytes.decode('utf-8')
            from_receive_id = from_receive_id_bytes.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise WeComCryptoError('解密内容不是合法的 UTF-8 文本') from exc
        if self.allow_empty_receive_id and (not self.receive_id):
            pass
        elif not hmac.compare_digest(from_receive_id, self.receive_id):
            if not (self.allow_empty_receive_id and from_receive_id == ''):
                raise WeComCryptoError('ReceiveID / CorpID 校验不匹配')
        return plaintext

    def verify_url(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        self.verify_signature(msg_signature, timestamp, nonce, echostr)
        return self.decrypt_ciphertext(echostr)

    def decrypt_callback_xml(self, *, msg_signature: str, timestamp: str, nonce: str, raw_xml: str | bytes) -> dict[str, str]:
        outer = parse_safe_xml_dict(raw_xml)
        encrypt_msg = outer.get('Encrypt', '')
        if not encrypt_msg:
            raise WeComCryptoError('回调 XML 缺少 <Encrypt> 字段')
        self.verify_signature(msg_signature, timestamp, nonce, encrypt_msg)
        inner_xml = self.decrypt_ciphertext(encrypt_msg)
        return parse_safe_xml_dict(inner_xml)

    def encrypt_reply_xml(self, reply_xml: str, *, timestamp: str | None=None, nonce: str | None=None) -> str:
        ts = str(int(time.time())) if not timestamp else str(timestamp)
        nc = secrets.token_hex(8) if not nonce else str(nonce)
        encrypt_msg = self.encrypt_plaintext(reply_xml)
        signature = compute_wecom_signature(self.token, ts, nc, encrypt_msg)
        return f'<xml><Encrypt><![CDATA[{encrypt_msg}]]></Encrypt><MsgSignature><![CDATA[{signature}]]></MsgSignature><TimeStamp>{escape_cdata(ts)}</TimeStamp><Nonce><![CDATA[{escape_cdata(nc)}]]></Nonce></xml>'

    def encrypt_reply_json(self, payload: dict[str, object], *, timestamp: str | None=None, nonce: str | None=None) -> dict[str, object]:
        ts = str(int(time.time())) if not timestamp else str(timestamp)
        nc = secrets.token_hex(8) if not nonce else str(nonce)
        raw_json = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        encrypt_msg = self.encrypt_plaintext(raw_json)
        signature = compute_wecom_signature(self.token, ts, nc, encrypt_msg)
        return {'encrypt': encrypt_msg, 'msgsignature': signature, 'timestamp': int(ts) if ts.isdigit() else ts, 'nonce': nc}

import asyncio

import threading

from types import SimpleNamespace
from json import JSONDecodeError

from hms.sdk.v1.errors import AppError

class SilentLogger:

    def debug(self, *args, **kwargs):
        pass
    info = warning = warn = error = debug

def wecom_client(bot_id, secret, *, factory=None):
    from aibot import WSClient, WSClientOptions
    return (factory or WSClient)(WSClientOptions(bot_id=bot_id, secret=secret, max_reconnect_attempts=-1, logger=SilentLogger()))

async def close_wecom(client):
    client.disconnect()
    manager = getattr(client, '_ws_manager', None)
    if manager:
        await manager._async_disconnect()

async def connect_wecom(client):
    ready = asyncio.get_running_loop().create_future()

    def authenticated():
        if not ready.done():
            ready.set_result(True)

    def error(*args):
        if not ready.done():
            ready.set_exception(AppError('企微机器人认证或连接失败', 502))
    client.on('authenticated', authenticated)
    client.on('error', error)
    try:
        async with asyncio.timeout(10):
            await client.connect()
            await ready
    finally:
        client.remove_listener('authenticated', authenticated)
        client.remove_listener('error', error)
        if not ready.done():
            ready.cancel()

async def send_wecom(bot_id, secret, chat_id, body, *, factory=None):
    client = wecom_client(bot_id, secret, factory=factory)
    client.on('error', lambda *_: None)
    try:
        await connect_wecom(client)
        try:
            ack = await asyncio.wait_for(client.send_message(chat_id, body), 12)
        except TimeoutError:
            err = AppError('企微机器人请求发送后超时，结果未知，已停止重试以避免重复发送', 502, 'ExternalServiceError')
            err.delivery_uncertain = True
            raise err from None
        ack_errcode = ack.get('errcode') if isinstance(ack, dict) else None
        if not isinstance(ack, dict) or type(ack_errcode) is not int:
            err = AppError('企微机器人未确认发送成功', 502, 'ExternalServiceError')
            err.delivery_uncertain = True
            raise err
        if ack_errcode != 0:
            err = AppError(f'企微机器人发送失败：errcode={ack_errcode}', 502, 'ExternalServiceError')
            err.delivery_uncertain = False
            err.allow_text_fallback = True
            raise err
        return {'ok': True, 'sent': True, 'channel': 'wecom_aibot', 'mode': 'websocket', 'message': '已发送到机器人会话'}
    except asyncio.CancelledError:
        raise
    except AppError:
        raise
    except Exception:
        err = AppError('企微机器人发送失败，请检查会话和连接配置', 502, 'ExternalServiceError')
        err.delivery_uncertain = True
        raise err from None
    finally:
        await close_wecom(client)

async def run_wecom(runtime):
    factory = getattr(runtime.interaction.app.state, 'wecom_sdk_factory', None)
    client = wecom_client(runtime.config.bot_id, runtime.config.secret, factory=factory)
    tasks = set()

    async def handle(frame):
        result = await runtime.process_event_payload(frame.get('body') or {})
        text = (result.get('reply') or {}).get('text')
        if not text:
            return
        if result.get('welcome'):
            await client.reply_welcome(frame, {'msgtype': 'text', 'text': {'content': text}})
            return
        try:
            ack = await asyncio.wait_for(client.send_message(result.get('chat_id') or runtime.last_chat_id, {'msgtype': 'markdown', 'markdown': {'content': text}}), 12)
            if not isinstance(ack, dict) or ack.get('errcode') != 0:
                raise ValueError('not_acknowledged')
        except Exception:
            await asyncio.wait_for(client.reply_stream(frame, secrets.token_hex(8), text, True), 12)

    def enqueue(frame):
        if len(tasks) >= 16 or runtime._closing:
            return
        task = asyncio.create_task(handle(frame))
        tasks.add(task)

        def done(job):
            tasks.discard(job)
            if not job.cancelled() and job.exception():
                runtime.last_error = '企微机器人回复失败'
        task.add_done_callback(done)
    client.on('message', enqueue)
    client.on('event.enter_chat', enqueue)
    client.on('error', lambda *_: setattr(runtime, 'last_error', '企微连接异常，正在重连'))
    try:
        await connect_wecom(client)
        runtime.last_error = ''
        await asyncio.Event().wait()
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*list(tasks), return_exceptions=True)
        await close_wecom(client)

from dataclasses import dataclass

from typing import Any, Callable

import httpx

import websockets

from hms.sdk.v1.bot import BotInteractionEngine, BoundedDeduplicator

@dataclass(slots=True)
class WeComAiBotConfig:
    enabled: bool = False
    mode: str = 'webhook'
    bot_id: str = ''
    token: str = ''
    encoding_aes_key: str = ''
    secret: str = ''
    webhook_url: str = ''
    ws_url: str = ''
    allowed_user_ids: tuple[str, ...] = ()
    proxy_url: str = ''

class WeComAiBotRuntime:
    """Handles WeCom Smart/AI Bot Webhook callbacks and optional WebSocket connection."""

    def __init__(self, config: WeComAiBotConfig, interaction: BotInteractionEngine, *, http_client: httpx.AsyncClient | None=None, ws_connect: Callable[..., Any] | None=None, deduplicator: BoundedDeduplicator | None=None) -> None:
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
        if not self.config.enabled or self.config.mode not in {'websocket', 'ws'} or (not (self.config.ws_url.strip() or (self.config.bot_id.strip() and self.config.secret.strip()))):
            return
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.create_task(self._ws_loop(), name='hms-wecom-aibot-ws')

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

    def _cryptor_or_none(self) -> WeComCrypto | None:
        if self.config.token.strip() and self.config.encoding_aes_key.strip():
            return WeComCrypto(token=self.config.token, encoding_aes_key=self.config.encoding_aes_key, receive_id=self.config.bot_id.strip(), allow_empty_receive_id=True)
        return None

    def verify_webhook_url(self, *, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        if not self.config.enabled:
            raise AppError('企微智能机器人尚未启用', 403, 'BotDisabledError')
        cryptor = self._cryptor_or_none()
        if cryptor is None:
            raise AppError('企微智能机器人尚未配置加解密密钥', 400, 'ConfigurationError')
        try:
            return cryptor.verify_url(msg_signature, timestamp, nonce, echostr)
        except WeComCryptoError as exc:
            raise AppError(f'企微智能机器人 URL 验证失败：{exc}', 401, 'AuthenticationError') from None

    async def handle_webhook(self, raw_body: bytes, *, msg_signature: str='', timestamp: str='', nonce: str='', token_header: str='') -> dict[str, Any]:
        if not self.config.enabled:
            raise AppError('企微智能机器人尚未启用', 403, 'BotDisabledError')
        if len(raw_body) > 262144:
            raise AppError('回调请求体积超出限制', 400, 'ValidationError')
        try:
            outer = json.loads(raw_body.decode('utf-8'))
        except Exception:
            raise AppError('企微智能机器人回调 JSON 无效', 400, 'ValidationError') from None
        if not isinstance(outer, dict):
            raise AppError('企微智能机器人回调载荷必须为 JSON 对象', 400, 'ValidationError')
        cryptor = self._cryptor_or_none()
        encrypted_mode = False
        if cryptor is not None:
            encrypt_field = outer.get('encrypt')
            if not isinstance(encrypt_field, str) or not encrypt_field.strip():
                raise AppError('已启用加密校验但回调缺少 encrypt 字段', 401, 'AuthenticationError')
            try:
                cryptor.verify_signature(msg_signature, timestamp, nonce, encrypt_field)
                decrypted_text = cryptor.decrypt_ciphertext(encrypt_field)
                payload = json.loads(decrypted_text)
            except WeComCryptoError as exc:
                raise AppError(f'企微智能机器人签名或解密失败：{exc}', 401, 'AuthenticationError') from None
            except Exception:
                raise AppError('企微智能机器人解密后 JSON 无效', 400, 'ValidationError') from None
            encrypted_mode = True
        else:
            expected_token = self.config.token.strip()
            if expected_token:
                provided_header = (token_header or '').strip()
                if provided_header:
                    if not hmac.compare_digest(provided_header, expected_token):
                        raise AppError('企微智能机器人 Token 校验失败', 401, 'AuthenticationError')
                elif msg_signature and timestamp and nonce:
                    expected_sig = compute_wecom_signature(expected_token, timestamp, nonce, raw_body.decode('utf-8'))
                    if not hmac.compare_digest(expected_sig, msg_signature.strip().lower()):
                        raise AppError('企微智能机器人签名校验失败', 401, 'AuthenticationError')
                else:
                    raise AppError('缺少企微智能机器人鉴权签名或 Token', 401, 'AuthenticationError')
            payload = outer
        reply_data = await self.process_event_payload(payload)
        if encrypted_mode and cryptor is not None:
            reply_obj = reply_data.get('reply')
            stream_content = str(reply_obj.get('text') or '') if isinstance(reply_obj, dict) else str(reply_data.get('text') or '') if isinstance(reply_data.get('text'), str) else ''
            stream_body = {'msgtype': 'stream', 'stream': {'id': secrets.token_hex(8), 'finish': True, 'content': stream_content}}
            return cryptor.encrypt_reply_json(stream_body, timestamp=timestamp, nonce=nonce)
        return reply_data

    async def process_event_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise AppError('事件载荷格式无效', 400, 'ValidationError')
        msg_id = str(payload.get('msgid') or payload.get('event_id') or '').strip()
        if msg_id and self.deduplicator.seen_or_add(f'aibot:{msg_id}'):
            return {'ok': True, 'duplicate': True, 'msgtype': 'text', 'text': {'content': ''}}
        sender = payload.get('from') if isinstance(payload.get('from'), dict) else {}
        user_id = str(sender.get('userid') or payload.get('user_id') or payload.get('userid') or '').strip()
        chat_id = str(payload.get('chatid') or payload.get('chat_id') or user_id).strip()
        if self.config.allowed_user_ids and user_id not in self.config.allowed_user_ids:
            return {'ok': True, 'ignored': 'unauthorized_user'}
        text_content = ''
        if isinstance(payload.get('text'), dict):
            text_content = str(payload['text'].get('content') or '').strip()
        elif isinstance(payload.get('text'), str):
            text_content = payload['text'].strip()
        elif isinstance(payload.get('content'), str):
            text_content = payload['content'].strip()
        if not text_content:

            def parts(value, depth=0):
                if depth > 6:
                    return []
                if isinstance(value, list):
                    return [text for item in value[:50] for text in parts(item, depth + 1)]
                if not isinstance(value, dict):
                    return []
                found = []
                for key in ('content', 'text', 'title', 'description', 'url', 'mixed', 'msg_item', 'items', 'markdown', 'image', 'voice', 'file'):
                    child = value.get(key)
                    if isinstance(child, str) and child.strip():
                        found.append(child.strip())
                    elif isinstance(child, (dict, list)):
                        found.extend(parts(child, depth + 1))
                return found
            text_content = '\n'.join(dict.fromkeys(parts(payload)))[:8192]
        event = payload.get('event') or {}
        welcome = event == 'enter_chat' or (isinstance(event, dict) and event.get('eventtype') == 'enter_chat')
        if welcome:
            text_content = '/help'
        if not text_content:
            text_content = '/help'
        if chat_id:
            self.last_chat_id = chat_id
            app = getattr(self.interaction, 'app', None)
            if app is not None:
                from hms.sdk.v1.storage import write_scoped_setting
                write_scoped_setting(app.state.sessions, 'hms.bot.wecom.last_target', {'chat_id': chat_id, 'bot_id': self.config.bot_id})
        reply = await self.interaction.handle_message('wecom_aibot', chat_id=chat_id or user_id or 'default', user_id=user_id, text=text_content)
        return {'ok': True, 'welcome': welcome, 'chat_id': chat_id, 'msgtype': 'text', 'text': {'content': reply.text}, 'reply': {'text': reply.text}}

    async def run_ws_session_once(self) -> int:
        """Connect once to `ws_url`, process incoming frames until closed; returns count."""
        ws_url = self.config.ws_url.strip()
        if not ws_url:
            await run_wecom(self)
            return 0
        handled = 0
        pending = {}
        async with self._ws_connect(ws_url) as ws:
            if self.config.bot_id.strip() or self.config.secret.strip():
                subscribe_frame = {'cmd': 'aibot_subscribe', 'headers': {'req_id': secrets.token_hex(8)}, 'body': {'bot_id': self.config.bot_id.strip(), 'secret': self.config.secret.strip()}}
                await ws.send(json.dumps(subscribe_frame, ensure_ascii=False))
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
                ack_id = (frame.get('headers') or {}).get('req_id')
                if ack_id in pending and 'errcode' in frame:
                    original, content = pending.pop(ack_id)
                    if frame['errcode']:
                        await ws.send(json.dumps({'cmd': 'aibot_respond_msg', 'headers': {'req_id': original}, 'body': {'msgtype': 'stream', 'stream': {'id': secrets.token_hex(8), 'finish': True, 'content': content}}}, ensure_ascii=False))
                    continue
                if frame.get('cmd') in {'pong', 'aibot_subscribe_ack'}:
                    continue
                body = frame.get('body') if isinstance(frame.get('body'), dict) else frame
                result = await self.process_event_payload(body)
                reply_text = result.get('reply', {}).get('text') if isinstance(result.get('reply'), dict) else None
                if reply_text:
                    req_id = frame.get('headers', {}).get('req_id') if isinstance(frame.get('headers'), dict) else secrets.token_hex(8)
                    target = result.get('chat_id') or getattr(self, 'last_chat_id', '')
                    if result.get('welcome'):
                        response_frame = {'cmd': 'aibot_respond_welcome_msg', 'headers': {'req_id': req_id}, 'body': {'msgtype': 'text', 'text': {'content': reply_text}}}
                    elif target:
                        active_id = secrets.token_hex(8)
                        pending[active_id] = (req_id, reply_text)
                        if len(pending) > 128:
                            pending.pop(next(iter(pending)))
                        response_frame = {'cmd': 'aibot_send_msg', 'headers': {'req_id': active_id}, 'body': {'chatid': target, 'msgtype': 'markdown', 'markdown': {'content': reply_text}}}
                    else:
                        response_frame = {'cmd': 'aibot_respond_msg', 'headers': {'req_id': req_id}, 'body': {'msgtype': 'stream', 'stream': {'id': secrets.token_hex(8), 'finish': True, 'content': reply_text}}}
                    try:
                        await ws.send(json.dumps(response_frame, ensure_ascii=False))
                    except Exception:
                        await ws.send(json.dumps({'cmd': 'aibot_respond_msg', 'headers': {'req_id': req_id}, 'body': {'msgtype': 'stream', 'stream': {'id': secrets.token_hex(8), 'finish': True, 'content': reply_text}}}, ensure_ascii=False))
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
                self.last_error = '企微智能机器人 WebSocket 连接断开，稍后重连'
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
async def send_wecom_aibot_message(*, webhook_url: str='', bot_id: str='', secret: str='', chat_id: str='', sdk_factory=None, title: str='HyperMS 通知测试', body: str='这是一条来自 HyperMS 的企微智能机器人测试消息。', image_url: str | None=None, link_url: str | None=None, api_base: str=DEFAULT_WECHAT_API_BASE, proxy_url: str | None=None, client: httpx.AsyncClient | None=None, transport: httpx.AsyncBaseTransport | None=None) -> dict[str, Any]:
    clean_webhook = _clean_str(webhook_url, field_name='webhook_url', max_len=2048)
    clean_bot_id = _clean_str(bot_id, field_name='bot_id', max_len=128)
    clean_secret = _clean_str(secret, field_name='secret', max_len=256)
    clean_chat_id = _clean_str(chat_id, field_name='chat_id', max_len=128)
    secrets_list = [s for s in (clean_webhook, clean_secret, proxy_url or '') if s]
    full_text = _compose_message(title, body)
    if clean_webhook:
        target_url = _validate_http_url(clean_webhook, field_name='wecom_aibot.webhook_url')
        mode = 'webhook'
        headers: dict[str, str] = {}
        if image_url and image_url.strip().lower().startswith(('http://', 'https://')):
            clean_img = image_url.strip()
            req_json: dict[str, Any] = {'msgtype': 'news', 'news': {'articles': [{'title': (title or 'HyperMS 通知')[:128], 'description': (body or title or '')[:512], 'url': link_url or clean_img, 'picurl': clean_img}]}}
        else:
            req_json = {'msgtype': 'text', 'text': {'content': full_text[:2048]}}
    else:
        if not clean_bot_id or not clean_secret:
            raise AppError('企微智能机器人未配置 Webhook URL 或 Bot ID / Secret', 400, 'ValidationError')
        if not clean_chat_id:
            err = AppError('企微机器人尚无接收会话，请先向机器人发送一条消息，或配置 chat_id', 400, 'ValidationError')
            err.reason_code = 'missing_chat_id'
            raise err
        if (api_base or DEFAULT_WECHAT_API_BASE).rstrip('/') == DEFAULT_WECHAT_API_BASE:
            message = {'msgtype': 'markdown', 'markdown': {'content': full_text[:4096]}}
            if image_url or link_url:
                card = {'card_type': 'news_notice', 'main_title': {'title': title[:128], 'desc': body[:512]}}
                if image_url:
                    card['card_image'] = {'url': image_url, 'aspect_ratio': 1.5}
                if link_url:
                    card['card_action'] = {'type': 1, 'url': link_url}
                message = {'msgtype': 'template_card', 'template_card': card}
            return await send_wecom(clean_bot_id, clean_secret, clean_chat_id, message, factory=sdk_factory)
        base = _validate_http_url(api_base or DEFAULT_WECHAT_API_BASE, field_name='wecom_aibot.api_base').rstrip('/')
        target_url = f'{base}/cgi-bin/aibot/send'
        mode = 'api'
        headers = {'Authorization': f'Bearer {clean_secret}'}
        req_json = {'bot_id': clean_bot_id, 'chatid': clean_chat_id, 'msgtype': 'text', 'text': {'content': full_text[:2048]}}
    if mode == 'api' and (image_url or link_url):
        card = {'card_type': 'news_notice', 'main_title': {'title': title[:128], 'desc': body[:512]}, 'card_action': {'type': 1, 'url': link_url or image_url}}
        if image_url:
            card['card_image'] = {'url': image_url, 'aspect_ratio': 1.5}
        req_json = {'bot_id': clean_bot_id, 'chatid': clean_chat_id, 'msgtype': 'template_card', 'template_card': card}
    async with _open_http_client(timeout=12.0, proxy_url=proxy_url, client=client, transport=transport, secrets=secrets_list) as http:
        try:
            resp = await http.post(target_url, json=req_json, headers=headers)
        except httpx.HTTPError as exc:
            detail = sanitize_error_text(exc, secrets=secrets_list)
            err = AppError(f'企微智能机器人请求失败：{detail}', 502, 'ExternalServiceError')
            err.delivery_uncertain = True
            raise err from None
    if resp.status_code != 200:
        detail = ''
        try:
            err_data = resp.json()
            if isinstance(err_data, dict):
                detail = str(err_data.get('errmsg') or '')
        except ValueError:
            detail = ''
        errmsg = sanitize_error_text(detail or f'HTTP {resp.status_code}', secrets=secrets_list)
        err = AppError(f'企微智能机器人发送失败：{errmsg}', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code)
    try:
        data = resp.json()
    except ValueError:
        err = AppError('企微智能机器人响应不是有效 JSON，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=True) from None
    if not isinstance(data, dict):
        err = AppError('企微智能机器人响应格式无效，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=True)
    errcode = data.get('errcode')
    if type(errcode) is not int or errcode != 0:
        is_uncertain = 'errcode' not in data or type(errcode) is not int
        err_text = data.get('errmsg') or ('缺少业务成功码 errcode' if 'errcode' not in data else f'errcode={errcode!r}')
        errmsg = sanitize_error_text(err_text, secrets=secrets_list)
        err = AppError(f'企微智能机器人发送失败：{errmsg}', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, resp.status_code, uncertain_on_200=is_uncertain)
    return {'channel': 'wecom_aibot', 'ok': True, 'sent': True, 'mode': mode, 'message': '企微智能机器人测试消息发送成功'}

class Transport:
    def __init__(self, context, config):
        self.context, self.config = context, config

    def create_runtime(self):
        values = self.context.bot_config()
        if values.get('enabled') and values.get('mode') in ('ws','websocket') and not values.get('ws_url'):
            from importlib.util import find_spec
            if find_spec('aibot') is None:
                raise AppError('此消息插件的长连接依赖未安装：wecom-aibot-python-sdk>=1.0.2,<2',409)
        allowed = {f.name for f in fields(WeComAiBotConfig)}
        config = WeComAiBotConfig(**{k:v for k,v in values.items() if k in allowed})
        return WeComAiBotRuntime(config, self.context.interaction, http_client=self.context.hook('http_client'),
            deduplicator=self.context.deduplicator, ws_connect=self.context.hook('ws_connect'))

    async def send(self, **options):
        self.context.fresh()
        return await send_wecom_aibot_message(**options)

    def validate(self, values):
        if values.get('encoding_aes_key') and values['encoding_aes_key']!='********':
            try:decode_encoding_aes_key(values['encoding_aes_key'])
            except WeComCryptoError as error:raise AppError(str(error),400) from None

    async def webhook(self, request, runtime):
        self.context.fresh()
        raw = await request.body()
        if len(raw)>262144:raise AppError('消息回调请求体超限',400)
        params={k:request.query_params.get(k,'') for k in ('msg_signature','timestamp','nonce')}
        if request.method=='GET':return PlainTextResponse(runtime.verify_webhook_url(**params,echostr=request.query_params.get('echostr','')))
        return await runtime.handle_webhook(raw,**params,token_header=request.headers.get('X-WeCom-Bot-Token',''))

    async def send_event(self, *, title, body, image_url=None, link_url=None):
        from hms.sdk.v1.messaging import decrypt_optional_secret, read_notification_state, resolve_effective_proxy_url
        from hms.sdk.v1.storage import read_scoped_setting
        app=self.context.app
        with app.state.sessions() as db:state=read_notification_state(db)
        vault=app.state.credential_vault
        values=state['wecom_aibot']
        if not values.get('enabled'):return None
        options={k:v for k,v in values.items() if k!='enabled' and not k.endswith('_ciphertext')}
        for field,cipher in values.items():
            if field.endswith('_ciphertext'):
                name=field[:-11]
                options[name]=decrypt_optional_secret(vault,'wecom_aibot'+'.'+name,cipher)
        if not options.get('chat_id'):
            remembered=read_scoped_setting(app.state.sessions,'hms.bot.wecom.last_target')
            if isinstance(remembered,dict) and remembered.get('bot_id')==options.get('bot_id'):options['chat_id']=remembered.get('chat_id','')
        options['sdk_factory']=getattr(app.state,'wecom_sdk_factory',None)
        options.update(title=title,body=body,image_url=image_url,link_url=link_url,proxy_url=resolve_effective_proxy_url(state,vault),
            client=self.context.http_client or getattr(app.state,'notification_http_client',None),transport=self.context.http_transport or getattr(app.state,'notification_http_transport',None))
        return await self.send(**options)


class MessagingPlugin:
    id = 'wecom-aibot-messaging'
    name = '企业微信智能机器人消息接入'
    kind = 'messaging_adapter'
    version = '1.0.0'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ()
    capabilities = ('message_transport',)
    config_fields = ()
    def __init__(self, config=None):self.config=config or {}
    def message_transports(self):return [{'key': 'wecom_aibot', 'name': '企业微信智能机器人消息接入', 'capabilities': ['bot', 'notification'], 'webhook_key': 'wecom-aibot', 'dependencies': [{'module': 'aibot', 'requirement': 'wecom-aibot-python-sdk>=1.0.2,<2'}]}]
    def message_adapter(self, key, context):
        if key!='wecom_aibot':raise AppError('消息通道不存在',404)
        return Transport(context,self.config)

