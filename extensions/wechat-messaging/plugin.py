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

from dataclasses import dataclass

from typing import Any, Callable

import httpx

import websockets

from hms.sdk.v1.bot import BotInteractionEngine, BoundedDeduplicator
from hms.sdk.v1.errors import AppError

@dataclass(slots=True)
class WeComAppConfig:
    enabled: bool = False
    corpid: str = ''
    agentid: str = ''
    secret: str = ''
    token: str = ''
    encoding_aes_key: str = ''
    allowed_user_ids: tuple[str, ...] = ()
    api_base: str = 'https://qyapi.weixin.qq.com'
    proxy_url: str = ''

class WeComAppRuntime:
    """Handles Enterprise WeChat self-built app URL verification and encrypted XML callbacks."""

    def __init__(self, config: WeComAppConfig, interaction: BotInteractionEngine, *, http_client: httpx.AsyncClient | None=None, deduplicator: BoundedDeduplicator | None=None) -> None:
        self.config = config
        self.interaction = interaction
        self._injected_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self.deduplicator = deduplicator if deduplicator is not None else BoundedDeduplicator()
        self.last_error: str = ''

    def _cryptor(self) -> WeComCrypto:
        if not self.config.enabled:
            raise AppError('企业微信应用机器人尚未启用', 403, 'BotDisabledError')
        if not self.config.token.strip() or not self.config.encoding_aes_key.strip() or (not self.config.corpid.strip()):
            raise AppError('企业微信应用尚未完成 Token / EncodingAESKey / CorpID 配置', 400, 'ConfigurationError')
        try:
            return WeComCrypto(token=self.config.token, encoding_aes_key=self.config.encoding_aes_key, receive_id=self.config.corpid)
        except WeComCryptoError as exc:
            raise AppError(str(exc), 400, 'ConfigurationError') from None

    def verify_webhook_url(self, *, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        cryptor = self._cryptor()
        try:
            return cryptor.verify_url(msg_signature, timestamp, nonce, echostr)
        except WeComCryptoError as exc:
            raise AppError(f'企业微信回调 URL 验证失败：{exc}', 401, 'AuthenticationError') from None

    async def handle_webhook_xml(self, *, msg_signature: str, timestamp: str, nonce: str, raw_xml: bytes | str) -> tuple[str, str]:
        cryptor = self._cryptor()
        try:
            msg = cryptor.decrypt_callback_xml(msg_signature=msg_signature, timestamp=timestamp, nonce=nonce, raw_xml=raw_xml)
        except WeComXmlSecurityError as exc:
            raise AppError(str(exc), 400, 'XmlSecurityError') from None
        except WeComCryptoError as exc:
            raise AppError(f'企业微信消息解密失败：{exc}', 401, 'AuthenticationError') from None
        msg_id = str(msg.get('MsgId') or '').strip()
        if msg_id and self.deduplicator.seen_or_add(f'wecom:{msg_id}'):
            return ('success', 'text/plain; charset=utf-8')
        from_user = str(msg.get('FromUserName') or '').strip()
        to_user = str(msg.get('ToUserName') or self.config.corpid).strip()
        if not from_user:
            return ('success', 'text/plain; charset=utf-8')
        if self.config.allowed_user_ids and from_user not in self.config.allowed_user_ids:
            return ('success', 'text/plain; charset=utf-8')
        msg_type = str(msg.get('MsgType') or '').strip().lower()
        if msg_type == 'text':
            content = str(msg.get('Content') or '').strip()
        elif msg_type == 'event':
            event_name = str(msg.get('Event') or '').strip().lower()
            event_key = str(msg.get('EventKey') or '').strip()
            if event_name in {'click'} and event_key:
                content = event_key
            elif event_name in {'subscribe', 'enter_agent'}:
                content = '/help'
            else:
                return ('success', 'text/plain; charset=utf-8')
        else:
            return ('success', 'text/plain; charset=utf-8')
        reply = await self.interaction.handle_message('wechat', chat_id=from_user, user_id=from_user, text=content)
        reply_xml = build_text_reply_xml(to_user=from_user, from_user=to_user, content=reply.text)
        from urllib.parse import urlsplit
        if reply.image_url and reply.link_url and (urlsplit(reply.link_url).scheme in ('http', 'https')):
            import xml.etree.ElementTree as ET
            root = ET.Element('xml')
            for key, value in [('ToUserName', from_user), ('FromUserName', to_user), ('CreateTime', str(int(time.time()))), ('MsgType', 'news'), ('ArticleCount', '1')]:
                ET.SubElement(root, key).text = value
            item = ET.SubElement(ET.SubElement(root, 'Articles'), 'item')
            for key, value in [('Title', reply.text.split('\n')[0][:128]), ('Description', reply.text[:512]), ('PicUrl', reply.image_url), ('Url', reply.link_url)]:
                ET.SubElement(item, key).text = value
            reply_xml = ET.tostring(root, encoding='unicode')
        encrypted_reply = cryptor.encrypt_reply_xml(reply_xml, timestamp=timestamp, nonce=nonce)
        return (encrypted_reply, 'application/xml; charset=utf-8')

    async def aclose(self) -> None:
        owned = self._owned_client
        self._owned_client = None
        if owned is not None:
            await owned.aclose()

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
async def send_wechat_app_message(*, corpid: str, appid: str, secret: str, touser: str='@all', title: str='HyperMS 通知测试', body: str='这是一条来自 HyperMS 的企业微信应用测试消息。', image_url: str | None=None, link_url: str | None=None, api_base: str=DEFAULT_WECHAT_API_BASE, proxy_url: str | None=None, client: httpx.AsyncClient | None=None, transport: httpx.AsyncBaseTransport | None=None) -> dict[str, Any]:
    cid = _clean_str(corpid, field_name='corpid', max_len=128)
    aid = _clean_str(str(appid or ''), field_name='appid', max_len=128)
    sec = _clean_str(secret, field_name='secret', max_len=256)
    target_user = _clean_str(touser or '@all', field_name='touser', max_len=256) or '@all'
    if not cid or not aid or (not sec):
        raise AppError('企业微信应用配置不完整，请填写 corpid、appid 与 secret', 400, 'ValidationError')
    base = _validate_http_url(api_base or DEFAULT_WECHAT_API_BASE, field_name='wechat.api_base').rstrip('/')
    secrets_list = [sec, proxy_url or '']
    async with _open_http_client(timeout=15.0, proxy_url=proxy_url, client=client, transport=transport, secrets=secrets_list) as http:
        try:
            token_resp = await http.get(f'{base}/cgi-bin/gettoken', params={'corpid': cid, 'corpsecret': sec})
        except httpx.HTTPError as exc:
            detail = sanitize_error_text(exc, secrets=secrets_list)
            err = AppError(f'企业微信获取 access_token 网络异常：{detail}', 502, 'ExternalServiceError')
            err.allow_text_fallback = False
            raise err from None
        if token_resp.status_code != 200:
            detail = ''
            try:
                err_data = token_resp.json()
                if isinstance(err_data, dict):
                    detail = str(err_data.get('errmsg') or '')
            except ValueError:
                detail = ''
            errmsg = sanitize_error_text(detail or f'HTTP {token_resp.status_code}', secrets=secrets_list)
            err = AppError(f'企业微信获取 access_token 失败：{errmsg}', 502, 'ExternalServiceError')
            err.upstream_status = token_resp.status_code
            err.allow_text_fallback = False
            raise err
        try:
            token_data = token_resp.json()
        except ValueError:
            err = AppError('企业微信获取 access_token 响应不是有效 JSON', 502, 'ExternalServiceError')
            err.upstream_status = token_resp.status_code
            err.allow_text_fallback = False
            raise err from None
        if not isinstance(token_data, dict):
            err = AppError('企业微信获取 access_token 响应格式无效', 502, 'ExternalServiceError')
            err.upstream_status = token_resp.status_code
            err.allow_text_fallback = False
            raise err
        access_token = token_data.get('access_token')
        errcode = token_data.get('errcode')
        if type(errcode) is not int or errcode != 0 or not isinstance(access_token, str) or not access_token:
            err_text = token_data.get('errmsg') or ('缺少业务成功码 errcode' if 'errcode' not in token_data else f'errcode={errcode!r}')
            errmsg = sanitize_error_text(err_text, secrets=secrets_list)
            err = AppError(f'企业微信获取 access_token 失败：{errmsg}', 502, 'ExternalServiceError')
            err.upstream_status = token_resp.status_code
            err.allow_text_fallback = False
            raise err
        secrets_list.append(access_token)
        agent_id: int | str = int(aid) if aid.isdigit() else aid
        if image_url and image_url.strip().lower().startswith(('http://', 'https://')):
            clean_img = image_url.strip()
            send_payload: dict[str, Any] = {'touser': target_user, 'msgtype': 'news', 'agentid': agent_id, 'news': {'articles': [{'title': (title or 'HyperMS 通知')[:128], 'description': (body or title or '')[:512], 'url': link_url or clean_img, 'picurl': clean_img}]}}
        else:
            send_payload = {'touser': target_user, 'msgtype': 'text', 'agentid': agent_id, 'text': {'content': _compose_message(title, body)[:2048]}, 'safe': 0}
        try:
            send_resp = await http.post(f'{base}/cgi-bin/message/send', params={'access_token': access_token}, json=send_payload)
        except httpx.HTTPError as exc:
            detail = sanitize_error_text(exc, secrets=secrets_list)
            err = AppError(f'企业微信消息推送网络异常：{detail}', 502, 'ExternalServiceError')
            err.delivery_uncertain = True
            raise err from None
    if send_resp.status_code != 200:
        detail = ''
        try:
            err_data = send_resp.json()
            if isinstance(err_data, dict):
                detail = str(err_data.get('errmsg') or '')
        except ValueError:
            detail = ''
        errmsg = sanitize_error_text(detail or f'HTTP {send_resp.status_code}', secrets=secrets_list)
        err = AppError(f'企业微信消息发送失败：{errmsg}', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, send_resp.status_code)
    try:
        send_data = send_resp.json()
    except ValueError:
        err = AppError('企业微信消息发送响应不是有效 JSON，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, send_resp.status_code, uncertain_on_200=True) from None
    if not isinstance(send_data, dict):
        err = AppError('企业微信消息发送响应格式无效，无法确认发送成功', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, send_resp.status_code, uncertain_on_200=True)
    send_errcode = send_data.get('errcode')
    if type(send_errcode) is not int or send_errcode != 0:
        is_uncertain = 'errcode' not in send_data or type(send_errcode) is not int
        err_text = send_data.get('errmsg') or ('缺少业务成功码 errcode' if 'errcode' not in send_data else f'errcode={send_errcode!r}')
        errmsg = sanitize_error_text(err_text, secrets=secrets_list)
        err = AppError(f'企业微信消息发送失败：{errmsg}', 502, 'ExternalServiceError')
        raise _classify_http_send_failure(err, send_resp.status_code, uncertain_on_200=is_uncertain)
    return {'channel': 'wechat', 'ok': True, 'sent': True, 'touser': target_user, 'msgid': send_data.get('msgid', '') if isinstance(send_data, dict) else '', 'message': '企业微信应用测试消息发送成功'}

class Transport:
    def __init__(self, context, config):
        self.context, self.config = context, config

    def create_runtime(self):
        values = self.context.bot_config()
        values['agentid']=values.pop('appid','')
        allowed = {f.name for f in fields(WeComAppConfig)}
        config = WeComAppConfig(**{k:v for k,v in values.items() if k in allowed})
        return WeComAppRuntime(config, self.context.interaction, http_client=self.context.hook('http_client'),
            deduplicator=self.context.deduplicator)

    async def send(self, **options):
        self.context.fresh()
        return await send_wechat_app_message(**options)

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
        content,media_type=await runtime.handle_webhook_xml(**params,raw_xml=raw)
        return Response(content,media_type=media_type)

    async def send_event(self, *, title, body, image_url=None, link_url=None):
        from hms.sdk.v1.messaging import decrypt_optional_secret, read_notification_state, resolve_effective_proxy_url
        app=self.context.app
        with app.state.sessions() as db:state=read_notification_state(db)
        vault=app.state.credential_vault
        values=state['wechat']
        if not values.get('enabled'):return None
        options={k:v for k,v in values.items() if k!='enabled' and not k.endswith('_ciphertext')}
        for field,cipher in values.items():
            if field.endswith('_ciphertext'):
                name=field[:-11]
                options[name]=decrypt_optional_secret(vault,'wechat'+'.'+name,cipher)
        options.update(title=title,body=body,image_url=image_url,link_url=link_url,proxy_url=resolve_effective_proxy_url(state,vault),
            client=self.context.http_client or getattr(app.state,'notification_http_client',None),transport=self.context.http_transport or getattr(app.state,'notification_http_transport',None))
        return await self.send(**options)


class MessagingPlugin:
    id = 'wechat-messaging'
    name = '企业微信应用消息接入'
    kind = 'messaging_adapter'
    version = '1.0.0'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ()
    capabilities = ('message_transport',)
    config_fields = ()
    def __init__(self, config=None):self.config=config or {}
    def message_transports(self):return [{'key': 'wechat', 'name': '企业微信应用消息接入', 'capabilities': ['bot', 'notification'], 'webhook_key': 'wechat', 'dependencies': []}]
    def message_adapter(self, key, context):
        if key!='wechat':raise AppError('消息通道不存在',404)
        return Transport(context,self.config)

