"""Live translation observability: per-session state file + append-only event log.

Design goals
------------
* fail-open: observability must never break or slow the translation path;
* no secrets: only prompts/translations and metadata (no auth headers/keys);
* private files: state/events files are chmod 0600, parent dir 0700;
* real-time: state file is atomically replaced after every input/output chunk
  so the Claude Code status line can poll it; events log is tailed by the
  local dashboard.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

MAX_STATE_PREVIEW = 88
MAX_EVENT_TEXT = 4000
MAX_EVENTS_BYTES = 5 * 1024 * 1024


def _preview(text: str, limit: int = MAX_STATE_PREVIEW) -> str:
    s = " ".join((text or "").split())
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def _clip(text: str, limit: int = MAX_EVENT_TEXT) -> str:
    t = text or ""
    if len(t) <= limit:
        return t
    return t[:limit] + f"… [truncated {len(t) - limit} chars]"


def _ensure_private_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path, 0o700)
        except Exception:
            pass
    except Exception:
        pass


class EventTracker:
    def __init__(
        self,
        state_path: str | Path | None = None,
        events_path: str | Path | None = None,
        provider: str = "",
        model: str = "",
        session_id: str | None = None,
        events_max_bytes: int = MAX_EVENTS_BYTES,
    ):
        self.state_path = Path(state_path) if state_path else None
        self.events_path = Path(events_path) if events_path else None
        self.provider = provider
        self.model = model
        self.session_id = session_id or uuid.uuid4().hex[:8]
        self.events_max_bytes = int(events_max_bytes)
        self._lock = threading.Lock()
        self._turn_seq = 0
        self._current_turn: str | None = None
        now = time.time()
        self._state: dict = {
            "session_id": self.session_id,
            "provider": provider,
            "model": model,
            "started_at": now,
            "updated_at": now,
            "last_input": None,
            "last_output": None,
            "counters": {
                "inputs": 0,
                "input_skipped": 0,
                "input_failures": 0,
                "output_chunks": 0,
                "output_done": 0,
                "output_failures": 0,
            },
        }
        if self.state_path is not None:
            _ensure_private_dir(self.state_path.parent)
        if self.events_path is not None:
            _ensure_private_dir(self.events_path.parent)
            self._rotate_events_if_needed()
        with self._lock:
            self._write_state_locked()

    # -- persistence ----------------------------------------------------
    def _rotate_events_if_needed(self) -> None:
        if self.events_path is None:
            return
        try:
            if self.events_path.exists() and self.events_path.stat().st_size > self.events_max_bytes:
                backup = self.events_path.with_name(self.events_path.name + ".1")
                os.replace(self.events_path, backup)
                try:
                    os.chmod(backup, 0o600)
                except Exception:
                    pass
        except Exception:
            pass

    def _write_state_locked(self) -> None:
        if self.state_path is None:
            return
        try:
            self._state["updated_at"] = time.time()
            data = json.dumps(self._state, ensure_ascii=False, separators=(",", ":"))
            tmp = self.state_path.with_name(
                f".{self.state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            tmp.write_text(data, encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, self.state_path)
            try:
                os.chmod(self.state_path, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    def _append_event_locked(self, kind: str, **fields) -> None:
        if self.events_path is None:
            return
        try:
            if self.events_path.exists() and self.events_path.stat().st_size > self.events_max_bytes:
                self._rotate_events_if_needed()
            rec = {
                "ts": time.time(),
                "session_id": self.session_id,
                "provider": self.provider,
                "model": self.model,
                "kind": kind,
            }
            rec.update(fields)
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
            fd = os.open(
                self.events_path,
                os.O_WRONLY | os.O_APPEND | os.O_CREAT,
                0o600,
            )
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
            try:
                os.chmod(self.events_path, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    def _new_turn_locked(self) -> str:
        self._turn_seq += 1
        self._current_turn = f"{self.session_id}-{self._turn_seq}"
        return self._current_turn

    # -- input ----------------------------------------------------------
    def record_input(
        self,
        original: str,
        translated: str,
        latency_ms: float = 0.0,
        cached: bool = False,
        status: str = "ok",
    ) -> None:
        with self._lock:
            turn = self._new_turn_locked()
            now = time.time()
            original = original or ""
            translated = translated or ""
            latency_ms = round(float(latency_ms or 0.0), 1)
            self._state["last_input"] = {
                "status": status,
                "original_preview": _preview(original),
                "translated_preview": _preview(translated),
                "original_chars": len(original),
                "translated_chars": len(translated),
                "latency_ms": latency_ms,
                "cached": bool(cached),
                "ts": now,
                "turn_id": turn,
            }
            self._state["last_output"] = None
            counters = self._state["counters"]
            if status == "ok":
                counters["inputs"] += 1
            elif status == "skipped":
                counters["input_skipped"] += 1
            elif status == "fail":
                counters["input_failures"] += 1
            self._write_state_locked()
            self._append_event_locked(
                "input",
                turn_id=turn,
                status=status,
                original=_clip(original),
                translated=_clip(translated),
                original_chars=len(original),
                translated_chars=len(translated),
                latency_ms=latency_ms,
                cached=bool(cached),
            )

    def record_input_skipped(self, original: str) -> None:
        self.record_input(original, "", status="skipped")

    def record_input_failure(self, original: str, latency_ms: float = 0.0) -> None:
        self.record_input(original, "", latency_ms=latency_ms, status="fail")

    # -- output ---------------------------------------------------------
    def _begin_output_locked(self) -> None:
        now = time.time()
        if self._current_turn is None:
            self._current_turn = f"{self.session_id}-out"
        self._state["last_output"] = {
            "status": "streaming",
            "turn_id": self._current_turn,
            "segments": 0,
            "original_chars": 0,
            "translated_chars": 0,
            "original_preview": "",
            "translated_preview": "",
            "failures": 0,
            "started_at": now,
            "updated_at": now,
            "latency_ms": 0.0,
        }

    def begin_output(self) -> None:
        with self._lock:
            self._begin_output_locked()
            self._write_state_locked()

    def output_chunk(self, original: str, translated: str, changed: bool = True, failure: bool = False) -> None:
        with self._lock:
            lo = self._state.get("last_output")
            if not isinstance(lo, dict) or lo.get("status") != "streaming":
                self._begin_output_locked()
                lo = self._state["last_output"]
            original = original or ""
            translated = translated or ""
            if changed:
                lo["segments"] = int(lo.get("segments", 0)) + 1
            if failure:
                lo["failures"] = int(lo.get("failures", 0)) + 1
            lo["original_chars"] = int(lo.get("original_chars", 0)) + len(original)
            lo["translated_chars"] = int(lo.get("translated_chars", 0)) + len(translated)
            if not lo.get("original_preview"):
                lo["original_preview"] = _preview(original)
            if not lo.get("translated_preview"):
                lo["translated_preview"] = _preview(translated)
            lo["updated_at"] = time.time()
            counters = self._state["counters"]
            counters["output_chunks"] += 1
            if failure:
                counters["output_failures"] += 1
            self._write_state_locked()
            self._append_event_locked(
                "output_chunk",
                turn_id=lo.get("turn_id"),
                original=_clip(original),
                translated=_clip(translated),
                changed=bool(changed),
                failure=bool(failure),
                segment=int(lo.get("segments", 0)),
            )

    def finish_output(self) -> None:
        with self._lock:
            lo = self._state.get("last_output")
            if not isinstance(lo, dict) or lo.get("status") != "streaming":
                return
            now = time.time()
            started = lo.get("started_at") or now
            lo["latency_ms"] = round((now - started) * 1000.0, 1)
            segments = int(lo.get("segments", 0))
            failures = int(lo.get("failures", 0))
            if failures > 0 and segments == 0:
                status = "fail"
            elif failures > 0:
                status = "partial"
            elif segments > 0:
                status = "ok"
            else:
                status = "noop"
            lo["status"] = status
            lo["updated_at"] = now
            self._state["counters"]["output_done"] += 1
            self._write_state_locked()
            self._append_event_locked(
                "output_done",
                turn_id=lo.get("turn_id"),
                status=status,
                segments=segments,
                original_chars=int(lo.get("original_chars", 0)),
                translated_chars=int(lo.get("translated_chars", 0)),
                latency_ms=lo["latency_ms"],
                failures=failures,
            )

    def cleanup(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.unlink(missing_ok=True)
        except Exception:
            pass
