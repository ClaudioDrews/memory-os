"""Offline tests: automatic capture does not feed the Fabric with what was just recalled (v0.4.0, F10).

When the answer quotes the memory the hook injected, the extractor turns the
recalled facts into entries and capture writes them: six entries for three
taught facts. An entry that only restates the injected context must not be
written. All writes are confined to temporary paths.
"""
import sqlite3
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks, lifecycle, state  # noqa: E402

INJECTED = ('[fabric] relevant to your request:\n'
            '  [2026-12-01 10:00] icarus: O código do cofre do projeto Garça é GARCA-8205')
RESTATED = {'type': 'note',
            'content': 'O código do cofre do projeto Garça é GARCA-8205.',
            'summary': 'Código do cofre do projeto Garça'}
NEW_SPECIFICS = {'type': 'note',
                 'content': 'A porta do cofre do projeto Garça foi trocada para 7741.',
                 'summary': 'Porta do cofre trocada para 7741'}
USER = 'Qual é o código do cofre do projeto Garça?'
ANSWER = 'O código do cofre é GARCA-8205, conforme registrado na memória. ' * 3


class CaptureRestatementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.fabric = self.home / 'fabric'
        self.fabric.mkdir()
        for attr, value in (('HERMES_HOME', self.home), ('FABRIC_DIR', self.fabric),
                            ('AGENT_NAME', 'test'), ('_STATE_FILE', self.home / '.icarus-state.json')):
            patcher = patch.object(state, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(state, 'hermes_home', return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        lifecycle._sessions.clear()
        self.addCleanup(lifecycle._sessions.clear)

    def run_turn(self, entries, injected=None, user=USER, answer=ANSWER):
        """One turn; injected is the context pre_llm_call returns (None: no call)."""
        with patch.object(hooks, 'pre_llm_call',
                          return_value={'context': injected} if injected else None), \
             patch.object(hooks, '_llm_extract_entries', return_value=entries) as extract:
            lifecycle.on_session_start('sid')
            if injected:
                lifecycle.pre_llm_call('sid', user)
            lifecycle.post_llm_call('sid', user, answer, turn_id='one')
            lifecycle.on_session_end('sid')
        return extract

    def fabric_files(self):
        return sorted(p.name for p in self.fabric.glob('*.md'))

    def turn_status(self):
        con = sqlite3.connect(self.home / 'icarus-capture.sqlite3')
        try:
            return con.execute('SELECT status FROM turns').fetchone()[0]
        finally:
            con.close()

    def test_restated_entry_is_not_written(self):
        self.run_turn([RESTATED], injected=INJECTED)
        self.assertEqual(self.fabric_files(), [])
        self.assertEqual(self.turn_status(), 'restated_context')

    def test_entry_with_new_specifics_is_written(self):
        self.run_turn([NEW_SPECIFICS], injected=INJECTED)
        self.assertEqual(len(self.fabric_files()), 1)
        self.assertEqual(self.turn_status(), 'processed')
        self.assertIn('7741', (self.fabric / self.fabric_files()[0]).read_text('utf-8'))

    def test_turn_without_injected_context_is_unchanged(self):
        extract = self.run_turn([RESTATED])
        self.assertEqual(len(self.fabric_files()), 1)
        self.assertEqual(self.turn_status(), 'processed')
        self.assertEqual(extract.call_args.args[0],
                         'User:\n' + USER + '\nAssistant:\n' + ANSWER)

    def test_injected_blocks_are_stripped_from_the_user_text(self):
        user = ('[fabric] relevant to your request:\n'
                '  [2026-12-01 10:00] icarus: O código do cofre é GARCA-8205\n'
                '\n'
                '[memory-retrieval-warning]\n'
                'Dense semantic Wiki retrieval degraded (timeout).\n'
                '\n'
                + USER)
        extract = self.run_turn([], user=user)
        transcript = extract.call_args.args[0]
        self.assertNotIn('[fabric]', transcript)
        self.assertNotIn('[memory-retrieval-warning]', transcript)
        self.assertNotIn('Dense semantic Wiki retrieval degraded', transcript)
        self.assertIn('User:\n' + USER + '\nAssistant:\n', transcript)

    def test_threshold_is_seventy_percent_of_the_entry_tokens(self):
        injected = 'alpha bravo charlie delta echo foxtrot golf hotel india juliett'
        self.assertTrue(lifecycle._restates_injected(
            {'content': 'alpha bravo charlie delta echo foxtrot golf kilo lima', 'summary': ''},
            injected))
        self.assertFalse(lifecycle._restates_injected(
            {'content': 'alpha bravo charlie delta echo foxtrot kilo lima mike', 'summary': ''},
            injected))
        self.assertFalse(lifecycle._restates_injected(
            {'content': 'alpha bravo charlie delta echo foxtrot golf kilo lima', 'summary': ''},
            ''))

    def test_injected_text_is_bounded(self):
        long_context = '[fabric] ' + 'palavra ' * 5000
        with patch.object(hooks, 'pre_llm_call', return_value={'context': long_context}):
            lifecycle.on_session_start('sid')
            lifecycle.pre_llm_call('sid', USER)
            lifecycle.post_llm_call('sid', USER, ANSWER, turn_id='one')
        injected = lifecycle._sessions['sid']['pending']['one'][3]
        self.assertEqual(lifecycle._INJECTED_MAX_CHARS, 20000)
        self.assertEqual(len(injected), 20000)


if __name__ == '__main__':
    unittest.main()
