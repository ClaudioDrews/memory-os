"""setup.sh generates a Qdrant API key and writes it to both env files (v0.4.0).

Qdrant only checks the api-key header when it was started with one, so the
installer mirrors the Redis password: an existing key wins (environment
variable, then a key the profile .env already holds, then the Compose env file
a previous run wrote), otherwise a random one is generated. The value must
never be printed, and an installation that ran without a key needs its Qdrant
container recreated.
"""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()

PHASE7 = SETUP[SETUP.index('# Generate random Redis password'):SETUP.index('compose() { docker compose')]
ADD_ENV = SETUP[SETUP.index('add_env() {'):SETUP.index('# Same, but an existing line is replaced in place.')]
SET_ENV = SETUP[SETUP.index('set_env() {'):SETUP.index('if [ -z "${PROFILE_NAME}" ]; then')]
RECREATE = SETUP[SETUP.index('if [ "${QDRANT_KEY_CHANGED}" -eq 1 ]; then'):SETUP.index('if compose up -d 2>&1; then')]

PRELUDE = '''set -euo pipefail
ok() {{ echo "OK: $1"; }}
info() {{ echo "INFO: $1"; }}
warn() {{ echo "WARN: $1"; }}
fail() {{ echo "FAIL: $1"; }}
compose_value() {{ sed -n "s/^$1=//p" "${{DOCKER_ENV_FILE}}" 2>/dev/null | tail -1 || true; }}
PROFILE_NAME=""
QDRANT_HOST_PORT=6333
REDIS_HOST_PORT=6379
OPENROUTER_KEY=offline-test
EMBEDDING_API_BASE=http://host.docker.internal:11434/v1
EMBEDDING_MODEL=qwen3-embedding:0.6b
EMBEDDING_API_KEY=""
EMBEDDING_DIMS=1024
COLLECTION_NAME=knowledge_base
LLM_BACKEND=ollama
OLLAMA_BASE_URL=http://host.docker.internal:11434
OLLAMA_MODEL=deepseek-v4-flash:cloud
ENV_FILE="{hermes_env}"
DOCKER_ENV_FILE="{compose_env}"
HERMES_HOME="{tmp}/hermes"
VAULT_PATH="{tmp}/hermes/vault"
'''

HEX48 = re.compile(r'^[0-9a-f]{48}$')


def run_install(env=None, compose_env=None, hermes_env=None):
    """Run the key generation and both writes; return (process, compose env, Hermes .env)."""
    with tempfile.TemporaryDirectory(prefix='memory-os-qdrant-') as tmp:
        tmp = Path(tmp)
        compose_file = tmp / 'memory-os-compose.env'
        hermes_file = tmp / '.env'
        if compose_env is not None:
            compose_file.write_text(compose_env)
        if hermes_env is not None:
            hermes_file.write_text(hermes_env)
        script = (PRELUDE.format(tmp=tmp, compose_env=compose_file, hermes_env=hermes_file)
                  + PHASE7 + ADD_ENV + SET_ENV
                  + 'set_env "QDRANT_API_KEY" "${QDRANT_KEY}"\n'
                  + 'echo "FLAGS=${QDRANT_KEY_ADDED} ${QDRANT_KEY_CHANGED}"\n')
        child = {k: v for k, v in os.environ.items() if k != 'QDRANT_API_KEY'}
        child.update(env or {})
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=child)
        return (proc,
                compose_file.read_text() if compose_file.exists() else '',
                hermes_file.read_text() if hermes_file.exists() else '')


def run_recreate(changed, added):
    script = ('set -euo pipefail\n'
              'ok() { echo "OK: $1"; }\ninfo() { echo "INFO: $1"; }\nfail() { echo "FAIL: $1"; }\n'
              'compose() { echo "COMPOSE: $*"; }\n'
              'DOCKER_ENV_FILE=/tmp/compose.env\nCOMPOSE_PROJECT_NAME=memory-os-default\n'
              f'QDRANT_KEY_CHANGED={changed}\nQDRANT_KEY_ADDED={added}\n' + RECREATE)
    return subprocess.run(['bash', '-c', script], capture_output=True, text=True)


def value(text, key):
    for line in text.splitlines():
        if line.startswith(key + '='):
            return line.split('=', 1)[1]
    return None


