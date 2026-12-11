"""Offline tests: a numeric env var never breaks the hooks import (v0.4.0, F4).

Module-level reads used raw float()/int(). With ICARUS_WIKI_SCORE_THRESHOLD=0,45
in the profile .env the plugin did not load at all, and a real session ran with
0 characters injected and no warning to the user. All five now go through
_env_num: an unset variable keeps its default in silence, an empty or invalid
one keeps the default and warns once, and a float also accepts a comma as the
decimal separator.
"""
import importlib
import logging
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from icarus import hooks  # noqa: E402

# environment variable -> (module attribute, default)
NUMBERS = {
    "ICARUS_EXTRACTION_MAX_TOKENS": ("_EXTRACTION_MAX_TOKENS", 4096),
    "ICARUS_RESULT_MAX_CHARS": ("_RESULT_MAX", 500),
    "ICARUS_TASK_MAX_CHARS": ("_TASK_MAX", 300),
    "ICARUS_WIKI_SCORE_THRESHOLD": ("_WIKI_SCORE_THRESHOLD", 0.40),
    "ICARUS_FACT_MIN_TRUST": ("_FACT_MIN_TRUST", 0.3),
}


class _Capture(logging.Handler):
    """The WARNING records of the import (assertLogs fails when there are none)."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class HookNumericEnvTests(unittest.TestCase):
    def load(self, **values):
        """Reload icarus.hooks with only these variables set (None = unset).

        Returns the module values and the warnings the import logged. A reload
        that raises fails the test: the import must never break.
        """
        for name in NUMBERS:
            os.environ.pop(name, None)
        capture = _Capture()
        logger = logging.getLogger("icarus.hooks")
        logger.addHandler(capture)
        try:
            with patch.dict(os.environ, {k: v for k, v in values.items() if v is not None}):
                importlib.reload(hooks)
                return ({attr: getattr(hooks, attr) for attr, _default in NUMBERS.values()},
                        list(capture.messages))
        finally:
            logger.removeHandler(capture)
            for name in NUMBERS:
                os.environ.pop(name, None)
            importlib.reload(hooks)

    def warnings_for(self, messages, name):
        return len([m for m in messages if name in m])

    def test_an_empty_value_keeps_the_default_and_warns_once(self):
        for name, (attr, default) in NUMBERS.items():
            with self.subTest(name=name):
                values, messages = self.load(**{name: ""})
                self.assertEqual(values[attr], default)
                self.assertEqual(self.warnings_for(messages, name), 1)

    def test_an_invalid_value_keeps_the_default_and_warns_once(self):
        for name, (attr, default) in NUMBERS.items():
            for raw in ("abc", "1.2.3"):
                with self.subTest(name=name, raw=raw):
                    values, messages = self.load(**{name: raw})
                    self.assertEqual(values[attr], default)
                    self.assertEqual(self.warnings_for(messages, name), 1)

    def test_a_comma_is_a_decimal_separator_for_floats_only(self):
        for name, (attr, default) in NUMBERS.items():
            with self.subTest(name=name):
                values, messages = self.load(**{name: "0,45"})
                if isinstance(default, float):
                    self.assertEqual(values[attr], 0.45)
                    self.assertEqual(self.warnings_for(messages, name), 0)
                else:
                    self.assertEqual(values[attr], default)
                    self.assertEqual(self.warnings_for(messages, name), 1)

    def test_an_unset_variable_keeps_the_default_silently(self):
        values, messages = self.load()
        for name, (attr, default) in NUMBERS.items():
            with self.subTest(name=name):
                self.assertEqual(values[attr], default)
                self.assertEqual(self.warnings_for(messages, name), 0)

    def test_valid_values_are_used_as_is_and_do_not_warn(self):
        values, messages = self.load(
            ICARUS_EXTRACTION_MAX_TOKENS="8192", ICARUS_RESULT_MAX_CHARS="600",
            ICARUS_TASK_MAX_CHARS="350", ICARUS_WIKI_SCORE_THRESHOLD="0.55",
            ICARUS_FACT_MIN_TRUST="0.6")
        self.assertEqual(values, {
            "_EXTRACTION_MAX_TOKENS": 8192, "_RESULT_MAX": 600, "_TASK_MAX": 350,
            "_WIKI_SCORE_THRESHOLD": 0.55, "_FACT_MIN_TRUST": 0.6})
        for name in NUMBERS:
            with self.subTest(name=name):
                self.assertEqual(self.warnings_for(messages, name), 0)

    def test_the_module_imports_with_a_comma_in_every_variable(self):
        # The incident: ICARUS_WIKI_SCORE_THRESHOLD=0,45 took the plugin down.
        values, messages = self.load(**{name: "0,45" for name in NUMBERS})
        self.assertEqual(values["_WIKI_SCORE_THRESHOLD"], 0.45)
        self.assertEqual(values["_FACT_MIN_TRUST"], 0.45)
        self.assertEqual(values["_EXTRACTION_MAX_TOKENS"], 4096)
        self.assertEqual(values["_RESULT_MAX"], 500)
        self.assertEqual(values["_TASK_MAX"], 300)


if __name__ == "__main__":
    unittest.main()
