"""setup.sh supports Hermes installed in Docker via --install-type docker (issue #32).

When Hermes runs inside a Docker container rather than directly on the host:
  - --install-type local|docker (default: local, or HERMES_INSTALL_TYPE) selects mode
  - --hermes-container <name> (or HERMES_CONTAINER) names the running container
  - pre-flight checks verify the container is running and contains `hermes`
  - hermes_cmd dispatches through `docker exec -i <container> hermes ...`
  - Phase 5b copies the enhancer, profile helper and redaction module instead of host symlinks
  - Phase 8 uses the shared Compose network for the stack and loopback for cron
  - Phase 10 prints a `docker restart` hint instead of querying host systemd
"""
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text(encoding='utf-8')


def extract(text, start_marker, end_marker):
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


PROFILE_BLOCK = extract(
    SETUP,
    'PROFILE_NAME=""',
    'VAULT_PATH="${VAULT_PATH:-${HERMES_HOME}/vault}"',
)
PREFLIGHT_BLOCK = extract(
    SETUP,
    'hermes_available() {',
    'banner "Phase 3: Python Dependencies"',
)
PHASE5B_BLOCK = extract(
    SETUP,
    'CE_SRC="${REPO_DIR}/scripts/context_enhancer.py"',
    '# ──────────────────────────────────────────────────────────────────────────────\n# Phase 6:',
)
HOST_REACHABLE_BLOCK = extract(
    SETUP,
    'host_reachable() {',
    'set_env_reported "EMBEDDING_API_BASE"',
)
QDRANT_REDIS_BLOCK = extract(
    SETUP,
    'if [ "${INSTALL_TYPE:-local}" = "docker" ]; then\n    set_env "QDRANT_URL"',
    'add_env "WIKI_ROOT"',
)


def run_args(args, extra_env=None):
    script = f'''set -euo pipefail
FAIL=0
fail() {{ printf "FAIL_CALL: %s\\n" "$1" >&2; FAIL=$((FAIL + 1)); }}
HOME="/tmp/testuser"
{PROFILE_BLOCK}
echo "INSTALL_TYPE=${{INSTALL_TYPE}}"
echo "HERMES_CONTAINER=${{HERMES_CONTAINER}}"
echo "PROFILE_NAME=${{PROFILE_NAME}}"
echo "HERMES_HOME=${{HERMES_HOME}}"
'''
    env = {k: v for k, v in os.environ.items()
           if k not in ('HERMES_INSTALL_TYPE', 'HERMES_CONTAINER', 'HERMES_HOME')}
    env.update(extra_env or {})
    return subprocess.run(['bash', '-c', script, '--'] + args,
                          capture_output=True, text=True, env=env)


def run_preflight_docker(running=True, hermes_ok=True, container='hermes-app'):
    with tempfile.TemporaryDirectory(prefix='memory-os-docker-pf-') as tmp:
        bindir = Path(tmp) / 'bin'
        bindir.mkdir()
        docker_log = Path(tmp) / 'docker.log'
        stub = f'''#!/bin/sh
printf '%s\\n' "$*" >> "{docker_log}"
if [ "$1" = "inspect" ]; then
    echo "{'true' if running else 'false'}"
    exit 0
fi
if [ "$1" = "exec" ]; then
    exit {0 if hermes_ok else 127}
fi
exit 1
'''
        (bindir / 'docker').write_text(stub, encoding='utf-8')
        (bindir / 'docker').chmod(0o755)
        script = f'''set -euo pipefail
PASS=0; FAIL=0; WARN=0
ok() {{ echo "OK: $1"; PASS=$((PASS + 1)); }}
fail() {{ echo "FAIL: $1"; FAIL=$((FAIL + 1)); }}
warn() {{ echo "WARN: $1"; WARN=$((WARN + 1)); }}
info() {{ echo "INFO: $1"; }}
INSTALL_TYPE="docker"
HERMES_CONTAINER="{container}"
HOME="{tmp}/home"
HERMES_HOME="{tmp}/hermes"
PATH="{bindir}:/usr/bin:/bin"
{PREFLIGHT_BLOCK}
echo "HERMES_BIN=${{HERMES_BIN:-}}"
if hermes_available; then echo "AVAILABLE=yes"; else echo "AVAILABLE=no"; fi
if [ "${{FAIL}}" -eq 0 ]; then
    hermes_cmd plugins list >/dev/null 2>&1 || true
fi
echo "FAIL_COUNT=${{FAIL}}"
'''
        env = dict(os.environ)
        env['PATH'] = f'{bindir}:/usr/bin:/bin'
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=env)
        log = docker_log.read_text(encoding='utf-8') if docker_log.exists() else ''
        return proc, proc.stdout + proc.stderr, log


