import json
import os
import tempfile
import unittest
from pathlib import Path

from backend import config


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {
            "CLAUDE_CN_CONFIG_DIR": str(self.root / "config"),
            "CLAUDE_CN_CACHE_DIR": str(self.root / "cache"),
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "HOME": str(self.root / "home"),
        }
        (self.root / "home").mkdir(parents=True, exist_ok=True)
        (self.root / "claude").mkdir(parents=True, exist_ok=True)
        (self.root / "work").mkdir(parents=True, exist_ok=True)

    def write_config(self, data):
        p = config.config_path(self.env)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_defaults(self):
        cfg = config.load_effective_config(env=self.env)
        t = cfg["translator"]
        self.assertEqual(t["provider"], "deepseek")
        self.assertEqual(t["model"], "deepseek-chat")
        self.assertEqual(t["api_style"], "openai")
        self.assertEqual(t["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(t["auth_header"], "bearer")
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["translate_input"])
        self.assertTrue(cfg["translate_output"])
        self.assertIn("deepseek:deepseek-chat:", t["namespace"])

    def test_provider_presets_and_file_overrides(self):
        self.write_config({"translator": {"provider": "deepseek"}})
        cfg = config.load_effective_config(env=self.env)
        self.assertEqual(cfg["translator"]["model"], "deepseek-chat")
        self.assertEqual(cfg["translator"]["api_style"], "openai")
        self.assertEqual(cfg["translator"]["base_url"], "https://api.deepseek.com/v1")

        self.write_config({"translator": {"provider": "deepseek", "model": "deepseek-reasoner"}})
        cfg = config.load_effective_config(env=self.env)
        self.assertEqual(cfg["translator"]["model"], "deepseek-reasoner")

    def test_siliconflow_preset(self):
        self.write_config({"translator": {"provider": "siliconflow"}})
        cfg = config.load_effective_config(env=self.env)
        t = cfg["translator"]
        self.assertEqual(t["provider"], "siliconflow")
        self.assertEqual(t["model"], "Qwen/Qwen2.5-7B-Instruct")
        self.assertEqual(t["api_style"], "openai")
        self.assertEqual(t["base_url"], "https://api.siliconflow.cn/v1")
        self.assertEqual(t["api_key_env"], "SILICONFLOW_API_KEY")
        self.assertEqual(t["auth_header"], "bearer")
        self.assertIn("siliconflow:Qwen/Qwen2.5-7B-Instruct:", t["namespace"])
        self.assertEqual(
            config.resolve_api_key(t, env=dict(self.env, SILICONFLOW_API_KEY="sf-key")),
            "sf-key",
        )
        # Model and international base_url are user-overridable.
        self.write_config(
            {
                "translator": {
                    "provider": "siliconflow",
                    "model": "deepseek-ai/DeepSeek-V3",
                    "base_url": "https://api.siliconflow.com/v1",
                }
            }
        )
        cfg = config.load_effective_config(env=self.env)
        self.assertEqual(cfg["translator"]["model"], "deepseek-ai/DeepSeek-V3")
        self.assertEqual(cfg["translator"]["base_url"], "https://api.siliconflow.com/v1")

    def test_env_provider_switch_clears_stale_file_overrides(self):
        self.write_config({"translator": {"provider": "openai", "model": "custom-model", "base_url": "http://x"}})
        env = dict(self.env, CLAUDE_CN_PROVIDER="deepseek")
        cfg = config.load_effective_config(env=env)
        self.assertEqual(cfg["translator"]["provider"], "deepseek")
        self.assertEqual(cfg["translator"]["model"], "deepseek-chat")
        self.assertEqual(cfg["translator"]["base_url"], "https://api.deepseek.com/v1")
        env["CLAUDE_CN_MODEL"] = "deepseek-reasoner"
        cfg = config.load_effective_config(env=env)
        self.assertEqual(cfg["translator"]["model"], "deepseek-reasoner")

    def test_env_disable_and_flags(self):
        env = dict(self.env, CLAUDE_CN_DISABLE="1", CLAUDE_CN_DEBUG="true", CLAUDE_CN_TRANSLATE_OUTPUT="0")
        cfg = config.load_effective_config(env=env)
        self.assertFalse(cfg["enabled"])
        self.assertTrue(cfg["debug"])
        self.assertFalse(cfg["translate_output"])

    def test_custom_requires_base_url_and_model(self):
        self.write_config({"translator": {"provider": "custom"}})
        with self.assertRaises(config.ConfigError):
            config.load_effective_config(env=self.env)
        self.write_config({"translator": {"provider": "custom", "base_url": "http://localhost:11434/v1", "model": "qwen"}})
        cfg = config.load_effective_config(env=self.env)
        self.assertEqual(cfg["translator"]["api_style"], "openai")
        self.assertEqual(cfg["translator"]["base_url"], "http://localhost:11434/v1")
        self.assertEqual(cfg["translator"]["auth_header"], "bearer")
        self.write_config({"translator": {"provider": "custom", "base_url": "https://gw.example/v1", "model": "m", "api_style": "anthropic"}})
        cfg = config.load_effective_config(env=self.env)
        self.assertEqual(cfg["translator"]["auth_header"], "x-api-key")

    def test_invalid_values(self):
        self.write_config({"translator": {"api_style": "grpc"}})
        with self.assertRaises(config.ConfigError):
            config.load_effective_config(env=self.env)
        bad = config.config_path(self.env)
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load_effective_config(env=self.env)

    def test_api_key_resolution(self):
        t = config.load_effective_config(env=self.env)["translator"]
        self.assertEqual(config.resolve_api_key(t, env=self.env), "")
        self.assertEqual(config.resolve_api_key(t, env=dict(self.env, DEEPSEEK_API_KEY="dsk")), "dsk")
        self.assertEqual(
            config.resolve_api_key(t, env=self.env, claude_settings_env={"DEEPSEEK_API_KEY": "settings-dsk"}),
            "settings-dsk",
        )
        t2 = dict(t, provider="openai", api_key_env="OPENAI_API_KEY")
        self.assertEqual(config.resolve_api_key(t2, env=dict(self.env, OPENAI_API_KEY="oai")), "oai")
        t3 = dict(t, api_key="literal", api_key_env="DEEPSEEK_API_KEY")
        self.assertEqual(config.resolve_api_key(t3, env=dict(self.env, DEEPSEEK_API_KEY="dsk")), "literal")

    def test_settings_env_sources_and_cli_last_wins(self):
        claude_dir = Path(self.env["CLAUDE_CONFIG_DIR"])
        (claude_dir / "settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://user-settings", "ANTHROPIC_AUTH_TOKEN": "u"}}),
            encoding="utf-8",
        )
        cwd = self.root / "work"
        (cwd / ".claude").mkdir()
        (cwd / ".claude" / "settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://project-settings"}}), encoding="utf-8"
        )
        args = ["--settings", json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://cli-first"}})]
        args += ["--settings=" + json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://cli-last"}})]
        merged = config.read_claude_settings_env(args=args, env=self.env, cwd=cwd)
        self.assertEqual(merged["ANTHROPIC_BASE_URL"], "http://cli-last")
        self.assertEqual(merged["ANTHROPIC_AUTH_TOKEN"], "u")

        # Settings env beats process env (mirrors observed Claude Code behavior).
        env_with_process = dict(self.env, ANTHROPIC_BASE_URL="http://process-env")
        self.assertEqual(
            config.resolve_upstream_base_url(args=args, env=env_with_process, cwd=cwd),
            "http://cli-last",
        )
        self.assertEqual(
            config.resolve_upstream_base_url(args=None, env=env_with_process, cwd=cwd),
            "http://project-settings",
        )
        # Enterprise managed settings have the highest precedence.
        managed = self.root / "managed-settings.json"
        managed.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://managed-settings"}}), encoding="utf-8")
        managed_env = dict(env_with_process, CLAUDE_CN_MANAGED_SETTINGS=str(managed))
        self.assertEqual(
            config.resolve_upstream_base_url(args=args, env=managed_env, cwd=cwd),
            "http://managed-settings",
        )
        self.assertEqual(
            config.read_claude_settings_env(args=args, env=managed_env, cwd=cwd)["ANTHROPIC_BASE_URL"],
            "http://managed-settings",
        )

    def test_settings_file_path_value(self):
        claude_dir = Path(self.env["CLAUDE_CONFIG_DIR"])
        (claude_dir / "settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://settings-file/"}}), encoding="utf-8"
        )
        custom = self.root / "custom-settings.json"
        custom.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://custom-file"}}), encoding="utf-8")
        args = ["--settings", str(custom)]
        self.assertEqual(
            config.resolve_upstream_base_url(args=args, env=self.env, cwd=self.root / "work"),
            "http://custom-file",
        )
        self.assertEqual(
            config.resolve_upstream_base_url(args=None, env=self.env, cwd=self.root / "work"),
            "http://settings-file",
        )

    def test_upstream_fallbacks(self):
        self.assertEqual(
            config.resolve_upstream_base_url(args=None, env=self.env, cwd=self.root / "work"),
            config.DEFAULT_ANTHROPIC_BASE_URL,
        )
        env = dict(self.env, ANTHROPIC_BASE_URL="http://process/")
        self.assertEqual(
            config.resolve_upstream_base_url(args=None, env=env, cwd=self.root / "work"),
            "http://process",
        )
        env["CLAUDE_CN_UPSTREAM_BASE_URL"] = "http://explicit"
        self.assertEqual(
            config.resolve_upstream_base_url(args=None, env=env, cwd=self.root / "work"),
            "http://explicit",
        )

    def test_build_args_appends_settings_before_double_dash(self):
        args = ["-p", "hello"]
        out = config.build_claude_args_with_proxy_settings(args, "http://127.0.0.1:1234")
        self.assertEqual(out[:2], ["-p", "hello"])
        self.assertEqual(out[2], "--settings")
        data = json.loads(out[3])
        self.assertEqual(data["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1234")

        args = ["-p", "--", "hello"]
        out = config.build_claude_args_with_proxy_settings(args, "http://127.0.0.1:1234")
        self.assertEqual(out[:2], ["-p", "--settings"])
        self.assertIn("--", out)

    def test_build_args_merges_user_settings_json(self):
        args = ["-p", "hi", "--settings", json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}, "env": {"FOO": "bar"}})]
        out = config.build_claude_args_with_proxy_settings(args, "http://127.0.0.1:1234")
        self.assertEqual(len(out), len(args))
        data = json.loads(out[out.index("--settings") + 1])
        self.assertEqual(data["env"]["FOO"], "bar")
        self.assertEqual(data["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1234")
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls:*)"]})

    def test_build_args_merges_user_settings_file_inline(self):
        p = self.root / "settings.json"
        p.write_text(json.dumps({"env": {"FOO": "1"}}), encoding="utf-8")
        args = ["--settings=" + str(p)]
        out = config.build_claude_args_with_proxy_settings(args, "http://127.0.0.1:1234")
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("--settings="))
        data = json.loads(out[0].split("=", 1)[1])
        self.assertEqual(data["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1234")
        self.assertEqual(data["env"]["FOO"], "1")

    def test_build_args_invalid_user_settings_preserved_last(self):
        args = ["-p", "hi", "--settings", "/nonexistent/settings.json"]
        out = config.build_claude_args_with_proxy_settings(args, "http://127.0.0.1:1234")
        self.assertEqual(out[-2:], ["--settings", "/nonexistent/settings.json"])
        self.assertEqual(out[2], "--settings")
        self.assertEqual(json.loads(out[3])["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1234")


if __name__ == "__main__":
    unittest.main()
