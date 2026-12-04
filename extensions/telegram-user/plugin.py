"""Telegram personal-account QR authorization and joined-channel resource search."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import re
import unicodedata
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from hms.sdk.v1.auth import (
    PluginAuthenticationExpired,
    PluginAuthenticationRateLimited,
    PluginSecondFactorInvalid,
    PluginSecondFactorRequired,
    is_envelope,
)
from hms.sdk.v1.errors import AppError
from hms.sdk.v1.resources import ResourceCandidate

RESOURCE_TYPES = ('115', 'quark', 'alipan', 'baidu', 'tianyi', 'uc', '123', 'xunlei',
                  'mobile', 'pikpak', 'guangya', 'magnet', 'ed2k')
# Match complete host names and known share paths; never fetch a link found in a post.
SHARE_HOSTS = {
    '115.com': ('115', r'/s/[^/?#]+'), '115cdn.com': ('115', r'/s/[^/?#]+'),
    'anxia.com': ('115', r'/s/[^/?#]+'), 'pan.quark.cn': ('quark', r'/(?:s|share)/[^/?#]+'),
    'www.alipan.com': ('alipan', r'/s/[^/?#]+'), 'alipan.com': ('alipan', r'/s/[^/?#]+'),
    'www.aliyundrive.com': ('alipan', r'/s/[^/?#]+'), 'aliyundrive.com': ('alipan', r'/s/[^/?#]+'),
    'pan.baidu.com': ('baidu', r'/(?:s/[^/?#]+|share/init)'),
    'cloud.189.cn': ('tianyi', r'/(?:t/[^/?#]+|web/share)'),
    'drive.uc.cn': ('uc', r'/s/[^/?#]+'),
    'www.123pan.com': ('123', r'/s/[^/?#]+'), '123pan.com': ('123', r'/s/[^/?#]+'),
    'www.123pan.cn': ('123', r'/s/[^/?#]+'), '123pan.cn': ('123', r'/s/[^/?#]+'),
    'www.123684.com': ('123', r'/s/[^/?#]+'), '123684.com': ('123', r'/s/[^/?#]+'),
    'www.123865.com': ('123', r'/s/[^/?#]+'), '123865.com': ('123', r'/s/[^/?#]+'),
    'caiyun.139.com': ('mobile', r'/(?:w/i/[^/?#]+|m/i)'), 'www.caiyun.139.com': ('mobile', r'/(?:w/i/[^/?#]+|m/i)'),
    'yun.139.com': ('mobile', r'/shareweb/'), 'www.yun.139.com': ('mobile', r'/shareweb/'),
    'caiyun.feixin.10086.cn': ('mobile', r'/[a-zA-Z0-9]+'),
    'pan.xunlei.com': ('xunlei', r'/s/[^/?#]+'),
    'mypikpak.com': ('pikpak', r'/s/[^/?#]+'), 'www.mypikpak.com': ('pikpak', r'/s/[^/?#]+'),
    'www.guangyapan.com': ('guangya', r'/s/[^/?#]+'), 'guangyapan.com': ('guangya', r'/s/[^/?#]+'),
}
URL = re.compile(r'ed2k://\|file\|[^|\r\n]+\|[0-9]+\|[a-fA-F0-9]{32,40}\|/?|(?:https?://|magnet:\?)[^\s<>"\[\]【】（），。；]+', re.I)
CODE = re.compile(r'(?:提取码|访问码|密码|pwd|password|passcode|pass_code)\s*[:：=]?\s*([a-zA-Z0-9]{4,16})', re.I)
TITLE = re.compile(r'^(?:名称|标题|片名|资源名称)\s*[:：]\s*')
META = re.compile(r'^(?:描述|简介|介绍|剧情|资源介绍|评分|类型|地区|语言|主演|大小|链接|投稿人|提取码|访问码|密码)\s*[:：]')
GENERIC = re.compile(r'^(?:下载|资源|链接|磁力|ed2k|网盘|地址|夸克|115|阿里|百度|天翼|UC|123|移动|迅雷|PikPak|光鸭|合集|分享|的|\s|[:：|｜丨-])*$' , re.I)


def proxy_config(value):
    if not value:
        return None
    try:
        url = urlsplit(value)
        if (url.scheme not in ('http', 'socks4', 'socks5') or not url.hostname or not url.port
                or url.path not in ('', '/') or url.query or url.fragment or re.search(r'[\s\\]', value)):
            raise ValueError()
        return {'proxy_type': url.scheme, 'addr': url.hostname, 'port': url.port, 'rdns': True,
                'username': unquote(url.username) if url.username else None,
                'password': unquote(url.password) if url.password else None}
    except ValueError:
        raise AppError('Telegram 代理须为 http://、socks4:// 或 socks5://主机:端口。', 400, 'ConfigurationError') from None


def client_for(config, session=''):
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        import python_socks  # Installed separately with this plugin, never by the host.
    except ImportError:
        raise AppError('请先按 Telegram 个人号插件 README 安装 Telethon 和 python-socks 依赖。', 503, 'ConfigurationError') from None
    if not config.get('api_id') or not config.get('api_hash') or is_envelope(config['api_hash']):
        raise AppError('请先配置 Telegram API ID 和 API Hash。', 400, 'ConfigurationError')
    return TelegramClient(StringSession(session), int(config['api_id']), config['api_hash'],
                          proxy=proxy_config(config.get('proxy_url', '')), timeout=10,
                          request_retries=0, connection_retries=1, retry_delay=1,
                          flood_sleep_threshold=0, device_model='HMS', app_version='1.0')


class TelegramAuthorization:
    def __init__(self, config):
        self.config, self.client, self.qr = config, None, None

    async def begin(self):
        self.client = client_for(self.config)
        from telethon import errors
        await self.client.connect()
        try:
            self.qr = await self.client.qr_login()
        except errors.FloodWaitError:
            raise PluginAuthenticationRateLimited() from None
        return {'uri': self.qr.url, 'expires_at': int(self.qr.expires.timestamp())}

    def result(self):
        return {'credentials': {'session': self.client.session.save()}, 'expires_at': None}

    async def wait(self):
        from telethon import errors
        try:
            await self.qr.wait()
        except errors.SessionPasswordNeededError:
            raise PluginSecondFactorRequired() from None
        except errors.FloodWaitError:
            raise PluginAuthenticationRateLimited() from None
        return self.result()

    async def password(self, password):
        from telethon import errors
        try:
            await self.client.sign_in(password=password)
        except errors.PasswordHashInvalidError:
            raise PluginSecondFactorInvalid() from None
        except errors.FloodWaitError:
            raise PluginAuthenticationRateLimited() from None
        finally:
            password = ''
        return self.result()

    async def close(self, *, revoke):
        if self.client is None:
            return
        try:
            # Invalidates the unused authorization key as well as a scanned grant.
            if revoke and self.client.is_connected():
                await self.client.log_out()
        finally:
            await self.client.disconnect()

    async def logout(self, context):
        client = client_for(self.config, context.credentials['session'])
        from telethon import errors
        try:
            await client.connect()
            if await client.is_user_authorized() and not await client.log_out():
                raise AppError('Telegram 未确认撤销会话。', 502, 'ExternalServiceError')
        except (errors.UnauthorizedError, errors.AuthKeyError):
            pass  # Already revoked at Telegram.
        finally:
            await client.disconnect()


def normalize(value):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', value).casefold())


def resource_type(url):
    if url.lower().startswith('magnet:?'):
        return 'magnet' if re.search(r'(?:\?|&)xt=urn:bt(?:ih|mh):[a-zA-Z0-9]+', url, re.I) else ''
    if url.lower().startswith('ed2k://|file|'):
        return 'ed2k' if re.search(r'\|\d+\|[a-fA-F0-9]{32}\|', url) else ''
    try:
        target = urlsplit(url)
        cloud, path = SHARE_HOSTS.get(target.hostname or '', ('', ''))
        if re.fullmatch(r'(?:www\.)?123(?:684|865|685|912|pan|592)\.(?:com|cn)', target.hostname or ''):
            cloud, path = '123', r'/s/[^/?#]+'
        return cloud if cloud and not target.username and not target.password and re.match(path, target.path) else ''
    except ValueError:
        return ''


def message_text(message):
    text = str(getattr(message, 'raw_text', '') or getattr(message, 'message', '') or '')[:65536]
    if not text.strip():
        text = str(getattr(getattr(message, 'file', None), 'name', '') or '')[:512]
    urls = [getattr(entity, 'url', '') for entity in (getattr(message, 'entities', None) or [])]
    for row in getattr(message, 'buttons', None) or []:
        urls.extend(getattr(button, 'url', '') for button in (row if isinstance(row, (list, tuple)) else [row]))
    for url in dict.fromkeys(urls):
        if isinstance(url, str) and len(url) <= 4096 and resource_type(url) and url not in text:
            text += '\n链接：' + url
    return text


def title_before(text, position):
    lines = text[:position].split('\n')
    for line in reversed(lines):
        line = line.strip(' \t:-：|｜丨🔗📁📂🎬📺')
        line = TITLE.sub('', line)
        if not line or URL.search(line) or META.match(line) or line.startswith('#'):
            continue
        # Inline labels such as “片名 | 夸克” retain the meaningful title.
        line = re.split(r'[|｜丨]', line)[0].strip()
        if not GENERIC.fullmatch(line):
            return line[:160]
    return ''


def resource_identity(url, cloud):
    parsed = urlsplit(url)
    if cloud == 'magnet':
        identity = next((value.casefold() for key, value in parse_qsl(parsed.query) if key.casefold() == 'xt'), url)
    elif cloud == 'ed2k':
        identity = url.split('|')[4].casefold()
    else:
        path = parsed.path.replace('/share/', '/s/') if cloud == 'quark' else parsed.path
        query = sorted((key, value) for key, value in parse_qsl(parsed.query)
                       if key.casefold() not in {'password', 'pwd', 'passcode', 'pass_code', '提取码'})
        fragment = '' if re.fullmatch(r'[a-zA-Z0-9]{4,16}', parsed.fragment) else parsed.fragment
        identity = path + '?' + urlencode(query) + '#' + fragment
    return sha256((cloud + ':' + identity).encode()).hexdigest()


def extract_resources(message, channel, keyword, cloud_types):
    text = message_text(message)
    matches = list(URL.finditer(text))[:200]
    published = getattr(message, 'date', None)
    date = (published.replace(tzinfo=timezone.utc) if published.tzinfo is None else published).astimezone(timezone.utc).isoformat() if isinstance(published, datetime) else ''
    username = getattr(channel, 'username', '') or ''
    origin = f'https://t.me/{username}/{message.id}' if username else f'https://t.me/c/{channel.id}/{message.id}'
    for index, match in enumerate(matches):
        url = unquote(match.group()).rstrip(').,;!，。；！\'')
        cloud = resource_type(url)
        if not cloud or cloud_types is not None and cloud not in cloud_types:
            continue
        title = title_before(text, match.start())
        query, normalized_title = normalize(keyword), normalize(title)
        tokens = [normalize(part) for part in keyword.split() if len(normalize(part)) >= 2]
        if not title or not (query in normalized_title or tokens and all(part in normalized_title for part in tokens)):
            continue
        parsed = urlsplit(url)
        params = parse_qs(parsed.query)
        code = next((params[key][0] for key in ('password', 'pwd', 'passcode', 'pass_code') if params.get(key)), '')
        if not code and re.fullmatch(r'[a-zA-Z0-9]{4,16}', parsed.fragment):
            code = parsed.fragment
        end = min(matches[index + 1].start() if index + 1 < len(matches) else len(text), match.end() + 120)
        line_start = text.rfind('\n', 0, match.start()) + 1
        local_code = CODE.search(text[match.end():end]) or CODE.search(text[line_start:match.start()])
        if not code and local_code:
            code = local_code.group(1)
        if code and cloud not in ('magnet', 'ed2k'):
            key = 'password' if cloud == '115' else 'pwd' if cloud in ('quark', 'baidu', 'xunlei') else ''
            if key and key not in params:
                url = urlunsplit(parsed._replace(query=urlencode([*parse_qsl(parsed.query), (key, code)])))
        size = re.search(r'\b\d+(?:\.\d+)?\s*(?:TiB|GiB|MiB|TB|GB|MB)\b', text, re.I)
        yield ResourceCandidate(source_key='telegram-user', title=title, resource_url=url,
              cloud_type_hint=cloud, access_code=code, has_access_code=bool(code),
              resource_key=resource_identity(url, cloud),
              published_at=date, size_text=size.group() if size else '', source_item_id=origin,
              source_user=str(getattr(channel, 'title', '') or username)[:200], source_instance='Telegram')


class TelegramSearch:
    def __init__(self, config, context):
        self.config, self.context = config, context

    async def search(self, *, keyword, cloud_types=None, limit=50, page=None, cursor=None):
        if page is not None or cursor is not None or not 1 <= limit <= 300 or not 1 <= len(keyword.strip()) <= 500:
            raise AppError('Telegram 搜索参数无效。', 400, 'ValidationError')
        client = client_for(self.config, self.context.credentials['session'])
        from telethon import errors, types
        candidates = {}
        try:
            async with asyncio.timeout(30):
                await client.connect()
                if not await client.is_user_authorized():
                    raise PluginAuthenticationExpired()
                # Global *account history* search, never Telegram's public-channel search.
                async for message in client.iter_messages(None, search=keyword.strip(), limit=min(1200, max(100, limit * 12))):
                    channel = getattr(message, 'chat', None) or await message.get_chat()
                    if (not isinstance(channel, types.Channel) or not channel.broadcast or channel.left
                            or channel.megagroup or channel.gigagroup or getattr(channel, 'deactivated', False)):
                        continue
                    if not getattr(message, 'id', 0):
                        continue
                    for candidate in extract_resources(message, channel, keyword, cloud_types):
                        # A single post can contain several different resources.
                        key = candidate.resource_key
                        previous = candidates.get(key)
                        if previous is None or (candidate.has_access_code, candidate.published_at) > (previous.has_access_code, previous.published_at):
                            candidates[key] = candidate
                    if len(candidates) >= limit:
                        break
        except (errors.UnauthorizedError, errors.AuthKeyError):
            raise PluginAuthenticationExpired() from None
        except errors.FloodWaitError:
            raise AppError('Telegram 请求过于频繁，请稍后重试。', 429, 'RateLimitError') from None
        except TimeoutError:
            raise AppError('Telegram 搜索超时，请检查代理或稍后重试。', 504, 'ExternalServiceError') from None
        finally:
            await client.disconnect()
        return sorted(candidates.values(), key=lambda item: (normalize(keyword) == normalize(item.title),
                      item.has_access_code, item.published_at), reverse=True)[:limit]


class TelegramUserPlugin:
    id = 'telegram-user'
    name = 'Telegram 个人号'
    kind = 'resource_source'
    version = '1.0.0'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('115', 'quark', 'alipan', 'baidu', 'tianyi', 'uc', '123', 'xunlei',
                      'mobile', 'pikpak', 'guangya', 'magnet', 'ed2k')
    capabilities = ('resource_search',)
    encrypted_config_fields = ('api_hash', 'proxy_url')
    config_fields = (
        {'key': 'api_id', 'label': 'Telegram API ID（my.telegram.org）', 'type': 'text', 'default': '', 'sensitive': False},
        {'key': 'api_hash', 'label': 'Telegram API Hash', 'type': 'password', 'default': '', 'sensitive': True},
        {'key': 'proxy_url', 'label': 'Telegram 代理 URL（可选，http / socks4 / socks5）', 'type': 'password', 'default': '', 'sensitive': True},
    )
    auth = {'auth_contract_version': 2, 'requirement': 'required', 'credential_scope': 'user',
            'methods': [{'id': 'qr', 'kind': 'qr_code', 'label': 'Telegram 个人号扫码'}],
            'supports_refresh': False, 'supports_remote_logout': True}

    @staticmethod
    def validate_config(config):
        if not isinstance(config, dict) or set(config) - {'api_id', 'api_hash', 'proxy_url', '_hms_revision'}:
            raise AppError('Telegram 配置无效。', 400, 'ConfigurationError')
        api_id, api_hash, proxy = (config.get(key, '') for key in ('api_id', 'api_hash', 'proxy_url'))
        if not isinstance(api_id, str) or api_id and (not re.fullmatch(r'[1-9][0-9]{0,9}', api_id) or int(api_id) > 2147483647):
            raise AppError('Telegram API ID 须为有效正整数。', 400, 'ConfigurationError')
        if not is_envelope(api_hash) and (not isinstance(api_hash, str) or api_hash and not re.fullmatch(r'[a-fA-F0-9]{32}', api_hash)):
            raise AppError('Telegram API Hash 须为 32 位十六进制字符。', 400, 'ConfigurationError')
        if not is_envelope(proxy):
            if not isinstance(proxy, str) or len(proxy) > 512:
                raise AppError('Telegram 代理配置无效。', 400, 'ConfigurationError')
            proxy_config(proxy)

    def __init__(self, config=None):
        self.validate_config(config or {})
        self.config = config or {}

    def resource_sources(self):
        return [{'key': self.id, 'label': self.name, 'plugin_id': self.id,
                 'configured': bool(self.config.get('api_id') and self.config.get('api_hash')),
                 'pagination': 'none', 'supports_cloud_types': True, 'default_limit': 50, 'max_limit': 300,
                 'allow_unrecognized_results': True}]

    def auth_provider_for(self, method):
        if method != 'qr':
            raise AppError('认证方法不存在。', 404, 'NotFoundError')
        return TelegramAuthorization(self.config)

    def resource_provider_for(self, source_key):
        raise AppError('请先扫码登录 Telegram 个人号。', 409, 'PluginAuthenticationRequired')

    def resource_provider_for_authenticated(self, source_key, context):
        if source_key != self.id:
            raise AppError('资源来源不存在。', 404, 'NotFoundError')
        return TelegramSearch(self.config, context)
