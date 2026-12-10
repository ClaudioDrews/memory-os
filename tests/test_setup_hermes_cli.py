"""setup.sh resolves the Hermes CLI once and puts it on PATH (v0.4.0).

A non-interactive shell often has no ~/.local/bin on PATH, and every later
phase gates a step on `command -v hermes`, so the run used to end with
"installed successfully" while Icarus, the facts provider, the session
database repair and the gateway had all been skipped.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()

PREFLIGHT = SETUP[SETUP.index('resolve_hermes_cli() {'):SETUP.index('banner "Phase 3: Python Dependencies"')]
SUMMARY = SETUP[SETUP.index('echo "  Passed:  ${PASS}"'):]

STUB = '#!/bin/sh\necho hermes\n'


def run(on_path=(), home_files=(), hermes_files=()):
    """Run the pre-flight block and the real summary; return (process, output)."""
    with tempfile.TemporaryDirectory(prefix='memory-os-hermes-') as tmp:
        tmp = Path(tmp)
        home, hermes_home, onpath = tmp / 'home', tmp / 'hermes', tmp / 'onpath'
        for directory in (home, hermes_home, onpath):
            directory.mkdir()
        for base, relatives in ((home, home_files), (hermes_home, hermes_files), (onpath, on_path)):
            for relative in relatives:
                path = base / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(STUB)
                path.chmod(0o755)
        script = f'''set -euo pipefail
PASS=0; FAIL=0; WARN=0
RED=''; GREEN=''; BOLD=''; NC=''
ok() {{ echo "OK: $1"; PASS=$((PASS + 1)); }}
fail() {{ echo "FAIL: $1"; FAIL=$((FAIL + 1)); }}
warn() {{ echo "WARN: $1"; WARN=$((WARN + 1)); }}
info() {{ echo "INFO: $1"; }}
banner() {{ echo "== $1 =="; }}
HOME="{home}"
HERMES_HOME="{hermes_home}"
PATH="{onpath}:/usr/bin:/bin"
DOCKER_ENV_FILE=/tmp/compose.env
COMPOSE_PROJECT_NAME=memory-os-default
VAULT_PATH=/tmp/vault
{PREFLIGHT}
echo "HERMES_BIN=${{HERMES_BIN:-}}"
if command -v hermes >/dev/null 2>&1; then echo "HERMES_ON_PATH=yes"; else echo "HERMES_ON_PATH=no"; fi
{SUMMARY}
'''
        env = dict(os.environ)
        env.update(HOME=str(home), PATH=f'{onpath}:/usr/bin:/bin')
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=env)
        return proc, proc.stdout + proc.stderr


class HermesCliTests(unittest.TestCase):
    def test_on_path_is_preflight_ok(self):
        proc, out = run(on_path=['hermes'])
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('OK: Hermes Agent CLI found', out)
        self.assertNotIn('FAIL:', out)
        self.assertIn('HERMES_ON_PATH=yes', out)
        self.assertIn('Memory OS installed successfully', out)

    def test_local_bin_is_resolved_and_put_on_path(self):
        proc, out = run(home_files=['.local/bin/hermes'])
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('OK: Hermes Agent CLI found', out)
        # a later `command -v hermes` has to work, not just the pre-flight check
        self.assertIn('HERMES_ON_PATH=yes', out)
        self.assertIn('Memory OS installed successfully', out)

    def test_absent_everywhere_fails_the_summary(self):
        proc, out = run()
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn('FAIL: Hermes Agent CLI not found', out)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', out)
        self.assertIn('HERMES_ON_PATH=no', out)
        # the run reaches the summary and fails there; no success banner
        self.assertIn('Passed:', out)
        self.assertIn('error(s) found', out)
        self.assertNotIn('Memory OS installed successfully', out)

    def test_documented_search_order(self):
        proc, out = run(home_files=['.local/bin/hermes'],
                        hermes_files=['bin/hermes', 'hermes-agent/venv/bin/hermes'])
        self.assertRegex(out, r'(?m)^HERMES_BIN=.*/\.local/bin/hermes$')
        proc, out = run(hermes_files=['bin/hermes', 'hermes-agent/venv/bin/hermes'])
        self.assertRegex(out, r'(?m)^HERMES_BIN=.*/hermes/bin/hermes$')
        proc, out = run(hermes_files=['hermes-agent/venv/bin/hermes'])
        self.assertRegex(out, r'(?m)^HERMES_BIN=.*/hermes-agent/venv/bin/hermes$')
        proc, out = run(on_path=['hermes'], home_files=['.local/bin/hermes'])
        self.assertRegex(out, r'(?m)^HERMES_BIN=.*/onpath/hermes$')


if __name__ == '__main__':
    unittest.main()
