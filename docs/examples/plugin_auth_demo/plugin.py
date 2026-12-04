"""Synthetic authentication example: no I/O, no real accounts or resources."""
import secrets
from hms.auth import AppError
from hms.plugin_auth_contract import PluginAuthenticationExpired


class AuthDemoPlugin:
    id = 'auth-demo'
    name = '虚拟认证资源源'
    kind = 'resource_source'
    version = '1.0.0'
    type_contract_version = 1
    content_types = ('video',)
    resource_types = ('magnet',)
    capabilities = ('resource_search',)
    config_fields = ({'key':'mode', 'label':'合成验收模式', 'type':'text', 'sensitive':False},)
    auth = {'auth_contract_version':1, 'requirement':'required', 'credential_scope':'user',
            'methods':[{'id':'account', 'kind':'password_form', 'label':'合成账号登录'}],
            'supports_refresh':False, 'supports_remote_logout':False}

    def __init__(self, config=None):
        self.config = config or {}

    @staticmethod
    def validate_config(config):
        if config.get('mode', '') not in ('', 'reject', 'expired', 'reflect', 'invalid'):
            raise AppError('合成模式无效')

    def resource_sources(self):
        return [{'key':self.id, 'plugin_id':self.id, 'label':self.name,
                 'configured':True,
                 'content_types':['video'], 'resource_types':['magnet'],
                 'pagination':'none', 'supports_cloud_types':False, 'default_limit':20, 'max_limit':20}]

    def auth_provider_for(self, method):
        return _Authentication(self.config.get('mode', ''))

    def resource_provider_for(self, source_key):
        raise AppError('此合成插件只通过已认证调用上下文运行。', 409)

    def resource_provider_for_authenticated(self, source_key, context):
        return _Search(self.config.get('mode', ''), context)


class _Authentication:
    def __init__(self, mode):self.mode = mode

    async def authenticate(self, *, username, password):
        if self.mode == 'reject':raise AppError('SYNTHETIC_UPSTREAM_SECRET_' + password, 401)
        if self.mode == 'reflect':return {'credentials':{'session':password}, 'expires_at':None}
        if self.mode == 'invalid':return {'error':password}
        if username != 'demo' or password != 'synthetic-password':raise AppError('合成账号无效', 401)
        return {'credentials':{'session':'synthetic-' + secrets.token_hex(24)}, 'expires_at':None}


class _Search:
    def __init__(self, mode, context):self.mode, self.context = mode, context

    async def search(self, **kwargs):
        if self.mode == 'expired':raise PluginAuthenticationExpired()
        if not self.context.credential_ref or not self.context.credentials.get('session', '').startswith('synthetic-'):
            raise PluginAuthenticationExpired()
        # Empty results prove the authenticated dispatch without real resources.
        return []
