import http.client
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from backend.dashboard import read_events, start_dashboard_server


class ReadEventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.events = self.root / "events.jsonl"

    def write_line(self, obj, newline=True):
        with open(self.events, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + ("\n" if newline else ""))

    def test_missing_file(self):
        self.assertEqual(read_events(self.events, None), {"offset": 0, "events": [], "reset": False})

    def test_incremental_offsets_and_partial_line(self):
        self.write_line({"kind": "input", "n": 1})
        self.write_line({"kind": "output_chunk", "n": 2})
        data = read_events(self.events, None)
        self.assertEqual([e["n"] for e in data["events"]], [1, 2])
        offset = data["offset"]
        self.assertEqual(offset, self.events.stat().st_size)

        self.write_line({"kind": "output_done", "n": 3})
        data2 = read_events(self.events, offset)
        self.assertEqual([e["n"] for e in data2["events"]], [3])
        self.assertFalse(data2["reset"])

        # Partial (not-yet-newline-terminated) line must not be consumed yet.
        self.write_line({"kind": "input", "n": 4}, newline=False)
        data3 = read_events(self.events, data2["offset"])
        self.assertEqual(data3["events"], [])
        self.assertEqual(data3["offset"], data2["offset"])
        with open(self.events, "a", encoding="utf-8") as fh:
            fh.write("\n")
        data4 = read_events(self.events, data3["offset"])
        self.assertEqual([e["n"] for e in data4["events"]], [4])

    def test_truncated_file_resets(self):
        self.write_line({"kind": "input", "n": 1})
        data = read_events(self.events, None)
        self.events.write_text(json.dumps({"kind": "input", "n": 9}) + "\n", encoding="utf-8")
        data2 = read_events(self.events, data["offset"] + 100)
        self.assertTrue(data2["reset"])
        self.assertEqual([e["n"] for e in data2["events"]], [9])

    def test_initial_tail_aligns_to_complete_line(self):
        # Create > 256KB of events so the initial tail skips early events.
        for i in range(400):
            self.write_line({"kind": "input", "n": i, "pad": "x" * 800})
        data = read_events(self.events, None)
        self.assertGreater(len(data["events"]), 0)
        self.assertLess(len(data["events"]), 400)
        self.assertEqual(data["events"][-1]["n"], 399)


class DashboardServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.events = self.root / "events.jsonl"
        self.events.write_text(
            json.dumps(
                {
                    "ts": 1,
                    "session_id": "s1",
                    "provider": "fake",
                    "model": "m",
                    "kind": "input",
                    "status": "ok",
                    "original": "中文",
                    "translated": "Chinese",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        self.server, _thread, self.url = start_dashboard_server(self.events, host="127.0.0.1", port=0)
        self.addCleanup(self._close)

    def _close(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")

    def test_html_and_api(self):
        status, ctype, html = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("claude-cn-cli 翻译实时看板", html)
        self.assertIn("中 → 英", html)
        self.assertIn("/api/events", html)

        status, ctype, body = self.get("/api/events")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        data = json.loads(body)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["original"], "中文")
        self.assertEqual(data["events"][0]["translated"], "Chinese")

        # Append a second event and fetch incrementally.
        with open(self.events, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": "output_done", "status": "ok", "segments": 1}) + "\n")
        status, _ctype, body2 = self.get(f"/api/events?offset={data['offset']}")
        data2 = json.loads(body2)
        self.assertEqual(len(data2["events"]), 1)
        self.assertEqual(data2["events"][0]["kind"], "output_done")

        status, _ctype, health = self.get("/api/health")
        self.assertEqual(json.loads(health), {"ok": True})

    def test_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/nope")
        self.assertEqual(ctx.exception.code, 404)

    def test_host_header_validation_blocks_dns_rebinding(self):
        port = self.server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/events", headers={"Host": f"evil.example:{port}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
        finally:
            conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("OPTIONS", "/api/events", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
        finally:
            conn.close()
        # Correct loopback Host still works.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read().decode()), {"ok": True})
        finally:
            conn.close()


class DashboardErrorHandlingTest(unittest.TestCase):
    def test_handle_error_is_silent_and_classifies_errors(self):
        import io
        import logging
        from contextlib import redirect_stderr
        from backend.dashboard import DashboardServer

        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        logger = logging.getLogger("test-dashboard-handle-error")
        logger.propagate = False
        logger.handlers = [Capture()]
        logger.setLevel(logging.DEBUG)
        server = DashboardServer(
            ("127.0.0.1", 0), "/tmp/does-not-exist-dashboard-events.jsonl", logger=logger
        )
        try:
            buf = io.StringIO()
            with redirect_stderr(buf):
                try:
                    raise ConnectionResetError(54, "Connection reset by peer")
                except Exception:
                    server.handle_error(None, ("127.0.0.1", 59233))
            self.assertEqual(buf.getvalue(), "")
            self.assertTrue(any(r.levelno == logging.DEBUG and "ConnectionResetError" in r.getMessage() for r in records))
            self.assertFalse(any(r.levelno >= logging.WARNING for r in records))

            buf = io.StringIO()
            with redirect_stderr(buf):
                try:
                    raise ValueError("Invalid IPv6 URL")
                except Exception:
                    server.handle_error(None, ("127.0.0.1", 59234))
            self.assertEqual(buf.getvalue(), "")
            warnings = [r for r in records if r.levelno == logging.WARNING]
            self.assertEqual(len(warnings), 1)
            self.assertIn("ValueError", warnings[0].getMessage())
        finally:
            server.server_close()


if __name__ == "__main__":
    unittest.main()
