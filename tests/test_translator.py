import json
import unittest

from _fakes import MockServer
from backend.cache import TranslationCache
from backend.translator import (
    CachedTranslator,
    TranslationError,
    Translator,
    anthropic_endpoint,
    openai_endpoint,
)


def make_translator(base_url, api_style="anthropic", api_key="secret-key", **overrides):
    cfg = {
        "provider": "test",
        "model": "test-model",
        "api_style": api_style,
        "base_url": base_url,
        "api_key_env": "",
        "api_key": api_key,
        "auth_header": "bearer" if api_style == "anthropic" else "bearer",
        "timeout_sec": 5,
        "max_retries": 1,
        "disable_thinking": True,
        "namespace": f"test:{api_style}:{api_key}",
    }
    cfg.update(overrides)
    return Translator(cfg, api_key=api_key)


class EndpointTest(unittest.TestCase):
    def test_anthropic_endpoint(self):
        self.assertEqual(anthropic_endpoint("http://127.0.0.1:8890"), "http://127.0.0.1:8890/v1/messages")
        self.assertEqual(anthropic_endpoint("https://x/gateway/"), "https://x/gateway/v1/messages")
        self.assertEqual(anthropic_endpoint("https://x/v1"), "https://x/v1/messages")
        self.assertEqual(anthropic_endpoint("https://x/v1/messages"), "https://x/v1/messages")

    def test_openai_endpoint(self):
        self.assertEqual(openai_endpoint("https://api.deepseek.com/v1"), "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(openai_endpoint("https://api.deepseek.com"), "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(openai_endpoint("http://x/v1/chat/completions"), "http://x/v1/chat/completions")


class AnthropicTranslatorTest(unittest.TestCase):
    def test_request_shape_and_json_parse(self):
        def responder(rec):
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": " Hello world. "}]}
            )

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        out = tr.translate("你好世界", "zh2en")
        self.assertEqual(out, "Hello world.")
        rec = srv.records[0]
        self.assertEqual(rec["method"], "POST")
        self.assertEqual(rec["path"], "/v1/messages")
        self.assertEqual(rec["headers"]["authorization"], "Bearer secret-key")
        self.assertEqual(rec["headers"]["anthropic-version"], "2023-06-01")
        body = rec["json"]
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["stream"], False)
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["messages"], [{"role": "user", "content": "你好世界"}])
        self.assertIn("professional translator", body["system"])
        self.assertIn("Chinese text", body["system"])

    def test_x_api_key_header(self):
        srv = MockServer(lambda rec: (200, {"Content-Type": "application/json"}, json.dumps({"content": [{"type": "text", "text": "ok"}]})))
        self.addCleanup(srv.close)
        tr = make_translator(srv.url, auth_header="x-api-key")
        self.assertEqual(tr.translate("hi", "en2zh"), "ok")
        self.assertEqual(srv.records[0]["headers"].get("x-api-key"), "secret-key")
        self.assertNotIn("authorization", srv.records[0]["headers"])

    def test_retry_without_thinking_on_400(self):
        seen = []

        def responder(rec):
            seen.append(rec["json"])
            if "thinking" in rec["json"]:
                return 400, {"Content-Type": "application/json"}, json.dumps({"error": {"message": "unknown field thinking"}})
            return 200, {"Content-Type": "application/json"}, json.dumps({"content": [{"type": "text", "text": "ok"}]})

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        self.assertEqual(tr.translate("hi", "en2zh"), "ok")
        self.assertEqual(len(seen), 2)
        self.assertIn("thinking", seen[0])
        self.assertNotIn("thinking", seen[1])

    def test_retry_on_500_then_success(self):
        state = {"n": 0}

        def responder(rec):
            state["n"] += 1
            if state["n"] == 1:
                return 500, {"Content-Type": "application/json"}, json.dumps({"error": "boom"})
            return 200, {"Content-Type": "application/json"}, json.dumps({"content": [{"type": "text", "text": "recovered"}]})

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url, max_retries=1)
        self.assertEqual(tr.translate("hi", "en2zh"), "recovered")
        self.assertEqual(state["n"], 2)

    def test_auth_error_not_retried(self):
        srv = MockServer(lambda rec: (401, {"Content-Type": "application/json"}, json.dumps({"error": {"message": "bad token"}})))
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        with self.assertRaises(TranslationError) as ctx:
            tr.translate("hi", "en2zh")
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(srv.records), 1)

    def test_sse_mislabeled_body_parsed(self):
        raw = (
            "event: content_block_delta\n"
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好"}}\n\n'
            "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
        )
        srv = MockServer(lambda rec: (200, {"Content-Type": "text/event-stream"}, raw))
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        self.assertEqual(tr.translate("hello", "en2zh"), "你好")

    def test_empty_result_raises(self):
        srv = MockServer(lambda rec: (200, {"Content-Type": "application/json"}, json.dumps({"content": []})))
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        with self.assertRaises(TranslationError):
            tr.translate("hi", "en2zh")


