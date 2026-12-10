"""setup.sh installs into the interpreter Hermes v1.0 actually runs (v0.4.0).

The runtime is the standalone interpreter under ~/.hermes/tools/python-*, not
the pre-1.0 venv, and every install route is verified with that same
interpreter before it is reported as ok: uv exiting 0 says nothing about
whether the runtime can import fastembed.
"""
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()

PHASE3 = SETUP[SETUP.index('REQ_FILE="${REPO_DIR}/requirements.txt"'):
               SETUP.index('banner "Phase 4: Database Setup"')]

SYSTEM_MODULES = ['requests', 'aiohttp', 'arq', 'redis', 'dotenv', 'yaml',
                  'qdrant_client', 'httpx', 'fastembed']
HERMES_MODULES = ['requests', 'fastembed']

BASH = shutil.which('bash')
# A hermetic PATH: a real uv or python3 on the machine must not leak into the run.
TOOLS = ('ls', 'sort', 'tail', 'tr', 'grep', 'cat', 'sed', 'awk', 'dirname', 'id', 'bash', 'sh')


def make_tools_dir(path):
    path.mkdir()
    for name in TOOLS:
        found = shutil.which(name)
        if found:
            (path / name).symlink_to(found)

INTERPRETER = r'''#!/bin/sh
# Fake interpreter: records its argv, answers -c "import ..." from the list of
# importable modules, and reports the user site and purelib directories.
# -I (how Hermes starts its runtime) drops the user site, so the list can
# differ from the one a plain python3 imports.
printf '%s\n' "$*" >> "{log}"
isolated=1
if [ "$1" = "-I" ]; then shift; else isolated=0; fi
case "$1" in
    -c)
        case "$2" in
            *getusersitepackages*) printf '%s\n' "{usersite}"; exit 0 ;;
            *sysconfig*) printf '%s\n' "{purelib}"; exit 0 ;;
            "import "*)
                if [ "$isolated" = 1 ]; then list="{importable}"; else list="{importable_plain}"; fi
                for module in $(printf '%s' "${{2#import }}" | tr ',' ' '); do
                    grep -qx -- "$module" "$list" || exit 1
                done
                exit 0 ;;
            *) exit 0 ;;
        esac ;;
    -m)
        [ "$2" = "pip" ] || exit 1
        if [ "$3" = "--version" ]; then exit {pip_version_rc}; fi
        exit {pip_rc} ;;
esac
exit 0
'''

UV = r'''#!/bin/sh
# Fake uv: records its argv, and can make one --target route "install" modules.
printf 'uv %s\n' "$*" >> "{log}"
prev=""
for arg in "$@"; do
    if [ "$prev" = "--target" ]; then
        case "$arg" in
{cases}
        esac
    fi
    prev="$arg"
done
exit {rc}
'''


