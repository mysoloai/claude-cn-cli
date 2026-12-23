"""Configuration loading, presets and Claude settings/upstream resolution.

Design notes
------------
* The wrapper must not rely on process env alone for ``ANTHROPIC_BASE_URL``:
  Claude Code gives ``settings.json`` ``env`` precedence over process env
  (verified on 2.1.346).  Therefore we also parse Claude settings sources to
  discover the *original* upstream, and inject a ``--settings`` override when
  launching Claude.
* All functions are side-effect free and accept injectable ``env``/``cwd``
  for tests.
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

APP_NAME = "claude-cn-cli"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / APP_NAME

PRESETS: dict[str, dict[str, str]] = {
    "deepseek": {
        "api_style": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "auth_header": "bearer",
    },
    "openai": {
        "api_style": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
        "auth_header": "bearer",
    },
    "openrouter": {
        "api_style": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "deepseek/deepseek-chat",
        "api_key_env": "OPENROUTER_API_KEY",
        "auth_header": "bearer",
    },
    "siliconflow": {
        "api_style": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "api_key_env": "SILICONFLOW_API_KEY",
        "auth_header": "bearer",
    },
    "anthropic": {
        "api_style": "anthropic",
        "base_url": "https://api.anthropic.com",
        "model": "claude-haiku-5-5",
        "api_key_env": "ANTHROPIC_API_KEY",
        "auth_header": "x-api-key",
    },
    "ollama": {
        "api_style": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "api_key_env": "",
        "auth_header": "none",
    },
    "custom": {
        "api_style": "openai",
        "base_url": "",
        "model": "",
        "api_key_env": "",
        "auth_header": "",
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "translate_input": True,
    "translate_output": True,
    "debug": False,
    "translator": {
        "provider": "deepseek",
        "model": None,
        "base_url": None,
        "api_style": None,
        "api_key_env": None,
        "api_key": "",
        "auth_header": None,
        "timeout_sec": 30,
        "max_retries": 1,
        "disable_thinking": True,
    },
}

TRUTHY = {"1", "true", "yes", "on"}
FALSY = {"0", "false", "no", "off", ""}


class ConfigError(Exception):
    """Raised when configuration is invalid."""


def _env(env: dict[str, str] | None) -> dict[str, str]:
    return os.environ if env is None else env


def config_dir(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_CONFIG_DIR"):
        return Path(env["CLAUDE_CN_CONFIG_DIR"]).expanduser()
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / APP_NAME


def cache_dir(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_CACHE_DIR"):
        return Path(env["CLAUDE_CN_CACHE_DIR"]).expanduser()
    xdg = env.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / APP_NAME


def config_path(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_CONFIG"):
        return Path(env["CLAUDE_CN_CONFIG"]).expanduser()
    return config_dir(env) / "config.json"


def cache_path(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_CACHE_DB"):
        return Path(env["CLAUDE_CN_CACHE_DB"]).expanduser()
    return cache_dir(env) / "translations.sqlite3"


def log_path(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_LOG"):
        return Path(env["CLAUDE_CN_LOG"]).expanduser()
    return cache_dir(env) / "claude-cn-cli.log"


def state_dir(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_STATE_DIR"):
        return Path(env["CLAUDE_CN_STATE_DIR"]).expanduser()
    return cache_dir(env) / "state"


def events_path(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CN_EVENTS_FILE"):
        return Path(env["CLAUDE_CN_EVENTS_FILE"]).expanduser()
    return cache_dir(env) / "events.jsonl"


def events_enabled(env: dict[str, str] | None = None) -> bool:
    value = str(_env(env).get("CLAUDE_CN_EVENTS_DISABLE", "")).strip().lower()
    return value not in ("1", "true", "yes", "on")


def event_log_path(env: dict[str, str] | None = None) -> Path | None:
    return events_path(env) if events_enabled(env) else None


def claude_config_dir(env: dict[str, str] | None = None) -> Path:
    env = _env(env)
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]).expanduser()
    return Path.home() / ".claude"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def read_config_file(path: Path | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else config_path(env)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"配置文件无法解析：{p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是 JSON 对象：{p}")
    return data


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in TRUTHY:
        return True
    if text in FALSY:
        return False
    return default


def _apply_env_overrides(cfg: dict[str, Any], env: dict[str, str]) -> None:
    t = cfg["translator"]

    # A provider switch via env should not inherit preset-dependent overrides
    # written for a different provider in the config file.
    env_provider = env.get("CLAUDE_CN_PROVIDER") or env.get("CLAUDE_CN_TRANSLATOR_PROVIDER")
    if env_provider:
        env_provider = env_provider.strip()
        if env_provider and env_provider != (t.get("provider") or "deepseek"):
            for key in ("model", "base_url", "api_style", "api_key_env", "auth_header"):
                t[key] = None
        t["provider"] = env_provider

    mapping = {
        "CLAUDE_CN_MODEL": ("model", "CLAUDE_CN_TRANSLATOR_MODEL"),
        "CLAUDE_CN_BASE_URL": ("base_url", "CLAUDE_CN_TRANSLATOR_BASE_URL"),
        "CLAUDE_CN_API_STYLE": ("api_style", "CLAUDE_CN_TRANSLATOR_API_STYLE"),
        "CLAUDE_CN_API_KEY_ENV": ("api_key_env", "CLAUDE_CN_TRANSLATOR_API_KEY_ENV"),
        "CLAUDE_CN_API_KEY": ("api_key", "CLAUDE_CN_TRANSLATOR_API_KEY"),
        "CLAUDE_CN_AUTH_HEADER": ("auth_header", "CLAUDE_CN_TRANSLATOR_AUTH_HEADER"),
    }
    for key, (field, alt) in mapping.items():
        value = env.get(key)
        if value is None:
            value = env.get(alt)
        if value is not None and value != "":
            t[field] = value

    for key, field in (("CLAUDE_CN_TIMEOUT", "timeout_sec"), ("CLAUDE_CN_MAX_RETRIES", "max_retries")):
        value = env.get(key)
        if value not in (None, ""):
            try:
                t[field] = float(value) if field == "timeout_sec" else int(value)
            except ValueError as exc:
                raise ConfigError(f"环境变量 {key} 不是数字：{value!r}") from exc

    if "CLAUDE_CN_DISABLE" in env:
        cfg["enabled"] = not _as_bool(env.get("CLAUDE_CN_DISABLE"), False)
    if env.get("CLAUDE_CN_DEBUG") not in (None, ""):
        cfg["debug"] = _as_bool(env.get("CLAUDE_CN_DEBUG"), False)
    if env.get("CLAUDE_CN_TRANSLATE_INPUT") not in (None, ""):
        cfg["translate_input"] = _as_bool(env.get("CLAUDE_CN_TRANSLATE_INPUT"), True)
    if env.get("CLAUDE_CN_TRANSLATE_OUTPUT") not in (None, ""):
        cfg["translate_output"] = _as_bool(env.get("CLAUDE_CN_TRANSLATE_OUTPUT"), True)


def _resolve_translator_fields(cfg: dict[str, Any]) -> None:
    t = cfg["translator"]
    provider = str(t.get("provider") or "deepseek").strip().lower()
    t["provider"] = provider
    preset = PRESETS.get(provider, PRESETS["custom"])

    def pick(field: str, default: str = "") -> str:
        value = t.get(field)
        if value is None or value == "":
            return str(preset.get(field, default) or "")
        return str(value)

    t["api_style"] = (str(t.get("api_style") or preset.get("api_style") or "openai")).strip().lower()
    if t["api_style"] not in ("openai", "anthropic"):
        raise ConfigError(f"不支持的 api_style: {t['api_style']!r}（可选 openai / anthropic）")
    t["base_url"] = pick("base_url").rstrip("/")
    t["model"] = pick("model")
    t["api_key_env"] = pick("api_key_env")

    auth_header = t.get("auth_header")
    if not auth_header:
        auth_header = preset.get("auth_header") or ("x-api-key" if t["api_style"] == "anthropic" else "bearer")
    auth_header = str(auth_header).strip().lower()
    if auth_header not in ("bearer", "x-api-key", "both", "none"):
        raise ConfigError(f"不支持的 auth_header: {auth_header!r}")
    t["auth_header"] = auth_header

    if not t["base_url"]:
        raise ConfigError(f"provider={provider!r} 缺少 base_url（用 `claude-cn config set base_url ...` 或环境变量 CLAUDE_CN_BASE_URL）")
    if not t["model"]:
        raise ConfigError(f"provider={provider!r} 缺少 model（用 `claude-cn config set model ...` 或环境变量 CLAUDE_CN_MODEL）")
    if "://" not in t["base_url"]:
        raise ConfigError(f"base_url 必须包含 http:// 或 https://：{t['base_url']!r}")

    try:
        t["timeout_sec"] = float(t.get("timeout_sec", 30))
    except (TypeError, ValueError) as exc:
        raise ConfigError("timeout_sec 必须是数字") from exc
    if t["timeout_sec"] <= 0:
        raise ConfigError("timeout_sec 必须大于 0")
    try:
        t["max_retries"] = max(0, int(t.get("max_retries", 1)))
    except (TypeError, ValueError) as exc:
        raise ConfigError("max_retries 必须是整数") from exc
    t["disable_thinking"] = _as_bool(t.get("disable_thinking", True), True)
    t["api_key"] = str(t.get("api_key") or "")
    t["namespace"] = translator_namespace(t)


def translator_namespace(t: dict[str, Any]) -> str:
    import hashlib

    base = str(t.get("base_url") or "")
    digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:8]
    return f"{t.get('provider')}:{t.get('model')}:{digest}"


def load_effective_config(
    env: dict[str, str] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    env = _env(env)
    raw = read_config_file(path, env)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    _deep_merge(cfg, raw)
    for key in ("enabled", "translate_input", "translate_output", "debug"):
        cfg[key] = _as_bool(cfg.get(key), DEFAULT_CONFIG[key])
    t = cfg.get("translator")
    if not isinstance(t, dict):
        raise ConfigError("translator 配置必须是 JSON 对象")
    cfg["translator"] = copy.deepcopy(DEFAULT_CONFIG["translator"]) | t
    _apply_env_overrides(cfg, env)
    _resolve_translator_fields(cfg)
    return cfg


def resolve_api_key(
    translator_cfg: dict[str, Any],
    env: dict[str, str] | None = None,
    claude_settings_env: dict[str, str] | None = None,
) -> str:
    env = _env(env)
    literal = str(translator_cfg.get("api_key") or "").strip()
    if literal:
        return literal
    env_name = str(translator_cfg.get("api_key_env") or "").strip()
    if env_name:
        if env.get(env_name):
            return str(env[env_name])
        settings = claude_settings_env or {}
        if settings.get(env_name):
            return str(settings[env_name])
    return ""


def public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a copy safe for display (literal api_key masked)."""
    out = copy.deepcopy(cfg)
    key = str(out.get("translator", {}).get("api_key") or "")
    if key:
        out["translator"]["api_key"] = "***"
    return out


