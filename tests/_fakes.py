"""Shared test helpers: deterministic fake translator and mock HTTP servers."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from backend.translator import TranslationError


class FakeTranslator:
    """Deterministic offline translator with optional failure injection."""

    def __init__(self, fail: bool = False, mapping: dict | None = None, namespace: str = "fake:test:00000000"):
        self.fail = fail
        self.mapping = dict(mapping or {})
        self.namespace = namespace
        self.calls: list[tuple[str, str]] = []
        self.batch_calls: list[tuple[str, list[str]]] = []
        self.provider = "fake"
        self.model = "fake-model"
        self.api_key = "fake"
        self.auth_header = "none"

    def translate(self, text: str, direction: str) -> str:
        self.calls.append((direction, text))
        if self.fail:
            raise TranslationError("injected translation failure", retryable=False)
        key = (direction, text)
        if key in self.mapping:
            return self.mapping[key]
        if direction == "zh2en":
            return f"EN<{text}>"
        if direction == "en2zh":
            return f"ZH<{text}>"
        raise TranslationError(f"unknown direction {direction}")

    def translate_batch(self, texts: list[str], direction: str) -> list[str]:
        self.batch_calls.append((direction, list(texts)))
        if self.fail:
            raise TranslationError("injected batch translation failure", retryable=False)
        out = []
        for text in texts:
            key = (direction, text)
            if key in self.mapping:
                out.append(self.mapping[key])
            elif direction == "zh2en":
                out.append(f"EN<{text}>")
            elif direction == "en2zh":
                out.append(f"ZH<{text}>")
            else:
                raise TranslationError(f"unknown direction {direction}")
        return out


def sse_event(name: str, obj: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n"


def anthropic_stream_events(
    text_chunks: list[str],
    *,
    extra_blocks: list[tuple[dict, list[dict], dict]] | None = None,
) -> list[tuple[str, dict]]:
    """Build a minimal Anthropic SSE event sequence with one text block."""
    events: list[tuple[str, dict]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "model": "test-model",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 0},
                },
            },
        ),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ]
    for chunk in text_chunks:
        events.append(
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": chunk}})
        )
    events.append(("content_block_stop", {"type": "content_block_stop", "index": 0}))
    for start_obj, deltas, stop_obj in extra_blocks or []:
        events.append(("content_block_start", start_obj))
        for delta in deltas:
            events.append(("content_block_delta", delta))
        events.append(("content_block_stop", stop_obj))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 20},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def encode_sse(events: list[tuple[str, dict]]) -> list[str]:
    return [sse_event(name, obj) for name, obj in events]


class MockServer:
    """Tiny HTTP server driven by a responder callable.

    ``responder(request_dict) -> (status, headers_dict, payload)`` where payload
    is bytes/str (served with Content-Length) or a list (chunked streaming;
    list items may be ``float``/``int`` sleeps or bytes/str chunks).
    """

    def __init__(self, responder):
        self.responder = responder
        self.records: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n > 0 else b""
                rec = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                try:
                    rec["json"] = json.loads(body) if body else None
                except Exception:
                    rec["json"] = None
                outer.records.append(rec)
                try:
                    status, headers, payload = outer.responder(rec)
                except Exception as exc:  # pragma: no cover
                    status, headers, payload = 500, {"Content-Type": "application/json"}, json.dumps({"error": str(exc)}).encode()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                if isinstance(payload, list):
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for item in payload:
                        if isinstance(item, (int, float)) and not isinstance(item, bool):
                            time.sleep(float(item))
                            continue
                        data = item if isinstance(item, bytes) else str(item).encode("utf-8")
                        self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    data = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)
                        self.wfile.flush()

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_DELETE = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def parse_sse(text: str) -> list[tuple[str | None, dict | str]]:
    """Parse an SSE response body into (event_name, parsed_json_or_raw)."""
    events: list[tuple[str | None, dict | str]] = []
    event_name = None
    data_lines: list[str] = []
    for raw_line in text.splitlines():
        if raw_line == "":
            if data_lines or event_name:
                payload = "\n".join(data_lines)
                try:
                    parsed = json.loads(payload)
                except Exception:
                    parsed = payload
                events.append((event_name, parsed))
            event_name = None
            data_lines = []
            continue
        if raw_line.startswith("event:"):
            event_name = raw_line[6:].strip()
        elif raw_line.startswith("data:"):
            value = raw_line[5:]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)
    if data_lines or event_name:
        payload = "\n".join(data_lines)
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = payload
        events.append((event_name, parsed))
    return events