class OpenAITranslatorTest(unittest.TestCase):
    def test_request_shape_and_parse_string(self):
        def responder(rec):
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": "Zhongwen"}}]}
            )

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url + "/v1", api_style="openai")
        out = tr.translate("中文", "zh2en")
        self.assertEqual(out, "Zhongwen")
        rec = srv.records[0]
        self.assertEqual(rec["path"], "/v1/chat/completions")
        self.assertEqual(rec["headers"]["authorization"], "Bearer secret-key")
        body = rec["json"]
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["stream"], False)
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertEqual(body["messages"][1], {"role": "user", "content": "中文"})

    def test_parse_content_list_and_temperature_retry(self):
        seen = []

        def responder(rec):
            seen.append(rec["json"])
            if "temperature" in rec["json"]:
                return 400, {"Content-Type": "application/json"}, json.dumps({"error": {"message": "Unsupported value: temperature"}})
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"choices": [{"message": {"content": [{"type": "text", "text": "你好"}, {"type": "text", "text": " 世界"}]}}]}
            )

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url, api_style="openai")
        self.assertEqual(tr.translate("hello", "en2zh"), "你好 世界")
        self.assertEqual(len(seen), 2)
        self.assertIn("temperature", seen[0])
        self.assertNotIn("temperature", seen[1])
        self.assertEqual(srv.records[1]["path"], "/v1/chat/completions")


class BatchTranslatorTest(unittest.TestCase):
    def test_anthropic_batch_json_roundtrip_and_fenced_json(self):
        def responder(rec):
            payload = rec["json"]["messages"][0]["content"]
            data = json.loads(payload)
            translated = {k: "ZH:" + v for k, v in data.items()}
            # Return fenced JSON to exercise cleanup.
            text = "```json\n" + json.dumps(translated, ensure_ascii=False) + "\n```"
            return 200, {"Content-Type": "application/json"}, json.dumps({"content": [{"type": "text", "text": text}]})

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        out = tr.translate_batch(["Which mode?", "Fast mode"], "en2zh")
        self.assertEqual(out, ["ZH:Which mode?", "ZH:Fast mode"])
        body = srv.records[0]["json"]
        self.assertIn("JSON object", body["system"])
        self.assertEqual(json.loads(body["messages"][0]["content"]), {"0": "Which mode?", "1": "Fast mode"})
        self.assertEqual(body["thinking"], {"type": "disabled"})

    def test_batch_invalid_json_retry_then_success(self):
        state = {"n": 0}

        def responder(rec):
            state["n"] += 1
            if state["n"] == 1:
                return 200, {"Content-Type": "application/json"}, json.dumps({"content": [{"type": "text", "text": "not json"}]})
            return 200, {"Content-Type": "application/json"}, json.dumps({"content": [{"type": "text", "text": json.dumps({"0": "中文"})}]})

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url, max_retries=1)
        self.assertEqual(tr.translate_batch(["Hello"], "en2zh"), ["中文"])
        self.assertEqual(state["n"], 2)

    def test_batch_failure_raises(self):
        srv = MockServer(lambda rec: (401, {"Content-Type": "application/json"}, json.dumps({"error": {"message": "bad"}})))
        self.addCleanup(srv.close)
        tr = make_translator(srv.url)
        with self.assertRaises(TranslationError):
            tr.translate_batch(["Hello"], "en2zh")

    def test_batch_empty_input(self):
        tr = make_translator("http://127.0.0.1:1")
        self.assertEqual(tr.translate_batch([], "en2zh"), [])

    def test_openai_batch_json_roundtrip(self):
        def responder(rec):
            payload = rec["json"]["messages"][1]["content"]
            data = json.loads(payload)
            translated = {k: "ZH:" + v for k, v in data.items()}
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": json.dumps(translated, ensure_ascii=False)}}]}
            )

        srv = MockServer(responder)
        self.addCleanup(srv.close)
        tr = make_translator(srv.url + "/v1", api_style="openai")
        out = tr.translate_batch(["Which mode?", "Fast mode"], "en2zh")
        self.assertEqual(out, ["ZH:Which mode?", "ZH:Fast mode"])
        rec = srv.records[0]
        self.assertEqual(rec["path"], "/v1/chat/completions")
        self.assertIn("JSON object", rec["json"]["messages"][0]["content"])
        self.assertEqual(json.loads(rec["json"]["messages"][1]["content"]), {"0": "Which mode?", "1": "Fast mode"})


