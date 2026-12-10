"""setup.sh's Hermes .env writers: add_env appends, set_env replaces (v0.4.0).

The relevance thresholds are measured again per model, so re-running the
installer has to update ICARUS_WIKI_SCORE_THRESHOLD and SESSION_SCORE_THRESHOLD
in a Hermes .env that already has them, and so does the Qdrant API key, which
has to match the key Qdrant was started with; every other key keeps add_env's
append-if-missing behaviour.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()

WRITERS = SETUP[SETUP.index('add_env() {'):SETUP.index('if [ -z "${PROFILE_NAME}" ]; then')]


def run(actions, env_text=''):
    """Run the two writers against a temporary .env; return (process, .env text)."""
    with tempfile.TemporaryDirectory(prefix='memory-os-env-') as tmp:
        env_file = Path(tmp) / '.env'
        env_file.write_text(env_text)
        script = 'set -euo pipefail\n' + f'ENV_FILE="{env_file}"\n' + WRITERS + actions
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


if __name__ == '__main__':
    unittest.main()