# ---------------------------------------------------------------------------
# Claude settings sources and upstream resolution
# ---------------------------------------------------------------------------

def iter_cli_settings_values(args: list[str]) -> list[str]:
    """Return values of every --settings flag in order."""
    values: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--settings" and i + 1 < len(args):
            values.append(args[i + 1])
            i += 2
            continue
        if arg.startswith("--settings="):
            values.append(arg.split("=", 1)[1])
        i += 1
    return values


def parse_settings_value(value: str) -> dict[str, Any] | None:
    """Parse a --settings value (JSON string or file path)."""
    text = value.strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except Exception:
            return None
        return data if isinstance(data, dict) else None
    path = Path(text).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _extract_env(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        return {}
    raw = data.get("env")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float, bool)) and v is not None}


def managed_settings_paths() -> list[Path]:
    """Enterprise managed-settings locations (highest precedence in Claude Code)."""
    if sys.platform == "darwin":
        return [Path("/Library/Application Support/ClaudeCode/managed-settings.json")]
    if os.name == "nt":
        return [Path(r"C:\Program Files\ClaudeCode\managed-settings.json")]
    return [Path("/etc/claude-code/managed-settings.json")]


def read_managed_settings_env(env: dict[str, str] | None = None) -> dict[str, str]:
    override = _env(env).get("CLAUDE_CN_MANAGED_SETTINGS")
    paths = [Path(override).expanduser()] if override else managed_settings_paths()
    merged: dict[str, str] = {}
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        merged.update(_extract_env(data))
    return merged


