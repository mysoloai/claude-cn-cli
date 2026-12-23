import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _fakes import MockServer

ROOT = Path(__file__).resolve().parent.parent
BIN_ADMIN = ROOT / "bin" / "claude-cn"
BIN_WRAPPER = ROOT / "bin" / "claude-cn-cli"


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "home").mkdir()
        (self.root / "claude").mkdir()
        self.env = {
            "HOME": str(self.root / "home"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CLAUDE_CN_CONFIG_DIR": str(self.root / "cn-config"),
            "CLAUDE_CN_CACHE_DIR": str(self.root / "cn-cache"),
        }

    def run_admin(self, args):
        return subprocess.run(
            [sys.executable, str(BIN_ADMIN)] + args,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def parse_json_output(self, text):
        start = text.find("{")
        self.assertGreaterEqual(start, 0, text)
        return json.loads(text[start:])

    def test_version_and_help(self):
        r = self.run_admin(["--version"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("claude-cn-cli 0.4.0", r.stdout)
        r = self.run_admin(["--help"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("config", r.stdout)
        self.assertIn("dashboard", r.stdout)
        self.assertIn("statusline", r.stdout)

    def test_config_init_show_set_and_mask(self):
        r = self.run_admin(["config", "init"])
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg_file = self.root / "cn-config" / "config.json"
        self.assertTrue(cfg_file.exists())
        mode = stat.S_IMODE(cfg_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

        r = self.run_admin(["config", "show"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = self.parse_json_output(r.stdout)
        self.assertEqual(data["effective"]["translator"]["provider"], "deepseek")
        self.assertEqual(data["effective"]["translator"]["model"], "deepseek-chat")
        self.assertEqual(data["effective"]["translator"]["base_url"], "https://api.deepseek.com/v1")

        r = self.run_admin(["config", "set", "provider", "deepseek"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = self.parse_json_output(r.stdout)
        self.assertEqual(data["effective"]["translator"]["provider"], "deepseek")
        self.assertEqual(data["effective"]["translator"]["model"], "deepseek-chat")
        self.assertEqual(data["effective"]["translator"]["api_style"], "openai")
        self.assertEqual(data["effective"]["translator"]["base_url"], "https://api.deepseek.com/v1")

        r = self.run_admin(["config", "set", "model", "deepseek-reasoner"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_admin(["config", "set", "api_key", "sk-secret"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("sk-secret", r.stdout)
        data = self.parse_json_output(r.stdout)
        self.assertEqual(data["effective"]["translator"]["api_key"], "***")
        self.assertTrue(data["translator_api_key_present"])

        r = self.run_admin(["config", "set", "translate_output", "false"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = self.parse_json_output(r.stdout)
        self.assertFalse(data["effective"]["translate_output"])

        # Switching provider clears stale literal api_key (and preset-dependent fields).
        r = self.run_admin(["config", "set", "provider", "openai"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = self.parse_json_output(r.stdout)
        self.assertEqual(data["effective"]["translator"]["provider"], "openai")
        self.assertEqual(data["effective"]["translator"]["model"], "gpt-4o-mini")
        self.assertEqual(data["effective"]["translator"]["api_key"], "")
        self.assertFalse(data["translator_api_key_present"])

        r = self.run_admin(["config", "set", "enabled", "nope"])
        self.assertEqual(r.returncode, 2)

    def test_config_set_custom_validation(self):
        self.run_admin(["config", "init"])
        r = self.run_admin(["config", "set", "provider", "custom"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("配置无效", r.stderr)
        r = self.run_admin(["config", "set", "base_url", "http://127.0.0.1:11434/v1"])
        self.assertEqual(r.returncode, 1)
        r = self.run_admin(["config", "set", "model", "qwen2.5:7b"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = self.parse_json_output(r.stdout)
        self.assertEqual(data["effective"]["translator"]["provider"], "custom")
        self.assertEqual(data["effective"]["translator"]["api_style"], "openai")

    def test_translate_live_via_openai_compatible_mock(self):
        srv = MockServer(
            lambda rec: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "Hello world"}}]}),
            )
        )
        self.addCleanup(srv.close)
        self.run_admin(["config", "init"])
        self.run_admin(["config", "set", "provider", "custom"])
        self.run_admin(["config", "set", "base_url", srv.url + "/v1"])
        self.run_admin(["config", "set", "model", "mock-model"])
        self.run_admin(["config", "set", "api_key_env", ""])
        r = self.run_admin(["translate", "--to", "en", "你好，世界"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "Hello world")
        self.assertEqual(srv.records[0]["path"], "/v1/chat/completions")
        self.assertEqual(srv.records[0]["json"]["model"], "mock-model")
        self.assertEqual(srv.records[0]["json"]["messages"][1]["content"], "你好，世界")

        r = self.run_admin(["translate", "--to", "zh", "--json", "Hello world"])
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertEqual(payload["translation"], "Hello world")
        self.assertEqual(payload["direction"], "en2zh")
        self.assertEqual(payload["provider"], "custom")

    def test_doctor_no_network(self):
        claude_bin = self.root / "claude-bin"
        claude_bin.write_text("#!/bin/sh\necho '2.1.346 (Claude Code)'\n", encoding="utf-8")
        claude_bin.chmod(0o755)
        self.env["CLAUDE_CN_CLAUDE_BIN"] = str(claude_bin)
        self.env["DEEPSEEK_API_KEY"] = "test-token"
        r = self.run_admin(["doctor", "--no-network"])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("claude-cn-cli", r.stdout)
        self.assertIn("2.1.346", r.stdout)
        self.assertIn("deepseek", r.stdout)
        self.assertIn("deepseek-chat", r.stdout)
        self.assertIn("结果：OK", r.stdout)

    def test_wrapper_help_and_version_passthrough_with_fake_claude(self):
        fake_dir = self.root / "fakebin"
        fake_dir.mkdir()
        fake = fake_dir / "claude"
        fake.write_text(
            f"#!{sys.executable}\nimport sys\nprint('FAKE_CLAUDE', ' '.join(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        env = dict(self.env, PATH=f"{fake_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:8890"
        env["ANTHROPIC_AUTH_TOKEN"] = "test-token"
        r = subprocess.run(
            [sys.executable, str(BIN_WRAPPER), "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("FAKE_CLAUDE --version --settings", r.stdout)
        # Disabled mode passes arguments byte-for-byte.
        env["CLAUDE_CN_DISABLE"] = "1"
        r = subprocess.run(
            [sys.executable, str(BIN_WRAPPER), "--version", "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "FAKE_CLAUDE --version --help")


if __name__ == "__main__":
    unittest.main()
