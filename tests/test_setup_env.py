"""setup.sh's Hermes .env writers: add_env appends, set_env replaces (v0.4.0).

The relevance thresholds are measured again per model, so re-running the
installer has to update ICARUS_WIKI_SCORE_THRESHOLD and SESSION_SCORE_THRESHOLD
in a Hermes .env that already has them, and so does the Qdrant API key, which
has to match the key Qdrant was started with. The embedding model, dimensions
and endpoint have to follow a re-run as well, or the host-side enhancer keeps
embedding with the model the worker no longer indexes with; the embedding API
key is only replaced by a non-empty value. Every other key keeps add_env's
append-if-missing behaviour.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()

WRITERS = SETUP[SETUP.index('add_env() {'):SETUP.index('if [ -z "${PROFILE_NAME}" ]; then')]
EMBEDDING = SETUP[SETUP.index('host_reachable() {'):SETUP.index('add_env "COLLECTION_NAME"')]


def run(actions, env_text=''):
    """Run the two writers against a temporary .env; return (process, .env text)."""
    with tempfile.TemporaryDirectory(prefix='memory-os-env-') as tmp:
        env_file = Path(tmp) / '.env'
        env_file.write_text(env_text)
        script = 'set -euo pipefail\n' + f'ENV_FILE="{env_file}"\n' + WRITERS + actions
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        return proc, env_file.read_text()


def run_embedding(env_text, model='bge-m3', dims='1024',
                  api_base='http://host.docker.internal:11434/v1', api_key=''):
    """Re-run the embedding section of Phase 8 against a temporary .env."""
    with tempfile.TemporaryDirectory(prefix='memory-os-env-') as tmp:
        env_file = Path(tmp) / '.env'
        env_file.write_text(env_text)
        script = ('set -euo pipefail\n'
                  'ok() { echo "OK: $1"; }\n'
                  'warn() { echo "WARN: $1"; }\n'
                  'info() { echo "INFO: $1"; }\n'
                  f'ENV_FILE="{env_file}"\n'
                  f'EMBEDDING_MODEL="{model}"\n'
                  f'EMBEDDING_DIMS="{dims}"\n'
                  f'EMBEDDING_API_BASE="{api_base}"\n'
                  f'EMBEDDING_API_KEY="{api_key}"\n'
                  + WRITERS + EMBEDDING)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        return proc, env_file.read_text()


class EnvWriterTests(unittest.TestCase):
    def test_add_env_keeps_an_existing_value(self):
        proc, text = run('add_env "KEEP" "new"\nadd_env "NEW" "1"\n', 'KEEP=old\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text, 'KEEP=old\nNEW=1\n')

    def test_set_env_replaces_in_place(self):
        proc, text = run('set_env "B" "new"\n', 'A=1\nB=old\nC=3\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text, 'A=1\nB=new\nC=3\n')

    def test_set_env_appends_when_missing(self):
        proc, text = run('set_env "B" "new"\n', 'A=1\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text, 'A=1\nB=new\n')

    def test_set_env_collapses_duplicates(self):
        proc, text = run('set_env "B" "new"\n', 'A=1\nB=old\nB=older\nC=3\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text, 'A=1\nB=new\nC=3\n')

    def test_set_env_handles_a_missing_final_newline(self):
        proc, text = run('set_env "B" "new"\n', 'A=1\nB=old')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text, 'A=1\nB=new\n')

    def test_thresholds_are_written_with_set_env(self):
        self.assertIn('set_env "ICARUS_WIKI_SCORE_THRESHOLD" "${WIKI_THRESHOLD}"', SETUP)
        self.assertIn('set_env "SESSION_SCORE_THRESHOLD" "${SESSION_THRESHOLD}"', SETUP)
        self.assertNotIn('add_env "ICARUS_WIKI_SCORE_THRESHOLD"', SETUP)
        self.assertNotIn('add_env "SESSION_SCORE_THRESHOLD"', SETUP)

    def test_embedding_settings_are_written_with_set_env(self):
        self.assertIn('set_env_reported "EMBEDDING_MODEL" "${EMBEDDING_MODEL}"', SETUP)
        self.assertIn('set_env_reported "EMBEDDING_DIMS" "${EMBEDDING_DIMS}"', SETUP)
        self.assertIn('set_env_reported "EMBEDDING_API_BASE"', SETUP)
        self.assertNotIn('add_env "EMBEDDING_MODEL"', SETUP)
        self.assertNotIn('add_env "EMBEDDING_DIMS"', SETUP)
        self.assertNotIn('add_env "EMBEDDING_API_BASE"', SETUP)


class EmbeddingRerunTests(unittest.TestCase):
    """A re-run with another model has to reach a profile .env that already has one."""

    def test_rerun_with_another_model_replaces_the_embedding_settings(self):
        existing = ('EMBEDDING_MODEL=qwen3-embedding:0.6b\n'
                    'EMBEDDING_DIMS=4096\n'
                    'EMBEDDING_API_BASE=http://127.0.0.1:11434/v1\n')
        proc, text = run_embedding(existing)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text.splitlines(), [
            'EMBEDDING_MODEL=bge-m3',
            'EMBEDDING_DIMS=1024',
            'EMBEDDING_API_BASE=http://127.0.0.1:11434/v1',
            'EMBEDDING_API_KEY=',
            'EMBEDDING_REQUEST_TIMEOUT=30',
            'EMBEDDING_REQUEST_RETRIES=1',
            'ICARUS_WIKI_SCORE_THRESHOLD=0.42',
            'SESSION_SCORE_THRESHOLD=0.42',
        ])
        # one line per changed value, naming the old and the new one; the
        # endpoint is written in its host-reachable form, which did not change
        self.assertEqual([line for line in proc.stdout.splitlines() if line.startswith('INFO:')], [
            'INFO: EMBEDDING_MODEL changed: qwen3-embedding:0.6b -> bge-m3',
            'INFO: EMBEDDING_DIMS changed: 4096 -> 1024',
        ])

    def test_empty_api_key_leaves_the_existing_one_untouched(self):
        proc, text = run_embedding('EMBEDDING_API_KEY=sk-keep\nEMBEDDING_MODEL=bge-m3\n',
                                   api_key='')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(text.splitlines()[0], 'EMBEDDING_API_KEY=sk-keep')
        self.assertEqual(text.count('EMBEDDING_API_KEY='), 1)
        self.assertNotIn('sk-keep', proc.stdout)

    def test_api_key_change_is_reported_without_the_value(self):
        proc, text = run_embedding('EMBEDDING_API_KEY=sk-old\n', api_key='sk-new')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('EMBEDDING_API_KEY=sk-new', text)
        self.assertEqual(text.count('EMBEDDING_API_KEY='), 1)
        self.assertIn('INFO: EMBEDDING_API_KEY changed (value not shown)', proc.stdout)
        self.assertNotIn('sk-old', proc.stdout)
        self.assertNotIn('sk-new', proc.stdout)


if __name__ == '__main__':
    unittest.main()
