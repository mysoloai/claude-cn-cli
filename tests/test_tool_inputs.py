import copy
import json
import unittest

from _fakes import FakeTranslator
from backend.cache import TranslationCache
from backend.tool_inputs import (
    is_translatable_tool,
    translate_ask_user_question_input,
    translate_exit_plan_mode_input,
    translate_markdown_en2zh,
    translate_tool_input,
)
from backend.translator import CachedTranslator


def make(mapping=None, fail=False):
    fake = FakeTranslator(mapping=mapping, fail=fail)
    cached = CachedTranslator(fake, TranslationCache(None))
    return fake, cached


class AskUserQuestionInputTest(unittest.TestCase):
    def sample(self):
        return {
            "questions": [
                {
                    "question": "Which mode should we use?",
                    "header": "Mode",
                    "multiSelect": False,
                    "options": [
                        {"label": "Fast mode", "description": "Start right away"},
                        {"label": "Expert mode", "description": "Full checklist"},
                    ],
                },
                {
                    "question": "这是中文问题？",
                    "header": "其他",
                    "multiSelect": True,
                    "options": [
                        {"label": "保留中文", "description": "不需要翻译"},
                        {"label": "Extra", "description": "  padded  "},
                    ],
                },
            ],
            "extra": {"keep": True},
        }

    def test_translates_only_english_user_facing_fields(self):
        obj = self.sample()
        snapshot = copy.deepcopy(obj)
        fake, cached = make()
        out, changed = translate_ask_user_question_input(obj, cached)
        self.assertTrue(changed)
        self.assertEqual(obj, snapshot)  # input not mutated
        q0 = out["questions"][0]
        self.assertEqual(q0["question"], "ZH<Which mode should we use?>")
        self.assertEqual(q0["header"], "ZH<Mode>")
        self.assertFalse(q0["multiSelect"])
        self.assertEqual(q0["options"][0]["label"], "ZH<Fast mode>")
        self.assertEqual(q0["options"][0]["description"], "ZH<Start right away>")
        self.assertEqual(q0["options"][1]["label"], "ZH<Expert mode>")
        self.assertEqual(q0["options"][1]["description"], "ZH<Full checklist>")
        q1 = out["questions"][1]
        self.assertEqual(q1["question"], "这是中文问题？")
        self.assertEqual(q1["header"], "其他")
        self.assertTrue(q1["multiSelect"])
        self.assertEqual(q1["options"][0]["label"], "保留中文")
        self.assertEqual(q1["options"][0]["description"], "不需要翻译")
        self.assertEqual(q1["options"][1]["label"], "ZH<Extra>")
        self.assertEqual(q1["options"][1]["description"], "  ZH<padded>  ")
        self.assertEqual(out["extra"], {"keep": True})
        # One batched call, Chinese strings never sent.
        self.assertEqual(len(fake.batch_calls), 1)
        direction, sent = fake.batch_calls[0]
        self.assertEqual(direction, "en2zh")
        self.assertEqual(
            sent,
            [
                "Which mode should we use?",
                "Mode",
                "Fast mode",
                "Start right away",
                "Expert mode",
                "Full checklist",
                "Extra",
                "padded",
            ],
        )
        self.assertEqual(fake.calls, [])

    def test_already_chinese_makes_no_call(self):
        obj = {"questions": [{"question": "中文问题", "header": "标题", "options": [{"label": "选项", "description": "说明"}]}]}
        fake, cached = make()
        out, changed = translate_ask_user_question_input(obj, cached)
        self.assertFalse(changed)
        self.assertEqual(out, obj)
        self.assertEqual(fake.batch_calls, [])

    def test_failure_falls_back_to_original(self):
        obj = self.sample()
        fake, cached = make(fail=True)
        out, changed = translate_ask_user_question_input(obj, cached)
        self.assertFalse(changed)
        self.assertEqual(out, obj)
        self.assertEqual(len(fake.batch_calls), 1)

    def test_malformed_shape_passthrough(self):
        fake, cached = make()
        self.assertEqual(translate_ask_user_question_input("x", cached), ("x", False))
        obj = {"questions": "nope"}
        self.assertEqual(translate_ask_user_question_input(obj, cached), (obj, False))
        self.assertEqual(fake.batch_calls, [])

    def test_empty_strings_preserved(self):
        obj = {"questions": [{"question": "Ask me", "header": "", "options": [{"label": "Yes", "description": ""}]}]}
        fake, cached = make()
        out, changed = translate_ask_user_question_input(obj, cached)
        self.assertTrue(changed)
        self.assertEqual(out["questions"][0]["question"], "ZH<Ask me>")
        self.assertEqual(out["questions"][0]["header"], "")
        self.assertEqual(out["questions"][0]["options"][0]["label"], "ZH<Yes>")
        self.assertEqual(out["questions"][0]["options"][0]["description"], "")


    def test_long_inputs_split_into_batches_preserving_order(self):
        descs = [f"Description number {i} " + ("word " * 220) for i in range(8)]
        questions = []
        for qn in range(2):
            options = []
            for oi in range(4):
                idx = qn * 4 + oi
                options.append({"label": f"Label {idx}", "description": descs[idx]})
            questions.append({"question": f"Question {qn}?", "header": f"H{qn}", "options": options})
        obj = {"questions": questions}
        fake, cached = make()
        out, changed = translate_ask_user_question_input(obj, cached)
        self.assertTrue(changed)
        self.assertGreaterEqual(len(fake.batch_calls), 2)
        self.assertTrue(all(0 < len(batch) for _, batch in fake.batch_calls))
        total_sent = sum(len(batch) for _, batch in fake.batch_calls)
        self.assertEqual(total_sent, 4 + 8 + 8)  # headers/questions + labels + descriptions
        for qn in range(2):
            q = out["questions"][qn]
            self.assertEqual(q["question"], f"ZH<Question {qn}?>")
            self.assertEqual(q["header"], f"ZH<H{qn}>")
            for oi in range(4):
                idx = qn * 4 + oi
                opt = q["options"][oi]
                self.assertEqual(opt["label"], f"ZH<Label {idx}>")
                self.assertTrue(opt["description"].startswith(f"ZH<Description number {idx} "))


