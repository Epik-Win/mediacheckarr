"""Mediacheck's calls to Debugarr: reviews, the key, and what a refusal says."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mclib

CFG = {"debuggarr_url": "http://debugarr.invalid:8095/api/notify"}


def refusal(code, body):
    return urllib.error.HTTPError("http://debugarr.invalid:8095/api/reviews", code, "Conflict", {},
                                  io.BytesIO(json.dumps(body).encode()))


class Answer:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ReviewTests(unittest.TestCase):
    def test_decisions_come_from_the_reviews_endpoint_only(self):
        asked = []

        def request(cfg, path, method="GET", payload=None):
            asked.append((method, path))
            return {"reviews": [{"review_id": "MC-1A2B3C4D", "decision": "accept"}]}

        with patch.object(mclib, "debuggarr_request", request):
            reviews = mclib.list_identity_review_decisions(CFG)
        self.assertEqual(asked, [("GET", "reviews?source=mediacheck&status=decided")])
        self.assertEqual([review["review_id"] for review in reviews], ["MC-1A2B3C4D"])

    def test_a_review_is_completed_on_the_reviews_endpoint(self):
        asked = []
        with patch.object(mclib, "debuggarr_request", lambda cfg, path, method="GET", payload=None:
                          asked.append((method, path, payload)) or {"status": "completed"}):
            mclib.complete_identity_review(CFG, "MC-1A2B3C4D", "kept")
        self.assertEqual(asked, [("POST", "reviews/MC-1A2B3C4D/complete", {"result": "kept"})])


class KeyTests(unittest.TestCase):
    def test_a_key_of_its_own_is_used_before_the_env_file(self):
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / "debugarr.env"
            env_file.write_text('OTHER=1\nAPI_SECRET="from-the-file"\n')
            with patch.object(mclib, "DEBUGGARR_ENV", str(env_file)):
                with patch.dict(os.environ, {"DEBUGGARR_API_KEY": ""}):
                    self.assertEqual(mclib._debuggarr_secret(), "from-the-file")
                with patch.dict(os.environ, {"DEBUGGARR_API_KEY": "mediacheck-own-key"}):
                    self.assertEqual(mclib._debuggarr_secret(), "mediacheck-own-key")

    def test_the_key_is_sent_in_its_header(self):
        sent = {}

        def urlopen(request, timeout=None):
            sent.update(headers=dict(request.header_items()), url=request.full_url)
            return Answer({"reviews": []})

        with patch.dict(os.environ, {"DEBUGGARR_API_KEY": "mediacheck-own-key"}), \
                patch("urllib.request.urlopen", urlopen):
            mclib.debuggarr_request(CFG, "reviews?source=mediacheck&status=decided")
        self.assertEqual(sent["headers"]["X-api-key"], "mediacheck-own-key")
        self.assertEqual(sent["url"], "http://debugarr.invalid:8095/api/reviews?source=mediacheck&status=decided")


class RefusalTests(unittest.TestCase):
    def test_a_refusal_says_what_debugarr_said(self):
        body = {"error": "review_not_decided", "message": "The review has no decision yet."}
        with patch.dict(os.environ, {"DEBUGGARR_API_KEY": "k"}), \
                patch("urllib.request.urlopen", side_effect=refusal(409, body)):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                mclib.debuggarr_request(CFG, "reviews/MC-1A2B3C4D/complete", "POST", {"result": "kept"})
        self.assertEqual(caught.exception.code, 409)
        self.assertIn("review_not_decided", str(caught.exception))
        self.assertIn("The review has no decision yet.", str(caught.exception))

    def test_an_answer_that_is_not_json_is_passed_on_as_it_is(self):
        plain = urllib.error.HTTPError("http://debugarr.invalid:8095/api/reviews", 502, "Bad Gateway", {},
                                       io.BytesIO(b"<html>upstream down</html>"))
        with patch.dict(os.environ, {"DEBUGGARR_API_KEY": "k"}), \
                patch("urllib.request.urlopen", side_effect=plain):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                mclib.debuggarr_request(CFG, "reviews?source=mediacheck&status=decided")
        self.assertEqual((caught.exception.code, caught.exception.reason), (502, "Bad Gateway"))


if __name__ == "__main__":
    unittest.main()
