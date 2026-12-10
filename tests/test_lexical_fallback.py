"""Offline tests: the lexical fallback reads the installed wiki, and a total
fallback failure is not silent (v0.4.0, D8).

The installer writes WIKI_ROOT into the profile .env; the enhancer read
WIKI_PATH, which nothing writes, and defaulted to ~/vault/wiki, so the lexical
level searched a directory that does not exist. The hook only turned a
degraded level into a warning for lexical and sqlite, not for none.
"""
import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402
from icarus import hooks  # noqa: E402


class WikiRootTests(unittest.TestCase):
    def setUp(self):
        self._env = {key: os.environ.get(key) for key in ('WIKI_PATH', 'WIKI_ROOT')}
        for key in self._env:
            os.environ.pop(key, None)
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_wiki_root_written_by_the_installer_is_searched(self):
        with tempfile.TemporaryDirectory() as tmp:
            wiki = Path(tmp) / 'wiki' / 'raw'
            wiki.mkdir(parents=True)
            (wiki / 'backup.md').write_text('restic backup runbook')
            os.environ['WIKI_ROOT'] = str(Path(tmp) / 'wiki')
            hits = ce.lexical_search_in_vault(['restic'])
        self.assertEqual([h['title'] for h in hits], ['backup'])

    def test_wiki_path_still_wins_over_wiki_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            chosen, other = Path(tmp) / 'chosen', Path(tmp) / 'other'
            chosen.mkdir()
            other.mkdir()
            (chosen / 'a.md').write_text('restic')
            (other / 'b.md').write_text('restic')
            os.environ['WIKI_PATH'] = str(chosen)
            os.environ['WIKI_ROOT'] = str(other)
            hits = ce.lexical_search_in_vault(['restic'])
        self.assertEqual([h['title'] for h in hits], ['a'])

    def test_profile_env_is_loaded_on_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            wiki = Path(tmp) / 'vault' / 'wiki'
            wiki.mkdir(parents=True)
            (wiki / 'note.md').write_text('restic')
            (Path(tmp) / '.env').write_text(f'WIKI_ROOT={wiki}\n')
            try:
                with patch.dict(os.environ, {'HERMES_HOME': tmp}):
                    importlib.reload(ce)
                    hits = ce.lexical_search_in_vault(['restic'])
            finally:
                importlib.reload(ce)
        self.assertEqual([h['title'] for h in hits], ['note'])


class NoneLevelWarningTests(unittest.TestCase):
    def recall(self, level):
        enhancer = Mock()
        enhancer.embed_query_with_status.return_value = Mock(vector=[0.1], error=None)
        enhancer.embed_query_sparse.return_value = None
        enhancer.SPARSE_ERROR = None
        enhancer.search_with_fallback.return_value = ([], level, 1, 1)
        enhancer.search_sessions_semantic.return_value = []
        with patch.object(hooks, '_load_context_enhancer', return_value=enhancer):
            return hooks._semantic_recall('backup', session_id='s')

    def test_none_is_reported_as_unavailable(self):
        _results, error, _sessions = self.recall('none')
        self.assertEqual(error, 'qdrant_semantic_search_unavailable')

    def test_a_clean_empty_answer_is_not_an_error(self):
        # Qdrant answered and nothing was relevant: a normal outcome.
        _results, error, _sessions = self.recall('dense-only')
        self.assertIsNone(error)

    def test_the_hook_injects_the_warning(self):
        old_tokens = hooks._last_query_tokens
        hooks._last_query_tokens = set()
        try:
            with patch.object(hooks.state, 'recall', return_value=[]), \
                 patch.object(hooks, '_semantic_recall',
                              return_value=([], 'qdrant_semantic_search_unavailable', [])), \
                 patch.object(hooks, '_search_sessions', return_value=[]), \
                 patch.object(hooks, '_search_facts', return_value=[]):
                result = hooks.pre_llm_call(session_id='test',
                                            user_message='find the wiki entry about backups',
                                            is_first_turn=True)
        finally:
            hooks._last_query_tokens = old_tokens
        self.assertIn('qdrant_semantic_search_unavailable', result['context'])


if __name__ == '__main__':
    unittest.main()
