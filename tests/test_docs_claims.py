"""Documentation that must match the code (v0.4.0).

D23: the install guide documented a fixed 0.6 for SESSION_SCORE_THRESHOLD, the
cosine a past exchange needs to be injected. Nothing writes 0.6: the installer
writes the value measured for the configured embedding model (0.61 for
qwen3-embedding:0.6b, 0.40 for qwen/qwen3-embedding-8b), and the enhancer
falls back to 0.40 when the variable is not set at all.

D22: the README said CREATIVE.md reaches the agent. The block is built from
Icarus' state file (.icarus-state.json); CREATIVE.md is written from that
state at the end of each session and nothing reads it back.

The other classes guard the README, the guides and the layer notes against
statements an independent check of v0.4.0 found unsupported: what the
conversation index stores, when the lexical fallback runs, what the decay scan
archives, how the install was tested, the comparison with mem0, Zep and Letta,
the Hermes version, and the embedding price and context.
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
QUICKSTART = (ROOT / 'QUICKSTART.md').read_text(encoding='utf-8')
ICARUS_README = (ROOT / 'icarus' / 'README.md').read_text(encoding='utf-8')
QDRANT_LAYER = (ROOT / 'layers' / '05-qdrant.md').read_text(encoding='utf-8')
ARCHITECTURE_SKILL = (ROOT / 'skills' / 'memory-architecture.md').read_text(encoding='utf-8')
V040_SUMMARY = (ROOT / 'docs' / 'validation' / 'v0.4.0.summary.md').read_text(encoding='utf-8')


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


def count_tests():
    """The number of cases `python -m unittest discover -s tests` finds."""
    return unittest.defaultTestLoader.discover(str(ROOT / 'tests')).countTestCases()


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


class ReadmeV040Tests(unittest.TestCase):
    """The v0.4.0 list describes what the code does."""

    def bullet(self, prefix):
        return next(line for line in readme_v040().splitlines() if line.startswith(prefix))

    def test_conversation_index_bullet(self):
        line = self.bullet('- **Semantic search across your conversations.**')
        self.assertNotIn('indexes each exchange', line)
        self.assertNotIn('keyword search found none', line)
        for phrase in ('each user message with the replies that follow it',
                       'redacted from the text and the title',
                       'after its exchange settled',
                       'an edited reply replaces the stale copy',
                       'leaves the index'):
            self.assertIn(phrase, line)

    def test_relevance_bullet(self):
        line = self.bullet('- **Relevance gates on every source.**')
        self.assertNotIn('lexical fallback runs only when Qdrant is down', line)
        for phrase in ('a common word', 'in every search mode',
                       'when Qdrant or the embedding endpoint is down'):
            self.assertIn(phrase, line)

    def test_facts_bullet_does_not_promise_extraction(self):
        line = self.bullet('- **Structured facts work out of the box.**')
        self.assertNotIn('extracted from what you state', line)
        self.assertIn('automatic extraction enabled', line)

    def test_decay_bullet(self):
        section = readme_v040()
        self.assertNotIn('**Decay works.**', section)
        line = self.bullet('- **Decay, within what the documented flow writes.**')
        for phrase in ('source_type=human', 'never archived automatically',
                       'logs/decay_vault_alerts.json'):
            self.assertIn(phrase, line)

    def test_install_bullet(self):
        line = self.bullet('- **Install fixes.**')
        for phrase in ('hermes sessions repair', 'not exercised in the tests',
                       'not on the PATH'):
            self.assertIn(phrase, line)

    def test_how_it_was_tested(self):
        section = readme_v040()
        for stale in ('109 offline tests', 'run exactly as cron runs them',
                      'nine recall questions'):
            self.assertNotIn(stale, section)
        tested = section[section.index('**How it was tested.**'):
                         section.index('**Known limits.**')]
        self.assertIn('the decay scanner run the way cron runs it', tested)
        self.assertNotIn('not re-run on a VM', tested)
        self.assertIn('the branch was redeployed on the same VM', tested)
        documented = re.search(r': (\d+) unittest cases under `tests/`', tested)
        self.assertIsNotNone(documented, tested)
        self.assertEqual(int(documented.group(1)), count_tests(),
                         'update the test count in README.md')

    def test_known_limits(self):
        section = readme_v040()
        self.assertNotIn('keeps existing thresholds when you switch models', section)
        self.assertNotIn('A short first message such as a greeting', section)
        self.assertIn('a thin margin', section)
        self.assertNotIn('Automatic fact extraction (`auto_extract`) was not measured.', section)
        self.assertIn('Automatic fact extraction (`auto_extract`) stored no fact', section)


class ReadmeFlowTests(unittest.TestCase):
    def test_social_closer_sentence(self):
        self.assertNotIn('A social-closer filter skips trivial messages entirely.', README)
        self.assertIn('skips the Qdrant, session and fact searches for trivial messages', README)


class ComparisonTableTests(unittest.TestCase):
    """The comparison with mem0, Zep and Letta, checked against their docs in December 2026."""

    def row(self, label):
        return next(line for line in README.splitlines() if line.startswith(f'| {label} |'))

    def test_dead_and_third_party_links_are_gone(self):
        self.assertNotIn('help.getzep.com/ce-deprecation-notice', README)
        self.assertNotIn('pypi.org/project/mem0-open-mcp', README)
        for url in ('https://docs.mem0.ai/open-source/configuration',
                    'https://docs.mem0.ai/platform/features/memory-expiration',
                    'https://help.getzep.com/faq',
                    'https://hermes-agent.nousresearch.com/marketplace/graphiti'):
            self.assertIn(url, README)

    def test_hermes_memory_provider_row(self):
        row = self.row('Hermes memory provider')
        self.assertIn('✓ (plugin catalog)', row)
        self.assertIn('✓ (community plugin)', row)
        self.assertIn('not in the catalog', row)

    def test_decay_row(self):
        self.assertIn('Partial', self.row('Decay + archival of generated memory'))

    def test_notes_cover_the_caveats(self):
        for phrase in ('MemFS', 'memory expiration', 'Neo4j'):
            self.assertIn(phrase, README)


class GuidesTests(unittest.TestCase):
    def test_quickstart_hermes_version(self):
        self.assertNotIn('(v0.14.0 or later)', QUICKSTART)
        self.assertIn('tested with v1.0.0', QUICKSTART)

    def test_icarus_readme_hermes_version(self):
        self.assertNotIn('hermes-agent) v0.6.0+', ICARUS_README)
        self.assertIn('hermes-agent) (tested with v1.0.0)', ICARUS_README)

    def test_install_guide_conversation_index(self):
        paragraph = conversation_index_paragraph(INSTALL)
        self.assertNotIn('once a\nnewer message follows it', paragraph)
        for phrase in ('a later user message follows a reply in its session',
                       'SESSION_INDEX_ORPHAN_TTL_SECONDS',
                       'an edited reply replaces the stale copy',
                       'leaves the index'):
            self.assertIn(phrase, paragraph)

    def test_install_guide_does_not_call_the_degradation_silent(self):
        self.assertNotIn('both degrade silently to', INSTALL)
        self.assertIn('the hook injects a warning', INSTALL)
        self.assertIn('hybrid_search_unavailable', INSTALL)

    def test_qdrant_layer(self):
        self.assertNotIn('$0.025/1M', QDRANT_LAYER)
        self.assertIn('$0.01/1M', QDRANT_LAYER)
        self.assertNotIn('if Qdrant offline', QDRANT_LAYER)
        self.assertIn('if Qdrant or the embedding endpoint is down', QDRANT_LAYER)
        self.assertNotIn('Embedding dimension mismatch is silent', QDRANT_LAYER)
        self.assertIn('logs/decay_vault_alerts.json', QDRANT_LAYER)

    def test_architecture_skill(self):
        self.assertNotIn('32K context', ARCHITECTURE_SKILL)
        self.assertIn('41K context', ARCHITECTURE_SKILL)


class ReleaseSummaryTests(unittest.TestCase):
    def test_corrections_section_lists_the_stale_statements(self):
        self.assertIn('## Corrections after the release', V040_SUMMARY)
        corrections = V040_SUMMARY[V040_SUMMARY.index('## Corrections after the release'):]
        for phrase in ('indexes each exchange', 'lexical fallback only when Qdrant fails',
                       'decay_vault_alerts.json', '.icarus-state.json', '0.61'):
            self.assertIn(phrase, corrections)


if __name__ == '__main__':
    unittest.main()
