"""Offline tests: a numeric environment variable never breaks the import (v0.4.0, D11).

An empty value in the profile .env (SESSION_SCORE_THRESHOLD=) reached float()
at import and raised ValueError, so the hook injected semantic_search_failed
and lost semantic session search for the turn. A comma is the decimal
separator of a hand-edited .env, so a float reads 0,45 as 0.45; an integer
stays strict and falls back.
"""
import contextlib
import importlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402

# environment variable -> (module attribute, default)
NUMBERS = {
    "EMBEDDING_DIMS": ("EMBEDDING_DIMS", 4096),
    "EMBEDDING_REQUEST_TIMEOUT": ("REQUEST_TIMEOUT", 10.0),
    "EMBEDDING_REQUEST_RETRIES": ("EMBEDDING_REQUEST_RETRIES", 0),
    "SESSION_SCORE_THRESHOLD": ("SESSION_SCORE_THRESHOLD", 0.40),
    "EMBEDDING_TOTAL_TIMEOUT": ("EMBEDDING_TOTAL_TIMEOUT", 15.0),
}


def warnings_for(err, name):
    return len([line for line in err.splitlines()
                if "[CE-WARNING]" in line and name in line])


class NumericEnvTests(unittest.TestCase):
    def load(self, **values):
        """Reload the module with only these numeric variables set (None = unset).

        Returns the module values and what the import printed to stderr.
        """
        err = io.StringIO()
        # An empty HERMES_HOME keeps the profile .env of the machine that runs
        # the tests out of the reload: the enhancer reads it on import.
        with tempfile.TemporaryDirectory(prefix="memory-os-env-") as home:
            try:
                with patch.dict(os.environ, {"HERMES_HOME": home}), contextlib.redirect_stderr(err):
                    for name in NUMBERS:
                        os.environ.pop(name, None)
                    for name, value in values.items():
                        if value is not None:
                            os.environ[name] = value
                    importlib.reload(ce)
                    return ({attr: getattr(ce, attr) for attr, _default in NUMBERS.values()},
                            err.getvalue())
            finally:
                importlib.reload(ce)

    def test_an_empty_value_keeps_the_default_and_warns_once(self):
        for name, (attr, default) in NUMBERS.items():
            with self.subTest(name=name):
                values, err = self.load(**{name: ""})
                self.assertEqual(values[attr], default)
                self.assertEqual(warnings_for(err, name), 1)

    def test_an_invalid_value_keeps_the_default_and_warns_once(self):
        for name, (attr, default) in NUMBERS.items():
            for raw in ("abc", "1.2.3"):
                with self.subTest(name=name, raw=raw):
                    values, err = self.load(**{name: raw})
                    self.assertEqual(values[attr], default)
                    self.assertEqual(warnings_for(err, name), 1)

    def test_a_comma_is_a_decimal_separator_for_floats_only(self):
        for name, (attr, default) in NUMBERS.items():
            with self.subTest(name=name):
                values, err = self.load(**{name: "0,4"})
                if isinstance(default, float):
                    self.assertEqual(values[attr], 0.4)
                    self.assertEqual(warnings_for(err, name), 0)
                else:
                    self.assertEqual(values[attr], default)
                    self.assertEqual(warnings_for(err, name), 1)

    def test_an_unset_variable_keeps_the_default_silently(self):
        values, err = self.load()
        for name, (attr, default) in NUMBERS.items():
            with self.subTest(name=name):
                self.assertEqual(values[attr], default)
                self.assertEqual(warnings_for(err, name), 0)

    def test_valid_values_are_used_as_is_and_do_not_warn(self):
        values, err = self.load(
            EMBEDDING_DIMS="1024", EMBEDDING_REQUEST_TIMEOUT="30",
            EMBEDDING_REQUEST_RETRIES="2", SESSION_SCORE_THRESHOLD="0.6",
            EMBEDDING_TOTAL_TIMEOUT="2.5")
        self.assertEqual(values, {
            "EMBEDDING_DIMS": 1024, "REQUEST_TIMEOUT": 30.0,
            "EMBEDDING_REQUEST_RETRIES": 2, "SESSION_SCORE_THRESHOLD": 0.6,
            "EMBEDDING_TOTAL_TIMEOUT": 2.5})
        for name in NUMBERS:
            with self.subTest(name=name):
                self.assertEqual(warnings_for(err, name), 0)

    def test_negative_retries_stay_clamped_at_zero(self):
        values, err = self.load(EMBEDDING_REQUEST_RETRIES="-3")
        self.assertEqual(values["EMBEDDING_REQUEST_RETRIES"], 0)
        self.assertEqual(warnings_for(err, "EMBEDDING_REQUEST_RETRIES"), 0)


if __name__ == "__main__":
    unittest.main()
