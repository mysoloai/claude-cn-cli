import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from _fakes import (
    FakeTranslator,
    MockServer,
    anthropic_stream_events,
    encode_sse,
    parse_sse,
)
from backend.cache import TranslationCache
from backend.events import EventTracker
from backend.proxy import is_main_request, start_proxy
from backend.request_transformer import RequestTransformer
from backend.translator import CachedTranslator


def post_json(url, body, timeout=10):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Authorization": "Bearer test", "anthropic-version": "2023-06-01"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, dict(resp.headers), resp.read().decode("utf-8")


def main_request_body(messages, model="test-model", tools=True):
    body = {
        "model": model,
        "stream": True,
        "max_tokens": 1000,
        "messages": messages,
        "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI."}],
    }
    if tools:
        body["tools"] = [{"name": "Bash", "input_schema": {"type": "object"}}]
    return body


class ProxyTestBase(unittest.TestCase):
    def setUp(self):
        self._servers = []
        self._proxies = []

    def tearDown(self):
        for server, _thread in self._proxies:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        for srv in self._servers:
            srv.close()

    def make_upstream(self, responder):
        srv = MockServer(responder)
        self._servers.append(srv)
        return srv

    def make_proxy(self, upstream_url, fake=None, translate_input=True, translate_output=True, tracker=None):
        cache = TranslationCache(None)
        fake = fake or FakeTranslator()
        cached = CachedTranslator(fake, cache)
        transformer = RequestTransformer(cached, cache, translate_input=translate_input, tracker=tracker)
        server, thread, url = start_proxy(
            upstream_url,
            request_transformer=transformer,
            cached_translator=cached,
            cache=cache,
            translate_output=translate_output,
            tracker=tracker,
        )
        self._proxies.append((server, thread))
        return url, fake, cache


