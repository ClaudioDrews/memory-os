"""Offline tests: semantic session search never returns archived points (v0.4.0, D14).

The decay scanner only scans knowledge_base today, so no session point is
archived yet. If one ever is, search_sessions_semantic would keep recalling
it: it sent no archived filter.
"""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402

ARCHIVED = {"key": "archived", "match": {"value": True}}
CURRENT_SESSION = {"key": "session_id", "match": {"value": "now"}}


def ok_response():
    r = Mock(status_code=200)
    r.raise_for_status = Mock()
    r.json.return_value = {"result": {"points": []}}
    return r


class SessionsArchivedTests(unittest.TestCase):
    def body(self, **kwargs):
        with patch.object(ce.requests, "post", return_value=ok_response()) as post:
            ce.search_sessions_semantic([0.1], **kwargs)
        return post.call_args.kwargs["json"]

    def test_archived_points_are_excluded_without_a_session_to_skip(self):
        body = self.body()
        self.assertEqual(body["filter"], {"must_not": [ARCHIVED]})

    def test_the_current_session_is_excluded_in_the_same_filter(self):
        body = self.body(exclude_session_id="now")
        self.assertEqual(list(body["filter"]), ["must_not"])
        self.assertCountEqual(body["filter"]["must_not"], [CURRENT_SESSION, ARCHIVED])

    def test_the_shared_filter_constant_is_not_modified(self):
        self.body(exclude_session_id="now")
        self.assertEqual(ce.NOT_ARCHIVED, {"must_not": [ARCHIVED]})


if __name__ == "__main__":
    unittest.main()