def make_interpreter(path, log, importable, usersite, purelib, pip_available=1, pip_rc=0,
                     importable_plain=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(INTERPRETER.format(log=log, importable=importable, usersite=usersite,
                                       purelib=purelib, pip_version_rc=0 if pip_available else 1,
                                       pip_rc=pip_rc, importable_plain=importable_plain or importable))
    path.chmod(0o755)


def make_uv(path, log, fixes=(), rc=0):
    cases = '\n'.join(
        f'            "{target}") for module in {modules}; do echo "$module" >> "{importable}"; done ;;'
        for target, modules, importable in fixes)
    path.write_text(UV.format(log=log, cases=cases, rc=rc))
    path.chmod(0o755)


def run(system_importable=None, hermes_importable=None, tools=True, venv=True, uv=True,
        uv_fixes=(), system_pip=(1, 0), hermes_pip=(1, 0), hermes_isolated_importable=None):
    """Run Phase 3 against fake interpreters; return (process, output, logs).

    uv_fixes is a list of (interpreter, modules): a uv --target into that
    interpreter's purelib makes those modules importable.
    hermes_isolated_importable is what the Hermes runtime imports under -I;
    without it the runtime imports the same list as a plain python3.
    """
    system_importable = SYSTEM_MODULES if system_importable is None else system_importable
    hermes_importable = HERMES_MODULES if hermes_importable is None else hermes_importable
    with tempfile.TemporaryDirectory(prefix='memory-os-deps-') as tmp:
        tmp = Path(tmp)
        repo, hermes, bindir, toolbin = tmp / 'repo', tmp / 'hermes', tmp / 'bin', tmp / 'toolbin'
        for directory in (repo, hermes, bindir):
            directory.mkdir()
        make_tools_dir(toolbin)
        (repo / 'requirements.txt').write_text('requests\nfastembed\n')
        logs = {name: tmp / f'{name}.log' for name in ('system', 'tools', 'venv', 'uv')}
        importable = {'system': tmp / 'system.importable', 'hermes': tmp / 'hermes.importable'}
        importable['system'].write_text(''.join(m + '\n' for m in system_importable))
        importable['hermes'].write_text(''.join(m + '\n' for m in hermes_importable))
        # What the runtime imports under -I (the user site is gone); a plain
        # python3 imports hermes_importable, so the two can differ (pip --user).
        plain = dict(importable)
        if hermes_isolated_importable is not None:
            importable['hermes'] = tmp / 'hermes.isolated.importable'
            importable['hermes'].write_text(''.join(m + '\n' for m in hermes_isolated_importable))
        purelib = {'system': tmp / 'system-purelib', 'hermes': tmp / 'hermes-purelib'}
        make_interpreter(bindir / 'python3', logs['system'], importable['system'],
                         tmp / 'system-usersite', purelib['system'], *system_pip)
        if tools:
            make_interpreter(hermes / 'tools' / 'python-3.14.9+20261021-linux-x64' / 'bin' / 'python3',
                             logs['tools'], importable['hermes'], tmp / 'tools-usersite',
                             purelib['hermes'], *hermes_pip, importable_plain=plain['hermes'])
        if venv:
            make_interpreter(hermes / 'hermes-agent' / 'venv' / 'bin' / 'python',
                             logs['venv'], importable['hermes'], tmp / 'venv-usersite',
                             purelib['hermes'], *hermes_pip, importable_plain=plain['hermes'])
        if uv:
            fixes = [(purelib[which], ' '.join(modules), importable[which])
                     for which, modules in uv_fixes]
            make_uv(bindir / 'uv', logs['uv'], fixes)
        script = ('set -euo pipefail\n'
                  'ok() { echo "OK: $1"; }\n'
                  'fail() { echo "FAIL: $1"; }\n'
                  'warn() { echo "WARN: $1"; }\n'
                  'info() { echo "INFO: $1"; }\n'
                  + f'REPO_DIR="{repo}"\nHERMES_HOME="{hermes}"\nPATH="{bindir}:{toolbin}"\n'
                  + PHASE3)
        proc = subprocess.run([BASH, '-c', script], capture_output=True, text=True,
                              env={'PATH': f'{bindir}:{toolbin}', 'HOME': str(tmp)})
        return (proc, proc.stdout + proc.stderr,
                {name: (path.read_text() if path.exists() else '') for name, path in logs.items()})


class DependencyTests(unittest.TestCase):
    def test_tools_interpreter_is_the_runtime_not_the_venv(self):
        proc, out, logs = run()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('/tools/python-3.14.9+20261021-linux-x64/bin/python3', logs['uv'])
        self.assertNotIn('hermes-agent/venv', logs['uv'])
        self.assertEqual(logs['venv'], '')
        self.assertIn('-c import requests', logs['tools'])
        self.assertIn('-c import fastembed', logs['tools'])
        self.assertIn('OK: Python dependencies installed for Hermes runtime (plugin, context enhancer) (uv)', out)

    def test_venv_is_used_only_without_a_tools_interpreter(self):
        proc, out, logs = run(tools=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('hermes-agent/venv/bin/python', logs['uv'])
        self.assertEqual(logs['tools'], '')

    def test_success_without_importable_modules_is_a_failure(self):
        proc, out, logs = run(hermes_importable=['requests'])
        self.assertEqual(proc.returncode, 1, out)
        self.assertNotIn('OK: Python dependencies installed for Hermes runtime', out)
        self.assertIn('FAIL: Could not install dependencies into the Hermes runtime', out)
        self.assertIn('fastembed does not import', out)
        self.assertIn('pip install --python', out)          # the exact manual command
        self.assertIn('Python dependencies are incomplete', out)
        # every remaining route was tried before giving up
        self.assertIn('--system --break-system-packages', logs['uv'])
        self.assertIn('--target', logs['uv'])

    def test_modules_checked_for_each_interpreter(self):
        proc, out, logs = run()
        for module in SYSTEM_MODULES:
            self.assertIn(f'-c import {module}', logs['system'])
        self.assertIn('-c import requests', logs['tools'])
        self.assertIn('-c import fastembed', logs['tools'])

    def test_runtime_is_checked_the_way_hermes_starts_it(self):
        proc, out, logs = run()
        self.assertEqual(proc.returncode, 0, out)
        # Hermes launches its runtime with -I; cron runs the scripts as plain python3
        self.assertIn('-I -c import requests', logs['tools'])
        self.assertIn('-I -c import fastembed', logs['tools'])
        self.assertNotIn('-I', logs['system'])

    def test_user_site_only_install_does_not_pass_for_the_runtime(self):
        # pip --user fills the user site: importable by a plain python3, not
        # by the runtime Hermes starts with -I.
        proc, out, logs = run(hermes_isolated_importable=[])
        self.assertEqual(proc.returncode, 1, out)
        self.assertNotIn('OK: Python dependencies installed for Hermes runtime', out)
        self.assertIn('FAIL: Could not install dependencies into the Hermes runtime', out)
        self.assertIn('requests does not import', out)

    def test_purelib_route_rescues_an_install_that_does_not_import(self):
        proc, out, logs = run(system_importable=[], uv_fixes=[('system', SYSTEM_MODULES)])
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('reported success but', out)
        self.assertIn('(uv --target purelib)', out)
        self.assertIn('OK: Python dependencies installed for system python3 (scheduled scripts)', out)

    def test_pip_route_when_uv_is_missing(self):
        proc, out, logs = run(uv=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('-m pip --version', logs['system'])
        self.assertIn('-m pip install --quiet --user --break-system-packages', logs['system'])
        self.assertIn('(pip --user)', out)

    def test_missing_runtime_interpreter_only_warns(self):
        proc, out, logs = run(tools=False, venv=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('WARN: Hermes runtime interpreter not found', out)

    def test_no_fastembed_paths_are_written_to_the_env(self):
        self.assertNotIn('FASTEMBED_SITEPKGS', SETUP)
        self.assertNotIn('FASTEMBED_VENV', SETUP)


if __name__ == '__main__':
    unittest.main()
