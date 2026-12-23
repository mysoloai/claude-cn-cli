"""Local HTTP proxy translating Claude Code Messages API traffic.

Architecture
------------
``claude-cn-cli`` launches the *original* ``claude`` binary with
``ANTHROPIC_BASE_URL`` overridden to this proxy (injected via ``--settings``,
because Claude Code settings env outrank process env).  The proxy forwards all
traffic to the original upstream, translating only main conversation
``POST /v1/messages`` requests/responses:

* request: Chinese user prose -> English; translated assistant history ->
  original English (via reverse cache); wrappers/tool blocks/system untouched.
* response (SSE): English assistant text deltas -> Chinese in paragraphs;
  fenced code, tool_use, thinking and non-text events untouched.
* non-streaming requests (auto-mode classifier, count_tokens, etc.) bypass
  translation untouched to avoid corrupting CLI internals.
"""
from __future__ import annotations

import http.client
import json
import logging
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .streaming import StreamSession

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
REQUEST_SKIP = HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
RESPONSE_SKIP = HOP_BY_HOP | {"content-length"}

SYSTEM_MARKERS = ("You are Claude Code", "Claude Agent SDK", "You are a Claude agent")
# Auxiliary streaming requests (e.g. title generation) have no tools and carry
# these instruction markers; they must stay untranslated and not pollute events.
AUXILIARY_MARKERS = (
    "write the title in the predominant language",
    "<tools-used-before-summary>",
    "generate a concise title",
    "create a detailed summary",
    "summarize the conversation",
)


