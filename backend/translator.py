"""Translation backends (Anthropic-style / OpenAI-style) with caching wrapper."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import config

SYSTEM_PROMPTS = {
    "zh2en": (
        "You are a professional translator. Translate the Chinese text in the user message "
        "into natural, idiomatic English. Preserve ALL of the following exactly and "
        "untranslated: inline code, commands, CLI flags, file paths, URLs, email addresses, "
        "numbers, XML/HTML tags, JSON/YAML keys, variable/function names, and Markdown "
        "syntax (headings, lists, tables, links, emphasis). Do not add explanations, notes, "
        "or quotation marks. Output ONLY the translated text."
    ),
    "en2zh": (
        "You are a professional translator. Translate the English text in the user message "
        "into natural, concise Simplified Chinese. Preserve ALL of the following exactly "
        "and untranslated: inline code, commands, CLI flags, file paths, URLs, email "
        "addresses, numbers, XML/HTML tags, JSON/YAML keys, variable/function names, and "
        "Markdown syntax (headings, lists, tables, links, emphasis). Keep the original line "
        "structure. Do not add explanations, notes, or quotation marks. Output ONLY the "
        "translated text."
    ),
}


BATCH_SYSTEM_PROMPTS = {
    "en2zh": (
        "You are a professional translator. The user message is a JSON object mapping numeric "
        "ids to English user-facing strings shown in an interactive prompt or plan (questions, "
        "headers, option labels/descriptions, plan text). Translate every string value into "
        "natural, concise Simplified Chinese. Preserve ALL of the following exactly and "
        "untranslated: inline code, fenced code blocks, commands, CLI flags, file paths, URLs, "
        "email addresses, numbers, XML/HTML tags, JSON/YAML keys, variable/function names, and "
        "Markdown syntax (headings, lists, tables, links, emphasis, line breaks). Do not add "
        "explanations, notes, or quotation marks. Output ONLY a valid JSON object with the "
        "exact same keys and string values."
    ),
}


class TranslationError(Exception):
    def __init__(self, message: str, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def anthropic_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1/messages"):
        return base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def openai_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _status_text(error: urllib.error.HTTPError) -> str:
    try:
        raw = error.read()
        return raw.decode("utf-8", "replace")[:800]
    except Exception:
        return ""


def _post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> tuple[int, str, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            # Never route loopback translation endpoints (Ollama / local gateway) through HTTP(S)_PROXY.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            open_fn = opener.open
        else:
            open_fn = urllib.request.urlopen
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, raw, resp.headers.get("content-type", "")
    except urllib.error.HTTPError as exc:
        snippet = _status_text(exc)
        retryable = exc.code in (408, 409, 429, 500, 502, 503, 504)
        raise TranslationError(f"HTTP {exc.code}: {snippet}", status=exc.code, retryable=retryable) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TranslationError(f"network error: {type(exc).__name__}: {exc}", status=None, retryable=True) from exc


def _parse_sse_text(raw: str) -> str:
    parts: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "content_block_delta":
            delta = obj.get("delta") or {}
            if isinstance(delta, dict) and isinstance(delta.get("text"), str):
                parts.append(delta["text"])
        choices = obj.get("choices")
        if isinstance(choices, list) and choices:
            delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                parts.append(delta["content"])
    return "".join(parts)


def _parse_anthropic_body(raw: str) -> str:
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            if data.get("error") and not data.get("content"):
                raise TranslationError(f"API error: {str(data.get('error'))[:300]}")
            content = data.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
                ]
                if parts:
                    return "".join(parts)
            if isinstance(data.get("completion"), str):
                return data["completion"]
    except TranslationError:
        raise
    except Exception:
        pass
    # Some gateways mislabel SSE as JSON; tolerate it.
    sse = _parse_sse_text(raw)
    if sse:
        return sse
    raise TranslationError(f"unparseable translation response: {raw[:200]!r}")


def _parse_openai_body(raw: str) -> str:
    try:
        data = json.loads(raw)
    except Exception:
        sse = _parse_sse_text(raw)
        if sse:
            return sse
        raise TranslationError(f"unparseable translation response: {raw[:200]!r}")
    if isinstance(data, dict):
        if data.get("error") and not data.get("choices"):
            raise TranslationError(f"API error: {str(data.get('error'))[:300]}")
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            first = choices[0]
            message = first.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    parts = [
                        p.get("text", "")
                        for p in content
                        if isinstance(p, dict) and isinstance(p.get("text"), str)
                    ]
                    if parts:
                        return "".join(parts)
            if isinstance(first.get("text"), str):
                return first["text"]
    raise TranslationError(f"unparseable translation response: {raw[:200]!r}")


def _parse_batch_json(raw: str, count: int) -> list[str]:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    data = None
    try:
        data = json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except Exception:
                data = None
    if not isinstance(data, dict):
        raise TranslationError("batch translation returned invalid JSON", retryable=True)
    out: list[str] = []
    for i in range(count):
        value = data.get(str(i))
        if value is None:
            value = data.get(i)
        out.append(value.strip() if isinstance(value, str) else "")
    if not any(out):
        raise TranslationError("empty batch translation result", retryable=True)
    return out


class Translator:
    """Direct translation client for one provider/model configuration."""

    def __init__(
        self,
        translator_cfg: dict[str, Any],
        api_key: str | None = None,
        logger: logging.Logger | None = None,
    ):
        self.cfg = translator_cfg
        self.provider = translator_cfg["provider"]
        self.model = translator_cfg["model"]
        self.api_style = translator_cfg["api_style"]
        self.base_url = translator_cfg["base_url"]
        self.auth_header = translator_cfg.get("auth_header", "bearer")
        self.timeout = float(translator_cfg.get("timeout_sec", 30))
        self.max_retries = int(translator_cfg.get("max_retries", 1))
        self.disable_thinking = bool(translator_cfg.get("disable_thinking", True))
        if api_key is None:
            api_key = str(translator_cfg.get("api_key") or "")
        self.api_key = api_key or ""
        self.namespace = translator_cfg.get("namespace") or config.translator_namespace(translator_cfg)
        self.logger = logger or logging.getLogger("claude-cn-cli")

    @classmethod
    def from_config(
        cls,
        cfg: dict[str, Any],
        env: dict[str, str] | None = None,
        claude_settings_env: dict[str, str] | None = None,
        logger: logging.Logger | None = None,
    ) -> "Translator":
        tcfg = cfg["translator"]
        api_key = config.resolve_api_key(tcfg, env=env, claude_settings_env=claude_settings_env)
        return cls(tcfg, api_key=api_key, logger=logger)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_style == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        if self.api_key:
            if self.auth_header in ("bearer", "both"):
                headers["Authorization"] = f"Bearer {self.api_key}"
            if self.auth_header in ("x-api-key", "both"):
                headers["x-api-key"] = self.api_key
        return headers

    def translate(self, text: str, direction: str) -> str:
        if direction not in SYSTEM_PROMPTS:
            raise TranslationError(f"unknown direction: {direction}")
        prompt = SYSTEM_PROMPTS[direction]
        attempts = self.max_retries + 1
        last_error: TranslationError | None = None
        for attempt in range(attempts):
            try:
                raw = self._call(text, prompt)
                cleaned = raw.strip()
                if not cleaned:
                    raise TranslationError("empty translation result")
                return cleaned
            except TranslationError as exc:
                last_error = exc
                if not exc.retryable or attempt + 1 >= attempts:
                    raise
                time.sleep(min(2.0, 0.4 * (attempt + 1)))
        raise last_error or TranslationError("translation failed")

    def translate_batch(self, texts: list[str], direction: str) -> list[str]:
        """Translate a list of short UI strings in one JSON-in/JSON-out call."""
        if not texts:
            return []
        if direction not in BATCH_SYSTEM_PROMPTS:
            raise TranslationError(f"unknown batch direction: {direction}")
        payload = json.dumps({str(i): t for i, t in enumerate(texts)}, ensure_ascii=False)
        prompt = BATCH_SYSTEM_PROMPTS[direction]
        attempts = self.max_retries + 1
        last_error: TranslationError | None = None
        for attempt in range(attempts):
            try:
                raw = self._call(payload, prompt)
                return _parse_batch_json(raw, len(texts))
            except TranslationError as exc:
                last_error = exc
                if not exc.retryable or attempt + 1 >= attempts:
                    raise
                time.sleep(min(2.0, 0.4 * (attempt + 1)))
        raise last_error or TranslationError("batch translation failed")

    def _call(self, text: str, prompt: str) -> str:
        if self.api_style == "anthropic":
            return self._call_anthropic(text, prompt)
        if self.api_style == "openai":
            return self._call_openai(text, prompt)
        raise TranslationError(f"unsupported api_style: {self.api_style}")

    def _call_anthropic(self, text: str, prompt: str) -> str:
        url = anthropic_endpoint(self.base_url)
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": min(8192, max(512, len(text) * 2 + 256)),
            "system": prompt,
            "messages": [{"role": "user", "content": text}],
            "temperature": 0,
            "stream": False,
        }
        if self.disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        last_error: TranslationError | None = None
        for _ in range(3):
            try:
                _, raw, _ = _post(url, self._headers(), payload, self.timeout)
                return _parse_anthropic_body(raw)
            except TranslationError as exc:
                last_error = exc
                msg = str(exc).lower()
                if exc.status == 400 and "thinking" in msg and "thinking" in payload:
                    payload.pop("thinking", None)
                    continue
                if exc.status == 400 and "temperature" in msg and "temperature" in payload:
                    payload.pop("temperature", None)
                    continue
                raise
        raise last_error or TranslationError("translation failed")

    def _call_openai(self, text: str, prompt: str) -> str:
        url = openai_endpoint(self.base_url)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": text},
            ],
            "stream": False,
            "temperature": 0,
        }
        last_error: TranslationError | None = None
        for _ in range(2):
            try:
                _, raw, _ = _post(url, self._headers(), payload, self.timeout)
                return _parse_openai_body(raw)
            except TranslationError as exc:
                last_error = exc
                msg = str(exc).lower()
                if exc.status == 400 and "temperature" in msg and "temperature" in payload:
                    payload.pop("temperature", None)
                    continue
                raise
        raise last_error or TranslationError("translation failed")


class CachedTranslator:
    """Cache + fail-open wrapper around Translator."""

    def __init__(self, translator: Translator, cache, logger: logging.Logger | None = None):
        self.translator = translator
        self.cache = cache
        self.logger = logger or logging.getLogger("claude-cn-cli")
        self.namespace = translator.namespace
        self.calls = 0
        self.cache_hits = 0
        self.failures = 0

    def translate(self, text: str, direction: str) -> str | None:
        cached = self.cache.get_translation(self.namespace, direction, text)
        if cached is not None:
            self.cache_hits += 1
            return cached
        try:
            result = self.translator.translate(text, direction)
        except Exception as exc:
            self.failures += 1
            self.logger.warning(
                "translation failed (%s, %s): %s; text_len=%d",
                direction,
                self.namespace,
                str(exc)[:300],
                len(text),
            )
            return None
        self.calls += 1
        self.cache.put_translation(self.namespace, direction, text, result)
        return result

    def translate_batch(self, texts: list[str], direction: str) -> list[str | None]:
        results: list[str | None] = [None] * len(texts)
        missing_texts: list[str] = []
        missing_indices: list[int] = []
        for i, text in enumerate(texts):
            cached = self.cache.get_translation(self.namespace, direction, text)
            if cached is not None:
                results[i] = cached
                self.cache_hits += 1
            else:
                missing_texts.append(text)
                missing_indices.append(i)
        if not missing_texts:
            return results
        unique_texts: list[str] = []
        index_by_text: dict[str, int] = {}
        for text in missing_texts:
            if text not in index_by_text:
                index_by_text[text] = len(unique_texts)
                unique_texts.append(text)
        try:
            translated = self.translator.translate_batch(unique_texts, direction)
        except Exception as exc:
            self.failures += 1
            self.logger.warning(
                "batch translation failed (%s, %s): %s; items=%d",
                direction,
                self.namespace,
                str(exc)[:300],
                len(unique_texts),
            )
            return results
        self.calls += 1
        resolved: dict[int, str] = {}
        for u_idx, text in enumerate(unique_texts):
            value = translated[u_idx] if u_idx < len(translated) else None
            if isinstance(value, str) and value.strip():
                cleaned = value.strip()
                resolved[index_by_text[text]] = cleaned
                self.cache.put_translation(self.namespace, direction, text, cleaned)
        for i, text in zip(missing_indices, missing_texts):
            results[i] = resolved.get(index_by_text[text])
        return results
