"""Offline tests: the creative block reaches a first turn with no content word (v0.4.0, D21).

``pre_llm_call`` returned None as soon as ``_tokenize`` found no content token,
before the creative block was built. A session that opened with "please help
me" or "👍" therefore carried no creative state on its first turn.
"""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks, state  # noqa: E402

CREATIVE = {'questions': ['Why does the backup fail on Sundays?'],
            'learnings': ['restic needs the repository password in the environment']}


class CreativeBlockTests(unittest.TestCase):
    def turn(self, message, is_first_turn, creative=CREATIVE):
        """One pre_llm_call with every source of recall and of state faked."""
        old = hooks._last_query_tokens
        hooks._last_query_tokens = set()
        try:
            with patch.object(state, 'load_creative', return_value=creative), \
                 patch.object(state, 'recall', Mock(return_value=[])) as recall, \
                 patch.object(hooks, '_semantic_recall', Mock(return_value=([], None, []))) as semantic, \
                 patch.object(hooks, '_search_sessions', Mock(return_value=[])) as sessions, \
                 patch.object(hooks, '_search_facts', Mock(return_value=[])) as facts:
                result = hooks.pre_llm_call(session_id='s', user_message=message,
                                            is_first_turn=is_first_turn)
        finally:
            hooks._last_query_tokens = old
        return result, (recall, semantic, sessions, facts)

    def test_first_turn_without_content_words_gets_the_creative_block(self):
        for message in ('please help me', '👍'):
            with self.subTest(message=message):
                self.assertEqual(hooks._tokenize(message), set())
                result, searches = self.turn(message, True)
                self.assertIn('[creative] your creative state (CREATIVE.md):', result['context'])
                self.assertIn('Why does the backup fail on Sundays?', result['context'])
                self.assertIn('restic needs the repository password in the environment', result['context'])
                for search in searches:
                    search.assert_not_called()

    def test_later_turn_without_content_words_injects_nothing(self):
        for message in ('please help me', '👍'):
            with self.subTest(message=message):
                result, searches = self.turn(message, False)
                self.assertIsNone(result)
                for search in searches:
                    search.assert_not_called()

    def test_first_turn_without_creative_state_injects_nothing(self):
        result, _ = self.turn('please help me', True, creative={'questions': [], 'learnings': []})
        self.assertIsNone(result)


if __name__ == '__main__':
    unittest.main()
