import base64
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from backend import config
from backend.statusline import format_badge, read_state, run_statusline

ROOT = Path(__file__).resolve().parent.parent
BIN_ADMIN = ROOT / "bin" / "claude-cn"


def badge_for(inp=None, out=None):
    return format_badge({"last_input": inp, "last_output": out})


class BadgeFormatTest(unittest.TestCase):
    def test_idle(self):
        self.assertIn("等待翻译", format_badge(None))
        self.assertIn("等待翻译", format_badge({}))

    def test_input_ok_and_output_streaming(self):
        text = badge_for(
            {
                "status": "ok",
                "original_chars": 24,
                "translated_preview": "Fix the bug in config.py",
                "cached": False,
            },
            {"status": "streaming", "segments": 2},
        )
        self.assertIn("中→英 ✓ 24字", text)
        self.assertIn('→ "Fix the bug in config.py"', text)
        self.assertIn("英→中 ⟳ 2 段", text)

    def test_cached_marker(self):
        text = badge_for(
            {"status": "ok", "original_chars": 2, "translated_preview": "Hello", "cached": True},
            None,
        )
        self.assertIn("(缓存)", text)

    def test_all_statuses(self):
        self.assertIn("未检测到可译中文", badge_for({"status": "skipped"}, None))
        self.assertIn("失败，已回退原文", badge_for({"status": "fail"}, None))
        self.assertIn("英→中 ✓ 3 段", badge_for(None, {"status": "ok", "segments": 3, "latency_ms": 1234.4}))
        self.assertIn("1234ms", badge_for(None, {"status": "ok", "segments": 3, "latency_ms": 1234.4}))
        self.assertIn("无需翻译", badge_for(None, {"status": "noop"}))
        self.assertIn("部分回退", badge_for(None, {"status": "partial", "segments": 2}))
        self.assertIn("英→中 ✗", badge_for(None, {"status": "fail"}))


class StatuslineStateAndWrapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()

    def write_state(self, name, data, mtime=None):
        p = self.state_dir / name
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def test_explicit_state_file_and_latest_fallback(self):
        now = time.time()
        p1 = self.write_state(
            "session-a.json",
            {"last_input": {"status": "ok", "original_chars": 2, "translated_preview": "Hello"}},
            mtime=now - 100,
        )
        p2 = self.write_state(
            "session-b.json",
            {"last_input": {"status": "ok", "original_chars": 2, "translated_preview": "World"}},
            mtime=now - 10,
        )
        # Stale files (>30min) are ignored for the no-env fallback path.
        self.write_state(
            "session-stale.json",
            {"last_input": {"status": "ok", "original_chars": 2, "translated_preview": "Stale"}},
            mtime=now - 7200,
        )
        env = {"CLAUDE_CN_STATE_DIR": str(self.state_dir)}
        state = read_state(env)
        self.assertEqual(state["last_input"]["translated_preview"], "World")
        env2 = {"CLAUDE_CN_STATE_DIR": str(self.state_dir), "CLAUDE_CN_STATE_FILE": str(p1)}
        self.assertEqual(read_state(env2)["last_input"]["translated_preview"], "Hello")
        env3 = {"CLAUDE_CN_STATE_DIR": str(self.state_dir), "CLAUDE_CN_STATE_FILE": str(self.root / "missing.json")}
        self.assertIsNone(read_state(env3))
        self.assertIsNone(read_state({"CLAUDE_CN_STATE_DIR": str(self.root / "empty")}))
        _ = p2

    def test_run_statusline_wraps_original_command(self):
        state_file = self.write_state(
            "session-x.json",
            {
                "last_input": {"status": "ok", "original_chars": 5, "translated_preview": "Hello world"},
                "last_output": {"status": "ok", "segments": 2, "latency_ms": 800},
            },
        )
        script = self.root / "orig_statusline.py"
        script.write_text(
            "import json, sys\n"
            "data = json.load(sys.stdin)\n"
            "print('ORIG:' + data['model']['display_name'])\n",
            encoding="utf-8",
        )
        cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
        b64 = base64.b64encode(cmd.encode("utf-8")).decode("ascii")
        stdin_text = json.dumps({"model": {"display_name": "deepseek-chat"}})
        env = dict(os.environ, CLAUDE_CN_STATE_FILE=str(state_file))
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = run_statusline(b64)
        self.assertEqual(rc, 0)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("中→英 ✓", lines[0])
        self.assertIn("英→中 ✓ 2 段 800ms", lines[0])
        self.assertEqual(lines[1], "ORIG:deepseek-chat")

    def test_run_statusline_without_wrap_ignores_recursive_wrap(self):
        state_file = self.write_state(
            "session-r.json",
            {"last_input": {"status": "skipped"}},
        )
        recursive_cmd = "claude-cn statusline --wrap-b64 abcdef"
        b64 = base64.b64encode(recursive_cmd.encode()).decode("ascii")
        env = dict(os.environ, CLAUDE_CN_STATE_FILE=str(state_file))
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(sys, "stdin", io.StringIO("{}")):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = run_statusline(b64)
        self.assertEqual(rc, 0)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("未检测到可译中文", lines[0])

    def test_cli_statusline_subcommand(self):
        state_file = self.write_state(
            "session-c.json",
            {"last_input": {"status": "ok", "original_chars": 3, "translated_preview": "Test"}},
        )
        env = dict(os.environ, CLAUDE_CN_STATE_FILE=str(state_file))
        r = subprocess.run(
            [sys.executable, str(BIN_ADMIN), "statusline"],
            input="{}",
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('中→英 ✓ 3字 → "Test"', r.stdout)


class StatuslineConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.claude_dir = self.root / "claude"
        self.claude_dir.mkdir()
        self.env = {
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "HOME": str(self.root / "home"),
        }
        (self.root / "home").mkdir()

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_resolve_statusline_precedence(self):
        user_sl = {"type": "command", "command": "echo user", "refreshInterval": 300}
        project_sl = {"type": "command", "command": "echo project"}
        cli_sl = {"type": "command", "command": "echo cli"}
        managed_sl = {"type": "command", "command": "echo managed"}
        self.write(self.claude_dir / "settings.json", {"env": {}, "statusLine": user_sl})
        self.write(self.cwd / ".claude" / "settings.json", {"statusLine": project_sl})
        self.assertEqual(config.resolve_claude_statusline(None, self.env, self.cwd), project_sl)
        args = ["--settings", json.dumps({"statusLine": cli_sl})]
        self.assertEqual(config.resolve_claude_statusline(args, self.env, self.cwd), cli_sl)
        # A later --settings without statusLine replaces the earlier flag source.
        args2 = args + ["--settings", json.dumps({"cleanupPeriodDays": 30})]
        self.assertEqual(config.resolve_claude_statusline(args2, self.env, self.cwd), project_sl)
        managed = self.root / "managed.json"
        managed.write_text(json.dumps({"statusLine": managed_sl}), encoding="utf-8")
        env2 = dict(self.env, CLAUDE_CN_MANAGED_SETTINGS=str(managed))
        self.assertEqual(config.resolve_claude_statusline(args, env2, self.cwd), managed_sl)
        other_cwd = self.root / "other"
        other_cwd.mkdir()
        self.assertIsNone(
            config.resolve_claude_statusline(None, {"CLAUDE_CONFIG_DIR": str(self.root / "none")}, other_cwd)
        )

    def test_build_statusline_setting(self):
        s = config.build_statusline_setting(None, "/path/to/claude-cn")
        self.assertEqual(s, {"type": "command", "command": "/path/to/claude-cn statusline", "refreshInterval": 300})
        existing = {"type": "command", "command": "echo 'x' | jq .", "refreshInterval": 300, "padding": 1}
        wrapped = config.build_statusline_setting(existing, "/path with space/claude-cn")
        self.assertIn("--wrap-b64 ", wrapped["command"])
        self.assertEqual(wrapped["refreshInterval"], 300)
        self.assertEqual(wrapped["padding"], 1)
        b64 = wrapped["command"].split("--wrap-b64 ", 1)[1]
        self.assertEqual(base64.b64decode(b64).decode(), "echo 'x' | jq .")
        self.assertIsNone(config.build_statusline_setting({"type": "static", "content": "x"}, "/bin/claude-cn"))
        self.assertIsNone(config.build_statusline_setting({"type": "command", "command": ""}, "/bin/claude-cn"))
        self.assertIsNone(config.build_statusline_setting(None, None))
        # Already wrapped: keep unchanged to avoid recursion.
        self.assertEqual(config.build_statusline_setting(wrapped, "/other/claude-cn"), wrapped)

    def test_build_args_merges_extra_settings(self):
        extra = {"statusLine": {"type": "command", "command": "/bin/claude-cn statusline", "refreshInterval": 300}}
        out = config.build_claude_args_with_proxy_settings(["-p", "hi"], "http://127.0.0.1:1234", extra_settings=extra)
        data = json.loads(out[-1])
        self.assertEqual(data["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1234")
        self.assertEqual(data["statusLine"], extra["statusLine"])

        user = {"env": {"FOO": "bar"}, "statusLine": {"type": "command", "command": "echo old"}, "permissions": {"allow": ["Bash(ls:*)"]}}
        args = ["-p", "hi", "--settings", json.dumps(user)]
        out = config.build_claude_args_with_proxy_settings(args, "http://127.0.0.1:1234", extra_settings=extra)
        data = json.loads(out[out.index("--settings") + 1])
        self.assertEqual(data["env"]["FOO"], "bar")
        self.assertEqual(data["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1234")
        self.assertEqual(data["statusLine"], extra["statusLine"])
        self.assertEqual(data["permissions"], user["permissions"])

        out = config.build_claude_args_with_proxy_settings(
            ["-p", "hi", "--settings", "/nonexistent/settings.json"],
            "http://127.0.0.1:1234",
            extra_settings=extra,
        )
        our_data = json.loads(out[out.index("--settings") + 1])
        self.assertEqual(our_data["statusLine"], extra["statusLine"])
        self.assertEqual(out[-2:], ["--settings", "/nonexistent/settings.json"])


if __name__ == "__main__":
    unittest.main()