class ProxyStreamingTest(ProxyTestBase):
    def test_streaming_roundtrip_and_history_restore(self):
        original_en = "Here is the answer.\n\n```python\nprint('你好')\n```\n\nDone."
        sse_body = "".join(
            encode_sse(
                anthropic_stream_events(
                    ["Here is the answer.\n\n", "```python\nprint('你好')\n```\n", "\nDone."]
                )
            )
        )

        def responder(rec):
            return 200, {"Content-Type": "text/event-stream; charset=utf-8"}, sse_body

        upstream = self.make_upstream(responder)
        proxy_url, fake, cache = self.make_proxy(upstream.url)

        user_prompt = "请解释这段代码：\n```python\nprint('你好')\n```"
        body = main_request_body(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "<system-reminder>中文提醒</system-reminder>"},
                        {"type": "text", "text": user_prompt},
                    ],
                }
            ]
        )
        status, _headers, raw = post_json(proxy_url + "/v1/messages?beta=true", body)
        self.assertEqual(status, 200)
        events = parse_sse(raw)
        names = [n for n, _ in events]
        self.assertEqual(names[0], "message_start")
        self.assertEqual(names[-1], "message_stop")
        translated_text = "".join(
            p["delta"]["text"] for n, p in events if n == "content_block_delta" and p.get("delta", {}).get("type") == "text_delta"
        )
        expected_zh = "ZH<Here is the answer.>\n\n```python\nprint('你好')\n```\n\nZH<Done.>"
        self.assertEqual(translated_text, expected_zh)
        self.assertEqual(cache.get_original(expected_zh), original_en)

        # Upstream saw English user text, wrapper untouched, tools/system untouched.
        rec = upstream.records[0]
        self.assertEqual(rec["path"], "/v1/messages?beta=true")
        up_body = rec["json"]
        blocks = up_body["messages"][0]["content"]
        self.assertEqual(blocks[0]["text"], "<system-reminder>中文提醒</system-reminder>")
        self.assertEqual(
            blocks[1]["text"],
            "EN<请解释这段代码：>\n```python\nprint('你好')\n```",
        )
        self.assertEqual(up_body["tools"], body["tools"])
        self.assertEqual(up_body["system"], body["system"])
        self.assertEqual(up_body["stream"], True)

        # Follow-up turn: CLI stores original Chinese user prompt and translated Chinese assistant reply.
        follow_up = main_request_body(
            [
                {"role": "user", "content": [{"type": "text", "text": user_prompt}]},
                {"role": "assistant", "content": [{"type": "text", "text": expected_zh}]},
                {"role": "user", "content": "继续"},
            ]
        )
        status2, _headers2, _raw2 = post_json(proxy_url + "/v1/messages?beta=true", follow_up)
        self.assertEqual(status2, 200)
        self.assertEqual(len(upstream.records), 2)
        up2 = upstream.records[1]["json"]
        self.assertEqual(
            up2["messages"][0]["content"][0]["text"],
            "EN<请解释这段代码：>\n```python\nprint('你好')\n```",
        )
        self.assertEqual(up2["messages"][1]["content"][0]["text"], original_en)
        self.assertEqual(up2["messages"][2]["content"], "EN<继续>")
        # User history segment was served from cache: first segment translated once total,
        # and only the new "继续" triggered a new zh2en call.
        zh2en_calls = [text for d, text in fake.calls if d == "zh2en"]
        self.assertEqual(zh2en_calls.count("继续"), 1)
        self.assertEqual(zh2en_calls.count("请解释这段代码："), 1)

    def test_tool_use_and_multiple_blocks_through_proxy(self):
        tool_start = {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}},
        }
        tool_delta = {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"command":"ls"}'},
        }
        tool_stop = {"type": "content_block_stop", "index": 1}
        sse_body = "".join(
            encode_sse(anthropic_stream_events(["Let me check."], extra_blocks=[(tool_start, [tool_delta], tool_stop)]))
        )
        upstream = self.make_upstream(lambda rec: (200, {"Content-Type": "text/event-stream"}, sse_body))
        proxy_url, fake, _cache = self.make_proxy(upstream.url)
        body = main_request_body([{"role": "user", "content": "Check the files."}])
        status, _h, raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        events = parse_sse(raw)
        payloads = [p for _, p in events]
        tool_deltas = [p for p in payloads if p.get("index") == 1 and p.get("type") == "content_block_delta"]
        self.assertEqual(tool_deltas[0]["delta"]["partial_json"], '{"command":"ls"}')
        self.assertEqual(tool_deltas[0]["delta"]["type"], "input_json_delta")
        text = "".join(
            p["delta"]["text"] for p in payloads if p.get("index") == 0 and p.get("delta", {}).get("type") == "text_delta"
        )
        self.assertEqual(text, "ZH<Let me check.>")
        # Input already English -> no zh2en call.
        self.assertFalse(any(d == "zh2en" for d, _ in fake.calls))

    def test_translation_failure_fails_open(self):
        sse_body = "".join(encode_sse(anthropic_stream_events(["Hello world.", " Another sentence."])))
        upstream = self.make_upstream(lambda rec: (200, {"Content-Type": "text/event-stream"}, sse_body))
        proxy_url, _fake, _cache = self.make_proxy(upstream.url, fake=FakeTranslator(fail=True))
        body = main_request_body([{"role": "user", "content": "你好"}])
        status, _h, raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        events = parse_sse(raw)
        self.assertEqual(events[-1][0], "message_stop")
        text = "".join(
            p["delta"]["text"] for n, p in events if n == "content_block_delta"
        )
        self.assertEqual(text, "Hello world. Another sentence.")

    def test_upstream_error_passthrough(self):
        err_body = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}})

        def responder(rec):
            return 429, {"Content-Type": "application/json", "request-id": "req_123"}, err_body

        upstream = self.make_upstream(responder)
        proxy_url, _fake, _cache = self.make_proxy(upstream.url)
        body = main_request_body([{"role": "user", "content": "你好"}])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(ctx.exception.code, 429)
        self.assertEqual(ctx.exception.read().decode("utf-8"), err_body)
        self.assertEqual(ctx.exception.headers.get("request-id"), "req_123")

    def test_upstream_connect_error_returns_502(self):
        proxy_url, _fake, _cache = self.make_proxy("http://127.0.0.1:1")
        body = main_request_body([{"role": "user", "content": "你好"}])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(ctx.exception.code, 502)
        payload = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertEqual(payload["type"], "error")


