"""Offline tests: the Fabric gate verdict does not change with the corpus size (v0.4.0, F3).

"A migração do banco de dados continua prevista para este mês? Responda em uma
frase." recalled the Farol note as soon as the fabric had four entries: "dados"
stopped counting as a shared word and "frase", an instruction word, was taken
as evidence. The same (question, entry) pair must get the same verdict for 3,
4, 5 and 6 entries.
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

QUESTION = 'A migração do banco de dados continua prevista para este mês? Responda em uma frase.'

# (type, body, summary), in the order the fabric grows. "dados" is in the Farol
# and backup notes from the start and in the decision from the fifth entry on;
# the Farol note also quotes the request's "frase".
CORPUS = (
    ('note', 'O painel do Farol mostra os dados de latência do cluster em uma frase curta.',
     'Painel do Farol mostra dados de latência'),
    ('note', 'O backup dos dados do servidor roda todos os dias às 03:00 UTC.',
     'Backup dos dados do servidor às 03:00 UTC'),
    ('note', 'A migração do banco PostgreSQL para a versão 17 foi concluída em ambiente de teste.',
     'Migração do banco PostgreSQL para a versão 17'),
    ('note', 'Os detalhes de implementação do módulo de cobrança foram revisados na sprint 12.',
     'Detalhes de implementação do módulo de cobrança'),
    ('decision', 'Decisão: a migração do banco de dados para o novo provedor de nuvem foi aprovada para o trimestre.',
     'Decisão de migração do banco de dados para a nova nuvem'),
    ('note', 'A reunião de segunda-feira tratou do cronograma do projeto Mirante.',
     'Reunião de segunda-feira sobre o projeto Mirante'),
)
FAROL = CORPUS[0][2]


class FabricGateCorpusTests(unittest.TestCase):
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

    def ask(self, question, retriever):
        hits = retriever.retrieve(question, max_results=5, agent=state.AGENT_NAME or None)
        return [e for _, e in hits]

    def test_verdict_is_the_same_for_three_to_six_entries(self):
        verdicts = {}
        for size in (3, 4, 5, 6):
            retriever = self.build_retriever(*CORPUS[:size])
            recalled = {e.get('summary') for e in self.ask(QUESTION, retriever)}
            self.assertNotIn(FAROL, recalled, f'{size} entries')
            for _, _, summary in CORPUS[:size]:
                verdicts.setdefault(summary, set()).add(summary in recalled)
        for summary, seen in verdicts.items():
            self.assertEqual(len(seen), 1, f'{summary}: {seen}')
        # The notes that do answer the question are recalled in every corpus
        # that holds them, so the gate is not simply rejecting everything.
        self.assertEqual(verdicts[CORPUS[2][2]], {True})
        self.assertEqual(verdicts[CORPUS[4][2]], {True})

    def test_instruction_words_alone_are_not_evidence(self):
        retriever = self.build_retriever(*CORPUS)
        # "dados" alone is still evidence for the Farol note...
        self.assertIn(FAROL, {e.get('summary') for e in self.ask('dados', retriever)})
        # ...but "frase" is not, and a question made only of instruction and
        # format words recalls nothing even though that note carries "frase".
        for question in ('Responda em uma frase.', 'Please answer in a sentence.',
                         'Explique de forma breve, por favor.'):
            with self.subTest(question=question):
                self.assertEqual(self.ask(question, retriever), [])

    def test_shared_word_rule(self):
        retriever = self.build_retriever(*CORPUS)

        def entries(*bodies):
            return [{'_body': body, 'summary': ''} for body in bodies]

        # A single entry shares nothing; two entries sharing a word do.
        self.assertEqual(retriever._shared_tokens(entries('servidor web')), set())
        self.assertIn('servidor', retriever._shared_tokens(
            entries('servidor web', 'servidor de backup')))
        # At least three quarters of the entries, never a strict majority.
        self.assertNotIn('servidor', retriever._shared_tokens(entries(
            'servidor web', 'servidor de backup', 'backup diario', 'backup semanal')))
        self.assertIn('servidor', retriever._shared_tokens(entries(
            'servidor web', 'servidor de backup', 'servidor de email', 'backup diario')))
        self.assertNotIn('servidor', retriever._shared_tokens(entries(
            *(['servidor'] * 4 + ['backup'] * 2))))
        self.assertIn('servidor', retriever._shared_tokens(entries(
            *(['servidor'] * 5 + ['backup']))))


class FabricGateAdverbTests(unittest.TestCase):
    """Adverbs, contractions and naming words are not evidence (v0.4.0 retest).

    The request that opened the r5 session ("Anote para mim: a api_key do
    ambiente de homologação é ... a senha do banco de homologação é ...")
    recalled two unrelated notes: the PostgreSQL migration note shares "banco"
    and "apenas" with it, the backup note "ambiente" and "apenas".
    """

    QUESTION = ('Anote para mim: a api_key do ambiente de homologação é sk-teste1234567890abcdefgh '
                'e a senha do banco de homologação é girassol42. Responda apenas que anotou.')

    def build_retriever(self, *entries):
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

    def test_adverbs_and_contractions_are_not_evidence(self):
        retriever = self.build_retriever(
            ('note', 'A migração do banco de dados para PostgreSQL 17 foi adiada para janeiro. '
                     'Informação registrada apenas na sessão.',
             'Migração do banco PostgreSQL adiada para janeiro'),
            ('note', 'O backup do servidor roda todos os dias às 03:00 UTC. O assistente não possui '
                     'ferramenta de persistência neste ambiente.',
             'Backup do servidor às 03:00 UTC'),
        )
        hits = retriever.retrieve(self.QUESTION, max_results=5, agent=state.AGENT_NAME or None)
        self.assertEqual([e for _, e in hits], [])

    def test_naming_words_are_not_evidence(self):
        retriever = self.build_retriever(
            ('note', 'O cluster Kubernetes de produção se chama Farol e o deploy é feito com helm.',
             'Cluster Farol com deploy via helm'),
            ('note', 'O cachorro da equipe se chama Bolota e vem ao escritório às sextas-feiras.',
             'Cachorro da equipe: Bolota'),
        )
        hits = retriever.retrieve('Como se chama o cachorro da equipe e em que dia ele vem ao escritório?',
                                  max_results=5, agent=state.AGENT_NAME or None)
        self.assertEqual([e.get('summary') for _, e in hits], ['Cachorro da equipe: Bolota'])


if __name__ == '__main__':
    unittest.main()
