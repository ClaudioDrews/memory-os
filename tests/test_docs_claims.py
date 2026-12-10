"""Documented numbers must be the ones the code uses (v0.4.0).

The install guide documented a fixed 0.6 for SESSION_SCORE_THRESHOLD, the
cosine a past exchange needs to be injected. Nothing writes 0.6: the installer
writes the value measured for the configured embedding model (0.61 for
qwen3-embedding:0.6b, 0.40 for qwen/qwen3-embedding-8b), and the enhancer
falls back to 0.40 when the variable is not set at all.
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / 'setup' / 'install.md').read_text(encoding='utf-8')
SETUP = (ROOT / 'setup.sh').read_text(encoding='utf-8')


def conversation_index_paragraph(text):
    """The "Conversation index." paragraph of the install guide."""
    start = text.index('**Conversation index.**')
    return text[start:text.index('\n\n', start)]


def code_default():
    """SESSION_SCORE_THRESHOLD as the enhancer computes it with nothing set."""
    with tempfile.TemporaryDirectory(prefix='memory-os-docs-') as tmp:
        env = {key: value for key, value in os.environ.items()
               if key not in ('SESSION_SCORE_THRESHOLD', 'QDRANT_API_KEY')}
        env['HERMES_HOME'] = tmp  # no profile .env to read a value from
        code = ('import sys; sys.path[:0] = [%r, %r]; '
                'from scripts import context_enhancer as ce; '
                'print(ce.SESSION_SCORE_THRESHOLD)'
                % (str(ROOT), str(ROOT / 'scripts')))
        out = subprocess.run([sys.executable, '-c', code], capture_output=True,
                             text=True, env=env, cwd=str(ROOT))
    if out.returncode != 0:
        raise AssertionError('context_enhancer did not import:\n' + out.stderr)
    return out.stdout.strip().splitlines()[-1]


class SessionThresholdDocTests(unittest.TestCase):
    def test_no_fixed_threshold_is_documented(self):
        paragraph = conversation_index_paragraph(INSTALL)
        self.assertNotRegex(paragraph, r'`SESSION_SCORE_THRESHOLD`\s*\(0\.6\b')

    def test_the_installer_value_is_pointed_at(self):
        paragraph = conversation_index_paragraph(INSTALL)
        self.assertIn('`SESSION_SCORE_THRESHOLD`', paragraph)
        self.assertRegex(paragraph, r'value measured for the embedding model')

    def test_installer_really_writes_the_threshold(self):
        self.assertIn('set_env "SESSION_SCORE_THRESHOLD" "${SESSION_THRESHOLD}"', SETUP)

    def test_documented_fallback_is_the_code_default(self):
        paragraph = conversation_index_paragraph(INSTALL)
        documented = re.search(r'falls back to (\d+\.\d+) when it is not set', paragraph)
        self.assertIsNotNone(documented, paragraph)
        self.assertEqual(float(documented.group(1)), float(code_default()))


if __name__ == '__main__':
    unittest.main()
