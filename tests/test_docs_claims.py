"""Documentation that must match the code (v0.4.0).

D23: the install guide documented a fixed 0.6 for SESSION_SCORE_THRESHOLD, the
cosine a past exchange needs to be injected. Nothing writes 0.6: the installer
writes the value measured for the configured embedding model (0.61 for
qwen3-embedding:0.6b, 0.40 for qwen/qwen3-embedding-8b), and the enhancer
falls back to 0.40 when the variable is not set at all.

D22: the README said CREATIVE.md reaches the agent. The block is built from
Icarus' state file (.icarus-state.json); CREATIVE.md is written from that
state at the end of each session and nothing reads it back.
"""
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks, state  # noqa: E402

INSTALL = (ROOT / 'setup' / 'install.md').read_text(encoding='utf-8')
SETUP = (ROOT / 'setup.sh').read_text(encoding='utf-8')
README = (ROOT / 'README.md').read_text(encoding='utf-8')


def conversation_index_paragraph(text):
    """The "Conversation index." paragraph of the install guide."""
    start = text.index('**Conversation index.**')
    return text[start:text.index('\n\n', start)]


def readme_v040():
    """The "What's New in v0.4.0" section of the README."""
    return README[README.index("## What's New in v0.4.0"):
                  README.index("## What's New in v0.3.1")]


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


class CreativeBlockDocTests(unittest.TestCase):
    """The creative block comes from Icarus' state file, not from CREATIVE.md (D22)."""

    def test_readme_bullet_names_the_state_file(self):
        section = readme_v040()
        self.assertNotIn('CREATIVE.md reaches the agent', section)
        bullet = next(line for line in section.splitlines()
                      if 'creative block reaches the agent' in line)
        self.assertIn('.icarus-state.json', bullet)
        self.assertIn('not read from that file', bullet)

    def test_architecture_diagram_does_not_say_creative_md_is_added(self):
        self.assertNotIn('CREATIVE.md added on each session', README)
        self.assertIn("creative state injected on each session's first turn", README)

    def test_comparison_table_names_the_state_file(self):
        row = next(line for line in README.splitlines()
                   if line.startswith('| Workspace memory |'))
        self.assertIn('.icarus-state.json', row)
        self.assertNotIn('+ CREATIVE.md +', row)

    def test_hook_docstring_does_not_call_it_the_content_of_creative_md(self):
        docstring = inspect.getdoc(hooks._creative_context)
        self.assertNotIn('the content of CREATIVE.md', docstring)
        self.assertIn('.icarus-state.json', docstring)

    def test_the_block_is_built_from_the_state_file(self):
        with tempfile.TemporaryDirectory(prefix='memory-os-creative-') as tmp:
            home = Path(tmp)
            (home / '.icarus-state.json').write_text(
                json.dumps({'questions': ['state question'], 'learnings': []}),
                encoding='utf-8')
            memories = home / 'memories'
            memories.mkdir()
            (memories / 'CREATIVE.md').write_text(
                '# creative state\n\n## open questions\n- file question\n',
                encoding='utf-8')
            with patch.object(state, '_STATE_FILE', home / '.icarus-state.json'):
                block = hooks._creative_context()
        self.assertIn('state question', block)
        self.assertNotIn('file question', block)


if __name__ == '__main__':
    unittest.main()
