"""Offline tests: the sparse (BM25) child and a missing fastembed (v0.4.0, D6, F5).

The hybrid half of retrieval runs in a child interpreter. Its site-packages
used to be guessed as ../lib/python3.12/site-packages, a directory that exists
for no other Python version, and a missing fastembed only left a bare traceback
line on stderr: every query fell back to dense-only in silence. Under Hermes
v1.0 the parent imports from the environment committed for the install, not
from sys.executable, so the child has to run there too.
"""
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402
from icarus import hooks  # noqa: E402

SPARSE_OK = '{"indices": [1, 7], "values": [0.5, 0.25]}\n'
SITE = '/opt/hermes/lib/python3.14/site-packages'


def completed(returncode=0, stdout='', stderr=''):
    return subprocess.CompletedProcess(args=['python'], returncode=returncode, stdout=stdout, stderr=stderr)


class SitePackagesTests(unittest.TestCase):
    def setUp(self):
        self._saved = (ce._FASTEMBED_SITEPKGS, ce._FASTEMBED_PYTHON)
        ce._FASTEMBED_SITEPKGS = ''
        ce._FASTEMBED_PYTHON = '/opt/hermes/bin/python3'
        self.addCleanup(self._restore)

    def _restore(self):
        ce._FASTEMBED_SITEPKGS, ce._FASTEMBED_PYTHON = self._saved

    def test_default_is_the_child_interpreters_own_purelib(self):
        with patch.object(ce.subprocess, 'run', return_value=completed(stdout=SITE + '\n')) as run:
            self.assertEqual(ce._fastembed_sitepkgs(), SITE)
        self.assertEqual(run.call_args.args[0][0], '/opt/hermes/bin/python3')
        self.assertIn('sysconfig', run.call_args.args[0][-1])

    def test_this_interpreter_needs_no_probe(self):
        ce._FASTEMBED_PYTHON = sys.executable
        with patch.object(ce.subprocess, 'run') as run:
            self.assertEqual(ce._fastembed_sitepkgs(), sysconfig.get_paths()['purelib'])
        run.assert_not_called()

    def test_explicit_environment_value_wins(self):
        ce._FASTEMBED_SITEPKGS = '/explicit/site-packages'
        with patch.object(ce.subprocess, 'run') as run:
            self.assertEqual(ce._fastembed_sitepkgs(), '/explicit/site-packages')
        run.assert_not_called()

    def test_falls_back_when_the_child_cannot_be_asked(self):
        with patch.object(ce.subprocess, 'run', side_effect=OSError('no such interpreter')):
            self.assertEqual(ce._fastembed_sitepkgs(), sysconfig.get_paths()['purelib'])

    def test_no_hard_coded_site_packages_path_remains(self):
        source = (ROOT / 'scripts' / 'context_enhancer.py').read_text()
        self.assertNotIn('os.path.join(os.path.dirname(sys.executable)', source)