class ExitPlanModeInputTest(unittest.TestCase):
    def test_plan_prose_translated_code_preserved(self):
        plan = "## Plan\n\nFix the bug in `config.py`.\n\n```python\nprint('hello')\n```\n\nThen run tests.\n"
        obj = {"plan": plan, "planFilePath": "/tmp/plan.md"}
        fake, cached = make()
        out, changed = translate_exit_plan_mode_input(obj, cached)
        self.assertTrue(changed)
        self.assertEqual(out["planFilePath"], "/tmp/plan.md")
        self.assertIn("```python\nprint('hello')\n```", out["plan"])
        self.assertNotIn("ZH<print", out["plan"])
        self.assertIn("ZH<## Plan", out["plan"])
        self.assertIn("ZH<Then run tests.>", out["plan"])
        self.assertEqual(len(fake.batch_calls), 1)
        sent = fake.batch_calls[0][1]
        self.assertEqual(len(sent), 2)
        self.assertNotIn("print('hello')", "".join(sent))

    def test_chinese_plan_unchanged(self):
        obj = {"plan": "## 计划\n\n修复 `config.py`。\n", "planFilePath": "x"}
        fake, cached = make()
        out, changed = translate_exit_plan_mode_input(obj, cached)
        self.assertFalse(changed)
        self.assertEqual(out, obj)
        self.assertEqual(fake.batch_calls, [])

    def test_markdown_helper_code_only(self):
        text = "```js\nconst x = 1;\n```\n"
        fake, cached = make()
        out, changed = translate_markdown_en2zh(text, cached)
        self.assertEqual(out, text)
        self.assertFalse(changed)
        self.assertEqual(fake.batch_calls, [])


class DispatchTest(unittest.TestCase):
    def test_is_translatable_tool(self):
        self.assertTrue(is_translatable_tool("AskUserQuestion"))
        self.assertTrue(is_translatable_tool("ExitPlanMode"))
        self.assertFalse(is_translatable_tool("AskFollowupQuestion"))
        self.assertFalse(is_translatable_tool("Bash"))
        self.assertFalse(is_translatable_tool(None))
        self.assertFalse(is_translatable_tool(123))

    def test_unknown_tool_untouched(self):
        fake, cached = make()
        obj = {"command": "echo hello"}
        out, changed = translate_tool_input("Bash", obj, cached)
        self.assertEqual(out, obj)
        self.assertFalse(changed)
        self.assertEqual(fake.batch_calls, [])


if __name__ == "__main__":
    unittest.main()
