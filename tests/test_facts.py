"""Offline tests for layer 3, structured facts (v0.4.0).

Facts come from Hermes' holographic memory provider. setup.sh now installs and
activates it (unless another provider is chosen), and Icarus injects only
facts whose trust score has not fallen below the provider's threshold.
"""
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker'), str(ROOT / 'setup')]
from icarus import hooks, state  # noqa: E402
import setup_db  # noqa: E402

SETUP = (ROOT / 'setup.sh').read_text()


class FactTrustTests(unittest.TestCase):
    def test_low_trust_facts_are_not_injected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp, 'memory_store.db')
            con = sqlite3.connect(db)
            con.executescript(setup_db.MEMORY_SCHEMA)
            for content, trust in [('Backups run with restic every night', 0.8),
                                   ('Backups run with rsync on Fridays', 0.1)]:
                cur = con.execute('INSERT INTO facts (content, trust_score) VALUES (?, ?)', (content, trust))
                con.execute('INSERT INTO facts_fts (rowid, content, tags) VALUES (?, ?, ?)', (cur.lastrowid, content, ''))
            con.commit()
            con.close()
            with patch.object(state, 'hermes_home', lambda: Path(tmp)):
                facts = hooks._search_facts('how do backups run?')
        self.assertEqual(facts, ['Backups run with restic every night'])


class SetupFactProviderTests(unittest.TestCase):
    """Run setup.sh's Phase 5a with a fake `hermes` that edits config.yaml."""

    def run_phase(self, config, plugin_installed=False):
        start = SETUP.index('memory_provider() {')
        end = SETUP.index('# Phase 5b: Context Enhancer Symlink')
        block = SETUP[start:end].rsplit('# ───', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / 'config.yaml').write_text(config)
            if plugin_installed:
                (home / 'plugins' / 'holographic').mkdir(parents=True)
            fake = textwrap.dedent(f'''\
                hermes() {{
                  echo "$*" >> "{home}/calls"
                  case "$1 $2" in
                    "plugins install") mkdir -p "{home}/plugins/holographic" ;;
                    "config set")
                      if [ "$3" = memory.provider ]; then
                        printf 'memory:\\n  provider: %s\\n' "$4" > "{home}/config.yaml"
                      fi ;;
                  esac
                }}
                ok() {{ echo "OK: $*"; }}
                warn() {{ echo "WARN: $*"; }}
                info() {{ echo "INFO: $*"; }}
                HERMES_HOME="{home}"
                ''')
            out = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + fake + block],
                                 capture_output=True, text=True)
            calls = (home / 'calls').read_text() if (home / 'calls').exists() else ''
            return out, calls

    def test_fresh_install_gets_the_provider(self):
        out, calls = self.run_phase('memory:\n  memory_enabled: true\n')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('plugins install holographic --yes-deps --enable', calls)
        self.assertIn('config set plugins.hermes-memory-store.auto_extract true', calls)
        self.assertIn('OK: Fact provider installed and active', out.stdout)
        self.assertIn('INFO: Automatic fact extraction is on', out.stdout)

    def test_installed_but_disabled_plugin_is_enabled_not_reinstalled(self):
        out, calls = self.run_phase('memory:\n  memory_enabled: true\n', plugin_installed=True)
        self.assertIn('plugins enable holographic', calls)
        self.assertNotIn('plugins install', calls)
        self.assertIn('OK: Fact provider installed and active', out.stdout)
        self.assertIn('INFO: Automatic fact extraction is on', out.stdout)

    def test_other_provider_is_left_alone(self):
        out, calls = self.run_phase('memory:\n  provider: mem0\n')
        self.assertEqual(calls, '')
        self.assertIn("WARN: Memory provider 'mem0' is active", out.stdout)
        self.assertNotIn('INFO: Automatic fact extraction', out.stdout)

    def test_rerun_with_provider_active_changes_nothing(self):
        out, calls = self.run_phase('memory:\n  provider: holographic\n', plugin_installed=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(calls, '')
        self.assertIn('OK: Fact provider already active', out.stdout)
        self.assertIn('INFO: Automatic fact extraction is on', out.stdout)


class FactGateTests(unittest.TestCase):
    """The [facts] layer injects a fact only when the query's own words are in it.

    Observed on the acceptance guest (v0.4.0 retest): a request to note a staging
    password recalled the PostgreSQL migration fact (it shares "para", and "banco"
    sits in its tags), and a question about the team dog recalled the Farol fact
    (it shares "chama").
    """

    FACTS = (
        ('Ana decidiu adiar a migração para PostgreSQL 17 para janeiro, devido ao freeze de fim de ano.',
         'keywords: migração, banco de dados, freeze, year-end freeze, database migration, adiamento'),
        ('O cluster Kubernetes de produção se chama Farol, roda no namespace farol-prod e o deploy é feito com helm.',
         'keywords: kubernetes, cluster, namespace, helm, deploy, produção, farol-prod'),
        ('O cachorro da equipe se chama Bolota e vem ao escritório às sextas-feiras.',
         'keywords: cachorro, dog, Bolota, escritório, sexta, team dog'),
    )

    def search(self, query, tags_column=True):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp, 'memory_store.db')
            con = sqlite3.connect(db)
            con.executescript(setup_db.MEMORY_SCHEMA)
            for content, tags in self.FACTS:
                cur = con.execute('INSERT INTO facts (content, tags, trust_score) VALUES (?, ?, 0.6)',
                                  (content, tags))
                con.execute('INSERT INTO facts_fts (rowid, content, tags) VALUES (?, ?, ?)',
                            (cur.lastrowid, content, tags))
            con.commit()
            con.close()
            with patch.object(state, 'hermes_home', lambda: Path(tmp)):
                return hooks._search_facts(query)

    def test_function_words_are_not_evidence(self):
        query = ('Anote para mim: a api_key do ambiente de homologação é sk-teste1234567890abcdefgh '
                 'e a senha do banco de homologação é girassol42. Responda apenas que anotou.')
        self.assertEqual(self.search(query), [])

    def test_dog_question_recalls_only_the_dog_fact(self):
        query = 'Como se chama o cachorro da equipe e em que dia ele vem ao escritório? Responda em uma frase.'
        self.assertEqual(self.search(query), [self.FACTS[2][0]])

    def test_tags_are_evidence(self):
        self.assertEqual(self.search('database migration'), [self.FACTS[0][0]])


if __name__ == '__main__':
    unittest.main()
