"""Claude Code statusLine integration + live translation badge formatter."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config


STALE_STATE_SECONDS = 30 * 60


def _state_files(env: dict[str, str] | None = None) -> list[Path]:
    env = os.environ if env is None else env
    state_dir = config.state_dir(env)
    if not state_dir.is_dir():
        return []
    try:
        cutoff = time.time() - STALE_STATE_SECONDS
        files = [p for p in state_dir.glob("session-*.json") if p.is_file() and p.stat().st_mtime >= cutoff]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return files
    except Exception:
        return []


def current_state_path(env: dict[str, str] | None = None) -> Path | None:
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_CN_STATE_FILE")
    if explicit:
        # A per-session file is authoritative: never fall back to another
        # concurrent session's state if our own file is missing/cleaned up.
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    files = _state_files(env)
    if files:
        return files[0]
    return None


def read_state(env: dict[str, str] | None = None) -> dict | None:
    path = current_state_path(env)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _short(text: str, limit: int = 38) -> str:
    s = " ".join((text or "").split())
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def format_badge(state: dict | None) -> str:
    if not isinstance(state, dict):
        return "🌐 claude-cn · 等待翻译"
    inp = state.get("last_input")
    inp = inp if isinstance(inp, dict) else {}
    out = state.get("last_output")
    out = out if isinstance(out, dict) else {}
    parts: list[str] = []
    in_status = inp.get("status")
    if in_status == "ok":
        text = f"🌐 中→英 ✓ {inp.get('original_chars', 0)}字"
        preview = _short(inp.get("translated_preview") or "")
        if preview:
            text += f' → "{preview}"'
        if inp.get("cached"):
            text += " (缓存)"
        parts.append(text)
    elif in_status == "skipped":
        parts.append("🌐 中→英 · 未检测到可译中文，原文直发")
    elif in_status == "fail":
        parts.append("🌐 中→英 ✗ 失败，已回退原文")
    else:
        parts.append("🌐 claude-cn · 等待翻译")

    out_status = out.get("status")
    if out_status == "streaming":
        parts.append(f"英→中 ⟳ {out.get('segments', 0)} 段")
    elif out_status == "ok":
        ms = int(round(float(out.get("latency_ms", 0) or 0)))
        parts.append(f"英→中 ✓ {out.get('segments', 0)} 段 {ms}ms")
    elif out_status == "partial":
        parts.append(f"英→中 ⚠ {out.get('segments', 0)} 段（部分回退）")
    elif out_status == "noop":
        parts.append("英→中 · 无需翻译")
    elif out_status == "fail":
        parts.append("英→中 ✗ 失败，已回退原文")
    return " │ ".join(parts)


def _is_recursive_wrap(command: str) -> bool:
    return "statusline" in command and "--wrap-b64" in command


def run_statusline(wrap_b64: str | None = None) -> int:
    try:
        stdin_data = "" if sys.stdin.isatty() else sys.stdin.read()
    except Exception:
        stdin_data = ""

    badge = "🌐 claude-cn · 等待翻译"
    try:
        badge = format_badge(read_state())
    except Exception:
        pass

    original_out = ""
    if wrap_b64:
        try:
            original_cmd = base64.b64decode(wrap_b64.encode("ascii")).decode("utf-8")
            if original_cmd.strip() and not _is_recursive_wrap(original_cmd):
                proc = subprocess.run(
                    ["/bin/sh", "-c", original_cmd],
                    input=stdin_data,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                original_out = (proc.stdout or "").rstrip("\n")
        except Exception:
            original_out = ""

    if original_out:
        sys.stdout.write(badge + "\n" + original_out + "\n")
    else:
        sys.stdout.write(badge + "\n")
    try:
        sys.stdout.flush()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(run_statusline())
