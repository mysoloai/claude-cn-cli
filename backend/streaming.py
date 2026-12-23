"""Streaming SSE response translation (English -> Chinese).

Consumes upstream Anthropic Messages SSE events and emits synthetic SSE
events whose assistant text blocks are translated paragraph-by-paragraph;
fenced code blocks, tool_use/thinking payloads and all non-text events pass
through unchanged.

The session is transport-agnostic: ``handle_event`` receives raw event data
and returns a list of ``(event_name, data_bytes)`` pairs to write downstream.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from .text_utils import StreamingMarkdownSplitter, translate_preserving_ws
from .tool_inputs import is_translatable_tool, translate_tool_input


def _encode(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass
class _TextBlockState:
    splitter: StreamingMarkdownSplitter
    original: str = ""
    translated: str = ""


@dataclass
class _ToolBlockState:
    name: str
    parts: list[str] = field(default_factory=list)


class StreamSession:
    def __init__(
        self,
        cached_translator,
        cache,
        logger: logging.Logger | None = None,
        splitter_factory: Callable[[], StreamingMarkdownSplitter] | None = None,
        tracker=None,
    ):
        self.cached = cached_translator
        self.cache = cache
        self.logger = logger or logging.getLogger("claude-cn-cli")
        self._splitter_factory = splitter_factory or (lambda: StreamingMarkdownSplitter())
        self._blocks: dict[int, _TextBlockState] = {}
        self._tool_blocks: dict[int, _ToolBlockState] = {}
        self.tracker = tracker
        self._output_begun = False

    def handle_event(self, event_name: str | None, data: bytes) -> list[tuple[str, bytes]]:
        default_name = event_name or "message"
        if data == b"[DONE]":
            return [(default_name, data)]
        try:
            obj = json.loads(data)
        except Exception:
            return [(default_name, data)]
        if not isinstance(obj, dict):
            return [(default_name, data)]
        etype = obj.get("type") or default_name
        name = event_name or etype
        passthrough = [(name, _encode(obj))]

        if etype == "message_start":
            self._output_begun = False
            self._tool_blocks.clear()
            return passthrough

        if etype == "content_block_start":
            idx = obj.get("index", 0)
            block = obj.get("content_block")
            if isinstance(block, dict) and block.get("type") == "text":
                self._ensure_output_begun()
                state = _TextBlockState(splitter=self._splitter_factory())
                self._blocks[idx] = state
                new_block = dict(block)
                initial = new_block.get("text") or ""
                new_block["text"] = ""
                new_obj = dict(obj)
                new_obj["content_block"] = new_block
                events: list[tuple[str, bytes]] = [(name, _encode(new_obj))]
                if isinstance(initial, str) and initial:
                    self._process_text(idx, initial, events)
                return events
            self._blocks.pop(idx, None)
            if isinstance(block, dict) and block.get("type") == "tool_use" and is_translatable_tool(block.get("name")):
                self._tool_blocks[idx] = _ToolBlockState(name=str(block.get("name")))
            else:
                self._tool_blocks.pop(idx, None)
            return passthrough

        if etype == "content_block_delta":
            idx = obj.get("index", 0)
            delta = obj.get("delta")
            if idx in self._tool_blocks and isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                partial = delta.get("partial_json")
                if isinstance(partial, str):
                    self._tool_blocks[idx].parts.append(partial)
                return []
            if idx in self._blocks and isinstance(delta, dict) and delta.get("type") == "text_delta":
                text = delta.get("text")
                if not isinstance(text, str):
                    return passthrough
                if text == "":
                    return []
                self._ensure_output_begun()
                events = []
                self._process_text(idx, text, events)
                return events
            return passthrough

        if etype == "content_block_stop":
            idx = obj.get("index", 0)
            tool_state = self._tool_blocks.pop(idx, None)
            if tool_state is not None:
                events = []
                self._flush_tool_block(idx, tool_state, events)
                events.append((name, _encode(obj)))
                return events
            state = self._blocks.pop(idx, None)
            if state is None:
                return passthrough
            events = []
            self._emit_actions(idx, state, state.splitter.flush(), events)
            self._remember(state)
            events.append((name, _encode(obj)))
            return events

        if etype == "message_stop":
            events = []
            for idx in sorted(list(self._blocks.keys())):
                state = self._blocks.pop(idx)
                self._emit_actions(idx, state, state.splitter.flush(), events)
                self._remember(state)
            for idx in sorted(list(self._tool_blocks.keys())):
                self._flush_tool_block(idx, self._tool_blocks.pop(idx), events)
            self._finish_output()
            events.append((name, _encode(obj)))
            return events

        return passthrough

    def finalize(self) -> list[tuple[str, bytes]]:
        """Flush any unfinished blocks if upstream EOF arrives without stop event."""
        events: list[tuple[str, bytes]] = []
        for idx in sorted(list(self._blocks.keys())):
            state = self._blocks.pop(idx)
            self._emit_actions(idx, state, state.splitter.flush(), events)
            self._remember(state)
        for idx in sorted(list(self._tool_blocks.keys())):
            self._flush_tool_block(idx, self._tool_blocks.pop(idx), events)
        self._finish_output()
        return events

    def _flush_tool_block(self, idx: int, state: _ToolBlockState, events: list[tuple[str, bytes]]) -> None:
        raw_json = "".join(state.parts)
        if not raw_json.strip():
            return
        output_json = raw_json
        try:
            parsed = json.loads(raw_json)
            translated, changed = translate_tool_input(state.name, parsed, self.cached)
            if changed:
                output_json = json.dumps(translated, ensure_ascii=False, separators=(",", ":"))
        except Exception as exc:
            self.logger.debug("tool input translation skipped (%s): %s", state.name, str(exc)[:200])
        events.append(
            (
                "content_block_delta",
                _encode(
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {"type": "input_json_delta", "partial_json": output_json},
                    }
                ),
            )
        )

    # -- observability (fail-open) --------------------------------------
    def _track(self, method: str, *args, **kwargs) -> None:
        if self.tracker is None:
            return
        try:
            getattr(self.tracker, method)(*args, **kwargs)
        except Exception:
            pass

    def _ensure_output_begun(self) -> None:
        if self.tracker is not None and not self._output_begun:
            self._track("begin_output")
            self._output_begun = True

    def _finish_output(self) -> None:
        if self.tracker is not None and self._output_begun:
            self._track("finish_output")
            self._output_begun = False

    def _remember(self, state: _TextBlockState) -> None:
        if state.translated and state.translated != state.original:
            try:
                self.cache.put_original(state.translated, state.original)
            except Exception as exc:
                self.logger.warning("reverse cache write failed: %s", str(exc)[:200])

    def _process_text(self, idx: int, text: str, events: list[tuple[str, bytes]]) -> None:
        state = self._blocks.get(idx)
        if state is None:
            return
        state.original += text
        actions = state.splitter.feed(text)
        self._emit_actions(idx, state, actions, events)

    def _emit_actions(
        self,
        idx: int,
        state: _TextBlockState,
        actions: list[tuple[str, str]],
        events: list[tuple[str, bytes]],
    ) -> None:
        for kind, piece in actions:
            if not piece:
                continue
            failure = False
            if kind == "raw":
                out_piece = piece
            else:
                failures_before = int(getattr(self.cached, "failures", 0) or 0)
                try:
                    out_piece = translate_preserving_ws(piece, "en2zh", self.cached)
                except Exception as exc:
                    self.logger.warning("stream translation error: %s", str(exc)[:300])
                    out_piece = piece
                failures_after = int(getattr(self.cached, "failures", 0) or 0)
                failure = failures_after > failures_before
                if self.tracker is not None:
                    self._ensure_output_begun()
                    self._track(
                        "output_chunk",
                        piece,
                        out_piece,
                        changed=(out_piece != piece),
                        failure=failure,
                    )
            if not out_piece:
                continue
            state.translated += out_piece
            events.append(
                (
                    "content_block_delta",
                    _encode(
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {"type": "text_delta", "text": out_piece},
                        }
                    ),
                )
            )