class QdrantKeyTests(unittest.TestCase):
    def assert_never_printed(self, proc, key):
        self.assertNotIn(key, proc.stdout)
        self.assertNotIn(key, proc.stderr)

    def test_generates_a_key_when_there_is_none(self):
        proc, compose_text, hermes_text = run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        key = value(compose_text, 'QDRANT_API_KEY')
        self.assertRegex(key, HEX48)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), key)
        self.assertIn('FLAGS=0 0', proc.stdout)
        self.assert_never_printed(proc, key)

    def test_keeps_a_key_from_the_compose_env_file(self):
        existing = 'a' * 48
        proc, compose_text, hermes_text = run_install(
            compose_env=f'QDRANT_API_KEY={existing}\nREDIS_PASSWORD=x\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(value(compose_text, 'QDRANT_API_KEY'), existing)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), existing)
        self.assertIn('FLAGS=0 0', proc.stdout)
        self.assert_never_printed(proc, existing)

    def test_environment_variable_wins(self):
        from_env = 'b' * 48
        proc, compose_text, hermes_text = run_install(
            env={'QDRANT_API_KEY': from_env}, compose_env='QDRANT_API_KEY=' + 'c' * 48 + '\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(value(compose_text, 'QDRANT_API_KEY'), from_env)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), from_env)
        # the key changed, so the container has to be recreated; there was one before
        self.assertIn('FLAGS=0 1', proc.stdout)
        self.assert_never_printed(proc, from_env)

    def test_switch_from_no_key_is_flagged_once(self):
        proc, compose_text, hermes_text = run_install(compose_env='QDRANT_API_KEY=\nREDIS_PASSWORD=x\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        key = value(compose_text, 'QDRANT_API_KEY')
        self.assertRegex(key, HEX48)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), key)
        self.assertIn('FLAGS=1 1', proc.stdout)
        self.assert_never_printed(proc, key)

    def test_keeps_a_key_written_by_hand_in_the_profile_env(self):
        by_hand = 'd' * 48
        proc, compose_text, hermes_text = run_install(
            hermes_env=f'# written by hand\nQDRANT_API_KEY={by_hand}\n',
            compose_env='REDIS_PASSWORD=x\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(value(compose_text, 'QDRANT_API_KEY'), by_hand)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), by_hand)
        # Qdrant was started without a key, so this one only takes effect on a recreate
        self.assertIn('FLAGS=1 1', proc.stdout)
        self.assert_never_printed(proc, by_hand)

    def test_hand_written_key_beats_the_compose_file(self):
        by_hand = 'd' * 48
        proc, compose_text, hermes_text = run_install(
            hermes_env=f'QDRANT_API_KEY={by_hand}\n',
            compose_env='QDRANT_API_KEY=' + 'c' * 48 + '\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(value(compose_text, 'QDRANT_API_KEY'), by_hand)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), by_hand)
        # Qdrant runs with the Compose key, which is not the one the host scripts send
        self.assertIn('FLAGS=0 1', proc.stdout)
        self.assert_never_printed(proc, by_hand)

    def test_environment_variable_beats_a_hand_written_key(self):
        from_env = 'f' * 48
        proc, compose_text, hermes_text = run_install(
            env={'QDRANT_API_KEY': from_env},
            hermes_env='QDRANT_API_KEY=' + 'g' * 48 + '\n',
            compose_env='QDRANT_API_KEY=' + 'c' * 48 + '\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(value(compose_text, 'QDRANT_API_KEY'), from_env)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), from_env)
        self.assertIn('FLAGS=0 1', proc.stdout)
        self.assert_never_printed(proc, from_env)

    def test_a_quoted_key_loses_its_quotes(self):
        key = 'e' * 48
        proc, compose_text, hermes_text = run_install(hermes_env=f'QDRANT_API_KEY="{key}"\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(value(compose_text, 'QDRANT_API_KEY'), key)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), key)
        self.assertEqual(hermes_text.count('QDRANT_API_KEY='), 1)
        self.assert_never_printed(proc, key)

    def test_fills_an_empty_key_line(self):
        proc, compose_text, hermes_text = run_install(
            hermes_env='QDRANT_API_KEY=\n', compose_env='QDRANT_API_KEY=\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        key = value(compose_text, 'QDRANT_API_KEY')
        self.assertRegex(key, HEX48)
        self.assertEqual(value(hermes_text, 'QDRANT_API_KEY'), key)
        self.assertIn('FLAGS=1 1', proc.stdout)
        self.assert_never_printed(proc, key)

    def test_recreate_forces_only_qdrant_and_says_so_once(self):
        proc = run_recreate(1, 1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('COMPOSE: up -d --force-recreate qdrant', proc.stdout)
        self.assertEqual([l for l in proc.stdout.splitlines() if l.startswith('INFO:')],
                         ['INFO: Qdrant had no API key - recreating its container so the new key takes effect'])

    def test_no_recreate_when_the_key_did_not_change(self):
        proc = run_recreate(0, 0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn('COMPOSE:', proc.stdout)
        self.assertNotIn('INFO:', proc.stdout)

    def test_setup_writes_the_generated_key_to_both_files(self):
        self.assertIn('openssl rand -hex 24', SETUP)
        self.assertIn('QDRANT_API_KEY=${QDRANT_KEY}', SETUP)
        self.assertIn('set_env "QDRANT_API_KEY" "${QDRANT_KEY}"', SETUP)


if __name__ == '__main__':
    unittest.main()
