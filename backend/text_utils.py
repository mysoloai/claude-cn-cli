"""Text helpers: CJK detection, Claude wrapper protection, markdown splitting."""
from __future__ import annotations

import re

CJK_RE = re.compile(r"[㐀-䶿一-鿿]")
LATIN_RE = re.compile(r"[A-Za-z]")
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
URL_RE = re.compile(r"https?://[^\s)]+")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
SENTENCE_END_RE = re.compile(r"[.!?。！？](?:[\"')\]]*)\s+")
ENDS_SENTENCE_RE = re.compile(r"[.!?。！？](?:[\"')\]]*)$")

# Tags Claude Code injects around non-user content.  Never translate these.
WRAPPER_TAGS = (
    "system-reminder",
    "command-name",
    "command-message",
    "command-args",
    "local-command-stdout",
    "local-command-stderr",
    "local-command-caveat",
    "bash-input",
    "bash-stdout",
    "bash-stderr",
    "ide_opened_file",
    "ide_selection",
    "user-prompt-submit-hook",
    "post-tool-use-hook",
    "session-start-hook",
    "environment_details",
    "open_files",
    "attached_files",
    "task-notification",
)
_WRAPPER_RE = re.compile(
    r"<(?P<tag>" + "|".join(re.escape(t) for t in WRAPPER_TAGS) + r")(?:\s[^>]*)?>.*?</(?P=tag)>",
    re.DOTALL,
)
_WRAPPER_OPEN_RE = re.compile(
    r"<(?P<tag>" + "|".join(re.escape(t) for t in WRAPPER_TAGS) + r")(?:\s[^>]*)?>"
)


def contains_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text or ""))


def _strip_inline_non_prose(text: str) -> str:
    """Ignore inline code and URLs when estimating the dominant language."""
    s = INLINE_CODE_RE.sub(" ", text or "")
    s = URL_RE.sub(" ", s)
    return s


def mostly_cjk(text: str) -> bool:
    prose = _strip_inline_non_prose(text)
    cjk = len(CJK_RE.findall(prose))
    latin = len(LATIN_RE.findall(prose))
    if cjk == 0:
        return False
    return cjk >= latin


def needs_translation(direction: str, text: str) -> bool:
    if not text:
        return False
    if direction == "zh2en":
        return contains_cjk(_strip_inline_non_prose(text))
    if direction == "en2zh":
        prose = _strip_inline_non_prose(text)
        cjk = len(CJK_RE.findall(prose))
        latin = len(LATIN_RE.findall(prose))
        if latin == 0:
            return False
        return not (cjk > 0 and cjk >= latin)
    return False