class ProxyPassthroughTest(ProxyTestBase):
    def test_non_stream_request_passthrough_untouched(self):
        response_body = json.dumps(
            {"id": "msg_1", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
        )

        def responder(rec):
            return 200, {"Content-Type": "application/json"}, response_body

        upstream = self.make_upstream(responder)
        proxy_url, fake, _cache = self.make_proxy(upstream.url)
        body = {
            "model": "test-model",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "你好，这是分类器输入"}],
            "system": "You are an AI safety classifier.",
        }
        status, _h, raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        self.assertEqual(raw, response_body)
        self.assertEqual(fake.calls, [])
        # Raw request forwarded byte-identically (no re-serialization).
        raw_sent = upstream.records[0]["body"].decode("utf-8")
        self.assertIn("你好，这是分类器输入", raw_sent)
        self.assertEqual(upstream.records[0]["json"], body)

    def test_non_main_streaming_request_passthrough_untouched(self):
        sse_body = "".join(encode_sse(anthropic_stream_events(["English only."])))
        upstream = self.make_upstream(lambda rec: (200, {"Content-Type": "text/event-stream"}, sse_body))
        proxy_url, fake, _cache = self.make_proxy(upstream.url)
        body = {
            "model": "test-model",
            "stream": True,
            "max_tokens": 10,
            "system": "Generate a short title.",
            "messages": [{"role": "user", "content": "你好"}],
        }
        status, _h, raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        self.assertEqual(raw, sse_body)
        self.assertEqual(fake.calls, [])
        self.assertIn("你好", upstream.records[0]["body"].decode("utf-8"))

    def test_count_tokens_and_get_passthrough(self):
        upstream = self.make_upstream(
            lambda rec: (200, {"Content-Type": "application/json"}, json.dumps({"path": rec["path"], "method": rec["method"]}))
        )
        proxy_url, fake, _cache = self.make_proxy(upstream.url)
        status, _h, raw = post_json(
            proxy_url + "/v1/messages/count_tokens?beta=true",
            {"model": "m", "messages": [{"role": "user", "content": "中文"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["path"], "/v1/messages/count_tokens?beta=true")
        self.assertIn("中文", upstream.records[0]["body"].decode("utf-8"))
        with urllib.request.urlopen(proxy_url + "/v1/models", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data, {"path": "/v1/models", "method": "GET"})
        self.assertEqual(fake.calls, [])

    def test_health_endpoint(self):
        srv = MockServer(lambda rec: (500, {}, b""))
        self._servers.append(srv)
        proxy_url, _fake, _cache = self.make_proxy(srv.url)
        with urllib.request.urlopen(proxy_url + "/__claude_cn_health", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data, {"ok": True, "service": "claude-cn-cli"})
        self.assertEqual(srv.records, [])

    def test_input_disabled_output_enabled(self):
        sse_body = "".join(encode_sse(anthropic_stream_events(["Hello world."])))
        upstream = self.make_upstream(lambda rec: (200, {"Content-Type": "text/event-stream"}, sse_body))
        proxy_url, fake, _cache = self.make_proxy(upstream.url, translate_input=False)
        body = main_request_body([{"role": "user", "content": "你好"}])
        status, _h, raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        self.assertIn("你好", upstream.records[0]["body"].decode("utf-8"))
        events = parse_sse(raw)
        text = "".join(p["delta"]["text"] for n, p in events if n == "content_block_delta")
        self.assertEqual(text, "ZH<Hello world.>")
        self.assertFalse(any(d == "zh2en" for d, _ in fake.calls))

    def test_output_disabled_input_enabled(self):
        sse_body = "".join(encode_sse(anthropic_stream_events(["Hello world."])))
        upstream = self.make_upstream(lambda rec: (200, {"Content-Type": "text/event-stream"}, sse_body))
        proxy_url, fake, _cache = self.make_proxy(upstream.url, translate_output=False)
        body = main_request_body([{"role": "user", "content": "你好"}])
        status, _h, raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        up_body = upstream.records[0]["json"]
        self.assertEqual(up_body["messages"][0]["content"], "EN<你好>")
        self.assertEqual(raw, sse_body)
        self.assertFalse(any(d == "en2zh" for d, _ in fake.calls))


class ProxyObservabilityTest(ProxyTestBase):
    def test_translation_events_and_state_recorded_end_to_end(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tracker = EventTracker(
            state_path=root / "state" / "s.json",
            events_path=root / "events.jsonl",
            provider="fake",
            model="fake-model",
            session_id="e2e",
        )
        sse_body = "".join(encode_sse(anthropic_stream_events(["Hello world.\n\n", "Done."])))
        upstream = self.make_upstream(lambda rec: (200, {"Content-Type": "text/event-stream"}, sse_body))
        proxy_url, _fake, _cache = self.make_proxy(upstream.url, tracker=tracker)
        body = main_request_body([{"role": "user", "content": "请解释这段代码：\n```python\nprint('你好')\n```"}])
        status, _h, _raw = post_json(proxy_url + "/v1/messages", body)
        self.assertEqual(status, 200)
        state = json.loads((root / "state" / "s.json").read_text(encoding="utf-8"))
        self.assertEqual(state["last_input"]["status"], "ok")
        self.assertIn("请解释这段代码：", state["last_input"]["original_preview"])
        self.assertIn("EN<请解释这段代码：>", state["last_input"]["translated_preview"])
        self.assertIn("print('你好')", state["last_input"]["translated_preview"])
        self.assertEqual(state["last_output"]["status"], "ok")
        self.assertEqual(state["last_output"]["segments"], 2)
        events = [json.loads(x) for x in (root / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual([e["kind"] for e in events], ["input", "output_chunk", "output_chunk", "output_done"])
        self.assertEqual(events[0]["session_id"], "e2e")
        self.assertEqual(events[-1]["status"], "ok")


class ProxyErrorHandlingTest(unittest.TestCase):
    def test_handle_error_never_writes_tracebacks_to_stderr(self):
        import io
        import logging
        from contextlib import redirect_stderr
        from backend.proxy import ProxyHandler, ProxyServer

        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        logger = logging.getLogger("test-proxy-handle-error")
        logger.propagate = False
        logger.handlers = [Capture()]
        logger.setLevel(logging.DEBUG)
        server = ProxyServer(
            ("127.0.0.1", 0),
            ProxyHandler,
            upstream_base_url="http://127.0.0.1:1",
            logger=logger,
        )
        try:
            # Client aborts an idle keep-alive connection or resets mid-request.
            for exc in (
                ConnectionResetError(54, "Connection reset by peer"),
                BrokenPipeError(32, "Broken pipe"),
                TimeoutError("timed out"),
            ):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    try:
                        raise exc
                    except Exception:
                        server.handle_error(None, ("127.0.0.1", 59233))
                self.assertEqual(buf.getvalue(), "")
            self.assertTrue(any(r.levelno == logging.DEBUG and "ConnectionResetError" in r.getMessage() for r in records))
            self.assertFalse(any(r.levelno >= logging.WARNING for r in records))
            # Unexpected handler bug: warning is logged, still nothing on stderr.
            buf = io.StringIO()
            with redirect_stderr(buf):
                try:
                    raise RuntimeError("unexpected handler bug")
                except Exception:
                    server.handle_error(None, ("127.0.0.1", 59234))
            self.assertEqual(buf.getvalue(), "")
            warnings = [r for r in records if r.levelno == logging.WARNING]
            self.assertEqual(len(warnings), 1)
            self.assertIn("RuntimeError", warnings[0].getMessage())
            self.assertIn("unexpected handler bug", warnings[0].getMessage())
        finally:
            server.server_close()


class MainRequestGateTest(unittest.TestCase):
    def test_gate(self):
        self.assertTrue(is_main_request({"stream": True, "tools": [{"name": "Bash"}]}))
        self.assertFalse(is_main_request({"stream": False, "tools": [{"name": "Bash"}]}))
        self.assertFalse(is_main_request({"tools": [{"name": "Bash"}]}))
        self.assertFalse(is_main_request({"stream": True, "tools": [], "system": "title generator"}))
        self.assertFalse(is_main_request({"stream": True, "tools": [], "system": "x cc_version=2.1.346"}))
        self.assertTrue(is_main_request({"stream": True, "system": [{"type": "text", "text": "You are Claude Code"}]}))
        # Title-generation request observed live: stream=true, no tools, auxiliary text marker.
        title_body = {
            "stream": True,
            "tools": [],
            "system": "x-anthropic-billing-header: cc_version=2.1.346",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "<tools-used-before-summary>x</tools-used-before-summary>\n<session>你好</session>\n\nWrite the title in the predominant language of the session",
                        }
                    ],
                }
            ],
        }
        self.assertFalse(is_main_request(title_body))
        # Tools-disabled main request whose HISTORY contains an auxiliary phrase
        # must still be recognized via its LAST user message.
        history_body = {
            "stream": True,
            "tools": [],
            "system": "You are Claude Code",
            "messages": [
                {"role": "user", "content": "please summarize the conversation"},
                {"role": "assistant", "content": [{"type": "text", "text": "summary..."}]},
                {"role": "user", "content": [{"type": "text", "text": "现在请用中文继续"}]},
            ],
        }
        self.assertTrue(is_main_request(history_body))


if __name__ == "__main__":
    unittest.main()
