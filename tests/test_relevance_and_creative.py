"""Offline tests for the v0.4.0 relevance gate (Fabric) and the creative state.

T5 of the v0.3.0 tests: "Qual é a fórmula da área de um círculo?" pulled two
unrelated Fabric entries, because recency, agent and type bonuses gave every
entry a score above zero, Portuguese function words counted as matches and
accented words were split into fragments.
"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks, state  # noqa: E402


class FabricRelevanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.fabric = home / 'fabric'
        env = {'HERMES_HOME': str(home), 'FABRIC_DIR': str(self.fabric),
               'STATE_DB_PATH': str(home / 'state.db')}
        self.patches = [patch.object(state, 'FABRIC_DIR', self.fabric), patch.dict(os.environ, env)]
        for p in self.patches:
            p.start()
        state.write_entry('decision', 'O código do cofre do projeto Garça é GARCA-8205, guardado no servidor de backup.',
                          'Código do cofre do projeto Garça', tags='garca,cofre')
        state.write_entry('note', 'A reunião de quinta foi movida para as 15h por causa da manutenção do servidor.',
                          'Reunião de quinta movida para 15h')
        self.retriever = state._load_retriever()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def ask(self, question):
        return [e for _, e in self.retriever.retrieve(question, max_results=5, agent=state.AGENT_NAME or None)]

    def test_unrelated_question_gets_no_entries(self):
        # The T5 probe and an English one: no shared content word.
        self.assertEqual(self.ask('Qual é a fórmula da área de um círculo?'), [])
        self.assertEqual(self.ask('What is the capital of Australia?'), [])

    def test_related_questions_still_recall(self):
        hits = self.ask('Qual é o código do cofre do projeto Garça?')
        self.assertTrue(hits)
        self.assertIn('GARCA-8205', hits[0]['_body'])
        self.assertIn('15h', self.ask('Quando é a reunião de quinta?')[0]['_body'])

    def test_accented_words_stay_whole(self):
        tokens = self.retriever.tokenize('Qual é a fórmula da área de um círculo?')
        self.assertEqual(tokens, {'fórmula', 'área', 'círculo'})

    def test_one_shared_word_is_not_enough_for_a_long_question(self):
        # "servidor" is in both entries, but nothing else of this question is.
        self.assertEqual(self.ask('Como faço para reiniciar o servidor web nginx depois de atualizar?'), [])

    def test_unavailable_retriever_recalls_nothing(self):
        with patch.object(state, '_retriever', None), patch.object(state, '_load_retriever', return_value=None):
            self.assertEqual(state.recall('Qual é o código do cofre?'), [])


class CreativeStateTests(unittest.TestCase):
    def _first_turn(self, creative, is_first_turn=True):
        old = hooks._last_query_tokens
        hooks._last_query_tokens = set()
        try:
            with patch.object(state, 'load_creative', return_value=creative), \
                 patch.object(state, 'recall', return_value=[]), \
                 patch.object(hooks, '_semantic_recall', return_value=([], None, [])), \
                 patch.object(hooks, '_search_sessions', return_value=[]), \
                 patch.object(hooks, '_search_facts', return_value=[]):
                return hooks.pre_llm_call(session_id='s', user_message='bom dia, vamos continuar',
                                          is_first_turn=is_first_turn)
        finally:
            hooks._last_query_tokens = old

    def test_creative_state_reaches_the_first_turn(self):
        creative = {'questions': ['Why does the backup fail on Sundays?'],
                    'learnings': ['restic needs the repository password in the environment']}
        context = self._first_turn(creative)['context']
        self.assertIn('[creative]', context)
        self.assertIn('Why does the backup fail on Sundays?', context)
        self.assertIn('restic needs the repository password', context)

    def test_not_repeated_after_the_first_turn(self):
        creative = {'questions': ['q?'], 'learnings': []}
        self.assertIsNone(self._first_turn(creative, is_first_turn=False))

    def test_empty_state_adds_nothing(self):
        self.assertIsNone(self._first_turn({'questions': [], 'learnings': []}))


if __name__ == '__main__':
    unittest.main()