def _flatten_system(system: Any) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _flatten_last_user_text(body: dict[str, Any]) -> str:
    """Flatten text blocks of the LAST user message only.

    Auxiliary requests (title generation) are single-turn; scanning all history
    would misclassify a tools-disabled main request whose earlier turns happen
    to contain an auxiliary phrase like "summarize the conversation".
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return ""
    content = None
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "\n".join(parts)


def is_main_request(body: dict[str, Any]) -> bool:
    """Gate translation to interactive/print main conversation requests.

    Claude Code auxiliary calls (auto-mode classifier, title generation,
    token counting, summaries) must not be translated.  Main conversation
    requests are streaming and carry the tool list.  Only when tools are
    disabled (empty/absent) do we fall back to strong main-system markers,
    while explicitly rejecting known auxiliary request markers.
    """
    if body.get("stream") is not True:
        return False
    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        return True
    user_text = _flatten_last_user_text(body).lower()
    if any(marker in user_text for marker in AUXILIARY_MARKERS):
        return False
    system = _flatten_system(body.get("system"))
    return any(marker in system for marker in SYSTEM_MARKERS)


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls,
        *,
        upstream_base_url: str,
        request_transformer=None,
        cached_translator=None,
        cache=None,
        logger: logging.Logger | None = None,
        translate_output: bool = True,
        upstream_timeout: float = 600.0,
        tracker=None,
    ):
        super().__init__(server_address, handler_cls)
        self.upstream_base_url = upstream_base_url
        self.request_transformer = request_transformer
        self.cached_translator = cached_translator
        self.cache = cache
        self.logger = logger or logging.getLogger("claude-cn-cli")
        self.translate_output = translate_output
        self.upstream_timeout = upstream_timeout
        self.tracker = tracker

    def handle_error(self, request, client_address) -> None:
        """Never let socketserver print tracebacks to stderr (it corrupts the Claude TUI)."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            self.logger.debug(
                "client connection closed from %s: %s: %s",
                client_address,
                type(exc).__name__,
                exc,
            )
            return
        self.logger.warning(
            "proxy handler error from %s: %s: %s",
            client_address,
            type(exc).__name__,
            exc,
        )
        try:
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug("proxy handler traceback", exc_info=exc)
        except Exception:
            pass


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the TUI clean
        return

    # -- HTTP method entrypoints ---------------------------------------
    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def do_PATCH(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()

    def do_HEAD(self) -> None:
        self._handle()

    def do_OPTIONS(self) -> None:
        self._handle()

    # -- helpers --------------------------------------------------------
    @property
    def srv(self) -> ProxyServer:
        return self.server  # type: ignore[return-value]

    def _send_json(self, status: int, obj: dict[str, Any]) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)
            self.wfile.flush()

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(
            status,
            {"type": "error", "error": {"type": "api_error", "message": message}},
        )

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size_part = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_part, 16)
                except ValueError:
                    break
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"", b"\r\n", b"\n"):
                            break
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return b""
        try:
            n = int(raw_len)
        except ValueError:
            return b""
        return self.rfile.read(n) if n > 0 else b""

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path_only = parsed.path.rstrip("/") or "/"
        if self.command == "GET" and path_only == "/__claude_cn_health":
            self._send_json(200, {"ok": True, "service": "claude-cn-cli"})
            return

        body = self._read_request_body()
        if self.command == "POST" and path_only == "/v1/messages" and body:
            try:
                body_json = json.loads(body)
            except Exception:
                body_json = None
            if isinstance(body_json, dict) and is_main_request(body_json):
                changed = False
                if self.srv.request_transformer is not None:
                    body_json, changed = self.srv.request_transformer.transform(body_json)
                    if changed:
                        body = json.dumps(body_json, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if self.srv.translate_output and body_json.get("stream") is True:
                    self._forward_translated_stream(body)
                    return
        self._forward_passthrough(body)

    # -- upstream connection -------------------------------------------
    def _open_upstream(self, method: str, body: bytes | None):
        parsed = urllib.parse.urlsplit(self.srv.upstream_base_url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"unsupported upstream scheme: {scheme!r}")
        host = parsed.hostname
        if not host:
            raise ValueError("upstream base_url missing host")
        port = parsed.port
        base_path = parsed.path or ""
        target = base_path.rstrip("/") + self.path
        if not target.startswith("/"):
            target = "/" + target
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=self.srv.upstream_timeout
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.srv.upstream_timeout)
        headers: dict[str, str] = {}
        for k, v in self.headers.items():
            if k.lower() in REQUEST_SKIP:
                continue
            headers[k] = v
        headers["Accept-Encoding"] = "identity"
        if body is not None:
            headers["Content-Length"] = str(len(body))
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        return conn, resp

    def _send_upstream_headers(self, resp: http.client.HTTPResponse) -> None:
        self.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() in RESPONSE_SKIP:
                continue
            self.send_header(k, v)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _write_chunk(self, data: bytes) -> None:
        if not data:
            return
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _end_chunked(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _relay_open(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse) -> None:
        try:
            self._send_upstream_headers(resp)
            try:
                while True:
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    self._write_chunk(chunk)
                self._end_chunked()
            except (BrokenPipeError, ConnectionResetError):
                self.srv.logger.debug("client disconnected during passthrough relay")
        finally:
            conn.close()

    def _forward_passthrough(self, body: bytes) -> None:
        send_body = body
        if self.command in ("GET", "HEAD") and not body:
            send_body = None
        try:
            conn, resp = self._open_upstream(self.command, send_body)
        except Exception as exc:
            self.srv.logger.warning("upstream connection failed: %s: %s", type(exc).__name__, str(exc)[:300])
            self._send_error_json(502, f"claude-cn-cli upstream error: {exc}")
            return
        self._relay_open(conn, resp)

    # -- translated streaming path -------------------------------------
    def _forward_translated_stream(self, body: bytes) -> None:
        try:
            conn, resp = self._open_upstream(self.command, body)
        except Exception as exc:
            self.srv.logger.warning("upstream connection failed: %s: %s", type(exc).__name__, str(exc)[:300])
            self._send_error_json(502, f"claude-cn-cli upstream error: {exc}")
            return
        content_type = (resp.getheader("Content-Type") or "").lower()
        if resp.status != 200 or "text/event-stream" not in content_type:
            self._relay_open(conn, resp)
            return
        session = StreamSession(
            self.srv.cached_translator, self.srv.cache, self.srv.logger, tracker=self.srv.tracker
        )
        try:
            self._send_upstream_headers(resp)
            try:
                self._pump_sse(resp, session)
                self._end_chunked()
            except (BrokenPipeError, ConnectionResetError):
                self.srv.logger.debug("client disconnected during translated stream")
                try:
                    session.finalize()
                except Exception:
                    pass
            except Exception as exc:
                self.srv.logger.warning("stream processing failed: %s: %s", type(exc).__name__, str(exc)[:300])
                try:
                    session.finalize()
                except Exception:
                    pass
                try:
                    err = {
                        "type": "error",
                        "error": {"type": "api_error", "message": f"claude-cn-cli stream error: {exc}"},
                    }
                    payload = (
                        "event: error\ndata: "
                        + json.dumps(err, ensure_ascii=False, separators=(",", ":"))
                        + "\n\n"
                    ).encode("utf-8")
                    self._write_chunk(payload)
                    self._end_chunked()
                except Exception:
                    pass
        finally:
            conn.close()

    def _pump_sse(self, resp: http.client.HTTPResponse, session: StreamSession) -> None:
        event_name: str | None = None
        data_lines: list[bytes] = []
        while True:
            line = resp.readline()
            if not line:
                if data_lines or event_name:
                    self._dispatch_sse(session, event_name, b"\n".join(data_lines))
                break
            stripped = line.rstrip(b"\r\n")
            if stripped == b"":
                if data_lines or event_name:
                    self._dispatch_sse(session, event_name, b"\n".join(data_lines))
                event_name = None
                data_lines = []
                continue
            if stripped.startswith(b":"):
                continue
            if stripped.startswith(b"event:"):
                event_name = stripped[6:].strip().decode("utf-8", "replace") or event_name
            elif stripped.startswith(b"data:"):
                value = stripped[5:]
                if value.startswith(b" "):
                    value = value[1:]
                data_lines.append(value)
        self._write_events(session.finalize())

    def _dispatch_sse(self, session: StreamSession, event_name: str | None, data: bytes) -> None:
        events = session.handle_event(event_name, data)
        self._write_events(events)

    def _write_events(self, events: list[tuple[str, bytes]]) -> None:
        for name, data in events:
            buf = f"event: {name}\n".encode("utf-8")
            for line in data.split(b"\n"):
                buf += b"data: " + line + b"\n"
            buf += b"\n"
            self._write_chunk(buf)


def start_proxy(
    upstream_base_url: str,
    *,
    request_transformer=None,
    cached_translator=None,
    cache=None,
    logger: logging.Logger | None = None,
    translate_output: bool = True,
    host: str = "127.0.0.1",
    port: int = 0,
    upstream_timeout: float = 600.0,
    tracker=None,
) -> tuple[ProxyServer, threading.Thread, str]:
    server = ProxyServer(
        (host, port),
        ProxyHandler,
        upstream_base_url=upstream_base_url,
        request_transformer=request_transformer,
        cached_translator=cached_translator,
        cache=cache,
        logger=logger,
        translate_output=translate_output,
        upstream_timeout=upstream_timeout,
        tracker=tracker,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    actual_port = server.server_address[1]
    return server, thread, f"http://{host}:{actual_port}"
