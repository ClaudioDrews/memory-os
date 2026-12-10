"""Offline tests for the fixes imported from PR #40 and PR #43 (v0.3.1)."""
import asyncio
import importlib.util
import io
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'docker/worker')]
from services import local_qdrant  # noqa: E402


class EnsureCollectionTests(unittest.IsolatedAsyncioTestCase):
    """PR #40: an alias satisfies the collection name and must not be recreated."""

    async def test_existing_name_or_alias_is_not_recreated(self):
        client = AsyncMock()
        client.collection_exists.return_value = True
        # get_collections lists real collections only, never aliases; the old
        # code read it and recreated an aliased name, which Qdrant refused.
        client.get_collections.return_value.collections = []
        await local_qdrant.ensure_collection(client)
        client.collection_exists.assert_awaited_once_with(local_qdrant.COLLECTION_NAME)
        client.create_collection.assert_not_called()

    async def test_missing_collection_is_created_hybrid(self):
        client = AsyncMock()
        client.collection_exists.return_value = False
        await local_qdrant.ensure_collection(client)
        kwargs = client.create_collection.await_args.kwargs
        self.assertEqual(kwargs['collection_name'], local_qdrant.COLLECTION_NAME)
        self.assertIn('dense', kwargs['vectors_config'])
        self.assertIn('sparse', kwargs['sparse_vectors_config'])


class _Response:
    status = 200

    async def json(self):
        return {'data': [{'embedding': [0.5, 0.25]}]}

    async def text(self):
        return ''

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({'url': url, 'headers': headers, 'json': json})
        return _Response()


def _load_bulk_ingest(env):
    """Import scripts/bulk_wiki_ingest.py fresh, under `env`, without fastembed."""
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(('EMBEDDING_', 'OPENROUTER', 'QDRANT_', 'WIKI_ROOT', 'COLLECTION_NAME'))}
    clean.update(env)
    spec = importlib.util.spec_from_file_location(
        f'bulk_wiki_ingest_test_{len(env)}_{id(env)}', ROOT / 'scripts/bulk_wiki_ingest.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, clean, clear=True), \
         patch.dict(sys.modules, {'fastembed': None}), \
         redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


class BulkIngestBackendTests(unittest.TestCase):
    """PR #43: bulk ingestion embeds with the same backend as the worker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_local_endpoint_needs_no_key_and_uses_configured_model(self):
        module = _load_bulk_ingest({
            'WIKI_ROOT': self.tmp.name,
            'EMBEDDING_API_BASE': 'http://127.0.0.1:11434/v1/',
            'EMBEDDING_MODEL': 'nomic-embed-text',
            'EMBEDDING_DIMS': '768',
        })
        session = _Session()
        vector = asyncio.run(module.get_embedding(session, 'hello'))
        self.assertEqual(vector, [0.5, 0.25])
        call = session.calls[0]
        self.assertEqual(call['url'], 'http://127.0.0.1:11434/v1/embeddings')
        self.assertNotIn('Authorization', call['headers'])
        self.assertEqual(call['json']['model'], 'nomic-embed-text')
        self.assertEqual(call['json']['dimensions'], 768)
        self.assertEqual(module.EMBEDDING_DIMS, 768)

    def test_authenticated_custom_endpoint_gets_its_own_key(self):
        module = _load_bulk_ingest({
            'WIKI_ROOT': self.tmp.name,
            'EMBEDDING_API_BASE': 'https://vllm.example/v1',
            'EMBEDDING_API_KEY': 'custom-test-key',
            'OPENROUTER_API_KEY': 'openrouter-test-key',
        })
        self.assertEqual(module._embedding_headers()['Authorization'], 'Bearer custom-test-key')

    def test_openrouter_default_keeps_its_key_and_refuses_without_one(self):
        module = _load_bulk_ingest({'WIKI_ROOT': self.tmp.name,
                                    'OPENROUTER_API_KEY': 'openrouter-test-key'})
        self.assertEqual(module.EMBEDDING_API_BASE, 'https://openrouter.ai/api/v1')
        self.assertEqual(module.EMBEDDING_DIMS, 4096)
        self.assertEqual(module._embedding_headers()['Authorization'], 'Bearer openrouter-test-key')
        with self.assertRaises(SystemExit):
            _load_bulk_ingest({'WIKI_ROOT': self.tmp.name})


if __name__ == '__main__':
    unittest.main()