def split_wrappers(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_protected_wrapper, segment) preserving exact text.

    Known Claude Code wrapper tags (``<system-reminder>`` etc.) are protected.
    An unclosed known wrapper at the tail is protected from its opening tag
    onward (conservative: don't translate CLI-injected text).
    """
    if not text:
        return []
    out: list[tuple[bool, str]] = []
    pos = 0
    for m in _WRAPPER_RE.finditer(text):
        if m.start() > pos:
            out.extend(_split_unclosed_wrapper(text[pos:m.start()]))
        out.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text):
        out.extend(_split_unclosed_wrapper(text[pos:]))
    if not out:
        return [(False, text)]
    return out


def _split_unclosed_wrapper(text: str) -> list[tuple[bool, str]]:
    if not text:
        return []
    m = _WRAPPER_OPEN_RE.search(text)
    if not m:
        return [(False, text)]
    out: list[tuple[bool, str]] = []
    if m.start() > 0:
        out.append((False, text[:m.start()]))
    out.append((True, text[m.start():]))
    return out


def _match_fence_open(bare_line: str) -> tuple[str, int] | None:
    m = FENCE_OPEN_RE.match(bare_line)
    if not m:
        return None
    fence = m.group(1)
    return fence[0], len(fence)


def _is_fence_close(bare_line: str, char: str, length: int) -> bool:
    pattern = r"^ {0,3}" + re.escape(char) + "{" + str(length) + r",}[ \t]*$"
    return bool(re.match(pattern, bare_line))


def split_fenced_segments(text: str) -> list[tuple[str, str]]:
    """Split text into ('prose'|'code', segment) with fenced code intact."""
    if not text:
        return []
    segments: list[tuple[str, str]] = []
    buf = ""
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if not in_fence:
            opened = _match_fence_open(bare)
            if opened:
                if buf:
                    segments.append(("prose", buf))
                    buf = ""
                buf += line
                in_fence = True
                fence_char, fence_len = opened
            else:
                buf += line
        else:
            buf += line
            if _is_fence_close(bare, fence_char, fence_len):
                segments.append(("code", buf))
                buf = ""
                in_fence = False
    if buf:
        segments.append(("code" if in_fence else "prose", buf))
    return segments


def split_edge_whitespace(text: str) -> tuple[str, str, str]:
    if not text or not text.strip():
        return text, "", ""
    lead_len = len(text) - len(text.lstrip())
    trail_len = len(text) - len(text.rstrip())
    lead = text[:lead_len]
    trail = text[len(text) - trail_len:] if trail_len else ""
    end = len(text) - trail_len if trail_len else len(text)
    core = text[lead_len:end]
    return lead, core, trail


def translate_preserving_ws(text: str, direction: str, cached_translator) -> str:
    """Translate the core of ``text`` while reattaching edge whitespace.

    ``cached_translator.translate`` returns ``None`` on failure; we fail open
    and return the original text.
    """
    if not text:
        return text
    lead, core, trail = split_edge_whitespace(text)
    if not core:
        return text
    if not needs_translation(direction, core):
        return text
    translated = cached_translator.translate(core, direction)
    if not translated:
        return text
    translated = translated.strip()
    if not translated:
        return text
    return lead + translated + trail


def translate_text_segments(
    text: str,
    direction: str,
    cached_translator,
    protect_wrappers: bool = True,
) -> tuple[str, bool]:
    """Translate user-visible prose while protecting wrappers and code fences.

    Returns (new_text, changed).
    """
    if not text or (direction == "zh2en" and not contains_cjk(text)):
        return text, False
    parts: list[tuple[bool, str]] = split_wrappers(text) if protect_wrappers else [(False, text)]
    out: list[str] = []
    changed = False
    for is_wrapper, segment in parts:
        if is_wrapper:
            out.append(segment)
            continue
        for kind, piece in split_fenced_segments(segment):
            if kind == "code":
                out.append(piece)
                continue
            translated = translate_preserving_ws(piece, direction, cached_translator)
            if translated != piece:
                changed = True
            out.append(translated)
    return "".join(out), changed


class StreamingMarkdownSplitter:
    """Incrementally split streamed markdown into prose chunks and raw code.

    * Prose is emitted at paragraph boundaries (blank line), at sentence
      boundaries once enough characters accumulated, or when max_chars hit.
    * Fenced code blocks (``` / ~~~) are emitted line-by-line as ``raw`` and
      never translated.
    * ``flush()`` emits all remaining buffered content (including an unclosed
      code fence) and resets state.
    """

    def __init__(self, min_chars: int = 260, max_chars: int = 900):
        self.min_chars = max(1, int(min_chars))
        self.max_chars = max(self.min_chars, int(max_chars))
        self._buf = ""
        self._prose = ""
        self._in_fence = False
        self._fence_char = ""
        self._fence_len = 0

    def _flush_prose(self, out: list[tuple[str, str]]) -> None:
        if not self._prose:
            return
        if self._prose.strip():
            out.append(("prose", self._prose))
        else:
            out.append(("raw", self._prose))
        self._prose = ""

    def _emit_prose_text(self, text: str, out: list[tuple[str, str]]) -> None:
        if not text:
            return
        if text.strip():
            out.append(("prose", text))
        else:
            out.append(("raw", text))

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if not chunk:
            return out
        self._buf += chunk
        while True:
            if self._in_fence:
                nl = self._buf.find("\n")
                if nl < 0:
                    break
                line = self._buf[: nl + 1]
                self._buf = self._buf[nl + 1:]
                out.append(("raw", line))
                bare = line.rstrip("\r\n")
                if _is_fence_close(bare, self._fence_char, self._fence_len):
                    self._in_fence = False
                continue

            nl = self._buf.find("\n")
            if nl >= 0:
                line = self._buf[: nl + 1]
                self._buf = self._buf[nl + 1:]
                bare = line.rstrip("\r\n")
                opened = _match_fence_open(bare)
                if opened:
                    self._flush_prose(out)
                    out.append(("raw", line))
                    self._in_fence = True
                    self._fence_char, self._fence_len = opened
                    continue
                self._prose += line
                if not bare.strip():
                    self._flush_prose(out)
                elif len(self._prose) >= self.max_chars:
                    self._flush_prose(out)
                elif len(self._prose) >= self.min_chars and ENDS_SENTENCE_RE.search(self._prose.rstrip()):
                    self._flush_prose(out)
                continue

            # Partial line without newline.
            if not self._buf:
                break
            stripped = self._buf.lstrip(" ")
            if stripped.startswith("`") or stripped.startswith("~"):
                # Could be a fence opener still arriving; wait for newline.
                break
            combined = self._prose + self._buf
            if len(combined) < self.min_chars:
                break
            cut = _last_sentence_end(combined)
            if len(combined) >= self.max_chars:
                if cut is None or cut < self.min_chars:
                    sp = combined.rfind(" ", self.min_chars, len(combined))
                    cut = sp + 1 if sp > 0 else len(combined)
            elif cut is None or cut < self.min_chars:
                break
            if cut <= 0:
                break
            if cut >= len(combined):
                if len(combined) < self.max_chars and len(combined) < self.min_chars:
                    break
                cut = len(combined)
            piece = combined[:cut]
            self._buf = combined[cut:]
            self._prose = ""
            self._emit_prose_text(piece, out)
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self._in_fence:
            if self._buf:
                out.append(("raw", self._buf))
                self._buf = ""
            self._in_fence = False
        else:
            if self._buf:
                self._prose += self._buf
                self._buf = ""
            self._flush_prose(out)
        self._fence_char = ""
        self._fence_len = 0
        return out


def _last_sentence_end(text: str) -> int | None:
    matches = list(SENTENCE_END_RE.finditer(text))
    if not matches:
        return None
    return matches[-1].end()
