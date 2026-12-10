"""Offline tests: the Fabric relevance gate does not fire on common words (v0.4.0, D19).

A question of up to three content words passed the gate on a single matched
word, so "dias uteis" recalled the reimbursement policy, "segunda-feira" the
meeting note and "o cliente pode comprar" the reimbursement policy. A word
that says nothing about what an entry is about is not evidence; a rare word
still is.
"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import state  # noqa: E402

REIMBURSEMENT = ('Politica de reembolso de viagem: o cliente pode comprar a passagem e '
                 'receber de volta as despesas de viagem, passagens, hotel e refeicoes '
                 'em ate 30 dias uteis.')
MEETING = ('Reuniao de segunda-feira sobre o cronograma do projeto Mirante e as metas '
           'trimestrais.')
SERVER_DOWN = 'O servidor de backup caiu durante a janela de manutencao.'
SERVER_UP = 'O servidor web foi atualizado para a versao nova.'


class FabricGateTests(unittest.TestCase):
    def build_retriever(self, *entries):
        """A retriever over a temporary fabric holding (type, body, summary) entries."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        fabric = home / 'fabric'
        env = {'HERMES_HOME': str(home), 'FABRIC_DIR': str(fabric),
               'STATE_DB_PATH': str(home / 'state.db')}
        with patch.object(state, 'FABRIC_DIR', fabric), patch.dict(os.environ, env):
            for entry_type, body, summary in entries:
                state.write_entry(entry_type, body, summary)
            return state._load_retriever()

    def setUp(self):
        self.retriever = self.build_retriever(
            ('decision', REIMBURSEMENT, 'Politica de reembolso de viagem'),
            ('note', MEETING, 'Reuniao de segunda-feira: cronograma e metas trimestrais'),
        )

    def ask(self, question, retriever=None):
        retriever = retriever or self.retriever
        hits = retriever.retrieve(question, max_results=5, agent=state.AGENT_NAME or None)
        return [e for _, e in hits]

    def test_common_words_alone_recall_nothing(self):
        for question in ('dias uteis', 'segunda-feira', 'o cliente pode comprar',
                         'produto interno bruto', 'receita de bolo'):
            with self.subTest(question=question):
                self.assertEqual(self.ask(question), [])

    def test_specific_words_still_recall(self):
        hits = self.ask('politica de reembolso de viagem')
        self.assertEqual(len(hits), 1)
        self.assertIn('30 dias uteis', hits[0]['_body'])
        hits = self.ask('reuniao de segunda-feira sobre o cronograma')
        self.assertEqual(len(hits), 1)
        self.assertIn('metas trimestrais', hits[0]['_body'])

    def test_one_rare_word_is_enough(self):
        for question in ('mirante', 'reembolso', '30'):
            with self.subTest(question=question):
                hits = self.ask(question)
                self.assertEqual(len(hits), 1, question)

    def test_a_word_every_entry_shares_is_not_evidence(self):
        retriever = self.build_retriever(
            ('note', SERVER_DOWN, 'Queda do servidor de backup'),
            ('note', SERVER_UP, 'Atualizacao do servidor web'),
        )
        self.assertEqual(self.ask('servidor', retriever), [])

    def test_a_single_entry_fabric_still_recalls(self):
        retriever = self.build_retriever(('note', SERVER_DOWN, 'Queda do servidor de backup'))
        self.assertEqual(len(self.ask('servidor', retriever)), 1)


if __name__ == '__main__':
    unittest.main()
