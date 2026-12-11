"""setup.sh installs into the environment Hermes v1.0 actually imports from (v0.4.0).

Hermes v1.0 runs a standalone interpreter under ~/.hermes/tools/python-*, but
that interpreter is a plugin-manager store entry whose recorded digest covers
every file, and nothing imports from its site-packages: every process calls
pm.environments.activate_dependencies() at boot, which puts the committed
generation venv on sys.path instead. So the installer leaves the store
interpreter untouched, installs requests and fastembed into the committed venv
and verifies the import the way Hermes starts its runtime. Without a plugin
manager, or without a committed generation, the old route - install into the
runtime interpreter and check it with -I - still applies. The system python3
that cron runs the scheduled scripts with is unchanged.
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

STORE = 'tools/python-3.14.9+20261021-linux-x64/bin/python3'
GENERATION = 'installs/d4a192658b96dc33/environments/baddc98d46a44caaae31eecbe076ebb5/venv'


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

STORE_INTERPRETER = r'''#!/bin/sh
# Fake Hermes store interpreter: records its argv, answers the two snippets
# setup.sh runs with -I (resolve the plugin manager's committed venv, then
# import the way Hermes starts its runtime) and behaves like INTERPRETER for
# the plain checks of the old route. pm.environments is importable only when
# the package is on disk; the committed venv is the path in {venv_file}.
printf '%s\n' "$*" >> "{log}"
isolated=1
if [ "$1" = "-I" ]; then shift; else isolated=0; fi
case "$1" in
    -c)
        case "$2" in
            *committed_venv*)
                [ -f "$3/pm/environments.py" ] || {{
                    echo "ModuleNotFoundError: No module named 'pm'" >&2
                    exit 1
                }}
                if [ -f "{venv_file}" ]; then cat "{venv_file}"; fi
                exit 0 ;;
            *activate_dependencies*)
                [ -f "$3/pm/environments.py" ] || exit 1
                grep -qx -- "$4" "{runtime_importable}" || exit 1
                exit 0 ;;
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
# Fake uv: records its argv, and can make one route "install" modules.
printf 'uv %s\n' "$*" >> "{log}"
prev=""
for arg in "$@"; do
    if [ "$prev" = "--target" ]; then
        case "$arg" in
{cases}
        esac
    fi
    if [ "$prev" = "--python" ]; then
        case "$arg" in
{python_cases}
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


def make_store_interpreter(path, log, importable, usersite, purelib, pip_available=1, pip_rc=0,
                           importable_plain=None, venv_file='', runtime_importable=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STORE_INTERPRETER.format(log=log, importable=importable, usersite=usersite,
                                             purelib=purelib,
                                             pip_version_rc=0 if pip_available else 1,
                                             pip_rc=pip_rc,
                                             importable_plain=importable_plain or importable,
                                             venv_file=venv_file,
                                             runtime_importable=runtime_importable))
    path.chmod(0o755)


def make_uv(path, log, fixes=(), python_fixes=(), rc=0):
    cases = '\n'.join(
        f'            "{target}") for module in {modules}; do echo "$module" >> "{importable}"; done ;;'
        for target, modules, importable in fixes)
    python_cases = '\n'.join(
        f'            "{target}") for module in {modules}; do echo "$module" >> "{importable}"; done ;;'
        for target, modules, importable in python_fixes)
    path.write_text(UV.format(log=log, cases=cases, python_cases=python_cases, rc=rc))
    path.chmod(0o755)


def run(system_importable=None, hermes_importable=None, tools=True, venv=True, uv=True,
        uv_fixes=(), system_pip=(1, 0), hermes_pip=(1, 0), hermes_isolated_importable=None,
        pm=True, committed=True, generation_importable=('requests',),
        generation_uv_installs=('requests', 'fastembed')):
    """Run Phase 3 against fake interpreters; return (process, output, logs).

    uv_fixes is a list of (interpreter, modules): a uv --target into that
    interpreter's purelib makes those modules importable.
    hermes_isolated_importable is what the Hermes runtime imports under -I;
    without it the runtime imports the same list as a plain python3.
    pm makes pm.environments importable from <hermes_home>/hermes-agent and
    committed gives the plugin manager a committed generation venv; with either
    missing the installer falls back to installing into the runtime interpreter.
    generation_importable is what that venv imports before the install, and
    generation_uv_installs what a uv --python <venv python> makes importable in
    the environment Hermes activates.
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
        logs = {name: tmp / f'{name}.log'
                for name in ('system', 'tools', 'venv', 'generation', 'uv')}
        importable = {'system': tmp / 'system.importable', 'hermes': tmp / 'hermes.importable'}
        importable['system'].write_text(''.join(m + '\n' for m in system_importable))
        importable['hermes'].write_text(''.join(m + '\n' for m in hermes_importable))
        # What the runtime imports under -I (the user site is gone); a plain
        # python3 imports hermes_importable, so the two can differ (pip --user).
        plain = dict(importable)
        if hermes_isolated_importable is not None:
            importable['hermes'] = tmp / 'hermes.isolated.importable'
            importable['hermes'].write_text(''.join(m + '\n' for m in hermes_isolated_importable))
        purelib = {'system': tmp / 'system-purelib', 'hermes': tmp / 'hermes-purelib',
                   'generation': tmp / 'generation-purelib'}
        make_interpreter(bindir / 'python3', logs['system'], importable['system'],
                         tmp / 'system-usersite', purelib['system'], *system_pip)
        # What the environment Hermes activates imports: the committed
        # generation venv, plus whatever a uv install into it adds.
        runtime_importable = tmp / 'runtime.importable'
        runtime_importable.write_text(''.join(m + '\n' for m in generation_importable))
        generation_py = hermes / GENERATION / 'bin' / 'python'
        venv_file = tmp / 'committed-venv'
        if committed:
            venv_file.write_text(str(hermes / GENERATION))
            make_interpreter(generation_py, logs['generation'], runtime_importable,
                             tmp / 'generation-usersite', purelib['generation'], *hermes_pip)
        if pm:
            (hermes / 'hermes-agent' / 'pm').mkdir(parents=True)
            (hermes / 'hermes-agent' / 'pm' / 'environments.py').write_text('# plugin manager\n')
        if tools:
            make_store_interpreter(hermes / STORE, logs['tools'], importable['hermes'],
                                   tmp / 'tools-usersite', purelib['hermes'], *hermes_pip,
                                   importable_plain=plain['hermes'], venv_file=venv_file,
                                   runtime_importable=runtime_importable)
        if venv:
            make_interpreter(hermes / 'hermes-agent' / 'venv' / 'bin' / 'python',
                             logs['venv'], importable['hermes'], tmp / 'venv-usersite',
                             purelib['hermes'], *hermes_pip, importable_plain=plain['hermes'])
        if uv:
            fixes = [(purelib[which], ' '.join(modules), importable[which])
                     for which, modules in uv_fixes]
            python_fixes = ([(generation_py, ' '.join(generation_uv_installs), runtime_importable)]
                            if generation_uv_installs else [])
            make_uv(bindir / 'uv', logs['uv'], fixes, python_fixes)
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


