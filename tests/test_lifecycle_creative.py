"""Offline tests: the installed lifecycle maintains the creative state (v0.4.0, F7).

icarus/__init__.py registers lifecycle.py, not hooks.py: its on_session_start
never called hooks.on_session_start and its post_llm_call never ran the hooks'
creative tracking, so ~/.hermes/.icarus-state.json was never written and the
[creative] block only appeared when the file was seeded by hand. All writes are
confined to temporary paths.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks, lifecycle, state  # noqa: E402

USER = 'Como configuro o backup do servidor?'
ANSWER = ('I learned that restic needs the repository password in the environment. '
          'I want to try a nightly vacuum on the sessions table to see whether it '
          'keeps the database small.')
SEEDED = {'cycle': 0, 'themes': [], 'learnings': [],
          'questions': ['Why does the backup fail on Sundays?']}


class LifecycleCreativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.fabric = self.home / 'fabric'
        self.fabric.mkdir()
        self.state_file = self.home / '.icarus-state.json'
        for attr, value in (('HERMES_HOME', self.home), ('FABRIC_DIR', self.fabric),
                            ('AGENT_NAME', 'test'), ('_STATE_FILE', self.state_file)):
            patcher = patch.object(state, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(state, 'hermes_home', return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        lifecycle._sessions.clear()
        self.addCleanup(lifecycle._sessions.clear)

    def creative(self):
        return json.loads(self.state_file.read_text('utf-8'))

    def test_session_start_creates_the_state_file(self):
        self.assertFalse(self.state_file.exists())
        lifecycle.on_session_start('sid')
        self.assertTrue(self.state_file.exists())
        self.assertEqual(self.creative()['cycle'], 1)

    def test_session_start_returns_the_hooks_context_and_keeps_the_block(self):
        # The block needs a question or a learning: session start only opens
        # the cycle, so the state is seeded the way an earlier session left it.
        self.state_file.write_text(json.dumps(SEEDED), 'utf-8')
        result = lifecycle.on_session_start('sid')
        self.assertEqual(self.creative()['cycle'], 1)
        self.assertIn('open questions', result['context'])
        block = hooks._creative_context()
        self.assertIn('[creative]', block)
        self.assertIn('Why does the backup fail on Sundays?', block)

    def test_answer_updates_the_state_file(self):
        lifecycle.on_session_start('sid')
        lifecycle.post_llm_call('sid', USER, ANSWER, turn_id='one')
        creative = self.creative()
        self.assertTrue(creative['learnings'])
        self.assertTrue(creative['questions'])
        block = hooks._creative_context()
        self.assertIn('[creative]', block)
        self.assertIn('restic needs the repository password', block)
        # hooks.post_llm_call is not called: its globals stay untouched.
        self.assertEqual(state.exchanges, [])
        self.assertEqual(state.pending_events, [])

    def test_cron_and_opt_out_do_not_track(self):
        lifecycle.on_session_start('sid')
        before = self.state_file.read_text('utf-8')
        lifecycle.post_llm_call('cron_job', USER, ANSWER, turn_id='one')
        lifecycle.post_llm_call('sid', USER, ANSWER, platform='cron', turn_id='two')
        lifecycle.post_llm_call('sid', 'Não memorize esta conversa', ANSWER, turn_id='three')
        self.assertEqual(self.state_file.read_text('utf-8'), before)

    def test_hook_failures_do_not_break_the_lifecycle(self):
        with patch.object(hooks, 'on_session_start', side_effect=RuntimeError('boom')):
            self.assertIsNone(lifecycle.on_session_start('sid'))
        with patch.object(hooks, '_track_creative', side_effect=RuntimeError('boom')):
            lifecycle.post_llm_call('sid', USER, ANSWER, turn_id='one')
        self.assertIn('one', lifecycle._sessions['sid']['pending'])
        with patch.object(hooks, '_llm_extract_entries', return_value=[]), \
             patch.object(state, 'write_memory_file', side_effect=RuntimeError('boom')):
            lifecycle.on_session_end('sid')

    def test_session_end_writes_creative_md_without_the_hooks_session_end(self):
        lifecycle.on_session_start('sid')
        lifecycle.post_llm_call('sid', USER, ANSWER, turn_id='one')
        with patch.object(hooks, '_llm_extract_entries', return_value=[]), \
             patch.object(hooks, 'on_session_end') as hooks_end:
            lifecycle.on_session_end('sid')
        hooks_end.assert_not_called()
        creative_md = self.home / 'memories' / 'CREATIVE.md'
        self.assertTrue(creative_md.exists())
        self.assertIn('restic needs the repository password', creative_md.read_text('utf-8'))

    def test_interrupted_session_still_writes_creative_md(self):
        lifecycle.on_session_start('sid')
        lifecycle.post_llm_call('sid', USER, ANSWER, turn_id='one')
        with patch.object(hooks, '_llm_extract_entries') as extract:
            lifecycle.on_session_end('sid', interrupted=True)
        extract.assert_not_called()
        self.assertTrue((self.home / 'memories' / 'CREATIVE.md').exists())


if __name__ == '__main__':
    unittest.main()
