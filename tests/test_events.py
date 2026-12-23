import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from backend.events import EventTracker


class EventTrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state" / "session-test.json"
        self.events_path = self.root / "events.jsonl"
        self.tracker = EventTracker(
            state_path=self.state_path,
            events_path=self.events_path,
            provider="fake",
            model="m",
            session_id="sess1",
        )

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def read_events(self):
        if not self.events_path.exists():
            return []
        return [json.loads(line) for line in self.events_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_input_skipped_and_failure_recorded_with_private_permissions(self):
        self.assertTrue(self.state_path.exists())
        self.assertEqual(stat.S_IMODE(self.state_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state_path.parent.stat().st_mode), 0o700)

        self.tracker.record_input("你好，世界", "Hello, world", latency_ms=12.34)
        st = self.read_state()
        self.assertEqual(st["last_input"]["status"], "ok")
        self.assertEqual(st["last_input"]["original_chars"], 5)
        self.assertEqual(st["last_input"]["translated_chars"], 12)
        self.assertEqual(st["last_input"]["translated_preview"], "Hello, world")
        self.assertAlmostEqual(st["last_input"]["latency_ms"], 12.3, places=1)
        self.assertIsNone(st["last_output"])
        self.assertEqual(st["counters"]["inputs"], 1)
        turn1 = st["last_input"]["turn_id"]
        self.assertTrue(turn1.startswith("sess1-"))

        self.tracker.record_input_skipped("plain english")
        st = self.read_state()
        self.assertEqual(st["last_input"]["status"], "skipped")
        self.assertEqual(st["counters"]["input_skipped"], 1)
        turn2 = st["last_input"]["turn_id"]
        self.assertNotEqual(turn1, turn2)

        self.tracker.record_input_failure("中文", latency_ms=5)
        st = self.read_state()
        self.assertEqual(st["last_input"]["status"], "fail")
        self.assertEqual(st["counters"]["input_failures"], 1)

        events = self.read_events()
        self.assertEqual([e["kind"] for e in events], ["input", "input", "input"])
        self.assertEqual([e["status"] for e in events], ["ok", "skipped", "fail"])
        self.assertEqual(events[0]["original"], "你好，世界")
        self.assertEqual(events[0]["translated"], "Hello, world")
        self.assertEqual(events[0]["session_id"], "sess1")
        self.assertEqual(stat.S_IMODE(self.events_path.stat().st_mode), 0o600)

    def test_output_streaming_lifecycle_and_statuses(self):
        self.tracker.record_input("你好", "Hello")
        turn = self.read_state()["last_input"]["turn_id"]

        self.tracker.begin_output()
        st = self.read_state()
        self.assertEqual(st["last_output"]["status"], "streaming")
        self.assertEqual(st["last_output"]["turn_id"], turn)
        self.tracker.output_chunk("Hello world.", "你好，世界。", changed=True)
        self.tracker.output_chunk(" Second.", " 第二句。", changed=True)
        self.tracker.finish_output()
        st = self.read_state()
        lo = st["last_output"]
        self.assertEqual(lo["status"], "ok")
        self.assertEqual(lo["segments"], 2)
        self.assertEqual(lo["failures"], 0)
        self.assertEqual(lo["translated_preview"], "你好，世界。")
        self.assertGreaterEqual(lo["latency_ms"], 0.0)
        self.assertEqual(st["counters"]["output_done"], 1)
        kinds = [e["kind"] for e in self.read_events()]
        self.assertEqual(kinds, ["input", "output_chunk", "output_chunk", "output_done"])
        self.assertEqual(self.read_events()[-1]["status"], "ok")

        # noop (nothing translated)
        self.tracker.begin_output()
        self.tracker.finish_output()
        self.assertEqual(self.read_state()["last_output"]["status"], "noop")

        # failure only
        self.tracker.begin_output()
        self.tracker.output_chunk("Hello", "Hello", changed=False, failure=True)
        self.tracker.finish_output()
        lo = self.read_state()["last_output"]
        self.assertEqual(lo["status"], "fail")
        self.assertEqual(lo["failures"], 1)

        # partial failure
        self.tracker.begin_output()
        self.tracker.output_chunk("A", "甲", changed=True)
        self.tracker.output_chunk("B", "B", changed=False, failure=True)
        self.tracker.finish_output()
        lo = self.read_state()["last_output"]
        self.assertEqual(lo["status"], "partial")
        self.assertEqual(lo["segments"], 1)

        # new input resets previous output state
        self.tracker.record_input("再来", "Again")
        st = self.read_state()
        self.assertEqual(st["last_input"]["status"], "ok")
        self.assertIsNone(st["last_output"])

    def test_implicit_begin_output(self):
        self.tracker.output_chunk("Hello", "你好", changed=True)
        self.assertEqual(self.read_state()["last_output"]["status"], "streaming")
        self.tracker.finish_output()
        self.assertEqual(self.read_state()["last_output"]["status"], "ok")

    def test_rotation_and_cleanup(self):
        t1 = EventTracker(
            state_path=self.root / "state2" / "s.json",
            events_path=self.root / "rot.jsonl",
            events_max_bytes=100,
            session_id="s2",
        )
        t1.record_input("a" * 200, "b" * 200)
        self.assertTrue((self.root / "rot.jsonl").exists())
        self.assertGreater((self.root / "rot.jsonl").stat().st_size, 100)
        t2 = EventTracker(
            state_path=self.root / "state2" / "s2.json",
            events_path=self.root / "rot.jsonl",
            events_max_bytes=100,
            session_id="s3",
        )
        self.assertTrue((self.root / "rot.jsonl.1").exists())
        t2.record_input("你好", "Hello")
        lines = (self.root / "rot.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["session_id"], "s3")
        state2 = self.root / "state2" / "s2.json"
        self.assertTrue(state2.exists())
        t2.cleanup()
        self.assertFalse(state2.exists())

    def test_fail_open_bad_paths(self):
        blocker = self.root / "blocker"
        blocker.write_text("x", encoding="utf-8")
        tracker = EventTracker(state_path=blocker / "state.json", events_path=blocker / "events.jsonl")
        tracker.record_input("你好", "Hello")
        tracker.begin_output()
        tracker.output_chunk("Hello", "你好")
        tracker.finish_output()
        tracker.cleanup()


if __name__ == "__main__":
    unittest.main()
