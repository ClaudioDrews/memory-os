"""setup.sh's install_cron replaces the entry under its marker (v0.4.0).

The installer owns the marker line and the entry below it; a changed
schedule, a moved repository, an edited entry or a deleted one has to reach
the crontab, and every other line has to survive in order.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()
CRON = SETUP[SETUP.index('install_cron() {'):SETUP.index('mkdir -p "${HERMES_HOME}/logs"')]

MARKER = '# memory-os wiki watcher'
SCHEDULE = '0 * * * *'
SCRIPT = 'wiki_continuous_ingest.py'
LOG = 'wiki-ingest.log'
LABEL = 'Wiki watcher'

STUB_CRONTAB = """#!/bin/sh
# Stub crontab: -l prints the tab (and fails when there is none), any other
# invocation replaces it from stdin.
if [ "$1" = "-l" ]; then
    if [ -f "$CRONTAB_FILE" ]; then cat "$CRONTAB_FILE"; exit 0; fi
    echo "no crontab for user" >&2
    exit 1
fi
cat > "$CRONTAB_FILE"
"""


class CronTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='memory-os-cron-')
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / 'home'
        self.bin = self.tmp / 'bin'
        self.home.mkdir()
        self.bin.mkdir()
        self.tab = self.tmp / 'crontab'
        (self.bin / 'crontab').write_text(STUB_CRONTAB)
        (self.bin / 'crontab').chmod(0o755)
        self.repo = self.tmp / 'repo'
        self.hermes = self.tmp / 'hermes'
        self.entry = (f'{SCHEDULE} cd "{self.repo}" && HERMES_HOME="{self.hermes}" '
                      f'python3 scripts/{SCRIPT} >> "{self.hermes}/logs/{LOG}" 2>&1')
        self.stale = (f'0 */2 * * * cd "/old/repo" && HERMES_HOME="{self.hermes}" '
                      f'python3 scripts/{SCRIPT} >> "{self.hermes}/logs/{LOG}" 2>&1')

    def run_installer(self, initial=None, runs=1, profile=''):
        """Run install_cron `runs` times against the stub crontab."""
        if initial is not None:
            self.tab.write_text(initial)
        script = f'''set -euo pipefail
ok() {{ echo "OK: $1"; }}
PROFILE_NAME="{profile}"
REPO_DIR="{self.repo}"
HERMES_HOME="{self.hermes}"
{CRON}
for _ in $(seq {runs}); do
    install_cron "wiki watcher" "{SCHEDULE}" "{SCRIPT}" "{LOG}" "{LABEL}"
done
'''
        env = dict(os.environ)
        env.update(HOME=str(self.home), PATH=f'{self.bin}:{os.environ["PATH"]}',
                   CRONTAB_FILE=str(self.tab))
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.splitlines(), (self.tab.read_text() if self.tab.exists() else '')

    def test_fresh_install_adds_marker_and_entry(self):
        out, tab = self.run_installer()
        self.assertEqual(tab, f'{MARKER}\n{self.entry}\n')
        self.assertEqual(out, [f'OK: {LABEL} cron installed'])

    def test_second_run_reports_already_installed(self):
        self.run_installer()
        first = self.tab.read_text()
        out, tab = self.run_installer()
        self.assertEqual(tab, first)
        self.assertEqual(out, [f'OK: {LABEL} cron already installed'])

    def test_edited_entry_is_replaced(self):
        out, tab = self.run_installer(f'{MARKER}\n{self.stale}\n')
        self.assertEqual(tab, f'{MARKER}\n{self.entry}\n')
        self.assertEqual(out, [f'OK: {LABEL} cron updated'])
        self.assertNotIn('/old/repo', tab)

    def test_deleted_entry_comes_back(self):
        other = '0 5 * * * /usr/local/bin/backup.sh'
        out, tab = self.run_installer(f'# my jobs\n{other}\n{MARKER}\n')
        self.assertEqual(tab, f'# my jobs\n{other}\n{MARKER}\n{self.entry}\n')
        self.assertEqual(out, [f'OK: {LABEL} cron updated'])

    def test_unrelated_lines_survive_in_order(self):
        initial = '\n'.join(['# my jobs', '0 1 * * * /usr/local/bin/one.sh', MARKER,
                              self.stale, '0 2 * * * /usr/local/bin/two.sh', '']) + '\n'
        out, tab = self.run_installer(initial)
        self.assertEqual(tab.splitlines(), ['# my jobs', '0 1 * * * /usr/local/bin/one.sh',
                                            '0 2 * * * /usr/local/bin/two.sh', '',
                                            MARKER, self.entry])
        self.assertEqual(out, [f'OK: {LABEL} cron updated'])

    def test_running_twice_does_not_duplicate(self):
        out, tab = self.run_installer(runs=2)
        self.assertEqual(tab, f'{MARKER}\n{self.entry}\n')
        self.assertEqual(out, [f'OK: {LABEL} cron installed',
                               f'OK: {LABEL} cron already installed'])

    def test_foreign_job_under_the_marker_survives(self):
        other = '0 5 * * * /usr/local/bin/backup.sh'
        out, tab = self.run_installer(f'{MARKER}\n{other}\n')
        self.assertEqual(tab, f'{other}\n{MARKER}\n{self.entry}\n')
        self.assertEqual(out, [f'OK: {LABEL} cron updated'])

    def test_duplicate_markers_collapse(self):
        out, tab = self.run_installer(f'{MARKER}\n{self.entry}\n{MARKER}\n{self.entry}\n')
        self.assertEqual(tab, f'{MARKER}\n{self.entry}\n')
        self.assertEqual(out, [f'OK: {LABEL} cron updated'])

    def test_profile_marker_is_kept(self):
        out, tab = self.run_installer(profile='coder')
        self.assertEqual(tab, f'{MARKER} (coder)\n{self.entry}\n')


if __name__ == '__main__':
    unittest.main()
