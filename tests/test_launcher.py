import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from backend import config
from backend.launcher import find_claude_binary, run_wrapper

FAKE_CLAUDE = """#!{python}
import json, os, sys, urllib.request
out = {{
    "args": sys.argv[1:],
    "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
    "original": os.environ.get("CLAUDE_CN_ORIGINAL_BASE_URL"),
    "active": os.environ.get("CLAUDE_CN_ACTIVE"),
    "state_file": os.environ.get("CLAUDE_CN_STATE_FILE"),
    "state_exists": bool(os.environ.get("CLAUDE_CN_STATE_FILE") and os.path.exists(os.environ["CLAUDE_CN_STATE_FILE"])),
}}
if os.environ.get("FAKE_CHECK_HEALTH") == "1":
    with urllib.request.urlopen(out["base_url"] + "/__claude_cn_health", timeout=5) as r:
        out["health"] = json.loads(r.read())
with open(os.environ["FAKE_OUT"], "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False)
sys.exit(int(os.environ.get("FAKE_RC", "0")))
"""


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.claude_cfg = self.root / "claude"
        self.claude_cfg.mkdir()
        (self.claude_cfg / "settings.json").write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8890",
                        "ANTHROPIC_AUTH_TOKEN": "test-token",
                    }
                }
            ),
            encoding="utf-8",
        )
        self.fake = self.root / "fake-claude"
        self.fake.write_text(FAKE_CLAUDE.format(python=sys.executable), encoding="utf-8")
        self.fake.chmod(0o755)
        self.out = self.root / "out.json"
        self.env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLAUDE_CONFIG_DIR": str(self.claude_cfg),
            "CLAUDE_CN_CONFIG_DIR": str(self.root / "cn-config"),
            "CLAUDE_CN_CACHE_DIR": str(self.root / "cn-cache"),
            "CLAUDE_CN_CLAUDE_BIN": str(self.fake),
            "FAKE_OUT": str(self.out),
            "FAKE_CHECK_HEALTH": "1",
            "FAKE_RC": "0",
            "DEEPSEEK_API_KEY": "test-key",
        }

    def read_out(self):
        return json.loads(self.out.read_text(encoding="utf-8"))

    def test_wrapper_injects_proxy_settings_and_preserves_args(self):
        env = dict(self.env, FAKE_RC="7")
        args = ["-p", "你好", "--model", "opus"]
        rc = run_wrapper(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 7)
        out = self.read_out()
        self.assertEqual(out["args"][:4], args)
        self.assertEqual(out["args"][4], "--settings")
        settings = json.loads(out["args"][5])
        self.assertEqual(settings["env"]["ANTHROPIC_BASE_URL"], out["base_url"])
        self.assertTrue(out["base_url"].startswith("http://127.0.0.1:"))
        self.assertEqual(out["original"], "http://127.0.0.1:8890")
        self.assertEqual(out["active"], "1")
        self.assertEqual(out["health"], {"ok": True, "service": "claude-cn-cli"})
        # statusLine plugin injected (no existing user statusline in fixture).
        sl = settings["statusLine"]
        self.assertEqual(sl["type"], "command")
        self.assertIn(" statusline", sl["command"])
        self.assertEqual(sl["refreshInterval"], 300)
        self.assertTrue(out["state_file"])
        self.assertTrue(out["state_exists"])


    def test_wraps_existing_statusline_preserving_command_and_options(self):
        import base64

        settings_file = self.claude_cfg / "settings.json"
        settings_file.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8890",
                        "ANTHROPIC_AUTH_TOKEN": "test-token",
                    },
                    "statusLine": {
                        "type": "command",
                        "command": "echo 'ORIGINAL STATUS'",
                        "refreshInterval": 250,
                        "padding": 1,
                    },
                    "permissions": {"allow": ["Bash(ls:*)"]},
                }
            ),
            encoding="utf-8",
        )
        env = dict(self.env)
        env.pop("FAKE_CHECK_HEALTH")
        rc = run_wrapper(["-p", "hi"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        out = self.read_out()
        settings = json.loads(out["args"][out["args"].index("--settings") + 1])
        sl = settings["statusLine"]
        self.assertIn("statusline --wrap-b64 ", sl["command"])
        self.assertEqual(sl["refreshInterval"], 250)
        self.assertEqual(sl["padding"], 1)
        b64 = sl["command"].split("--wrap-b64 ", 1)[1]
        self.assertEqual(base64.b64decode(b64).decode("utf-8"), "echo 'ORIGINAL STATUS'")
        self.assertEqual(settings["env"]["ANTHROPIC_BASE_URL"], out["base_url"])
        self.assertNotIn("permissions", settings)

    def test_disabled_launches_direct_untouched(self):
        env = dict(self.env, CLAUDE_CN_DISABLE="1")
        env.pop("FAKE_CHECK_HEALTH")
        args = ["--version"]
        rc = run_wrapper(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        out = self.read_out()
        self.assertEqual(out["args"], args)
        self.assertIsNone(out["base_url"])
        self.assertIsNone(out["original"])
        self.assertIsNone(out["active"])

    def test_events_disable_env_skips_event_log(self):
        env = dict(self.env, CLAUDE_CN_EVENTS_DISABLE="1")
        env.pop("FAKE_CHECK_HEALTH")
        rc = run_wrapper(["-p", "hi"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        cache_dir = Path(env["CLAUDE_CN_CACHE_DIR"])
        self.assertFalse((cache_dir / "events.jsonl").exists())

    def test_statusline_disable_env(self):
        env = dict(self.env, CLAUDE_CN_STATUSLINE_DISABLE="1")
        env.pop("FAKE_CHECK_HEALTH")
        rc = run_wrapper(["-p", "hi"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        out = self.read_out()
        settings = json.loads(out["args"][out["args"].index("--settings") + 1])
        self.assertNotIn("statusLine", settings)

    def test_nested_reuses_outer_proxy(self):
        env = dict(self.env, CLAUDE_CN_ACTIVE="1", ANTHROPIC_BASE_URL="http://127.0.0.1:19999")
        env["CLAUDE_CN_ORIGINAL_BASE_URL"] = "http://127.0.0.1:8890"
        env.pop("FAKE_CHECK_HEALTH")
        rc = run_wrapper(["-p", "hi"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        out = self.read_out()
        self.assertEqual(out["args"][:2], ["-p", "hi"])
        self.assertEqual(out["args"][2], "--settings")
        settings = json.loads(out["args"][3])
        self.assertEqual(settings["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:19999")
        self.assertEqual(out["base_url"], "http://127.0.0.1:19999")
        self.assertEqual(out["original"], "http://127.0.0.1:8890")

    def test_invalid_config_falls_back_to_direct(self):
        cfg_dir = self.root / "cn-config"
        cfg_dir.mkdir()
        (cfg_dir / "config.json").write_text("{bad json", encoding="utf-8")
        env = dict(self.env)
        env.pop("FAKE_CHECK_HEALTH")
        warn = io.StringIO()
        rc = run_wrapper(["--version"], env=env, warn_stream=warn, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        self.assertIn("配置无效", warn.getvalue())
        out = self.read_out()
        self.assertEqual(out["args"], ["--version"])
        self.assertIsNone(out["base_url"])

    def test_claude_not_found(self):
        env = dict(self.env)
        env.pop("CLAUDE_CN_CLAUDE_BIN")
        env["PATH"] = str(self.root / "empty-bin")
        (self.root / "empty-bin").mkdir()
        warn = io.StringIO()
        rc = run_wrapper([], env=env, warn_stream=warn)
        self.assertEqual(rc, 127)
        self.assertIn("未找到 claude", warn.getvalue())

    def test_find_claude_skips_self_wrapper(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        fake_self = bindir / "claude-cn-cli"
        fake_self.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_self.chmod(0o755)
        (bindir / "claude").symlink_to(fake_self)
        real_dir = self.root / "realbin"
        real_dir.mkdir()
        real_claude = real_dir / "claude"
        real_claude.write_text("#!/bin/sh\necho real\n", encoding="utf-8")
        real_claude.chmod(0o755)
        env = {"PATH": f"{bindir}{os.pathsep}{real_dir}"}
        self.assertEqual(find_claude_binary(env), str(real_claude))

    def test_missing_key_warns_but_still_runs(self):
        env = dict(self.env)
        env["CLAUDE_CN_PROVIDER"] = "openai"
        env.pop("CLAUDE_CN_CLAUDE_BIN")
        bin_dir = self.root / "bin2"
        bin_dir.mkdir()
        (bin_dir / "claude").symlink_to(self.fake)
        env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        env.pop("FAKE_CHECK_HEALTH")
        # Clear token env/settings fallback so no key is found for openai provider.
        env.pop("OPENAI_API_KEY", None)
        warn = io.StringIO()
        rc = run_wrapper(["--version"], env=env, warn_stream=warn, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(rc, 0)
        self.assertIn("未找到翻译模型凭证", warn.getvalue())


if __name__ == "__main__":
    unittest.main()
