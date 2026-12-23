import sys
import unittest

from _fakes import FakeTranslator
from backend.text_utils import (
    StreamingMarkdownSplitter,
    contains_cjk,
    mostly_cjk,
    needs_translation,
    split_edge_whitespace,
    split_fenced_segments,
    split_wrappers,
    translate_preserving_ws,
    translate_text_segments,
)
from backend.translator import CachedTranslator
from backend.cache import TranslationCache


def make_cached(translator=None, mapping=None):
    fake = translator or FakeTranslator(mapping=mapping)
    cached = CachedTranslator(fake, TranslationCache(None))
    return fake, cached


class CjkAndWrappersTest(unittest.TestCase):
    def test_cjk_detection(self):
        self.assertTrue(contains_cjk("你好"))
        self.assertFalse(contains_cjk("hello"))
        self.assertTrue(mostly_cjk("这是中文 API"))
        self.assertFalse(mostly_cjk("This is English 你好"))
        self.assertTrue(needs_translation("zh2en", "中文"))
        self.assertFalse(needs_translation("zh2en", "English"))
        self.assertTrue(needs_translation("en2zh", "Hello world"))
        self.assertFalse(needs_translation("en2zh", "这是中文"))
        self.assertFalse(needs_translation("en2zh", "12345"))
        # Inline code / URLs are ignored when detecting dominant language.
        self.assertFalse(needs_translation("en2zh", "修复 `config.py`。"))
        self.assertFalse(needs_translation("zh2en", "`中文`"))
        self.assertTrue(needs_translation("en2zh", "Run `pytest -q` first."))

    def test_split_wrappers(self):
        text = "<system-reminder>不要翻译</system-reminder>\n帮我看看这个报错"
        parts = split_wrappers(text)
        self.assertEqual(parts[0], (True, "<system-reminder>不要翻译</system-reminder>"))
        self.assertEqual(parts[1], (False, "\n帮我看看这个报错"))
        self.assertEqual("".join(s for _, s in parts), text)

    def test_split_wrappers_multiple_and_unclosed(self):
        text = "前文<system-reminder>a 中文</system-reminder>中间<command-name>/x</command-name>后文"
        parts = split_wrappers(text)
        self.assertEqual([p[0] for p in parts], [False, True, False, True, False])
        unclosed = "正文<system-reminder>未闭合的中文"
        parts = split_wrappers(unclosed)
        self.assertEqual(parts, [(False, "正文"), (True, "<system-reminder>未闭合的中文")])

    def test_unknown_xml_not_protected(self):
        text = "<div>中文内容</div>"
        parts = split_wrappers(text)
        self.assertEqual(parts, [(False, text)])

    def test_split_fenced_segments(self):
        text = "说明中文：\n```python\nprint('你好')\n```\n后面英文 tail\n"
        segs = split_fenced_segments(text)
        self.assertEqual([k for k, _ in segs], ["prose", "code", "prose"])
        self.assertEqual("".join(s for _, s in segs), text)
        self.assertEqual(segs[1][1], "```python\nprint('你好')\n```\n")

    def test_split_fenced_tilde_and_unclosed(self):
        text = "a\n~~~js\nconst x = 1;\n~~~\nb"
        segs = split_fenced_segments(text)
        self.assertEqual([k for k, _ in segs], ["prose", "code", "prose"])
        segs = split_fenced_segments("前\n```\nunclosed code")
        self.assertEqual([k for k, _ in segs], ["prose", "code"])

    def test_translate_text_segments(self):
        fake, cached = make_cached()
        text = (
            "<system-reminder>中文提醒</system-reminder>"
            "请解释这段代码\n```python\nprint('中文在代码里')\n```\n谢谢"
        )
        out, changed = translate_text_segments(text, "zh2en", cached)
        self.assertTrue(changed)
        self.assertIn("<system-reminder>中文提醒</system-reminder>", out)
        self.assertIn("```python\nprint('中文在代码里')\n```", out)
        self.assertIn("EN<请解释这段代码", out)
        self.assertIn("EN<谢谢>", out)
        # Wrapper + code never sent to translator
        for direction, sent in fake.calls:
            self.assertEqual(direction, "zh2en")
            self.assertNotIn("system-reminder", sent)
            self.assertNotIn("print('中文在代码里')", sent)

    def test_translate_text_segments_no_cjk_no_call(self):
        fake, cached = make_cached()
        out, changed = translate_text_segments("plain English", "zh2en", cached)
        self.assertEqual(out, "plain English")
        self.assertFalse(changed)
        self.assertEqual(fake.calls, [])

    def test_translate_preserving_ws(self):
        fake, cached = make_cached(mapping={("en2zh", "Hello"): "你好"})
        self.assertEqual(translate_preserving_ws("  Hello\n\n", "en2zh", cached), "  你好\n\n")
        self.assertEqual(split_edge_whitespace("  x \n"), ("  ", "x", " \n"))
        self.assertEqual(translate_preserving_ws("   \n", "en2zh", cached), "   \n")

    def test_translate_preserving_ws_failure_falls_back(self):
        fake = FakeTranslator(fail=True)
        _ = fake
        cached = CachedTranslator(fake, TranslationCache(None))
        self.assertEqual(translate_preserving_ws("Hello\n", "en2zh", cached), "Hello\n")


