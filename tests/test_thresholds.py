"""setup.sh picks relevance thresholds for the embedding model (v0.4.0)."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / 'setup.sh').read_text()
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402
from icarus import hooks  # noqa: E402


def thresholds(model):
    start = SETUP.index('case "${EMBEDDING_MODEL,,}" in')
    end = SETUP.index('set_env "ICARUS_WIKI_SCORE_THRESHOLD"')
    script = ('set -euo pipefail\nwarn(){ echo "WARN: $*"; }\ninfo(){ echo "INFO: $*"; }\nENV_FILE=x\n'
              f'EMBEDDING_MODEL="{model}"\n' + SETUP[start:end] + 'echo "T=$WIKI_THRESHOLD $SESSION_THRESHOLD"\n')
    out = subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=True).stdout
    return out.strip().splitlines()[-1], out


def values(model):
    """The (wiki, session) thresholds for `model`, as floats."""
    wiki, session = thresholds(model)[0].split('=')[1].split()
    return float(wiki), float(session)


class ThresholdTests(unittest.TestCase):
    def test_measured_models(self):
        self.assertEqual(thresholds('qwen3-embedding:0.6b')[0], 'T=0.45 0.61')
        self.assertEqual(thresholds('bge-m3:latest')[0], 'T=0.42 0.42')
        self.assertEqual(thresholds('qwen/qwen3-embedding-8b')[0], 'T=0.40 0.40')

    def test_measured_intervals(self):
        # 8b: unrelated pairs score 0.047-0.310, related ones 0.470-0.591.
        for value in values('qwen/qwen3-embedding-8b'):
            self.assertGreater(value, 0.310)
            self.assertLessEqual(value, 0.470)
        # 0.6b sessions: unrelated conversations reached 0.60 and related
        # ones start at 0.62 - the gate sits between them, a thin margin.
        wiki, session = values('qwen3-embedding:0.6b')
        self.assertGreater(session, 0.60)
        self.assertLessEqual(session, 0.62)
        # 0.6b wiki: the unrelated runbook scored 0.37 and 0.43, the wiki
        # document's related pairs 0.510 and 0.592.
        self.assertGreater(wiki, 0.43)
        self.assertLessEqual(wiki, 0.510)

    def test_model_names_are_case_insensitive(self):
        self.assertEqual(thresholds('QWEN3-EMBEDDING:0.6B')[0], thresholds('qwen3-embedding:0.6b')[0])
        self.assertEqual(thresholds('Qwen/Qwen3-Embedding-8B')[0], thresholds('qwen/qwen3-embedding-8b')[0])
        self.assertEqual(thresholds('BGE-M3:latest')[0], thresholds('bge-m3:latest')[0])

    def test_nomic_warns(self):
        last, out = thresholds('nomic-embed-text')
        self.assertIn('WARN: nomic-embed-text cannot tell', out)

    def test_unknown_model_says_so(self):
        last, out = thresholds('text-embedding-3-small')
        self.assertEqual(last, 'T=0.55 0.55')
        self.assertIn('No measured relevance thresholds', out)


class DefaultThresholdTests(unittest.TestCase):
    def test_defaults_match_the_measured_8b_gate(self):
        # Without the environment variables the enhancer and the hook fall
        # back to the gate measured for the default paid model.
        for name in ('ICARUS_WIKI_SCORE_THRESHOLD', 'SESSION_SCORE_THRESHOLD'):
            if name in os.environ:
                self.skipTest(f'{name} is set in this environment')
        self.assertEqual(ce.SCORE_THRESHOLD_DEFAULT, 0.40)
        self.assertEqual(ce.SESSION_SCORE_THRESHOLD, 0.40)
        self.assertEqual(hooks._WIKI_SCORE_THRESHOLD, 0.40)


if __name__ == '__main__':
    unittest.main()
