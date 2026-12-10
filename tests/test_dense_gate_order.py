"""Offline tests: hybrid hits are gated before they are cut to top_k (v0.4.0, D25).

search_with_fallback asked Qdrant for top_k * 2 hybrid candidates but cut the
list to top_k before _dense_gate ran, so a relevant hit whose RRF rank sat
behind an irrelevant one was dropped before the gate ever saw it.
"""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402

# RRF order: the runbook first, the carrot cake second.
HYBRID = [{"id": "runbook", "score": 1.0, "payload": {"text": "farol", "title": "Farol"}},
          {"id": "cake", "score": 0.5, "payload": {"text": "cenoura", "title": "Bolo"}}]


def response(points):
    r = Mock(status_code=200)
    r.raise_for_status = Mock()
    r.json.return_value = {"result": {"points": points}}
    return r


class DenseGateOrderTests(unittest.TestCase):
    def search(self, gate_response, top_k=1):
        side = [response(HYBRID), gate_response, response([])]
        with patch.object(ce.requests, "post", side_effect=side) as post:
            results, level, _q, _f = ce.search_with_fallback(
                dense_vector=[0.1], sparse_vector=([1], [1.0]), query_text="q",
                top_k=top_k, score_threshold=0.55)
        return results, level, post

    def test_a_relevant_hit_behind_an_irrelevant_one_is_returned(self):
        results, level, post = self.search(response([{"id": "runbook", "score": 0.2},
                                                      {"id": "cake", "score": 0.8}]))
        self.assertEqual([r["id"] for r in results], ["cake"])
        self.assertEqual(level, "hybrid")
        self.assertAlmostEqual(results[0]["score"], 0.8)
        gate_body = post.call_args_list[1].kwargs["json"]
        self.assertEqual(gate_body["filter"]["must"][0]["has_id"], ["runbook", "cake"])

    def test_survivors_keep_rrf_order_and_are_cut_to_top_k(self):
        results, level, _post = self.search(response([{"id": "runbook", "score": 0.8},
                                                      {"id": "cake", "score": 0.9}]))
        self.assertEqual([r["id"] for r in results], ["runbook"])
        self.assertEqual(level, "hybrid")

    def test_the_dense_only_path_is_unchanged(self):
        with patch.object(ce.requests, "post", return_value=response(HYBRID)) as post:
            results, level, _q, _f = ce.search_with_fallback(
                dense_vector=[0.1], sparse_vector=None, query_text="q",
                top_k=1, score_threshold=0.55)
        self.assertEqual([r["id"] for r in results], ["runbook"])
        self.assertEqual(level, "dense-only")
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
