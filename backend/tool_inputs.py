"""Translate user-facing strings inside interactive tool_use inputs.

Only two Claude Code tools carry natural-language UI shown directly to the
user: AskUserQuestion (question / header / option label / description) and
ExitPlanMode (plan markdown).  Other tool inputs (commands, file contents,
JSON arguments) must stay byte-identical.
"""
from __future__ import annotations

import copy
from typing import Any

from .text_utils import needs_translation, split_edge_whitespace, split_fenced_segments

QUESTION_TOOL_NAMES = {"AskUserQuestion"}
PLAN_TOOL_NAMES = {"ExitPlanMode"}
TRANSLATABLE_TOOL_NAMES = QUESTION_TOOL_NAMES | PLAN_TOOL_NAMES
MAX_BATCH_CHARS = 6000


def is_translatable_tool(name: Any) -> bool:
    return isinstance(name, str) and name in TRANSLATABLE_TOOL_NAMES


def _translate_cores(cores: list[str], cached) -> list[str | None]:
    results: list[str | None] = [None] * len(cores)
    start = 0
    while start < len(cores):
        end = start
        total = 0
        while end < len(cores) and (end == start or total + len(cores[end]) <= MAX_BATCH_CHARS):
            total += len(cores[end])
            end += 1
        part = cached.translate_batch(cores[start:end], "en2zh")
        for offset, original_index in enumerate(range(start, end)):
            results[original_index] = part[offset] if offset < len(part) else None
        start = end
    return results


def translate_ask_user_question_input(obj: Any, cached) -> tuple[Any, bool]:
    if not isinstance(obj, dict):
        return obj, False
    out = copy.deepcopy(obj)
    questions = out.get("questions")
    if not isinstance(questions, list):
        return out, False
    slots: list[tuple[dict, str, str, str, str]] = []

    def collect(container: dict, key: str) -> None:
        value = container.get(key)
        if not isinstance(value, str):
            return
        lead, core, trail = split_edge_whitespace(value)
        if core and needs_translation("en2zh", core):
            slots.append((container, key, lead, core, trail))

    for question in questions:
        if not isinstance(question, dict):
            continue
        collect(question, "question")
        collect(question, "header")
        options = question.get("options")
        if isinstance(options, list):
            for option in options:
                if isinstance(option, dict):
                    collect(option, "label")
                    collect(option, "description")
    if not slots:
        return out, False
    translated = _translate_cores([s[3] for s in slots], cached)
    changed = False
    for (container, key, lead, _core, trail), result in zip(slots, translated):
        if result:
            container[key] = lead + result.strip() + trail
            changed = True
    return out, changed


def translate_markdown_en2zh(text: str, cached) -> tuple[str, bool]:
    """Translate prose segments while preserving fenced code blocks exactly."""
    if not text:
        return text, False
    segments = split_fenced_segments(text)
    if not segments:
        return text, False
    out_segments = [piece for _, piece in segments]
    slots: list[tuple[int, str, str, str]] = []
    for idx, (kind, piece) in enumerate(segments):
        if kind != "prose":
            continue
        lead, core, trail = split_edge_whitespace(piece)
        if core and needs_translation("en2zh", core):
            slots.append((idx, lead, core, trail))
    if not slots:
        return text, False
    translated = _translate_cores([s[2] for s in slots], cached)
    changed = False
    for (idx, lead, _core, trail), result in zip(slots, translated):
        if result:
            out_segments[idx] = lead + result.strip() + trail
            changed = True
    return "".join(out_segments), changed


def translate_exit_plan_mode_input(obj: Any, cached) -> tuple[Any, bool]:
    if not isinstance(obj, dict):
        return obj, False
    out = copy.deepcopy(obj)
    plan = out.get("plan")
    if not isinstance(plan, str) or not plan.strip():
        return out, False
    translated_plan, changed = translate_markdown_en2zh(plan, cached)
    if changed:
        out["plan"] = translated_plan
    return out, changed


def translate_tool_input(tool_name: Any, obj: Any, cached) -> tuple[Any, bool]:
    """Fail-open dispatcher: returns (possibly translated copy, changed)."""
    try:
        if tool_name in QUESTION_TOOL_NAMES:
            return translate_ask_user_question_input(obj, cached)
        if tool_name in PLAN_TOOL_NAMES:
            return translate_exit_plan_mode_input(obj, cached)
    except Exception:
        return obj, False
    return obj, False
