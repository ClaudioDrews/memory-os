"""Offline tests: hybrid hits of search_knowledge_base are gated by dense cosine (v0.4.0, D13).

search_with_fallback gated its hybrid hits with _dense_gate, but
search_knowledge_base applied no threshold at all in hybrid mode: the question
"receita de bolo de cenoura" returned the Farol runbook with RRF score 1.0
while the dense query returned nothing.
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


class KnowledgeBaseThresholdTests(unittest.TestCase):
    def search(self, gate_response, top_k=2):
        side = [response(HYBRID), gate_response]
        with patch.object(ce.requests, "post", side_effect=side) as post:
            results = ce.search_knowledge_base([0.1], ([1], [1.0]), top_k=top_k, score_threshold=0.55)
        return results, post

    def test_a_hit_below_the_cosine_threshold_is_dropped(self):
        results, post = self.search(response([{"id": "runbook", "score": 0.2},
                                              {"id": "cake", "score": 0.8}]))
        self.assertEqual([r["id"] for r in results], ["cake"])
        self.assertAlmostEqual(results[0]["score"], 0.8)
        gate_body = post.call_args_list[1].kwargs["json"]
        self.assertEqual(gate_body["filter"]["must"][0]["has_id"], ["runbook", "cake"])

    def test_an_unrelated_question_gets_nothing(self):
        results, _post = self.search(response([{"id": "runbook", "score": 0.2},
                                               {"id": "cake", "score": 0.1}]))
        self.assertEqual(results, [])

    def test_a_failed_gate_keeps_the_hybrid_hits(self):
        broken = Mock(status_code=500)
        broken.raise_for_status.side_effect = RuntimeError("qdrant 500")
        results, _post = self.search(broken)
        self.assertEqual([r["id"] for r in results], ["runbook", "cake"])

    def test_survivors_are_truncated_to_top_k_in_rrf_order(self):
        results, _post = self.search(response([{"id": "runbook", "score": 0.8},
                                               {"id": "cake", "score": 0.9}]), top_k=1)
        self.assertEqual([r["id"] for r in results], ["runbook"])

    def test_the_dense_only_path_keeps_its_own_threshold(self):
        with patch.object(ce.requests, "post", return_value=response(HYBRID)) as post:
            results = ce.search_knowledge_base([0.1], None, top_k=2, score_threshold=0.55)
        self.assertEqual([r["id"] for r in results], ["runbook"])
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
