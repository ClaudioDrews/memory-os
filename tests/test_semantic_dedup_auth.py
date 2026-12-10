"""The host-side dedup scanner must send the Qdrant API key (v0.4.0, D17).

scripts/semantic_dedup.py loads the profile .env and builds an api-key header
for its own HTTP calls, but the qdrant-client it creates for the neighbour
search was built with the URL alone. Once the installer generates a key,
Qdrant answers 401 to that client and the monthly scan finds no duplicates.

The client is stubbed: no network, no live Qdrant, no real key.
"""
import importlib
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts')]

ENV_KEYS = ('QDRANT_API_KEY', 'QDRANT_URL', 'QDRANT_COLLECTION', 'COLLECTION_NAME', 'HERMES_HOME')
CHUNKS = [{'id': 'a', 'vector': [0.1, 0.2], 'payload': {}},
          {'id': 'b', 'vector': [0.2, 0.1], 'payload': {}}]


class FakeQdrantClient:
    """Records how semantic_dedup builds its client; reports no neighbour."""

    calls = []

    def __init__(self, **kwargs):
        type(self).calls.append(kwargs)

    def query_batch_points(self, collection_name, requests):
        return [types.SimpleNamespace(points=[]) for _ in requests]


def fake_models():
    """The parts of qdrant_client.models that find_near_duplicates touches."""
    return types.SimpleNamespace(QueryRequest=lambda **kw: kw,
                                 Filter=lambda **kw: kw,
                                 HasIdCondition=lambda **kw: kw)


class SemanticDedupAuthTests(unittest.TestCase):
    def setUp(self):
        self._env = {key: os.environ.get(key) for key in ENV_KEYS}
        self._modules = {name: sys.modules.get(name) for name in ('qdrant_client', 'semantic_dedup')}
        FakeQdrantClient.calls = []
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name, module in self._modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def scan(self, env, home):
        """Import the scanner with a stub client under the given environment, then scan."""
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        os.environ['HERMES_HOME'] = home
        os.environ.update(env)
        fake = types.ModuleType('qdrant_client')
        fake.QdrantClient = FakeQdrantClient
        fake.models = fake_models()
        sys.modules['qdrant_client'] = fake
        sys.modules.pop('semantic_dedup', None)
        dedup = importlib.import_module('semantic_dedup')
        self.assertEqual(dedup.find_near_duplicates(CHUNKS, threshold=0.92, collection='knowledge_base'), [])
        self.assertEqual(len(FakeQdrantClient.calls), 1)
        return FakeQdrantClient.calls[0]

    def test_client_is_built_with_the_api_key(self):
        with tempfile.TemporaryDirectory(prefix='memory-os-dedup-') as home:
            kwargs = self.scan({'QDRANT_URL': 'http://127.0.0.1:6333', 'QDRANT_API_KEY': 'k' * 48}, home)
        self.assertEqual(kwargs['url'], 'http://127.0.0.1:6333')
        self.assertEqual(kwargs.get('api_key'), 'k' * 48)

    def test_client_gets_no_key_when_none_is_configured(self):
        with tempfile.TemporaryDirectory(prefix='memory-os-dedup-') as home:
            kwargs = self.scan({'QDRANT_URL': 'http://127.0.0.1:6333'}, home)
        self.assertIsNone(kwargs.get('api_key'))

    def test_key_comes_from_the_profile_env_file(self):
        with tempfile.TemporaryDirectory(prefix='memory-os-dedup-') as home:
            (Path(home) / '.env').write_text(
                'QDRANT_URL=http://127.0.0.1:6333\nQDRANT_API_KEY=' + 'd' * 48 + '\n')
            kwargs = self.scan({}, home)
        self.assertEqual(kwargs['url'], 'http://127.0.0.1:6333')
        self.assertEqual(kwargs.get('api_key'), 'd' * 48)


if __name__ == '__main__':
    unittest.main()
