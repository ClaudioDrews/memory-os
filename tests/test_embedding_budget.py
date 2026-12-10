"""Offline tests: one dense embedding call never outlives its budget (v0.4.0, D9).

The installer writes EMBEDDING_REQUEST_TIMEOUT=30 with one retry, so an
endpoint that accepts the connection and never answers blocked every turn for
about a minute (30 s + 0.25 s backoff + 30 s). EMBEDDING_TOTAL_TIMEOUT is the
budget for the whole call: every attempt and every backoff sleep together.
EMBEDDING_REQUEST_TIMEOUT and EMBEDDING_REQUEST_RETRIES stay upper bounds.
"""
import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402


class FakeClock:
    """Monotonic clock that only moves when the code under test waits."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds):
        self.now += seconds


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self._saved = {name: getattr(ce, name) for name in (
            "EMBEDDING_API_BASE", "EMBEDDING_DIMS", "REQUEST_TIMEOUT",
            "EMBEDDING_REQUEST_RETRIES", "EMBEDDING_TOTAL_TIMEOUT")}
        self.addCleanup(self._restore)
        ce.EMBEDDING_API_BASE = "http://localai.lan/v1"
        self.clock = FakeClock()
        self.timeouts = []

    def _restore(self):
        for name, value in self._saved.items():
            setattr(ce, name, value)

    def hung_endpoint(self):
        """A fake requests.post: the call takes its whole timeout and never answers."""
        def post(*_args, **kwargs):
            timeout = kwargs["timeout"]
            self.timeouts.append(timeout)
            self.clock.advance(timeout)
            raise requests.Timeout("no answer")
        return post

    def embed(self, budget, request_timeout, retries):
        ce.EMBEDDING_TOTAL_TIMEOUT = budget
        ce.REQUEST_TIMEOUT = request_timeout
        ce.EMBEDDING_REQUEST_RETRIES = retries
        start = self.clock.now
        with patch.object(ce.time, "monotonic", self.clock.monotonic), \
             patch.object(ce.time, "sleep", self.clock.sleep), \
             patch.object(ce.requests, "post", side_effect=self.hung_endpoint()):
            result = ce.embed_query_with_status("wiki query")
        return result, self.clock.now - start

    def test_hung_endpoint_stops_at_the_budget(self):
        # The installer's .env (30 s per attempt, one retry) against a 2 s
        # budget: one attempt capped to the budget, no retry, no minute.
        result, elapsed = self.embed(budget=2.0, request_timeout=30, retries=1)
        self.assertEqual(result, ce.EmbeddingQueryResult(None, "embedding_timeout"))
        self.assertLessEqual(elapsed, 2.0)
        self.assertEqual(self.timeouts, [2.0])
        self.assertLessEqual(max(self.timeouts), 2.0)

    def test_retries_and_backoff_are_capped_by_the_budget(self):
        # 1 s per attempt and six attempts allowed: the budget still ends the
        # call after the second attempt, which gets only what is left (0.75 s)
        # after the first attempt and the 0.25 s backoff.
        result, elapsed = self.embed(budget=2.0, request_timeout=1.0, retries=5)
        self.assertEqual(result, ce.EmbeddingQueryResult(None, "embedding_timeout"))
        self.assertLessEqual(elapsed, 2.0)
        self.assertEqual(self.timeouts, [1.0, 0.75])
        self.assertLessEqual(max(self.timeouts), 2.0)
        self.assertEqual(self.clock.sleeps[0], 0.25)
        self.assertLessEqual(sum(self.clock.sleeps), 0.25)

    def test_request_timeout_and_retries_still_bound_the_call(self):
        # A generous budget changes nothing: 3 s per attempt, one retry and
        # the usual 0.25 s backoff.
        result, elapsed = self.embed(budget=100.0, request_timeout=3.0, retries=1)
        self.assertEqual(result, ce.EmbeddingQueryResult(None, "embedding_timeout"))
        self.assertEqual(self.timeouts, [3.0, 3.0])
        self.assertEqual(self.clock.sleeps, [0.25])
        self.assertEqual(elapsed, 6.25)

    def test_an_answer_inside_the_budget_is_unaffected(self):
        ce.EMBEDDING_TOTAL_TIMEOUT = 15.0
        ce.REQUEST_TIMEOUT = 10.0
        ce.EMBEDDING_REQUEST_RETRIES = 1
        ce.EMBEDDING_DIMS = 3
        resp = Mock()
        resp.raise_for_status = Mock()
        resp.json.return_value = {"data": [{"embedding": [0.1, 0.2, 0.3]}]}
        with patch.object(ce.time, "monotonic", self.clock.monotonic), \
             patch.object(ce.time, "sleep", self.clock.sleep), \
             patch.object(ce.requests, "post", return_value=resp) as post:
            result = ce.embed_query_with_status("wiki query")
        self.assertEqual(result.vector, [0.1, 0.2, 0.3])
        self.assertIsNone(result.error)
        self.assertEqual(post.call_args.kwargs["timeout"], 10.0)
        self.assertEqual(self.clock.sleeps, [])


class BudgetEnvTests(unittest.TestCase):
    def load(self, value):
        """Reload the module with EMBEDDING_TOTAL_TIMEOUT set to value (None = unset)."""
        # An empty HERMES_HOME keeps the profile .env of the machine that runs
        # the tests out of the reload: the enhancer reads it on import.
        with tempfile.TemporaryDirectory(prefix="memory-os-budget-") as home:
            try:
                with patch.dict(os.environ, {"HERMES_HOME": home}):
                    if value is None:
                        os.environ.pop("EMBEDDING_TOTAL_TIMEOUT", None)
                    else:
                        os.environ["EMBEDDING_TOTAL_TIMEOUT"] = value
                    importlib.reload(ce)
                    return ce.EMBEDDING_TOTAL_TIMEOUT
            finally:
                importlib.reload(ce)

    def test_unset_empty_or_invalid_budget_falls_back_to_15(self):
        for value in (None, "", "abc"):
            with self.subTest(value=value):
                self.assertEqual(self.load(value), 15.0)

    def test_a_valid_budget_is_used(self):
        self.assertEqual(self.load("2.5"), 2.5)


if __name__ == "__main__":
    unittest.main()
