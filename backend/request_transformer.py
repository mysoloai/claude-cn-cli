"""Translate outgoing Anthropic Messages API request bodies.

Outgoing history contains:
* user messages originally typed in Chinese,
* assistant messages that Claude Code stored after we translated them to
  Chinese.

For the model context we translate user Chinese -> English (cached) and map
translated assistant blocks back to their original English via the reverse
cache, so the model sees a consistent English conversation.

When an optional EventTracker is attached, only the *current* (last) user
message is recorded for the live status line / dashboard; history replay is
never reported as a new translation event.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from .text_utils import contains_cjk, split_wrappers, translate_text_segments


def _has_user_prose(text: str) -> bool:
    return any((not is_wrapper) and bool(segment.strip()) for is_wrapper, segment in split_wrappers(text))


class RequestTransformer:
    def __init__(
        self,
        cached_translator,
        cache,
        logger: logging.Logger | None = None,
        translate_input: bool = True,
        tracker=None,
    ):
        self.cached = cached_translator
        self.cache = cache
        self.logger = logger or logging.getLogger("claude-cn-cli")
        self.translate_input = translate_input
        self.tracker = tracker

    def transform(self, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if not self.translate_input:
            return body, False
        messages = body.get("messages")
        if not isinstance(messages, list):
            return body, False
        last_user_idx = -1
        for i, message in enumerate(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                last_user_idx = i
        changed = False
        for i, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "user":
                new_content, msg_changed = self._transform_user_content(
                    message.get("content"), record=(i == last_user_idx)
                )
            elif role == "assistant":
                new_content, msg_changed = self._transform_assistant_content(message.get("content"))
            else:
                # e.g. Claude Code / harness-injected role=system messages
                continue
            if msg_changed:
                message["content"] = new_content
                changed = True
        return body, changed

    # -- user -----------------------------------------------------------
    def _transform_user_content(self, content: Any, record: bool = False) -> tuple[Any, bool]:
        if isinstance(content, str):
            new_text, changed, _ = self._transform_user_text(content, record=record)
            return (new_text, True) if changed else (content, False)
        if isinstance(content, list):
            changed_any = False
            recorded = False
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                text = block.get("text")
                if not isinstance(text, str):
                    continue
                new_text, changed, did_record = self._transform_user_text(
                    text, record=record and not recorded
                )
                if did_record:
                    recorded = True
                if changed:
                    block["text"] = new_text
                    changed_any = True
            return content, changed_any
        return content, False

    def _transform_user_text(self, text: str, record: bool = False) -> tuple[str, bool, bool]:
        has_prose = _has_user_prose(text)
        if not contains_cjk(text):
            did_record = False
            if record and has_prose and self.tracker is not None:
                try:
                    self.tracker.record_input_skipped(text)
                    did_record = True
                except Exception:
                    pass
            return text, False, did_record

        t0 = time.time()
        failures_before = int(getattr(self.cached, "failures", 0) or 0)
        calls_before = int(getattr(self.cached, "calls", 0) or 0)
        try:
            new_text, changed = translate_text_segments(text, "zh2en", self.cached, protect_wrappers=True)
        except Exception as exc:
            self.logger.warning("user prompt translation error: %s", str(exc)[:300])
            new_text, changed = text, False
        latency_ms = (time.time() - t0) * 1000.0

        did_record = False
        if record and has_prose and self.tracker is not None:
            try:
                failures_after = int(getattr(self.cached, "failures", 0) or 0)
                calls_after = int(getattr(self.cached, "calls", 0) or 0)
                if changed:
                    cached_hit = failures_after == failures_before and calls_after == calls_before
                    self.tracker.record_input(
                        text, new_text, latency_ms=latency_ms, cached=cached_hit, status="ok"
                    )
                elif failures_after > failures_before:
                    self.tracker.record_input_failure(text, latency_ms=latency_ms)
                else:
                    self.tracker.record_input_skipped(text)
                did_record = True
            except Exception:
                pass
        return new_text, changed, did_record

    # -- assistant history ----------------------------------------------
    def _transform_assistant_content(self, content: Any) -> tuple[Any, bool]:
        if isinstance(content, str):
            new_text, changed = self._restore_assistant_text(content)
            return (new_text, True) if changed else (content, False)
        if isinstance(content, list):
            changed_any = False
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                text = block.get("text")
                if not isinstance(text, str):
                    continue
                new_text, changed = self._restore_assistant_text(text)
                if changed:
                    block["text"] = new_text
                    changed_any = True
            return content, changed_any
        return content, False

    def _restore_assistant_text(self, text: str) -> tuple[str, bool]:
        if not contains_cjk(text):
            return text, False
        original = self.cache.get_original(text)
        if original is not None:
            return original, original != text
        try:
            translated, changed = translate_text_segments(
                text, "zh2en", self.cached, protect_wrappers=False
            )
        except Exception as exc:
            self.logger.warning("assistant history restore error: %s", str(exc)[:300])
            return text, False
        if changed:
            self.cache.put_original(text, translated)
            return translated, True
        return text, False
