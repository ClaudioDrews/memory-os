"""Offline tests: the weekly decay scan reports stale vault points (v0.4.0, D15).

Every point the documented ingestion flow writes is source_type=human, and the
scanner skipped those before computing anything: "Escanados 2, Arquivados 1,
Skipped human 1" - the real wiki point was exempt and nothing was said about
it. Human points are still never archived; a stale one is now a weekly alert
for manual review.
"""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
import decay_scanner as ds  # noqa: E402


def point(pid, source_type, age, **extra):
    payload = {"source_type": source_type, "importance_score": 0.5,
               "last_accessed_at": (datetime.now(timezone.utc) - timedelta(days=age)).isoformat(),
               "archived": False, "confidence_score": 0.5}
    payload.update(extra)
    return {"id": pid, "payload": payload}


class DecayScannerTests(unittest.TestCase):
    def run_scan(self, points, *argv):
        """Run main() against one scroll page; return (report, posted, stdout, alert file)."""
        posted = []

        def post(url, headers=None, json=None, timeout=None):
            posted.append((url, json))
            if url.endswith("/points/scroll"):
                body = {"result": {"points": points, "next_page_offset": None}}
            else:
                body = {"result": True}
            return Mock(status_code=200, raise_for_status=Mock(), json=Mock(return_value=body))

        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            with patch.object(ds, "LOG_DIR", log_dir), \
                 patch.object(ds, "LOG_FILE", log_dir / "decay_scanner.log"), \
                 patch.object(ds, "ALERT_FILE", log_dir / "decay_vault_alerts.json"), \
                 patch.object(ds.requests, "post", side_effect=post), \
                 patch.object(sys, "argv", ["decay_scanner.py", *argv]), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                ds.main()
            alert_file = log_dir / "decay_vault_alerts.json"
            alerts = json.loads(alert_file.read_text()) if alert_file.exists() else None
        return json.loads(err.getvalue()), posted, out.getvalue(), alerts

    def archived(self, posted):
        return [body["points"] for url, body in posted if url.endswith("/points/payload")]

    def test_stale_vault_point_is_alerted_and_never_archived(self):
        report, posted, out, alerts = self.run_scan(
            [point("h1", "human", 400, file_path="/wiki/raw/old.md", title="Old")])
        self.assertEqual(report["scanned"], 1)
        self.assertEqual(report["archived"], 0)
        self.assertEqual(report["stale_human"], 1)
        self.assertEqual([a["point_id"] for a in report["vault_alerts"]], ["h1"])
        self.assertEqual(report["vault_alerts"][0]["file_path"], "/wiki/raw/old.md")
        self.assertGreater(report["vault_alerts"][0]["age_days"], 399)
        self.assertEqual(self.archived(posted), [])
        self.assertIn("ALERTA VAULT", out)
        self.assertIn("/wiki/raw/old.md", out)
        self.assertEqual([a["point_id"] for a in alerts["alerts"]], ["h1"])

    def test_fresh_vault_point_is_left_alone(self):
        report, posted, out, alerts = self.run_scan([point("h2", "human", 3)])
        self.assertEqual(report["stale_human"], 0)
        self.assertEqual(report["vault_alerts"], [])
        self.assertEqual(report["skipped_human"], 1)
        self.assertEqual(self.archived(posted), [])
        self.assertNotIn("ALERTA VAULT", out)
        self.assertEqual(alerts["alerts"], [])

    def test_ai_point_is_still_archived(self):
        report, posted, _out, _alerts = self.run_scan([point("a1", "ai", 400)])
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["stale_human"], 0)
        self.assertEqual(self.archived(posted), [["a1"]])

    def test_dry_run_writes_no_alert_file(self):
        report, posted, out, alerts = self.run_scan([point("h1", "human", 400)], "--dry-run")
        self.assertEqual(report["stale_human"], 1)
        self.assertEqual(self.archived(posted), [])
        self.assertIn("ALERTA VAULT", out)
        self.assertIsNone(alerts)

    def test_a_null_importance_score_does_not_stop_the_scan(self):
        report, _posted, _out, _alerts = self.run_scan(
            [point("h3", "human", 400, importance_score=None), point("a2", "ai", 400)])
        self.assertEqual(report["scanned"], 2)
        self.assertEqual(report["stale_human"], 1)
        self.assertEqual(report["archived"], 1)

    def test_naive_null_timestamps_and_null_confidence_do_not_crash_scan(self):
        naive_old = (datetime.now(timezone.utc) - timedelta(days=400)).replace(tzinfo=None).isoformat()
        report, _posted, _out, _alerts = self.run_scan([
            point("h_naive", "human", 400, last_accessed_at=naive_old),
            point("a_naive", "ai", 400, last_accessed_at=naive_old, confidence_score=0.5),
            point("a_null_ts", "ai", 400, last_accessed_at=None, confidence_score=None),
            point("a_null_conf", "ai", 400, confidence_score=None),
        ])
        self.assertEqual(report["scanned"], 4)
        self.assertEqual(report["stale_human"], 1)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["alerted"], 1)


if __name__ == "__main__":
    unittest.main()