class ActivatedEnvironmentTests(unittest.TestCase):
    """F5: the sparse child runs in the environment the parent imports from."""

    def venv(self, root, *, cfg=True, python='python3'):
        root = Path(root)
        site = root / 'lib' / 'python3.14' / 'site-packages'
        site.mkdir(parents=True)
        if cfg:
            (root / 'pyvenv.cfg').write_text('home = /opt/hermes\n')
        if python:
            binary = root / 'bin' / python
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text('#!/bin/sh\n')
            binary.chmod(0o755)
        return site

    def test_activated_venv_interpreter_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.venv(tmp)
            with patch.object(sys, 'path', [str(site), '/usr/lib/python3.14']):
                self.assertEqual(ce._activated_venv_python(), str(Path(tmp) / 'bin' / 'python3'))

    def test_first_qualifying_environment_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = self.venv(Path(tmp) / 'first')
            second = self.venv(Path(tmp) / 'second')
            with patch.object(sys, 'path', [str(first), str(second)]):
                self.assertEqual(ce._activated_venv_python(), str(Path(tmp) / 'first' / 'bin' / 'python3'))

    def test_system_site_packages_do_not_qualify(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.venv(tmp, cfg=False)
            with patch.object(sys, 'path', [str(site)]):
                self.assertEqual(ce._activated_venv_python(), '')

    def test_environment_without_an_interpreter_does_not_qualify(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.venv(tmp, python=None)
            with patch.object(sys, 'path', [str(site)]):
                self.assertEqual(ce._activated_venv_python(), '')

    def test_python_is_the_fallback_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.venv(tmp, python='python')
            with patch.object(sys, 'path', [str(site)]):
                self.assertEqual(ce._activated_venv_python(), str(Path(tmp) / 'bin' / 'python'))

    def test_non_string_path_entries_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.venv(tmp)
            with patch.object(sys, 'path', [None, 42, str(site)]):
                self.assertEqual(ce._activated_venv_python(), str(Path(tmp) / 'bin' / 'python3'))

    def test_default_order_is_override_then_environment_then_self(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.venv(tmp)
            with patch.object(sys, 'path', [str(site)]):
                with patch.object(ce, 'FASTEMBED_VENV', '/explicit/python'):
                    self.assertEqual(ce._default_fastembed_python(), '/explicit/python')
                with patch.object(ce, 'FASTEMBED_VENV', ''):
                    self.assertEqual(ce._default_fastembed_python(), str(Path(tmp) / 'bin' / 'python3'))
                    with patch.object(sys, 'path', []):
                        self.assertEqual(ce._default_fastembed_python(), sys.executable)


class SparseErrorTests(unittest.TestCase):
    def setUp(self):
        self._saved = (ce.SPARSE_QUERY_ENABLED, ce.SPARSE_ERROR, ce._FASTEMBED_SITEPKGS)
        ce.SPARSE_QUERY_ENABLED = True
        ce._FASTEMBED_SITEPKGS = SITE
        self.addCleanup(self._restore)

    def _restore(self):
        ce.SPARSE_QUERY_ENABLED, ce.SPARSE_ERROR, ce._FASTEMBED_SITEPKGS = self._saved

    def sparse(self, result):
        err = io.StringIO()
        with patch.object(ce.subprocess, 'run', return_value=result) as run, contextlib.redirect_stderr(err):
            out = ce.embed_query_sparse('wiki query')
        return out, err.getvalue(), run

    def test_missing_fastembed_is_named_with_the_install_command(self):
        stderr = ('Traceback (most recent call last):\n  File "<string>", line 3, in <module>\n'
                  "ModuleNotFoundError: No module named 'fastembed'\n")
        out, err, _run = self.sparse(completed(1, '', stderr))
        self.assertIsNone(out)
        self.assertEqual(ce.SPARSE_ERROR, 'fastembed_not_installed')
        self.assertIn('[CE-ERROR]', err)
        self.assertIn('fastembed does not import from', err)
        self.assertIn(ce._FASTEMBED_PYTHON, err)
        self.assertIn('uv pip install --python', err)

    def test_other_failures_keep_the_generic_message(self):
        out, err, _run = self.sparse(completed(1, '', 'RuntimeError: boom\n'))
        self.assertIsNone(out)
        self.assertEqual(ce.SPARSE_ERROR, 'sparse_embedding_failed')
        self.assertIn('Embedding sparse failed', err)
        self.assertNotIn('uv pip install', err)

    def test_success_clears_the_error_and_passes_the_site_packages(self):
        ce.SPARSE_ERROR = 'fastembed_not_installed'
        out, _err, run = self.sparse(completed(0, SPARSE_OK))
        self.assertEqual(out, ([1, 7], [0.5, 0.25]))
        self.assertIsNone(ce.SPARSE_ERROR)
        self.assertEqual(run.call_args.kwargs['env']['FASTEMBED_SITEPKGS'], SITE)

    def test_disabled_query_reports_why(self):
        ce.SPARSE_QUERY_ENABLED = False
        with patch.object(ce.subprocess, 'run') as run:
            self.assertIsNone(ce.embed_query_sparse('wiki query'))
        run.assert_not_called()
        self.assertEqual(ce.SPARSE_ERROR, 'sparse_query_disabled')


class HookHybridWarningTests(unittest.TestCase):
    def recall(self, sparse_error):
        enhancer = Mock()
        enhancer.embed_query_with_status.return_value = Mock(vector=[0.1], error=None)
        enhancer.embed_query_sparse.return_value = None
        enhancer.SPARSE_ERROR = sparse_error
        enhancer._FASTEMBED_PYTHON = '/opt/hermes/bin/python3'
        enhancer.search_with_fallback.return_value = ([], 'dense-only', 1, 1)
        enhancer.search_sessions_semantic.return_value = []
        with patch.object(hooks, '_load_context_enhancer', return_value=enhancer), \
             patch.object(hooks.logger, 'warning') as warning:
            _results, error, _sessions = hooks._semantic_recall('backup', session_id='s')
        return error, warning

    def test_missing_fastembed_becomes_a_visible_warning(self):
        error, warning = self.recall('fastembed_not_installed')
        self.assertEqual(error, 'hybrid_search_unavailable')
        self.assertTrue(any('hybrid (BM25) retrieval is off' in str(c) for c in warning.call_args_list))
        context = hooks._memory_warning_context(error)
        self.assertIn('hybrid_search_unavailable', context)
        self.assertIn('BM25 keyword', context)
        self.assertIn('Mention this limitation', context)

    def test_a_disabled_sparse_query_is_not_an_error(self):
        error, warning = self.recall('sparse_query_disabled')
        self.assertIsNone(error)
        warning.assert_not_called()


if __name__ == '__main__':
    unittest.main()