class StreamingMarkdownSplitterTest(unittest.TestCase):
    def test_whole_text_with_code(self):
        text = "Here is the answer.\n\n```python\nprint('你好')\n```\n\nDone."
        sp = StreamingMarkdownSplitter()
        actions = sp.feed(text) + sp.flush()
        self.assertEqual("".join(p for _, p in actions), text)
        prose = "".join(p for k, p in actions if k == "prose")
        raw = "".join(p for k, p in actions if k == "raw")
        self.assertEqual(prose, "Here is the answer.\n\nDone.")
        self.assertEqual(raw, "```python\nprint('你好')\n```\n\n")
        self.assertNotIn("print", prose)

    def test_char_by_char_reconstructs_exactly(self):
        text = "## Title\n\nFirst paragraph here.\n\n```bash\necho hi\n```\n\nLast `code` line.\n"
        sp = StreamingMarkdownSplitter(min_chars=10, max_chars=50)
        actions = []
        for ch in text:
            actions += sp.feed(ch)
        actions += sp.flush()
        self.assertEqual("".join(p for _, p in actions), text)
        raw = "".join(p for k, p in actions if k == "raw")
        self.assertIn("```bash\necho hi\n```", raw)
        self.assertNotIn("echo hi", "".join(p for k, p in actions if k == "prose"))

    def test_fence_open_split_across_chunks(self):
        sp = StreamingMarkdownSplitter(min_chars=5, max_chars=50)
        actions = []
        for chunk in ["Some prose text. ", "``", "`python\n", "x = 1\n", "```", "\n", "after text."]:
            actions += sp.feed(chunk)
        actions += sp.flush()
        self.assertEqual("".join(p for _, p in actions), "Some prose text. ```python\nx = 1\n```\nafter text.")
        prose = "".join(p for k, p in actions if k == "prose")
        self.assertNotIn("x = 1", prose)

    def test_paragraph_flush_and_sentence_flush(self):
        sp = StreamingMarkdownSplitter(min_chars=20, max_chars=80)
        actions = sp.feed("Short paragraph.\n\n")
        self.assertEqual(actions, [("prose", "Short paragraph.\n\n")])
        # No newline, but >= min_chars with a sentence boundary -> partial flush.
        actions = sp.feed("This is a fairly long sentence that exceeds twenty chars. ")
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0][0], "prose")
        self.assertTrue(actions[0][1].rstrip().endswith("chars."))

    def test_flush_unclosed_fence_is_raw(self):
        sp = StreamingMarkdownSplitter()
        actions = sp.feed("Intro.\n```python\nx = 1") + sp.flush()
        self.assertEqual("".join(p for _, p in actions), "Intro.\n```python\nx = 1")
        self.assertTrue(any(k == "raw" and "x = 1" in p for k, p in actions))

    def test_whitespace_only_is_raw(self):
        sp = StreamingMarkdownSplitter()
        actions = sp.feed("\n\n") + sp.flush()
        self.assertEqual("".join(p for _, p in actions), "\n\n")
        self.assertTrue(all(k == "raw" for k, _ in actions))


if __name__ == "__main__":
    unittest.main()