class PluginManagerRouteTests(unittest.TestCase):
    """Hermes v1.0 with a plugin manager: the committed venv, never the store."""

    def test_store_interpreter_is_left_untouched(self):
        proc, out, logs = run()
        self.assertEqual(proc.returncode, 0, out)
        # The store interpreter only resolved the committed venv and verified
        # the imports the way Hermes starts its runtime.
        self.assertIn('committed_venv', logs['tools'])
        self.assertIn('activate_dependencies', logs['tools'])
        self.assertIn(' requests\n', logs['tools'])
        self.assertIn(' fastembed\n', logs['tools'])
        self.assertNotIn('pip', logs['tools'])
        self.assertNotIn('-c import ', logs['tools'])
        # Nothing was installed into it, and no route targeted it.
        self.assertNotIn(STORE, logs['uv'])
        # The committed venv received exactly requests and fastembed.
        self.assertIn(f'{GENERATION}/bin/python requests fastembed', logs['uv'])
        self.assertIn('OK: Python dependencies installed for Hermes runtime (plugin, context enhancer) (uv)', out)

    def test_verification_failure_reports_the_manual_command(self):
        # uv reports success, the runtime still cannot import: only the check counts.
        proc, out, logs = run(generation_uv_installs=())
        self.assertEqual(proc.returncode, 1, out)
        self.assertNotIn('OK: Python dependencies installed for Hermes runtime', out)
        self.assertIn('FAIL: Could not install dependencies into the Hermes runtime', out)
        self.assertIn('fastembed does not import', out)
        # the exact manual command
        self.assertIn('pip install --python', out)
        self.assertIn(f'{GENERATION}/bin/python requests fastembed', out)
        self.assertIn('Python dependencies are incomplete', out)
        # every remaining route was tried, and none of them touched the store
        self.assertIn('--system --break-system-packages', logs['uv'])
        self.assertIn('--target', logs['uv'])
        self.assertNotIn(STORE, logs['uv'])
        self.assertNotIn('pip install', logs['tools'])

    def test_without_a_plugin_manager_the_runtime_interpreter_is_installed_into(self):
        proc, out, logs = run(pm=False, committed=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn(STORE, logs['uv'])
        self.assertNotIn('hermes-agent/venv', logs['uv'])
        self.assertEqual(logs['venv'], '')
        self.assertEqual(logs['generation'], '')
        self.assertIn('-c import requests', logs['tools'])
        self.assertIn('-c import fastembed', logs['tools'])
        self.assertIn('OK: Python dependencies installed for Hermes runtime (plugin, context enhancer) (uv)', out)

    def test_without_a_committed_venv_the_runtime_interpreter_is_installed_into(self):
        proc, out, logs = run(committed=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn(STORE, logs['uv'])
        self.assertEqual(logs['generation'], '')
        self.assertIn('-c import requests', logs['tools'])
        self.assertIn('OK: Python dependencies installed for Hermes runtime (plugin, context enhancer) (uv)', out)

    def test_modules_checked_for_each_interpreter(self):
        proc, out, logs = run()
        for module in SYSTEM_MODULES:
            self.assertIn(f'-c import {module}', logs['system'])
        # the Hermes runtime is checked the way Hermes starts it
        self.assertIn('activate_dependencies', logs['tools'])
        self.assertIn(' requests\n', logs['tools'])
        self.assertIn(' fastembed\n', logs['tools'])


class LegacyRouteTests(unittest.TestCase):
    """No plugin manager (or no committed generation): install into the runtime."""

    def test_venv_is_used_only_without_a_tools_interpreter(self):
        proc, out, logs = run(tools=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('hermes-agent/venv/bin/python', logs['uv'])
        self.assertEqual(logs['tools'], '')

    def test_success_without_importable_modules_is_a_failure(self):
        proc, out, logs = run(pm=False, committed=False, hermes_importable=['requests'])
        self.assertEqual(proc.returncode, 1, out)
        self.assertNotIn('OK: Python dependencies installed for Hermes runtime', out)
        self.assertIn('FAIL: Could not install dependencies into the Hermes runtime', out)
        self.assertIn('fastembed does not import', out)
        self.assertIn('pip install --python', out)          # the exact manual command
        self.assertIn('Python dependencies are incomplete', out)
        # every remaining route was tried before giving up
        self.assertIn('--system --break-system-packages', logs['uv'])
        self.assertIn('--target', logs['uv'])

    def test_runtime_is_checked_the_way_hermes_starts_it(self):
        proc, out, logs = run(pm=False, committed=False)
        self.assertEqual(proc.returncode, 0, out)
        # Hermes launches its runtime with -I; cron runs the scripts as plain python3
        self.assertIn('-I -c import requests', logs['tools'])
        self.assertIn('-I -c import fastembed', logs['tools'])
        self.assertNotIn('-I', logs['system'])

    def test_user_site_only_install_does_not_pass_for_the_runtime(self):
        # pip --user fills the user site: importable by a plain python3, not
        # by the runtime Hermes starts with -I.
        proc, out, logs = run(pm=False, committed=False, hermes_isolated_importable=[])
        self.assertEqual(proc.returncode, 1, out)
        self.assertNotIn('OK: Python dependencies installed for Hermes runtime', out)
        self.assertIn('FAIL: Could not install dependencies into the Hermes runtime', out)
        self.assertIn('requests does not import', out)

    def test_missing_runtime_interpreter_only_warns(self):
        proc, out, logs = run(tools=False, venv=False, pm=False, committed=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('WARN: Hermes runtime interpreter not found', out)


class SystemPythonTests(unittest.TestCase):
    """The system python3 that cron runs the scheduled scripts with is unchanged."""

    def test_purelib_route_rescues_an_install_that_does_not_import(self):
        proc, out, logs = run(system_importable=[], uv_fixes=[('system', SYSTEM_MODULES)])
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('reported success but', out)
        self.assertIn('(uv --target purelib)', out)
        self.assertIn('OK: Python dependencies installed for system python3 (scheduled scripts)', out)

    def test_pip_route_when_uv_is_missing(self):
        proc, out, logs = run(uv=False, pm=False, committed=False)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn('-m pip --version', logs['system'])
        self.assertIn('-m pip install --quiet --user --break-system-packages', logs['system'])
        self.assertIn('(pip --user)', out)

    def test_no_fastembed_paths_are_written_to_the_env(self):
        self.assertNotIn('FASTEMBED_SITEPKGS', SETUP)
        self.assertNotIn('FASTEMBED_VENV', SETUP)


if __name__ == '__main__':
    unittest.main()