class InstallTypeArgTests(unittest.TestCase):
    def test_defaults_to_local(self):
        proc = run_args([])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('INSTALL_TYPE=local', proc.stdout)
        self.assertIn('HERMES_CONTAINER=\n', proc.stdout)

    def test_docker_space_and_equals_forms(self):
        for args in (
            ['--install-type', 'docker', '--hermes-container', 'hermes-agent'],
            ['--install-type=docker', '--hermes-container=hermes-agent'],
        ):
            proc = run_args(args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('INSTALL_TYPE=docker', proc.stdout)
            self.assertIn('HERMES_CONTAINER=hermes-agent', proc.stdout)

    def test_env_var_configuration(self):
        proc = run_args([], extra_env={
            'HERMES_INSTALL_TYPE': 'docker',
            'HERMES_CONTAINER': 'my.hermes_1',
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('INSTALL_TYPE=docker', proc.stdout)
        self.assertIn('HERMES_CONTAINER=my.hermes_1', proc.stdout)

    def test_docker_without_container_fails(self):
        proc = run_args(['--install-type', 'docker'])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('--hermes-container', proc.stderr)

    def test_invalid_install_type_fails(self):
        for bad in ('podman', 'k8s', ''):
            proc = run_args(['--install-type', bad])
            self.assertNotEqual(proc.returncode, 0, f'expected failure for {bad!r}')

    def test_invalid_container_name_fails(self):
        for bad in ('-flag', 'a b', 'a/b', 'c;rm', ''):
            proc = run_args(['--install-type', 'docker', '--hermes-container', bad])
            self.assertNotEqual(proc.returncode, 0, f'expected failure for {bad!r}')

    def test_combined_with_profile(self):
        proc = run_args(['--profile', 'coder', '--install-type=docker', '--hermes-container=hermes-coder'])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('PROFILE_NAME=coder', proc.stdout)
        self.assertIn('INSTALL_TYPE=docker', proc.stdout)
        self.assertIn('HERMES_CONTAINER=hermes-coder', proc.stdout)
        self.assertRegex(proc.stdout, r'(?m)^HERMES_HOME=.*/\.hermes/profiles/coder$')


class DockerPreflightTests(unittest.TestCase):
    def test_running_container_with_hermes_passes_and_dispatches(self):
        proc, out, log = run_preflight_docker(running=True, hermes_ok=True, container='hermes-app')
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('OK: Hermes Agent CLI found in Docker container (hermes-app)', out)
        self.assertIn('HERMES_BIN=docker:hermes-app', out)
        self.assertIn('AVAILABLE=yes', out)
        self.assertIn('FAIL_COUNT=0', out)
        self.assertIn('inspect -f {{.State.Running}} hermes-app', log)
        self.assertIn('exec hermes-app hermes --version', log)
        self.assertRegex(log, r'(?m)^exec -i -e HERMES_HOME=.+/hermes hermes-app hermes plugins list$')

    def test_stopped_container_fails_preflight(self):
        proc, out, _ = run_preflight_docker(running=False, hermes_ok=True, container='hermes-app')
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("FAIL: Hermes Agent CLI not reachable in Docker container 'hermes-app'", out)
        self.assertIn('AVAILABLE=no', out)
        self.assertIn('FAIL_COUNT=1', out)

    def test_missing_hermes_binary_in_container_fails_preflight(self):
        proc, out, _ = run_preflight_docker(running=True, hermes_ok=False, container='hermes-app')
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("FAIL: Hermes Agent CLI not reachable in Docker container 'hermes-app'", out)
        self.assertIn('AVAILABLE=no', out)
        self.assertIn('FAIL_COUNT=1', out)


class DockerBehaviorTests(unittest.TestCase):
    def test_phase5b_copies_scripts_in_docker_mode(self):
        with tempfile.TemporaryDirectory(prefix='memory-os-5b-') as tmp:
            tmp = Path(tmp)
            repo, hermes = tmp / 'repo', tmp / 'hermes'
            (repo / 'scripts').mkdir(parents=True)
            (repo / 'docker' / 'worker' / 'tasks').mkdir(parents=True)
            (hermes / 'scripts').mkdir(parents=True)
            for name in ('context_enhancer.py', 'hermes_env.py'):
                src = repo / 'scripts' / name
                src.write_bytes((ROOT / 'scripts' / name).read_bytes())
                (hermes / 'scripts' / name).symlink_to(src)
            red_src = repo / 'docker' / 'worker' / 'tasks' / 'redaction.py'
            red_src.write_text('# red\n', encoding='utf-8')
            (hermes / 'scripts' / 'redaction.py').symlink_to(red_src)
            script = f'''set -euo pipefail
ok() {{ echo "OK: $1"; }}
fail() {{ echo "FAIL: $1"; }}
warn() {{ echo "WARN: $1"; }}
INSTALL_TYPE="docker"
REPO_DIR="{repo.as_posix()}"
HERMES_HOME="{hermes.as_posix()}"
{PHASE5B_BLOCK}
'''
            proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            ce = hermes / 'scripts' / 'context_enhancer.py'
            red = hermes / 'scripts' / 'redaction.py'
            self.assertTrue(ce.exists() and not ce.is_symlink())
            self.assertTrue(red.exists() and not red.is_symlink())
            self.assertFalse((ce.parent / 'hermes_env.py').is_symlink())
            repo.rename(tmp / 'checkout-hidden')
            subprocess.run(
                [sys.executable, '-I', '-c',
                 "import sys, types, runpy; sys.modules['requests'] = types.ModuleType('requests'); "
                 "runpy.run_path('context_enhancer.py')"],
                cwd=ce.parent, env={'HOME': str(tmp), 'HERMES_HOME': str(hermes)}, check=True,
            )
            self.assertEqual(red.read_text(encoding='utf-8'), '# red\n')
            self.assertIn('copied to', proc.stdout)

    def test_host_reachable_preserves_docker_internal_in_docker_mode(self):
        script = f'''set -euo pipefail
{HOST_REACHABLE_BLOCK}
INSTALL_TYPE="local"
echo "LOCAL=$(host_reachable 'http://host.docker.internal:11434/v1')"
INSTALL_TYPE="docker"
echo "DOCKER=$(host_reachable 'http://host.docker.internal:11434/v1')"
'''
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('LOCAL=http://127.0.0.1:11434/v1', proc.stdout)
        self.assertIn('DOCKER=http://host.docker.internal:11434/v1', proc.stdout)

    def test_phase8_uses_compose_services_for_qdrant_and_redis(self):
        with tempfile.TemporaryDirectory(prefix='memory-os-p8-') as tmp:
            env_file = Path(tmp) / '.env'
            env_file.write_text('', encoding='utf-8')
            script = f'''set -euo pipefail
add_env() {{ echo "$1=$2" >> "$ENV_FILE"; }}
set_env() {{ echo "$1=$2" >> "$ENV_FILE"; }}
ENV_FILE="{env_file.as_posix()}"
INSTALL_TYPE="docker"
QDRANT_HOST_PORT="6333"
QDRANT_KEY="test-key"
{QDRANT_REDIS_BLOCK}
'''
            proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text = env_file.read_text(encoding='utf-8')
            self.assertIn('QDRANT_URL=http://qdrant:6333', text)
            self.assertIn('REDIS_HOST=redis', text)
            self.assertIn('REDIS_PORT=6379', text)
            self.assertIn('QDRANT_API_KEY=test-key', text)

    def test_docker_network_required_before_cron(self):
        block = extract(SETUP, '# Redis and Qdrant publish only', '# ─')
        for network, status in [('bridge', 1), ('project_default', 0)]:
            script = """
INSTALL_TYPE=docker
COMPOSE_PROJECT_NAME=project
HERMES_CONTAINER=hermes
docker() { echo "$NETWORK"; }
fail() { echo "$1"; }
""" + block
            result = subprocess.run(['bash', '-c', script], env={'NETWORK': network},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, status, result.stderr)
            if status:
                self.assertIn('docker network connect project_default hermes', result.stdout)

    def test_docker_cron_uses_published_ports(self):
        block = extract(SETUP, 'install_cron() {', '    # Every copy of this job')
        script = block + """
    echo "$entry"
}
PROFILE_NAME=demo
REPO_DIR=/repo
HERMES_HOME=/profile
INSTALL_TYPE=docker
QDRANT_HOST_PORT=16333
REDIS_HOST_PORT=16379
install_cron watcher hourly watcher.py log
"""
        entry = subprocess.check_output(['bash', '-c', script], text=True)
        self.assertIn('QDRANT_URL=http://127.0.0.1:16333', entry)
        self.assertIn('REDIS_HOST=127.0.0.1 REDIS_PORT=16379 python3 scripts/watcher.py', entry)

    def test_setup_sh_syntax_valid(self):
        proc = subprocess.run(['bash', '-n', str(ROOT / 'setup.sh')], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_docker_restart_hint_in_phase10(self):
        self.assertIn('docker restart ${HERMES_CONTAINER}', SETUP)


if __name__ == '__main__':
    unittest.main()
