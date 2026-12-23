"""Offline tests for extraction model names and cross-host redirect protection.

Custom ``ICARUS_ENDPOINT`` values must keep ``provider/model`` slugs verbatim.
The automatic DeepSeek fallback still strips a leftover ``provider/`` prefix.
OpenRouter keeps slugs. Extraction HTTP calls must not forward Authorization
to a different hostname on redirect.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from icarus import hooks  # noqa: E402


_EXTRACT_ENTRY = {
    "type": "note",
    "summary": "Kept a provider slug on the custom endpoint",
    "content": (
        "## Context\nA custom OpenAI-compatible endpoint was configured.\n"
        "## Action/Decision\nThe extraction model slug was sent verbatim.\n"
        "## Outcome\nThe provider accepted the request and returned JSON."
    ),
    "training_value": "normal",
}


def _chat_body(content=None):
    payload = content if content is not None else json.dumps([_EXTRACT_ENTRY])
    return json.dumps({
        "choices": [{"message": {"content": payload}, "finish_reason": "stop"}]
    }).encode("utf-8")


class _RecordingHandler(BaseHTTPRequestHandler):
    """Minimal chat-completions stand-in that records Authorization headers."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A003
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.calls.append({
            "host": self.headers.get("Host"),
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "body": body,
        })
        redirect_to = getattr(self.server, "redirect_to", None)
        if redirect_to and self.path.rstrip("/").endswith("/redirect"):
            # urllib follows 302 on POST (as GET). 307 POST is not followed.
            self.send_response(302)
            self.send_header("Location", redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = _chat_body()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.do_POST()


def _start_server(bind_host):
    server = ThreadingHTTPServer((bind_host, 0), _RecordingHandler)
    server.calls = []
    server.redirect_to = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class ResolveLlmModelTests(unittest.TestCase):
    """``_resolve_llm_model()`` keeps or strips prefixes by route, not by slash."""

    def resolve(self, *, endpoint="", deepseek="", model="deepseek/deepseek-v4-flash"):
        with patch.object(hooks, "_ICARUS_ENDPOINT", endpoint), \
             patch.object(hooks, "_DEEPSEEK_KEY", deepseek), \
             patch.object(hooks, "_EXTRACTION_MODEL", model):
            return hooks._resolve_llm_model()

    def test_custom_endpoint_preserves_provider_model_slug(self):
        self.assertEqual(
            self.resolve(
                endpoint="https://api.together.xyz/v1/chat/completions",
                model="deepseek/deepseek-v4-flash",
            ),
            "deepseek/deepseek-v4-flash",
        )

    def test_custom_endpoint_preserves_org_model_slug(self):
        self.assertEqual(
            self.resolve(
                endpoint="https://router.huggingface.co/v1/chat/completions",
                model="meta-llama/Llama-3.1-8B-Instruct",
            ),
            "meta-llama/Llama-3.1-8B-Instruct",
        )

    def test_custom_endpoint_preserves_bare_model_name(self):
        self.assertEqual(
            self.resolve(
                endpoint="http://127.0.0.1:11434/v1/chat/completions",
                model="qwen2.5:7b-instruct",
            ),
            "qwen2.5:7b-instruct",
        )

    def test_custom_endpoint_wins_over_deepseek_and_keeps_slug(self):
        self.assertEqual(
            self.resolve(
                endpoint="https://litellm.example/v1/chat/completions",
                deepseek="sk-deepseek-test",
                model="openai/gpt-4o-mini",
            ),
            "openai/gpt-4o-mini",
        )

    def test_custom_deepseek_url_still_keeps_configured_slug(self):
        # ICARUS_ENDPOINT is verbatim even when it points at api.deepseek.com.
        self.assertEqual(
            self.resolve(
                endpoint="https://api.deepseek.com/v1/chat/completions",
                model="deepseek/deepseek-v4-flash",
            ),
            "deepseek/deepseek-v4-flash",
        )

    def test_deepseek_fallback_strips_provider_prefix(self):
        self.assertEqual(
            self.resolve(deepseek="sk-deepseek-test", model="deepseek/deepseek-v4-flash"),
            "deepseek-v4-flash",
        )

    def test_deepseek_fallback_keeps_bare_model_name(self):
        self.assertEqual(
            self.resolve(deepseek="sk-deepseek-test", model="deepseek-v4-flash"),
            "deepseek-v4-flash",
        )

    def test_openrouter_preserves_provider_model_slug(self):
        self.assertEqual(
            self.resolve(model="deepseek/deepseek-v4-flash"),
            "deepseek/deepseek-v4-flash",
        )

    def test_openrouter_preserves_bare_model_name(self):
        self.assertEqual(
            self.resolve(model="deepseek-v4-flash"),
            "deepseek-v4-flash",
        )

    def test_fallback_chain_stays_provider_agnostic(self):
        with patch.object(hooks, "_ICARUS_ENDPOINT", "https://custom.example/v1/chat/completions"), \
             patch.object(hooks, "_DEEPSEEK_KEY", "sk-deepseek-test"):
            self.assertEqual(
                hooks._resolve_llm_endpoint(),
                "https://custom.example/v1/chat/completions",
            )
        with patch.object(hooks, "_ICARUS_ENDPOINT", ""), \
             patch.object(hooks, "_DEEPSEEK_KEY", "sk-deepseek-test"):
            self.assertEqual(
                hooks._resolve_llm_endpoint(),
                "https://api.deepseek.com/v1/chat/completions",
            )
        with patch.object(hooks, "_ICARUS_ENDPOINT", ""), \
             patch.object(hooks, "_DEEPSEEK_KEY", ""):
            self.assertEqual(
                hooks._resolve_llm_endpoint(),
                "https://openrouter.ai/api/v1/chat/completions",
            )


class ExtractionRedirectTests(unittest.TestCase):
    """Extraction requests follow same-host redirects and refuse cross-host ones."""

    def setUp(self):
        self.origin, self.origin_thread = _start_server("127.0.0.1")
        # Bind the second host as "localhost" so a leaked redirect is observable.
        self.other, self.other_thread = _start_server("localhost")
        self.addCleanup(self._stop, self.origin, self.origin_thread)
        self.addCleanup(self._stop, self.other, self.other_thread)

    @staticmethod
    def _stop(server, thread):
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    def _extract(self, endpoint):
        with patch.object(hooks, "_ICARUS_ENDPOINT", endpoint), \
             patch.object(hooks, "_ICARUS_API_KEY_ENV", "CUSTOM_API_KEY"), \
             patch.object(hooks, "_EXTRACTION_MODEL", "org/model-name"), \
             patch.dict(os.environ, {"CUSTOM_API_KEY": "redirect-test-key"}):
            return hooks._llm_extract_entries("User:\nrequest\nAssistant:\nanswer")

    def test_same_host_redirect_is_followed_and_keeps_authorization(self):
        origin_port = self.origin.server_address[1]
        self.origin.redirect_to = f"http://127.0.0.1:{origin_port}/v1/chat/completions"
        result = self._extract(f"http://127.0.0.1:{origin_port}/redirect")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "note")
        self.assertGreaterEqual(len(self.origin.calls), 2)
        for call in self.origin.calls:
            self.assertEqual(call["authorization"], "Bearer redirect-test-key")
        self.assertEqual(self.other.calls, [])
        first = json.loads(self.origin.calls[0]["body"].decode("utf-8"))
        self.assertEqual(first["model"], "org/model-name")

    def test_cross_host_redirect_is_blocked_and_does_not_forward_authorization(self):
        origin_port = self.origin.server_address[1]
        other_port = self.other.server_address[1]
        # localhost and 127.0.0.1 are different hostnames even on one machine.
        self.origin.redirect_to = f"http://localhost:{other_port}/v1/chat/completions"
        with self.assertLogs("icarus.hooks", level="WARNING") as captured:
            result = self._extract(f"http://127.0.0.1:{origin_port}/redirect")
        self.assertEqual(result, [])
        self.assertEqual(len(self.origin.calls), 1)
        self.assertEqual(self.origin.calls[0]["authorization"], "Bearer redirect-test-key")
        self.assertEqual(self.other.calls, [])
        self.assertTrue(
            any("cross-host redirect" in message for message in captured.output),
            captured.output,
        )

    def test_redirect_handler_compares_hostnames_not_ports(self):
        handler = hooks._SameHostRedirectHandler()
        req = hooks.urllib.request.Request("http://api.example:443/v1/chat/completions")
        redirected = handler.redirect_request(
            req, None, 302, "Found", {},
            "http://api.example:8443/v1/chat/completions",
        )
        self.assertEqual(
            urlsplit(redirected.full_url).hostname,
            "api.example",
        )
        with self.assertRaises(hooks.urllib.error.HTTPError):
            handler.redirect_request(
                req, None, 302, "Found", {},
                "http://evil.example/v1/chat/completions",
            )


if __name__ == "__main__":
    unittest.main()
