"""Local real-time translation dashboard (stdlib HTTP server + single-page UI)."""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import config

INITIAL_TAIL_BYTES = 256 * 1024


def read_events(events_path: str | Path, offset: str | int | None = None) -> dict[str, Any]:
    """Read newline-delimited JSON events from byte offset.

    ``offset is None`` returns the tail of the log (up to INITIAL_TAIL_BYTES
    aligned to a complete line). A smaller file than ``offset`` signals
    rotation/truncation via ``reset: true``.
    """
    p = Path(events_path)
    if not p.exists():
        return {"offset": 0, "events": [], "reset": False}
    try:
        size = p.stat().st_size
    except Exception:
        return {"offset": 0, "events": [], "reset": False}
    reset = False
    base = 0
    use_tail = offset is None
    if use_tail:
        base = max(0, size - INITIAL_TAIL_BYTES)
    else:
        try:
            base = int(offset)  # type: ignore[arg-type]
        except Exception:
            base = 0
        if base < 0 or base > size:
            base = 0
            reset = True
    try:
        with open(p, "rb") as fh:
            fh.seek(base)
            raw = fh.read()
    except Exception:
        return {"offset": base, "events": [], "reset": reset}
    if use_tail and base > 0:
        nl = raw.find(b"\n")
        if nl >= 0:
            base += nl + 1
            raw = raw[nl + 1:]
        else:
            # One huge unterminated line; fall back to scanning from the start.
            try:
                with open(p, "rb") as fh:
                    raw = fh.read()
                base = 0
            except Exception:
                raw = b""
    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        chunk = b""
        new_offset = base
    else:
        chunk = raw[: last_nl + 1]
        new_offset = base + len(chunk)
    events: list[dict[str, Any]] = []
    for line in chunk.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return {"offset": new_offset, "events": events, "reset": reset}


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>claude-cn-cli · 翻译实时看板</title>
<style>
  :root {
    --bg: #08101d;
    --panel: rgba(17, 27, 46, 0.92);
    --panel-2: rgba(11, 19, 34, 0.88);
    --line: rgba(148, 163, 184, 0.18);
    --text: #e5edf8;
    --muted: #8ea1bb;
    --cyan: #38bdf8;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #fb7185;
    --violet: #a78bfa;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; }
  body {
    min-height: 100vh;
    background:
      radial-gradient(1100px 540px at 12% -8%, rgba(56,189,248,.18), transparent 60%),
      radial-gradient(900px 500px at 92% 0%, rgba(167,139,250,.14), transparent 55%),
      var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 14px;
    line-height: 1.6;
  }
  .top {
    position: sticky; top: 0; z-index: 10;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 18px 28px 14px;
    backdrop-filter: blur(14px);
    background: linear-gradient(180deg, rgba(8,16,29,.94), rgba(8,16,29,.72));
    border-bottom: 1px solid var(--line);
  }
  .brand { display: flex; align-items: center; gap: 14px; min-width: 0; }
  .logo {
    width: 42px; height: 42px; border-radius: 13px; display: grid; place-items: center;
    font-size: 22px; background: linear-gradient(135deg, rgba(56,189,248,.28), rgba(167,139,250,.24));
    border: 1px solid rgba(125,211,252,.35); box-shadow: 0 8px 24px rgba(56,189,248,.14);
  }
  h1 { margin: 0; font-size: 17px; letter-spacing: .2px; font-weight: 650; }
  .sub { margin: 2px 0 0; color: var(--muted); font-size: 12px; }
  .live {
    flex: none; display: inline-flex; align-items: center; gap: 8px;
    padding: 6px 12px; border-radius: 999px; font-size: 12px;
    border: 1px solid var(--line); color: var(--muted); background: var(--panel-2);
  }
  .live .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--amber); box-shadow: 0 0 0 4px rgba(251,191,36,.12); }
  .live.on { color: #bbf7d0; border-color: rgba(52,211,153,.35); }
  .live.on .dot { background: var(--green); box-shadow: 0 0 0 4px rgba(52,211,153,.16); animation: pulse 1.6s infinite; }
  .live.off { color: #fecdd3; border-color: rgba(251,113,133,.35); }
  .live.off .dot { background: var(--red); }
  @keyframes pulse { 0%,100% { opacity: 1; transform: scale(1); } 50% { opacity: .55; transform: scale(.82); } }
  .stats {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px;
    padding: 16px 28px 6px; max-width: 1240px; margin: 0 auto;
  }
  .stat {
    padding: 12px 16px; border-radius: 14px; background: var(--panel); border: 1px solid var(--line);
    display: flex; flex-direction: column; gap: 2px;
  }
  .stat .label { color: var(--muted); font-size: 12px; }
  .stat strong { font-size: 22px; font-weight: 680; font-variant-numeric: tabular-nums; }
  main { max-width: 1240px; margin: 0 auto; padding: 14px 28px 40px; display: flex; flex-direction: column; gap: 14px; }
  .empty {
    margin-top: 30px; padding: 42px 24px; text-align: center;
    border: 1px dashed rgba(148,163,184,.3); border-radius: 20px; background: rgba(15,23,42,.45);
  }
  .empty-icon { font-size: 34px; margin-bottom: 6px; }
  .empty h2 { margin: 0 0 8px; font-size: 17px; font-weight: 620; }
  .empty p { margin: 6px 0; color: var(--muted); }
  .empty pre {
    display: inline-block; text-align: left; margin: 14px 0 8px; padding: 14px 18px; border-radius: 12px;
    background: rgba(2,6,23,.65); border: 1px solid var(--line); color: #cbd5e1; font-size: 12.5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  code {
    padding: 1px 6px; border-radius: 6px; background: rgba(148,163,184,.14); color: #dbeafe;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px;
  }
  .hint { font-size: 12px; }
  .card {
    border-radius: 18px; padding: 16px 18px; background: var(--panel);
    border: 1px solid var(--line); box-shadow: 0 12px 34px rgba(2,6,23,.28);
    animation: cardIn .25s ease-out;
  }
  @keyframes cardIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
  .card-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px; }
  .turn { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: #cbd5e1; }
  .pill { font-size: 11.5px; padding: 2px 9px; border-radius: 999px; border: 1px solid var(--line); color: var(--muted); }
  .pill.model { color: #c4b5fd; border-color: rgba(167,139,250,.28); background: rgba(167,139,250,.08); }
  .spacer { flex: 1; }
  .time { color: var(--muted); font-size: 12px; font-variant-numeric: tabular-nums; }
  .io { border-radius: 14px; padding: 12px 14px; background: var(--panel-2); border: 1px solid rgba(148,163,184,.12); }
  .io + .io { margin-top: 10px; }
  .block-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px; }
  .badge { font-size: 12px; font-weight: 620; padding: 2px 9px; border-radius: 7px; }
  .badge.in { color: #7dd3fc; background: rgba(56,189,248,.13); border: 1px solid rgba(56,189,248,.28); }
  .badge.out { color: #86efac; background: rgba(52,211,153,.12); border: 1px solid rgba(52,211,153,.26); }
  .status { font-size: 12px; color: var(--green); }
  .status.warn { color: var(--amber); }
  .status.fail { color: var(--red); }
  .status.muted { color: var(--muted); }
  .meta { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .pair { display: grid; grid-template-columns: minmax(0, 1fr) 24px minmax(0, 1fr); gap: 10px; align-items: stretch; }
  .arrow { display: grid; place-items: center; color: var(--cyan); font-size: 18px; font-weight: 600; }
  .pane { min-width: 0; border-radius: 11px; padding: 10px 12px; background: rgba(2,6,23,.42); border: 1px solid rgba(148,163,184,.12); }
  .pane.target { border-color: rgba(56,189,248,.2); background: rgba(8,47,73,.28); }
  .pane-label { color: var(--muted); font-size: 11px; margin-bottom: 5px; letter-spacing: .2px; }
  .text { white-space: pre-wrap; word-break: break-word; overflow-wrap: anywhere; }
  .text.orig { color: #e2e8f0; }
  .text.trans { color: #dbeafe; }
  .muted-text { color: var(--muted) !important; }
  .output-block .text.out-trans { color: #dcfce7; }
  .output-block.streaming { border-color: rgba(56,189,153,.35); box-shadow: 0 0 0 1px rgba(52,211,153,.08) inset; }
  .output-block.streaming .status { animation: pulse 1.2s infinite; }
  details { margin-top: 8px; }
  details summary { cursor: pointer; color: var(--muted); font-size: 12px; user-select: none; }
  details .sub-text { margin-top: 6px; color: var(--muted); font-size: 12.5px; white-space: pre-wrap; word-break: break-word; }
  footer { text-align: center; color: var(--muted); font-size: 12px; padding: 0 20px 28px; }
  @media (max-width: 760px) {
    .top { padding: 14px 16px; align-items: flex-start; flex-direction: column; }
    .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); padding: 12px 16px 4px; }
    main { padding: 12px 16px 30px; }
    .pair { grid-template-columns: 1fr; }
    .arrow { display: none; }
  }
</style>
</head>
<body>
<header class="top">
  <div class="brand">
    <div class="logo">🌐</div>
    <div>
      <h1>claude-cn-cli 翻译实时看板</h1>
      <p class="sub">实时查看用户中文输入是否真的译成英文，以及 Claude 英文输出如何译回中文</p>
    </div>
  </div>
  <div class="live" id="live"><span class="dot"></span><span id="live-text">连接中…</span></div>
</header>
<section class="stats">
  <div class="stat"><span class="label">用户输入事件</span><strong id="stat-inputs">0</strong></div>
  <div class="stat"><span class="label">中→英 成功</span><strong id="stat-input-ok">0</strong></div>
  <div class="stat"><span class="label">英→中 翻译段</span><strong id="stat-output-segments">0</strong></div>
  <div class="stat"><span class="label">失败 / 回退</span><strong id="stat-failures">0</strong></div>
</section>
<main id="feed">
  <div class="empty" id="empty">
    <div class="empty-icon">👀</div>
    <h2>等待翻译事件…</h2>
    <p>在另一个终端运行 <code>claude-cn-cli</code> 并输入中文，这里会实时显示：</p>
    <pre>用户中文原文  →  实际发给 Claude 的英文译文
Claude 英文输出  →  实时译回的中文</pre>
    <p class="hint">事件来自 <code>~/.cache/claude-cn-cli/events.jsonl</code>（仅本机可读，权限 600）</p>
  </div>
</main>
<footer>claude-cn-cli · 本地回环看板 · 每 400ms 轮询新事件 · 不展示密钥</footer>
<script>
(() => {
  const feed = document.getElementById('feed');
  const empty = document.getElementById('empty');
  const liveBox = document.getElementById('live');
  const liveText = document.getElementById('live-text');
  const statsEls = {
    inputs: document.getElementById('stat-inputs'),
    inputOk: document.getElementById('stat-input-ok'),
    segments: document.getElementById('stat-output-segments'),
    failures: document.getElementById('stat-failures'),
  };
  const MAX_CARDS = 80;
  const state = {
    offset: null,
    inputs: 0,
    inputOk: 0,
    segments: 0,
    failures: 0,
    latestCardBySession: new Map(),
    activeOutputBySession: new Map(),
    cards: [],
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function fmtTime(ts) {
    try { return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false }); }
    catch (e) { return ''; }
  }
  function updateStats() {
    statsEls.inputs.textContent = state.inputs;
    statsEls.inputOk.textContent = state.inputOk;
    statsEls.segments.textContent = state.segments;
    statsEls.failures.textContent = state.failures;
  }
  function setLive(mode) {
    liveBox.classList.remove('on', 'off');
    if (mode === 'on') { liveBox.classList.add('on'); liveText.textContent = 'LIVE · 实时监听中'; }
    else if (mode === 'off') { liveBox.classList.add('off'); liveText.textContent = '重连中…'; }
  }
  function nearBottom() {
    return window.innerHeight + window.scrollY >= document.body.scrollHeight - 180;
  }
  function scrollIfNeeded(should) {
    if (should) window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
  }
  function makeCard(ev) {
    const card = el('article', 'card');
    const head = el('div', 'card-head');
    const turn = ev.turn_id ? '#' + String(ev.turn_id).split('-').slice(-1)[0] : '#' + String(ev.session_id || '?').slice(0, 4);
    head.appendChild(el('span', 'turn', 'turn ' + turn));
    if (ev.provider || ev.model) {
      head.appendChild(el('span', 'pill model', (ev.provider || '?') + ' · ' + (ev.model || '?')));
    }
    head.appendChild(el('span', 'spacer'));
    head.appendChild(el('span', 'time', fmtTime(ev.ts)));
    card.appendChild(head);
    const outputs = el('div', 'outputs');
    card.appendChild(outputs);
    card._outputs = outputs;
    feed.appendChild(card);
    state.cards.push(card);
    while (state.cards.length > MAX_CARDS) {
      const old = state.cards.shift();
      if (old && old.parentNode) old.parentNode.removeChild(old);
    }
    return card;
  }
  function renderInput(card, ev) {
    const box = el('div', 'io input-block');
    const title = el('div', 'block-title');
    title.appendChild(el('span', 'badge in', '中 → 英'));
    const status = ev.status === 'ok' ? '已译成英文 ✓' : (ev.status === 'skipped' ? '未检测到可译中文，原文直发' : '翻译失败，已回退原文');
    title.appendChild(el('span', 'status ' + (ev.status === 'ok' ? '' : (ev.status === 'skipped' ? 'muted' : 'fail')), status));
    let meta = '';
    if (ev.status === 'ok') {
      meta = Math.round(ev.latency_ms || 0) + 'ms' + (ev.cached ? ' · 缓存命中' : '');
    }
    if (meta) title.appendChild(el('span', 'meta', meta));
    box.appendChild(title);

    const pair = el('div', 'pair');
    const origPane = el('div', 'pane');
    origPane.appendChild(el('div', 'pane-label', '用户输入（中文原文）'));
    origPane.appendChild(el('div', 'text orig', ev.original || ''));
    pair.appendChild(origPane);
    if (ev.status === 'ok') {
      pair.appendChild(el('div', 'arrow', '→'));
      const transPane = el('div', 'pane target');
      transPane.appendChild(el('div', 'pane-label', '实际发给 Claude（英文译文）'));
      transPane.appendChild(el('div', 'text trans', ev.translated || ''));
      pair.appendChild(transPane);
    }
    box.appendChild(pair);
    if (ev.status !== 'ok') {
      const note = el('div', 'meta');
      note.style.marginTop = '8px';
      note.textContent = ev.status === 'skipped'
        ? '未检测到可译中文，Claude 收到的是用户原文。'
        : '翻译失败 / 超时，claude-cn-cli 已 fail-open 回退为用户原文。';
      box.appendChild(note);
    }
    card.insertBefore(box, card._outputs);
  }
  function createOutputBlock(card) {
    const box = el('div', 'io output-block streaming');
    const title = el('div', 'block-title');
    title.appendChild(el('span', 'badge out', '英 → 中'));
    const status = el('span', 'status', '⟳ 流式翻译中…');
    title.appendChild(status);
    const meta = el('span', 'meta', '0 段');
    title.appendChild(meta);
    box.appendChild(title);
    const pane = el('div', 'pane');
    pane.appendChild(el('div', 'pane-label', 'Claude 输出译文（中文）'));
    const trans = el('div', 'text out-trans', '');
    pane.appendChild(trans);
    box.appendChild(pane);
    const details = el('details');
    details.appendChild(el('summary', null, '查看英文原文片段'));
    const orig = el('div', 'sub-text', '');
    details.appendChild(orig);
    box.appendChild(details);
    card._outputs.appendChild(box);
    return { box, status, meta, trans, orig, details, transText: '', origText: '', segments: 0 };
  }
  function handleEvent(ev) {
    if (!ev || !ev.kind) return;
    const shouldScroll = nearBottom();
    if (ev.kind === 'input') {
      state.inputs += 1;
      if (ev.status === 'ok') state.inputOk += 1;
      if (ev.status === 'fail') state.failures += 1;
      state.activeOutputBySession.delete(ev.session_id);
      const card = makeCard(ev);
      renderInput(card, ev);
      state.latestCardBySession.set(ev.session_id, card);
      empty.style.display = 'none';
      updateStats();
      scrollIfNeeded(shouldScroll);
      return;
    }
    if (ev.kind === 'output_chunk') {
      if (ev.changed) state.segments += 1;
      let card = state.latestCardBySession.get(ev.session_id);
      if (!card) {
        card = makeCard(ev);
        state.latestCardBySession.set(ev.session_id, card);
        empty.style.display = 'none';
      }
      let active = state.activeOutputBySession.get(ev.session_id);
      if (!active) {
        active = createOutputBlock(card);
        state.activeOutputBySession.set(ev.session_id, active);
      }
      active.origText += (ev.original || '');
      active.transText += (ev.translated || '');
      active.trans.textContent = active.transText;
      active.orig.textContent = active.origText;
      active.segments = ev.segment || (active.segments + (ev.changed ? 1 : 0));
      active.meta.textContent = '⟳ ' + active.segments + ' 段' + (ev.failure ? ' · 回退原文' : '');
      if (ev.failure) active.status.classList.add('warn');
      updateStats();
      scrollIfNeeded(shouldScroll);
      return;
    }
    if (ev.kind === 'output_done') {
      let card = state.latestCardBySession.get(ev.session_id);
      if (!card) {
        card = makeCard(ev);
        state.latestCardBySession.set(ev.session_id, card);
        empty.style.display = 'none';
      }
      let active = state.activeOutputBySession.get(ev.session_id);
      if (!active) active = createOutputBlock(card);
      state.activeOutputBySession.delete(ev.session_id);
      active.box.classList.remove('streaming');
      active.status.classList.remove('warn', 'fail', 'muted');
      const status = ev.status;
      if (status === 'ok') {
        active.status.textContent = '✓ 翻译完成';
        active.meta.textContent = (ev.segments || 0) + ' 段 · ' + Math.round(ev.latency_ms || 0) + 'ms';
      } else if (status === 'noop') {
        active.status.classList.add('muted');
        active.status.textContent = '· 无需翻译';
        active.meta.textContent = '0 段';
        if (!active.transText) {
          active.trans.textContent = '（模型输出已是中文，或本轮只有代码 / 工具调用，无需翻译）';
          active.trans.classList.add('muted-text');
        }
        active.details.style.display = 'none';
      } else if (status === 'partial') {
        active.status.classList.add('warn');
        active.status.textContent = '⚠ 部分翻译段回退原文';
        active.meta.textContent = (ev.segments || 0) + ' 段 · ' + Math.round(ev.latency_ms || 0) + 'ms';
        state.failures += 1;
      } else {
        active.status.classList.add('fail');
        active.status.textContent = '✗ 翻译失败，已回退原文';
        active.meta.textContent = (ev.failures || 0) + ' 次失败';
        if (!active.transText) active.trans.textContent = '（英文翻译失败或超时，Claude 输出按英文原文透传）';
        state.failures += 1;
      }
      updateStats();
      scrollIfNeeded(shouldScroll);
      return;
    }
  }
  function resetView() {
    for (const card of state.cards) { if (card.parentNode) card.parentNode.removeChild(card); }
    state.cards = [];
    state.latestCardBySession.clear();
    state.activeOutputBySession.clear();
    state.inputs = 0; state.inputOk = 0; state.segments = 0; state.failures = 0;
    updateStats();
    empty.style.display = '';
  }
  async function poll() {
    try {
      const url = state.offset === null ? '/api/events' : '/api/events?offset=' + encodeURIComponent(state.offset);
      const res = await fetch(url, { cache: 'no-store' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();
      if (data.reset) resetView();
      state.offset = data.offset;
      for (const ev of (data.events || [])) handleEvent(ev);
      setLive('on');
    } catch (e) {
      setLive('off');
    }
    setTimeout(poll, 400);
  }
  setLive('on');
  poll();
})();
</script>
</body>
</html>
"""


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        events_path: str | Path,
        logger: logging.Logger | None = None,
    ):
        super().__init__(server_address, DashboardHandler)
        self.events_path = Path(events_path)
        self.logger = logger or logging.getLogger("claude-cn-cli")
        port = self.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        bind_host = str(self.server_address[0])
        if bind_host not in ("0.0.0.0", "::", ""):
            hosts.add(f"[{bind_host}]:{port}" if ":" in bind_host else f"{bind_host}:{port}")
        self.allowed_hosts = hosts

    def handle_error(self, request, client_address) -> None:
        """Keep aborted connections silent while still logging real handler bugs."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            self.logger.debug(
                "dashboard client connection closed from %s: %s: %s",
                client_address,
                type(exc).__name__,
                exc,
            )
            return
        self.logger.warning(
            "dashboard handler error from %s: %s: %s",
            client_address,
            type(exc).__name__,
            exc,
        )
        try:
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug("dashboard handler traceback", exc_info=exc)
        except Exception:
            pass


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
            self.wfile.flush()

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        allowed = getattr(self.server, "allowed_hosts", set())
        return bool(host) and host in allowed

    def do_GET(self) -> None:
        if not self._host_allowed():
            # Reject DNS-rebinding / non-loopback Host headers: the dashboard
            # serves conversation text and is strictly a localhost tool.
            self._send(403, "text/plain; charset=utf-8", b"forbidden host")
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", DASHBOARD_HTML.encode("utf-8"))
            return
        if parsed.path == "/api/events":
            qs = urllib.parse.parse_qs(parsed.query)
            raw_offset = qs.get("offset", [None])[0]
            data = read_events(self.server.events_path, raw_offset)  # type: ignore[attr-defined]
            self._send(
                200,
                "application/json; charset=utf-8",
                json.dumps(data, ensure_ascii=False).encode("utf-8"),
            )
            return
        if parsed.path == "/api/health":
            self._send(200, "application/json; charset=utf-8", b'{"ok":true}')
            return
        self._send(404, "text/plain; charset=utf-8", b"not found")

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_OPTIONS(self) -> None:
        self._send(403, "text/plain; charset=utf-8", b"forbidden")


def start_dashboard_server(
    events_path: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    logger: logging.Logger | None = None,
) -> tuple[DashboardServer, threading.Thread, str]:
    target = Path(events_path) if events_path is not None else config.events_path()
    try:
        server = DashboardServer((host, port), target, logger=logger)
    except OSError:
        server = DashboardServer((host, 0), target, logger=logger)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    actual_port = server.server_address[1]
    return server, thread, f"http://{host}:{actual_port}"


def run_dashboard(
    host: str = "127.0.0.1",
    port: int = 8787,
    open_browser: bool = True,
    events_path: str | Path | None = None,
    logger: logging.Logger | None = None,
) -> int:
    if logger is None:
        from .logging_utils import setup_logging

        logger = setup_logging(config.log_path())
    server, _thread, url = start_dashboard_server(
        events_path=events_path, host=host, port=port, logger=logger
    )
    print(f"claude-cn-cli 翻译实时看板：{url}", flush=True)
    print(f"事件文件：{server.events_path}", flush=True)
    print("按 Ctrl+C 结束看板（不会影响正在运行的 claude-cn-cli 会话）", flush=True)
    if open_browser:
        try:
            threading.Timer(0.35, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0
