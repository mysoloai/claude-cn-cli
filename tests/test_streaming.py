import json
import tempfile
import unittest
from pathlib import Path

from _fakes import FakeTranslator, anthropic_stream_events, encode_sse
from backend.cache import TranslationCache
from backend.events import EventTracker
from backend.streaming import StreamSession
from backend.translator import CachedTranslator


def run_events(events, fake=None, cache=None, splitter_factory=None, tracker=None):
    cache = cache if cache is not None else TranslationCache(None)
    fake = fake or FakeTranslator()
    cached = CachedTranslator(fake, cache)
    session = StreamSession(cached, cache, splitter_factory=splitter_factory, tracker=tracker)
    out = []
    for name, obj in events:
        out += session.handle_event(name, json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    out += session.finalize()
    return out, fake, cache


class StreamSessionTest(unittest.TestCase):
    def test_text_block_translation_with_code_and_reverse_cache(self):
        original = "Here is the answer.\n\n```python\nprint('x')\n```\n\nDone."
        chunks = ["Here is the answer.\n\n", "```python\nprint('x')\n```\n", "\nDone."]
        events = anthropic_stream_events(chunks)
        out, fake, cache = run_events(events)
        names = [n for n, _ in out]
        self.assertEqual(names[0], "message_start")
        self.assertEqual(names[1], "content_block_start")
        self.assertEqual(names[-2], "message_delta")
        self.assertEqual(names[-1], "message_stop")
        self.assertIn("content_block_stop", names)

        start = [json.loads(d) for n, d in out if n == "content_block_start"][0]
        self.assertEqual(start["content_block"]["text"], "")
        deltas = [json.loads(d)["delta"]["text"] for n, d in out if n == "content_block_delta"]
        text = "".join(deltas)
        expected = "ZH<Here is the answer.>\n\n```python\nprint('x')\n```\n\nZH<Done.>"
        self.assertEqual(text, expected)
        self.assertEqual(cache.get_original(expected), original)
        # Only prose sent for translation; code never sent.
        for direction, sent in fake.calls:
            self.assertEqual(direction, "en2zh")
            self.assertNotIn("print('x')", sent)

    def test_tool_use_and_thinking_events_pass_through(self):
        tool_start = {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}},
        }
        tool_delta1 = {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"command":"echo 中文"}'},
        }
        tool_stop = {"type": "content_block_stop", "index": 1}
        events = anthropic_stream_events(["Hello there."], extra_blocks=[(tool_start, [tool_delta1], tool_stop)])
        out, _fake, _cache = run_events(events)
        names = [n for n, _ in out]
        self.assertEqual(names.count("content_block_start"), 2)
        payloads = [json.loads(d) for _, d in out]
        passed_tool_start = [p for p in payloads if p.get("index") == 1 and p.get("type") == "content_block_start"]
        self.assertEqual(len(passed_tool_start), 1)
        self.assertEqual(passed_tool_start[0]["content_block"]["type"], "tool_use")
        passed_delta = [p for p in payloads if p.get("index") == 1 and p.get("type") == "content_block_delta"]
        self.assertEqual(passed_delta[0]["delta"]["partial_json"], '{"command":"echo 中文"}')
        self.assertEqual(passed_delta[0]["delta"]["type"], "input_json_delta")
        text = "".join(p["delta"]["text"] for p in payloads if p.get("index") == 0 and p.get("type") == "content_block_delta")
        self.assertEqual(text, "ZH<Hello there.>")

    def test_thinking_block_passthrough(self):
        events = [
            ("message_start", {"type": "message_start", "message": {"id": "m", "content": []}}),
            (
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            ),
            (
                "content_block_delta",
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "some thought"}},
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_stop", {"type": "message_stop"}),
        ]
        out, fake, _cache = run_events(events)
        self.assertEqual(fake.calls, [])
        payloads = [json.loads(d) for _, d in out]
        self.assertTrue(any(p.get("delta", {}).get("thinking") == "some thought" for p in payloads))

    def test_failure_falls_back_to_original_text(self):
        original = "Here is the answer.\n\nDone."
        events = anthropic_stream_events(["Here is the answer.\n\n", "Done."])
        fake = FakeTranslator(fail=True)
        out, _fake, cache = run_events(events, fake=fake)
        text = "".join(
            json.loads(d)["delta"]["text"]
            for n, d in out
            if n == "content_block_delta"
        )
        self.assertEqual(text, original)
        self.assertIsNone(cache.get_original(original))
        self.assertEqual([n for n, _ in out][-1], "message_stop")

    def test_start_block_initial_text_and_multiple_indices(self):
        events = [
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "Hello "}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "world."}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": "Second."}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        ]
        out, _fake, cache = run_events(events)
        payloads = [json.loads(d) for _, d in out]
        text0 = "".join(
            p["delta"]["text"] for p in payloads if p.get("index") == 0 and p.get("delta", {}).get("type") == "text_delta"
        )
        text1 = "".join(
            p["delta"]["text"] for p in payloads if p.get("index") == 1 and p.get("delta", {}).get("type") == "text_delta"
        )
        start1 = [p for p in payloads if p.get("index") == 1 and p.get("type") == "content_block_start"][0]
        self.assertEqual(start1["content_block"]["text"], "")
        self.assertEqual(text0, "ZH<Hello world.>")
        self.assertEqual(text1, "ZH<Second.>")
        self.assertEqual(cache.get_original("ZH<Second.>"), "Second.")

    def test_message_stop_flushes_unfinished_block(self):
        events = [
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Unfinished text."}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        out, _fake, cache = run_events(events)
        text = "".join(json.loads(d)["delta"]["text"] for n, d in out if n == "content_block_delta")
        self.assertEqual(text, "ZH<Unfinished text.>")
        self.assertEqual(cache.get_original("ZH<Unfinished text.>"), "Unfinished text.")

    def test_malformed_and_ping_data_pass_through(self):
        cache = TranslationCache(None)
        session = StreamSession(CachedTranslator(FakeTranslator(), cache), cache)
        ev = session.handle_event("ping", b'{"type":"ping"}')
        self.assertEqual(ev[0][0], "ping")
        raw = session.handle_event("weird", b"not-json")
        self.assertEqual(raw, [("weird", b"not-json")])
        done = session.handle_event(None, b"[DONE]")
        self.assertEqual(done, [("message", b"[DONE]")])


class StreamSessionTrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state" / "s.json"
        self.events_path = self.root / "events.jsonl"

    def make_tracker(self):
        tracker = EventTracker(
            state_path=self.state_path,
            events_path=self.events_path,
            provider="fake",
            model="m",
            session_id="s1",
        )
        tracker.record_input("你好", "Hello")
        return tracker

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def events(self):
        if not self.events_path.exists():
            return []
        return [json.loads(x) for x in self.events_path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_success_records_streaming_chunks_and_done(self):
        tracker = self.make_tracker()
        original = "Hello world.\n\nDone."
        events = anthropic_stream_events(["Hello world.\n\n", "Done."])
        run_events(events, tracker=tracker)
        st = self.state()
        lo = st["last_output"]
        self.assertEqual(lo["status"], "ok")
        self.assertEqual(lo["segments"], 2)
        self.assertEqual(lo["turn_id"], st["last_input"]["turn_id"])
        self.assertEqual(lo["translated_preview"], "ZH<Hello world.>")
        evs = self.events()
        self.assertEqual([e["kind"] for e in evs], ["input", "output_chunk", "output_chunk", "output_done"])
        self.assertTrue(all(e["changed"] for e in evs[1:3]))
        self.assertEqual(evs[-1]["status"], "ok")
        self.assertEqual(evs[-1]["segments"], 2)

    def test_failure_and_noop(self):
        tracker = self.make_tracker()
        run_events(anthropic_stream_events(["Hello world."]), fake=FakeTranslator(fail=True), tracker=tracker)
        self.assertEqual(self.state()["last_output"]["status"], "fail")
        self.assertEqual(self.events()[-1]["status"], "fail")
        self.assertTrue(self.events()[1]["failure"])

        tracker2 = EventTracker(
            state_path=self.root / "state" / "s2.json",
            events_path=self.root / "events2.jsonl",
            provider="fake",
            model="m",
            session_id="s2",
        )
        tracker2.record_input("你好", "Hello")
        fake = FakeTranslator()
        run_events(anthropic_stream_events(["这是中文回答。"]), fake=fake, tracker=tracker2)
        state2 = json.loads((self.root / "state" / "s2.json").read_text(encoding="utf-8"))
        self.assertEqual(state2["last_output"]["status"], "noop")
        self.assertEqual(fake.calls, [])
        evs2 = [json.loads(x) for x in (self.root / "events2.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual([e["kind"] for e in evs2], ["input", "output_chunk", "output_done"])
        self.assertFalse(evs2[1]["changed"])
        self.assertEqual(evs2[-1]["status"], "noop")

    def test_tool_only_message_does_not_begin_output(self):
        tracker = self.make_tracker()
        events = [
            ("message_start", {"type": "message_start", "message": {"id": "m", "content": []}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_stop", {"type": "message_stop"}),
        ]
        run_events(events, tracker=tracker)
        st = self.state()
        self.assertIsNone(st["last_output"])
        self.assertEqual([e["kind"] for e in self.events()], ["input"])


class StreamSessionInteractiveToolTest(unittest.TestCase):
    def _tool_events(self, name, chunks, index=0):
        events = [
            ("message_start", {"type": "message_start", "message": {"id": "m", "content": []}}),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": name, "input": {}},
                },
            ),
        ]
        for chunk in chunks:
            events.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "input_json_delta", "partial_json": chunk},
                    },
                )
            )
        events += [
            ("content_block_stop", {"type": "content_block_stop", "index": index}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        return events

    def _delta_jsons(self, out):
        return [json.loads(d) for n, d in out if n == "content_block_delta"]

    def test_ask_user_question_translated_at_block_stop(self):
        raw_obj = {
            "questions": [
                {
                    "question": "Which mode?",
                    "header": "Mode",
                    "multiSelect": False,
                    "options": [
                        {"label": "Fast", "description": "Start now"},
                        {"label": "Expert", "description": "Full checklist"},
                    ],
                }
            ]
        }
        raw = json.dumps(raw_obj, ensure_ascii=False)
        chunks = [raw[:15], raw[15:50], raw[50:]]
        events = self._tool_events("AskUserQuestion", chunks)
        fake = FakeTranslator()
        out, _fake, _cache = run_events(events, fake=fake)
        names = [n for n, _ in out]
        self.assertEqual(
            names,
            ["message_start", "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop"],
        )
        delta = self._delta_jsons(out)[0]
        self.assertEqual(delta["delta"]["type"], "input_json_delta")
        payload = json.loads(delta["delta"]["partial_json"])
        q = payload["questions"][0]
        self.assertEqual(q["question"], "ZH<Which mode?>")
        self.assertEqual(q["header"], "ZH<Mode>")
        self.assertFalse(q["multiSelect"])
        self.assertEqual(q["options"][0]["label"], "ZH<Fast>")
        self.assertEqual(q["options"][0]["description"], "ZH<Start now>")
        self.assertEqual(q["options"][1]["label"], "ZH<Expert>")
        self.assertEqual(q["options"][1]["description"], "ZH<Full checklist>")
        self.assertEqual(len(fake.batch_calls), 1)
        self.assertEqual(fake.batch_calls[0][0], "en2zh")

    def test_exit_plan_mode_translates_plan_and_keeps_code(self):
        raw_obj = {
            "plan": "## Plan\n\nFix `config.py`.\n\n```python\nprint('x')\n```\n\nDone.\n",
            "planFilePath": "/tmp/plan.md",
        }
        raw = json.dumps(raw_obj, ensure_ascii=False)
        events = self._tool_events("ExitPlanMode", [raw[:30], raw[30:]])
        fake = FakeTranslator()
        out, _fake, _cache = run_events(events, fake=fake)
        payload = json.loads(self._delta_jsons(out)[0]["delta"]["partial_json"])
        self.assertEqual(payload["planFilePath"], "/tmp/plan.md")
        self.assertIn("```python\nprint('x')\n```", payload["plan"])
        self.assertIn("ZH<## Plan", payload["plan"])
        self.assertIn("ZH<Done.>", payload["plan"])
        self.assertEqual(len(fake.batch_calls), 1)

    def test_other_tool_input_streams_untouched(self):
        parts = ['{"command":', '"echo hi"}']
        events = self._tool_events("Bash", parts)
        fake = FakeTranslator()
        out, _fake, _cache = run_events(events, fake=fake)
        deltas = self._delta_jsons(out)
        self.assertEqual([d["delta"]["partial_json"] for d in deltas], parts)
        self.assertEqual(fake.batch_calls, [])

    def test_tool_input_failure_falls_back_to_original_json(self):
        raw = json.dumps({"questions": [{"question": "Which?", "header": "Q", "options": [{"label": "A", "description": "B"}]}]})
        events = self._tool_events("AskUserQuestion", [raw[:20], raw[20:]])
        fake = FakeTranslator(fail=True)
        out, _fake, _cache = run_events(events, fake=fake)
        deltas = self._delta_jsons(out)
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0]["delta"]["partial_json"], raw)
        self.assertEqual([n for n, _ in out][-1], "message_stop")

    def test_malformed_tool_json_passthrough(self):
        parts = ['{"questions": [', "not-json"]
        events = self._tool_events("AskUserQuestion", parts)
        out, _fake, _cache = run_events(events)
        deltas = self._delta_jsons(out)
        self.assertEqual(deltas[0]["delta"]["partial_json"], "".join(parts))
        self.assertEqual([n for n, _ in out][-1], "message_stop")

    def test_tool_block_unterminated_flushed_on_message_stop(self):
        raw = json.dumps({"questions": [{"question": "Why?", "header": "H", "options": [{"label": "A", "description": "B"}]}]})
        events = [
            ("message_start", {"type": "message_start", "message": {"id": "m", "content": []}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t", "name": "AskUserQuestion", "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": raw}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        out, _fake, _cache = run_events(events)
        deltas = self._delta_jsons(out)
        self.assertEqual(len(deltas), 1)
        self.assertEqual(json.loads(deltas[0]["delta"]["partial_json"])["questions"][0]["question"], "ZH<Why?>")


if __name__ == "__main__":
    unittest.main()
