"""Run only this authored demo in an in-memory app; no plugin loading endpoint."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import inspect

from hms.auth import AppError, initialize_admin, new_session
from hms.config import Settings
from hms.credentials import CredentialVault
from hms.database import Base, User, create_database
from hms.combined_auth_schema_manifest import CURRENT_TABLE_NAMES
from hms.metadata import MetadataItem, MetadataSourceDescriptor
from hms.plugins.manifest import validate_manifest
from hms.plugins.registry import PluginRegistry
from plugin import ENTRIES, SOURCES, OfflineHomeDemoPlugin

DIRECTORY = Path(__file__).resolve().parent
FORBIDDEN_CALLS = []


def reject(*_args, **_kwargs):
    FORBIDDEN_CALLS.append(True)
    raise AssertionError('Offline verification forbids network or credential access')


def offline_guards():
    db_url = os.environ['HMS_DB_URL']
    guards = ExitStack()
    for owner, method in [(socket, 'getaddrinfo'), (socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                          (httpx.HTTPTransport, 'handle_request'), (httpx.AsyncHTTPTransport, 'handle_async_request'),
                          (CredentialVault, '_fernet'), (CredentialVault, 'encrypt'), (CredentialVault, 'decrypt')]:
        guards.enter_context(patch.object(owner, method, reject))
    guards.enter_context(patch.dict(os.environ, {'HMS_DB_URL': db_url,
                                               'HMS_DISCOVERY_ENABLED': 'false'}, clear=True))
    return guards


class DemoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FORBIDDEN_CALLS.clear()
        self.guards = offline_guards()
        self.addCleanup(self.guards.close)
        self.plugin = OfflineHomeDemoPlugin({})

    def tearDown(self):
        self.assertEqual(FORBIDDEN_CALLS, [], 'Network/credential access was attempted')

    def test_static_declaration_and_real_registry(self):
        manifest = validate_manifest(OfflineHomeDemoPlugin)
        declaration = json.loads((DIRECTORY / 'declaration.json').read_text())
        self.assertEqual(manifest.type_contract_version, 1)
        for key in ('id', 'name', 'kind', 'version', 'type_contract_version', 'content_types',
                    'resource_types', 'capabilities', 'config_fields'):
            self.assertEqual(declaration['class_attributes'][key], json.loads(json.dumps(getattr(OfflineHomeDemoPlugin, key))))
        self.assertEqual(declaration['HMS_import_supported'], False)
        engine, sessions = create_database(os.environ['HMS_DB_URL'])
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with patch('hms.plugins.registry.BUNDLED_PLUGINS', (OfflineHomeDemoPlugin,)), sessions() as db:
            registry = PluginRegistry(db, catalog=(OfflineHomeDemoPlugin,))
            metadata = registry.list_installed()[0]
            self.assertEqual(metadata['content_types'], ['video'])
            self.assertEqual(metadata['resource_types'], [])
            self.assertEqual(len(metadata['sources']), 2)
            MetadataSourceDescriptor.model_validate(metadata['metadata_sources'][0])
            registry.update(self.plugin.id, enabled=False)
            self.assertEqual(registry.sources(), [])
            registry.delete(self.plugin.id)
            self.assertEqual(registry.list_installed(), [])
            registry.install(self.plugin.id)
            self.assertEqual(len(registry.sources()), 2)
            with self.assertRaises(AppError): registry.install('not-in-reviewed-catalog')

    def test_complete_pagination_and_filters(self):
        for source, (media_type, _) in SOURCES.items():
            provider = self.plugin.provider_for(source)
            pages = [provider.recommendations(source_key=source, page=n, filters={}) for n in range(1, 4)]
            self.assertEqual([p['total'] for p in pages], [6, 6, 6])
            self.assertEqual([p['has_more'] for p in pages], [True, False, False])
            self.assertEqual([len(p['items']) for p in pages], [3, 3, 0])
            ids = [item['external_id'] for p in pages for item in p['items']]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(set(ids), {entry.external_id for entry in ENTRIES if entry.media_type == media_type})
            for p in pages:
                for item in p['items']:
                    self.assertEqual((item['content_type'], item['media_type']), ('video', media_type))
                    self.assertEqual((item['poster_url'], item['backdrop_url']), ('', ''))
                    self.assertNotIn('search_context', item)
            filtered = provider.recommendations(source_key='', page=1, filters={'category': 'family', 'year': 2026})
            self.assertEqual((filtered['total'], filtered['has_more'], len(filtered['items'])), (1, False, 1))
            empty = provider.recommendations(source_key=source, page=1, filters={'year': 1900})
            self.assertEqual((empty['total'], empty['items'], empty['has_more']), (0, [], False))
            pages[0]['items'][0]['genres'].append('mutated')
            fresh = provider.recommendations(source_key=source, page=1, filters={})
            self.assertNotIn('mutated', fresh['items'][0]['genres'])

    def test_recommendation_input_errors_and_no_image_policy(self):
        provider = self.plugin.provider_for(self.plugin.default_source)
        cases = [{'source_key': 'unknown'}, {'source_key': []}, {'page': True}, {'page': 0},
                 {'page': -1}, {'page': 10001}, {'page': '1'}, {'filters': []},
                 {'filters': {'category': 'unknown'}}, {'filters': {'category': []}},
                 {'filters': {'year': True}}, {'filters': {'year': '2026'}}, {'filters': {'year': 0}},
                 {'filters': {'year': 10000}}, {'filters': {'unknown': ''}},
                 {'filters': {'region': 'unsupported'}}, {'filters': {'media_type': 'tv'}},
                 {'filters': {'min_rating': 0}}]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(AppError) as caught:
                provider.recommendations(**{'source_key': self.plugin.default_source, 'page': 1, 'filters': {}, **changes})
            self.assertEqual(caught.exception.status, 400)
        for source in ('unknown', None, []):
            with self.assertRaises(AppError): self.plugin.provider_for(source)
        for config in ({'api_key': 'synthetic-rejected'}, [], '', False):
            with self.assertRaises(AppError): OfflineHomeDemoPlugin(config)
        for value in ('', 'https://images.example.invalid/not-fetched', None):
            with self.assertRaises(AppError) as caught: self.plugin.resource_request(value)
            self.assertEqual(caught.exception.status, 403)

    async def test_metadata_search_details_and_copy(self):
        provider = self.plugin.metadata_provider_for(self.plugin.id)
        for entry in ENTRIES:
            item = await provider.get_details(external_id=entry.external_id, media_type=entry.media_type)
            MetadataItem.model_validate(item.model_dump())
            self.assertEqual(item.title, entry.title)
            self.assertEqual((item.cover_url, item.backdrop_url), ('', ''))
            self.assertEqual(item.source_key, self.plugin.id)
            result = await provider.search(title=entry.title, media_type=entry.media_type, year=entry.year, limit=1)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].external_id, entry.external_id)
            item.genres.append('mutated')
            self.assertNotIn('mutated', (await provider.get_details(external_id=entry.external_id, media_type=entry.media_type)).genres)
        self.assertEqual(await provider.search(title='不存在的虚拟标题', media_type='movie'), [])
        self.assertIsNone(await provider.get_details(external_id='demo-movie-999', media_type='movie'))
        self.assertIsNone(await provider.get_details(external_id='demo-movie-001', media_type='tv'))
        self.assertEqual(await provider.search(title='云帆', media_type='movie', year=1900), [])

    async def test_metadata_input_errors(self):
        provider = self.plugin.metadata_provider_for(self.plugin.id)
        for changes in ({'title': ''}, {'title': ' '}, {'title': 'x'*201}, {'title': 'x\n'},
                        {'media_type': 'music_album'}, {'year': True}, {'year': 10000},
                        {'limit': True}, {'limit': 0}, {'limit': 21}):
            with self.subTest(changes=changes), self.assertRaises(AppError):
                await provider.search(**{'title': '云', 'media_type': 'movie', **changes})
        for identity in (None, [], '', '../demo-movie-001', 'demo-movie-001\n', 'unknown'):
            with self.assertRaises(AppError): await provider.get_details(external_id=identity, media_type='movie')

    async def test_real_authenticated_HTTP_and_automatic_type_routing(self):
        import hms.plugins.registry as registry_module
        from hms.main import create_app
        calls = []
        class EmptyVideoSource:
            id, name, kind = 'demo-test-video-a', '合成搜索探针 A', 'resource_source'
            version, type_contract_version = '1.0.0', 1
            content_types, resource_types, capabilities = ('video',), ('magnet',), ('resource_search',)
            config_fields = ()
            def __init__(self, config): pass
            def resource_sources(self):
                return [{'key': self.id, 'plugin_id': self.id, 'label': self.name,
                         'configured': True,
                         'pagination': 'none', 'default_limit': 20, 'max_limit': 20}]
            def resource_provider_for(self, source_key):
                assert source_key == self.id
                return self
            async def search(self, *, keyword, cloud_types=None, limit=20, page=None, cursor=None):
                calls.append((self.id, keyword))
                return []
        class OtherVideoSource(EmptyVideoSource):
            id, name = 'demo-test-video-b', '合成搜索探针 B'
        class AnimeSource(EmptyVideoSource):
            id, name, content_types = 'demo-test-anime', '不得匹配的动漫探针', ('anime',)
        catalog = (OfflineHomeDemoPlugin, EmptyVideoSource, OtherVideoSource, AnimeSource)
        with patch.object(registry_module, 'BUNDLED_PLUGINS', catalog):
            app = create_app(Settings(db_url=os.environ['HMS_DB_URL'], discovery_enabled=True, cookie_secure=False,
                                      credential_key_file=Path('/nonexistent-offline-demo/unused.key'),
                                      setup_trusted_proxy_cidrs=(), frontend_dist=Path('/nonexistent-offline-demo/ui')))
            async with app.router.lifespan_context(app):
                with app.state.sessions() as db:
                    initialize_admin(db, 'offline-owner', 'offline-demo-password')
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://offline.test', trust_env=False) as client:
                    async def get(path, params=None, status=200, headers=None):
                        result = await client.get('/api/v1/' + path, params=params, headers=headers)
                        self.assertEqual(result.status_code, status, result.text)
                        return result.json().get('data')
                    await get('homepage/recommendations', status=401)
                    result = await client.post('/api/v1/auth/login', json={'username': 'offline-owner', 'password': 'offline-demo-password'})
                    self.assertEqual(result.status_code, 200)
                    first = await get('homepage/recommendations', {'source_key': 'offline-demo-movie'})
                    self.assertEqual((first['total'], first['has_more'], len(first['items'])), (6, True, 3))
                    card = first['items'][0]
                    self.assertEqual(card['search_content_types'], ['video'])
                    self.assertTrue(card['search_context'])
                    self.assertEqual(card['poster_url'], '')
                    await get('homepage/recommendations', {'source_key': 'offline-demo-tv', 'page': 2})
                    await get('homepage/recommendations', {'category': 'unknown'}, status=400)
                    await get('homepage/recommendations', {'page': 0}, status=422)
                    proof = {'source_key': card['source_key'], 'search_context': card['search_context']}
                    context = await get('homepage/resource-context', proof)
                    self.assertEqual({x['key'] for x in context['sources']}, {'demo-test-video-a', 'demo-test-video-b'})
                    await get('homepage/resource-search', {**proof, 'keyword': card['title']})
                    self.assertEqual(set(calls), {('demo-test-video-a', card['title']), ('demo-test-video-b', card['title'])})
                    calls.clear()
                    with app.state.sessions() as db: PluginRegistry(db).update('demo-test-video-a', enabled=False)
                    await get('homepage/resource-search', {**proof, 'keyword': card['title']})
                    self.assertEqual(calls, [('demo-test-video-b', card['title'])])
                    await get('homepage/resource-context', {**proof, 'search_context': 'invalid'}, status=400)
                    prefix = 'metadata-sources/offline-home-demo/'
                    result = await get(prefix + 'search', {'title': '云帆', 'media_type': 'movie'})
                    self.assertEqual(len(result['items']), 1)
                    detail = await get(prefix + 'details', {'external_id': card['external_id'], 'media_type': 'movie'})
                    self.assertEqual(detail['item']['title'], card['title'])
                    await get(prefix + 'details', {'external_id': 'demo-movie-999', 'media_type': 'movie'}, status=404)
                    await get('resources/offline-home-demo', {'url': 'https://images.example.invalid/blocked'}, status=403)
                    with app.state.sessions() as db: PluginRegistry(db).update(self.plugin.id, enabled=False)
                    await get(prefix + 'details', {'external_id': card['external_id'], 'media_type': 'movie'}, status=403)
                    self.assertEqual(set(inspect(app.state.engine).get_table_names()), set(CURRENT_TABLE_NAMES))
            app.state.engine.dispose()


if __name__ == '__main__':
    unittest.main(verbosity=2)
