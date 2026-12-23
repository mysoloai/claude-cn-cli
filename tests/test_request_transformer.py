import json
import tempfile
import unittest
from pathlib import Path

from _fakes import FakeTranslator
from backend.cache import TranslationCache
from backend.events import EventTracker
from backend.request_transformer import RequestTransformer
from backend.translator import CachedTranslator


def make_transformer(mapping=None, translate_input=True, fail=False):
    cache = TranslationCache(None)
    fake = FakeTranslator(mapping=mapping, fail=fail)
    cached = CachedTranslator(fake, cache)
    return RequestTransformer(cached, cache, translate_input=translate_input), fake, cache


class RequestTransformerTest(unittest.TestCase):
    def test_user_content_blocks_wrappers_code_and_tools(self):
        tr, fake, _cache = make_transformer()
        body = {
            "model": "m",
            "stream": True,
            "tools": [{"name": "Bash"}],
            "system": "中文系统提示不应翻译",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "<system-reminder>中文提醒</system-reminder>"},
                        {"type": "text", "text": "请解释这段代码：\n```python\nprint('中文')\n```\n谢谢"},
                        {"type": "image", "source": {"data": "abc"}},
                    ],
                },
                {"role": "system", "content": "中文系统消息"},
            ],
        }
        out, changed = tr.transform(body)
        self.assertTrue(changed)
        blocks = out["messages"][0]["content"]
        self.assertEqual(blocks[0]["text"], "<system-reminder>中文提醒</system-reminder>")
        self.assertIn("EN<请解释这段代码：", blocks[1]["text"])
        self.assertIn("```python\nprint('中文')\n```", blocks[1]["text"])
        self.assertIn("EN<谢谢>", blocks[1]["text"])
        self.assertEqual(blocks[2], {"type": "image", "source": {"data": "abc"}})
        self.assertEqual(out["system"], "中文系统提示不应翻译")
        self.assertEqual(out["messages"][1]["content"], "中文系统消息")
        self.assertEqual({d for d, _ in fake.calls}, {"zh2en"})
        self.assertEqual(len(fake.calls), 2)

    def test_user_string_content(self):
        tr, _fake, _cache = make_transformer(mapping={("zh2en", "你好"): "Hello"})
        body = {"messages": [{"role": "user", "content": "你好"}]}
        out, changed = tr.transform(body)
        self.assertTrue(changed)
        self.assertEqual(out["messages"][0]["content"], "Hello")

    def test_user_string_with_wrapper_and_user_text(self):
        tr, _fake, _cache = make_transformer()
        text = "<system-reminder>提醒</system-reminder>帮我看下"
        body = {"messages": [{"role": "user", "content": text}]}
        out, changed = tr.transform(body)
        self.assertTrue(changed)
        self.assertEqual(out["messages"][0]["content"], "<system-reminder>提醒</system-reminder>EN<帮我看下>")

    def test_tool_result_not_translated(self):
        tr, fake, _cache = make_transformer()
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "这是工具输出 中文"}]}
                    ],
                }
            ]
        }
        out, changed = tr.transform(body)
        self.assertFalse(changed)
        self.assertEqual(fake.calls, [])

    def test_assistant_history_reverse_cache_restore(self):
        tr, fake, cache = make_transformer(mapping={("zh2en", "请解释"): "Please explain"})
        original_en = "Here is the explanation.\n\n```python\nprint(1)\n```\n\nDone."
        translated_zh = "这是解释。\n\n```python\nprint(1)\n```\n\n完成。"
        cache.put_original(translated_zh, original_en)

        body = {
            "messages": [
                {"role": "user", "content": "请解释"},
                {"role": "assistant", "content": [{"type": "text", "text": translated_zh}, {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "echo 中文"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "中文输出"}]},
                {"role": "user", "content": "继续"},
            ]
        }
        out, changed = tr.transform(body)
        self.assertTrue(changed)
        self.assertEqual(out["messages"][0]["content"], "Please explain")
        self.assertEqual(out["messages"][1]["content"][0]["text"], original_en)
        self.assertEqual(out["messages"][1]["content"][1]["input"], {"command": "echo 中文"})
        self.assertEqual(out["messages"][2]["content"][0]["content"], "中文输出")
        self.assertEqual(out["messages"][3]["content"], "EN<继续>")
        # Only user prompts translated, no assistant translation needed.
        self.assertTrue(all(d == "zh2en" for d, _ in fake.calls))
        self.assertNotIn("继续", [t for _, t in fake.calls if "这是解释" in t])

    def test_assistant_history_fallback_translate_and_store(self):
        tr, fake, cache = make_transformer()
        zh_text = "这是没有缓存的中文回答。\n\n```python\nprint('中文')\n```"
        body = {"messages": [{"role": "assistant", "content": zh_text}]}
        out, changed = tr.transform(body)
        self.assertTrue(changed)
        restored = out["messages"][0]["content"]
        self.assertIn("EN<这是没有缓存的中文回答。", restored)
        self.assertIn("```python\nprint('中文')\n```", restored)
        self.assertEqual(cache.get_original(zh_text), restored)
        self.assertEqual(len(fake.calls), 1)

    def test_translate_input_disabled(self):
        tr, fake, _cache = make_transformer(translate_input=False)
        body = {"messages": [{"role": "user", "content": "中文"}]}
        out, changed = tr.transform(body)
        self.assertFalse(changed)
        self.assertEqual(out["messages"][0]["content"], "中文")
        self.assertEqual(fake.calls, [])

    def test_translator_failure_fail_open(self):
        tr, fake, _cache = make_transformer(fail=True)
        body = {"messages": [{"role": "user", "content": "中文"}]}
        out, changed = tr.transform(body)
        self.assertFalse(changed)
        self.assertEqual(out["messages"][0]["content"], "中文")


class RequestTransformerTrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state" / "s.json"
        self.events_path = self.root / "events.jsonl"

    def make(self, fail=False, mapping=None):
        cache = TranslationCache(None)
        fake = FakeTranslator(fail=fail, mapping=mapping)
        cached = CachedTranslator(fake, cache)
        tracker = EventTracker(
            state_path=self.state_path,
            events_path=self.events_path,
            provider="fake",
            model="m",
            session_id="t1",
        )
        return RequestTransformer(cached, cache, tracker=tracker), fake, tracker

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def events(self):
        if not self.events_path.exists():
            return []
        return [json.loads(x) for x in self.events_path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_only_current_user_prompt_is_recorded(self):
        tr, _fake, _tracker = self.make()
        body = {
            "messages": [
                {"role": "user", "content": "旧问题"},
                {"role": "assistant", "content": [{"type": "text", "text": "旧回答"}]},
                {"role": "user", "content": [{"type": "text", "text": "<system-reminder>提醒</system-reminder>"}, {"type": "text", "text": "新问题"}]},
            ]
        }
        out, changed = tr.transform(body)
        self.assertTrue(changed)
        self.assertEqual(out["messages"][0]["content"], "EN<旧问题>")
        self.assertEqual(out["messages"][2]["content"][1]["text"], "EN<新问题>")
        st = self.state()
        self.assertEqual(st["last_input"]["status"], "ok")
        self.assertEqual(st["last_input"]["original_preview"], "新问题")
        self.assertEqual(st["last_input"]["translated_preview"], "EN<新问题>")
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "input")
        self.assertEqual(events[0]["original"], "新问题")
        self.assertEqual(events[0]["translated"], "EN<新问题>")

    def test_skipped_wrapper_only_and_failure(self):
        tr, fake, _tracker = self.make()
        body = {"messages": [{"role": "user", "content": "plain english prompt"}]}
        tr.transform(body)
        st = self.state()
        self.assertEqual(st["last_input"]["status"], "skipped")
        self.assertEqual(fake.calls, [])
        self.assertEqual([e["kind"] for e in self.events()], ["input"])
        self.assertEqual(self.events()[-1]["status"], "skipped")

        # Wrapper-only current message must not create a new event.
        body2 = {"messages": [{"role": "user", "content": "<system-reminder>中文提醒</system-reminder>"}]}
        tr.transform(body2)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.state()["last_input"]["status"], "skipped")

        # Translator failure records fail status.
        tr2, _fake2, _tracker2 = self.make(fail=True)
        body3 = {"messages": [{"role": "user", "content": "中文失败"}]}
        tr2.transform(body3)
        st = self.state()
        self.assertEqual(st["last_input"]["status"], "fail")
        self.assertEqual(self.events()[-1]["status"], "fail")

    def test_cache_hit_flag(self):
        tr, fake, _tracker = self.make(mapping={("zh2en", "缓存问题"): "Cached question"})
        tr.transform({"messages": [{"role": "user", "content": "缓存问题"}]})
        self.assertFalse(self.state()["last_input"]["cached"])
        tr.transform({"messages": [{"role": "user", "content": "缓存问题"}]})
        self.assertTrue(self.state()["last_input"]["cached"])
        self.assertEqual(len(fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