def read_claude_settings_env(
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> dict[str, str]:
    """Merged ``env`` map from Claude settings sources, low -> high precedence.

    Order approximates Claude Code: user settings (JSON then local), project
    settings (shared then local), CLI ``--settings`` values in order (the last
    one wins, as observed on 2.1.346).
    """
    env = _env(env)
    cwd_path = Path(cwd or os.getcwd())
    merged: dict[str, str] = {}
    candidates = [
        claude_config_dir(env) / "settings.json",
        claude_config_dir(env) / "settings.local.json",
        cwd_path / ".claude" / "settings.json",
        cwd_path / ".claude" / "settings.local.json",
    ]
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        merged.update(_extract_env(data))
    for value in iter_cli_settings_values(args or []):
        data = parse_settings_value(value)
        if data is not None:
            merged.update(_extract_env(data))
    merged.update(read_managed_settings_env(env))
    return merged


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _claude_settings_dicts_high_to_low(
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Raw Claude settings dicts ordered high -> low precedence."""
    env = _env(env)
    cwd_path = Path(cwd or os.getcwd())
    out: list[dict[str, Any]] = []
    override = env.get("CLAUDE_CN_MANAGED_SETTINGS")
    managed_paths = [Path(override).expanduser()] if override else managed_settings_paths()
    for path in managed_paths:
        data = _read_json_dict(path)
        if data is not None:
            out.append(data)
    # Only the last valid CLI --settings value participates (observed behavior).
    for value in reversed(iter_cli_settings_values(args or [])):
        data = parse_settings_value(value)
        if data is not None:
            out.append(data)
            break
    for path in (
        cwd_path / ".claude" / "settings.local.json",
        cwd_path / ".claude" / "settings.json",
        claude_config_dir(env) / "settings.local.json",
        claude_config_dir(env) / "settings.json",
    ):
        data = _read_json_dict(path)
        if data is not None:
            out.append(data)
    return out


def resolve_claude_statusline(
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> Any:
    """Resolve the user's existing Claude Code statusLine setting (or None)."""
    for data in _claude_settings_dicts_high_to_low(args, env, cwd):
        if "statusLine" in data and data.get("statusLine") is not None:
            return copy.deepcopy(data["statusLine"])
    return None


def build_statusline_setting(existing: Any, admin_bin: str | Path | None) -> dict[str, Any] | None:
    """Build a statusLine setting that displays our badge and chains the user's command.

    Returns None when the existing setting is not a command type (leave it alone)
    or when the admin binary is unavailable.
    """
    import base64
    import shlex

    if not admin_bin:
        return None
    admin = str(admin_bin)
    if existing is None:
        return {"type": "command", "command": f"{shlex.quote(admin)} statusline", "refreshInterval": 300}
    if not isinstance(existing, dict):
        return None
    if existing.get("type") not in (None, "command"):
        return None
    original = existing.get("command")
    if not isinstance(original, str) or not original.strip():
        return None
    if "--wrap-b64" in original and "statusline" in original:
        return copy.deepcopy(existing)
    encoded = base64.b64encode(original.encode("utf-8")).decode("ascii")
    setting = copy.deepcopy(existing)
    setting.setdefault("type", "command")
    setting["command"] = f"{shlex.quote(admin)} statusline --wrap-b64 {encoded}"
    setting.setdefault("refreshInterval", 300)
    return setting


def _clean_base_url(url: str) -> str:
    return url.strip().rstrip("/")


def resolve_upstream_base_url(
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> str:
    """Resolve the Anthropic API base URL Claude would use without the wrapper.

    Mirrors the observed precedence: settings env beats process env, CLI
    ``--settings`` beats settings files.
    """
    env = _env(env)
    original = env.get("CLAUDE_CN_ORIGINAL_BASE_URL")
    if original:
        return _clean_base_url(original)
    explicit = env.get("CLAUDE_CN_UPSTREAM_BASE_URL")
    if explicit:
        return _clean_base_url(explicit)

    managed_env = read_managed_settings_env(env)
    if managed_env.get("ANTHROPIC_BASE_URL"):
        return _clean_base_url(managed_env["ANTHROPIC_BASE_URL"])

    # Last user --settings value wins among CLI settings values.
    vals = iter_cli_settings_values(args or [])
    for value in reversed(vals):
        data = parse_settings_value(value)
        if data is not None:
            settings_env = _extract_env(data)
            if settings_env.get("ANTHROPIC_BASE_URL"):
                return _clean_base_url(settings_env["ANTHROPIC_BASE_URL"])
            # Observed: a later --settings value replaces the earlier flag
            # source entirely; stop at the last valid one.
            break

    settings_env = read_claude_settings_env(args=None, env=env, cwd=cwd)
    if settings_env.get("ANTHROPIC_BASE_URL"):
        return _clean_base_url(settings_env["ANTHROPIC_BASE_URL"])

    if env.get("ANTHROPIC_BASE_URL"):
        return _clean_base_url(str(env["ANTHROPIC_BASE_URL"]))
    return DEFAULT_ANTHROPIC_BASE_URL


def build_claude_args_with_proxy_settings(
    args: list[str],
    proxy_url: str,
    extra_settings: dict[str, Any] | None = None,
) -> list[str]:
    """Return Claude args with ANTHROPIC_BASE_URL overridden to proxy_url.

    Claude Code prioritizes settings env over process env, so a ``--settings``
    flag is required.  If the user already passed ``--settings``, merge our
    env key (and any ``extra_settings`` such as our chained statusLine) into
    the last one, preserving their other settings; otherwise append a small
    settings JSON (before a bare ``--`` if present).
    """
    out = list(args)
    extra = copy.deepcopy(extra_settings) if isinstance(extra_settings, dict) else {}

    def our_settings() -> dict[str, Any]:
        obj: dict[str, Any] = {"env": {"ANTHROPIC_BASE_URL": proxy_url}}
        for key, value in extra.items():
            if key == "env" and isinstance(value, dict):
                obj["env"].update(value)
            else:
                obj[key] = copy.deepcopy(value)
        return obj

    # Locate the last user --settings occurrence.
    last_idx = -1
    last_form = ""
    i = 0
    while i < len(out):
        arg = out[i]
        if arg == "--settings" and i + 1 < len(out):
            last_idx, last_form = i, "pair"
            i += 2
            continue
        if arg.startswith("--settings="):
            last_idx, last_form = i, "inline"
        i += 1

    if last_idx >= 0:
        value = out[last_idx + 1] if last_form == "pair" else out[last_idx].split("=", 1)[1]
        data = parse_settings_value(value)
        if data is not None:
            merged = copy.deepcopy(data)
            env_map = merged.get("env")
            if not isinstance(env_map, dict):
                env_map = {}
            env_map = dict(env_map)
            env_map["ANTHROPIC_BASE_URL"] = proxy_url
            merged["env"] = env_map
            for key, val in extra.items():
                if key == "env":
                    continue
                merged[key] = copy.deepcopy(val)
            encoded = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
            if last_form == "pair":
                out[last_idx + 1] = encoded
            else:
                out[last_idx] = "--settings=" + encoded
            return out
        # User's --settings is invalid (missing file/bad JSON): let Claude
        # surface the original error; insert ours before it so it remains last.
        insert_at = last_idx
        out[insert_at:insert_at] = [
            "--settings",
            json.dumps(our_settings(), ensure_ascii=False, separators=(",", ":")),
        ]
        return out

    flag = ["--settings", json.dumps(our_settings(), ensure_ascii=False, separators=(",", ":"))]
    if "--" in out:
        idx = out.index("--")
        out[idx:idx] = flag
    else:
        out.extend(flag)
    return out