class CachedTranslatorTest(unittest.TestCase):
    def test_cache_and_namespace(self):
        fake = None
        from _fakes import FakeTranslator

        fake = FakeTranslator()
        cache = TranslationCache(None)
        cached = CachedTranslator(fake, cache)
        self.assertEqual(cached.translate("你好", "zh2en"), "EN<你好>")
        self.assertEqual(cached.translate("你好", "zh2en"), "EN<你好>")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(cached.calls, 1)
        self.assertEqual(cached.cache_hits, 1)

        fake2 = FakeTranslator(namespace="fake:other:11111111")
        cached2 = CachedTranslator(fake2, cache)
        self.assertEqual(cached2.translate("你好", "zh2en"), "EN<你好>")
        self.assertEqual(len(fake2.calls), 1)

    def test_failure_fail_open(self):
        from _fakes import FakeTranslator

        fake = FakeTranslator(fail=True)
        cached = CachedTranslator(fake, TranslationCache(None))
        self.assertIsNone(cached.translate("hello", "en2zh"))
        self.assertEqual(cached.failures, 1)
        self.assertEqual(cached.calls, 0)

    def test_batch_dedupe_and_cache(self):
        from _fakes import FakeTranslator

        fake = FakeTranslator()
        cache = TranslationCache(None)
        cached = CachedTranslator(fake, cache)
        out = cached.translate_batch(["Fast", "Expert", "Fast"], "en2zh")
        self.assertEqual(out, ["ZH<Fast>", "ZH<Expert>", "ZH<Fast>"])
        self.assertEqual(len(fake.batch_calls), 1)
        self.assertEqual(fake.batch_calls[0][1], ["Fast", "Expert"])
        # Cached call: no new batch request.
        out2 = cached.translate_batch(["Fast", "Expert"], "en2zh")
        self.assertEqual(out2, ["ZH<Fast>", "ZH<Expert>"])
        self.assertEqual(len(fake.batch_calls), 1)
        self.assertEqual(cached.cache_hits, 2)

    def test_batch_failure_returns_nones(self):
        from _fakes import FakeTranslator

        fake = FakeTranslator(fail=True)
        cached = CachedTranslator(fake, TranslationCache(None))
        self.assertEqual(cached.translate_batch(["A", "B"], "en2zh"), [None, None])
        self.assertEqual(cached.failures, 1)
        self.assertEqual(cached.calls, 0)


if __name__ == "__main__":
    unittest.main()
