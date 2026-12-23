"""Entry points: transparent wrapper (claude-cn-cli) and admin CLI (claude-cn)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import __version__, config
from .cache import TranslationCache
from .dashboard import run_dashboard
from .events import EventTracker
from .launcher import find_claude_binary, run_wrapper
from .logging_utils import setup_logging
from .proxy import start_proxy
from .request_transformer import RequestTransformer
from .statusline import run_statusline
from .translator import CachedTranslator, TranslationError, Translator


def main_wrapper(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        return run_wrapper(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # never prevent claude from launching on unknown bug
        sys.stderr.write(f"claude-cn-cli: 未预期错误，已尝试退出：{type(exc).__name__}: {exc}\n")
        return 1


# ---------------------------------------------------------------------------
# Admin CLI
# ---------------------------------------------------------------------------

def _print_effective() -> int:
    env = os.environ
    try:
        cfg = config.load_effective_config(env)
    except config.ConfigError as exc:
        print(f"配置无效：{exc}", file=sys.stderr)
        return 1
    settings_env = config.read_claude_settings_env(env=env)
    api_key = config.resolve_api_key(cfg["translator"], env=env, claude_settings_env=settings_env)
    out = {
        "config_file": str(config.config_path(env)),
        "config_file_exists": config.config_path(env).exists(),
        "cache_db": str(config.cache_path(env)),
        "log_file": str(config.log_path(env)),
        "upstream_base_url": config.resolve_upstream_base_url(env=env),
        "translator_api_key_present": bool(api_key),
        "effective": config.public_config(cfg),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _parse_bool(value: str) -> bool:
    v = value.strip().lower()
    if v in config.TRUTHY:
        return True
    if v in config.FALSY:
        return False
    raise ValueError(f"不是布尔值：{value!r}（可用 true/false）")


def _write_json_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, path)


def cmd_config(args: argparse.Namespace) -> int:
    sub = args.config_command
    env = os.environ
    path = config.config_path(env)
    if sub == "path":
        print(path)
        return 0
    if sub == "init":
        if path.exists() and not args.force:
            print(f"配置文件已存在：{path}（如需覆盖请加 --force）", file=sys.stderr)
            return 1
        _write_json_private(path, {"translator": {"provider": "deepseek"}})
        print(f"已写入默认配置：{path}")
        return _print_effective()
    if sub == "show":
        return _print_effective()
    if sub == "set":
        key = args.key.strip().lower()
        value = args.value
        try:
            raw = config.read_config_file(env=env)
        except config.ConfigError as exc:
            print(f"无法读取现有配置：{exc}", file=sys.stderr)
            return 1
        translator = raw.get("translator")
        if not isinstance(translator, dict):
            translator = {}
        raw["translator"] = translator

        top_bool = {"enabled", "translate_input", "translate_output", "debug"}
        if key in top_bool:
            try:
                raw[key] = _parse_bool(value)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        elif key == "provider":
            provider = value.strip().lower()
            if provider not in config.PRESETS:
                print(f"未知 provider：{provider}（可选：{', '.join(config.PRESETS)}）", file=sys.stderr)
                return 2
            for dep in ("model", "base_url", "api_style", "api_key_env", "auth_header", "api_key"):
                translator.pop(dep, None)
            translator["provider"] = provider
        elif key in ("model", "base_url", "api_style", "api_key_env", "api_key", "auth_header"):
            if key == "api_style" and value.strip().lower() not in ("openai", "anthropic"):
                print("api_style 只能是 openai 或 anthropic", file=sys.stderr)
                return 2
            translator[key] = value
        elif key in ("timeout_sec", "timeout"):
            try:
                translator["timeout_sec"] = float(value)
            except ValueError:
                print("timeout 必须是数字（秒）", file=sys.stderr)
                return 2
        elif key == "max_retries":
            try:
                translator["max_retries"] = int(value)
            except ValueError:
                print("max_retries 必须是整数", file=sys.stderr)
                return 2
        elif key in ("disable_thinking", "disable-thinking"):
            try:
                translator["disable_thinking"] = _parse_bool(value)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        else:
            print(
                "未知配置项。可用：enabled, translate_input, translate_output, debug, "
                "provider, model, base_url, api_style, api_key_env, api_key, auth_header, "
                "timeout, max_retries, disable_thinking",
                file=sys.stderr,
            )
            return 2
        try:
            _write_json_private(path, raw)
        except Exception as exc:
            print(f"写入配置失败：{exc}", file=sys.stderr)
            return 1
        return _print_effective()
    print("未知 config 子命令", file=sys.stderr)
    return 2


def _resolve_direction(args: argparse.Namespace) -> str:
    direction = args.direction
    if args.to:
        mapped = {"en": "zh2en", "zh": "en2zh", "zh2en": "zh2en", "en2zh": "en2zh"}.get(args.to)
        if mapped is None:
            raise ValueError(f"无效 --to：{args.to}")
        if direction and direction != mapped:
            raise ValueError("--direction 与 --to 冲突")
        direction = mapped
    return direction or "zh2en"


def cmd_translate(args: argparse.Namespace) -> int:
    try:
        direction = _resolve_direction(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    text = " ".join(args.text) if args.text else sys.stdin.read()
    if not text.strip():
        print("没有可翻译的文本（参数或 stdin 为空）", file=sys.stderr)
        return 2
    env = os.environ
    try:
        cfg = config.load_effective_config(env)
        settings_env = config.read_claude_settings_env(env=env)
        translator = Translator.from_config(cfg, env=env, claude_settings_env=settings_env)
    except Exception as exc:
        print(f"初始化翻译器失败：{exc}", file=sys.stderr)
        return 1
    t0 = time.time()
    try:
        result = translator.translate(text, direction)
    except TranslationError as exc:
        print(f"翻译失败：{exc}", file=sys.stderr)
        return 1
    dt_ms = int((time.time() - t0) * 1000)
    if args.json:
        print(
            json.dumps(
                {
                    "direction": direction,
                    "provider": translator.provider,
                    "model": translator.model,
                    "latency_ms": dt_ms,
                    "translation": result,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(result)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    env = os.environ
    ok = True
    print(f"claude-cn-cli {__version__} doctor")

    claude_bin = find_claude_binary(env)
    if not claude_bin:
        print("✗ claude 可执行文件：未找到（检查 PATH 或 CLAUDE_CN_CLAUDE_BIN）")
        ok = False
    else:
        version = "?"
        try:
            r = subprocess.run([claude_bin, "--version"], capture_output=True, text=True, timeout=15)
            version = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else "?"
        except Exception as exc:
            version = f"version check failed: {exc}"
        print(f"✓ claude 可执行文件：{claude_bin} ({version})")

    try:
        cfg = config.load_effective_config(env)
    except config.ConfigError as exc:
        print(f"✗ 配置：{exc}")
        return 1
    tcfg = cfg["translator"]
    upstream = config.resolve_upstream_base_url(env=env)
    settings_env = config.read_claude_settings_env(env=env)
    api_key = config.resolve_api_key(tcfg, env=env, claude_settings_env=settings_env)
    print(f"✓ 配置：{config.config_path(env)}")
    print(f"✓ 翻译模型：provider={tcfg['provider']} model={tcfg['model']} api_style={tcfg['api_style']} base_url={tcfg['base_url']}")
    print(f"✓ Claude 原始上游：{upstream}")
    print(f"✓ 翻译缓存：{config.cache_path(env)}")
    if tcfg.get("auth_header") != "none" and not api_key:
        print(f"✗ 未找到翻译模型凭证（环境变量 {tcfg.get('api_key_env') or '(未设置)'} 或配置 api_key）")
        ok = False
    else:
        print(f"✓ 翻译模型凭证：{'已找到（不显示）' if api_key else '无需凭证'}")

    if not args.no_network:
        try:
            translator = Translator.from_config(cfg, env=env, claude_settings_env=settings_env)
            t0 = time.time()
            out = translator.translate("你好，世界。这是一次连通性测试。", "zh2en")
            dt_ms = int((time.time() - t0) * 1000)
            print(f"✓ 实测翻译（{dt_ms} ms）：{out}")
        except Exception as exc:
            print(f"✗ 实测翻译失败：{exc}")
            ok = False
    else:
        print("· 已跳过实测翻译（--no-network）")

    print("结果：" + ("OK" if ok else "存在问题"))
    return 0 if ok else 1


def cmd_proxy(args: argparse.Namespace) -> int:
    env = os.environ
    try:
        cfg = config.load_effective_config(env)
    except config.ConfigError as exc:
        print(f"配置无效：{exc}", file=sys.stderr)
        return 1
    upstream = config.resolve_upstream_base_url(env=env)
    settings_env = config.read_claude_settings_env(env=env)
    logger = setup_logging(config.log_path(env), debug=bool(cfg.get("debug")))
    translator = Translator.from_config(cfg, env=env, claude_settings_env=settings_env, logger=logger)
    try:
        cache_root = config.cache_dir(env)
        cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(cache_root, 0o700)
    except Exception:
        pass
    cache = TranslationCache(config.cache_path(env))
    cached = CachedTranslator(translator, cache, logger)
    state_dir = config.state_dir(env)
    try:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(state_dir, 0o700)
    except Exception:
        pass
    state_path = state_dir / f"proxy-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    tracker = EventTracker(
        state_path=state_path,
        events_path=config.event_log_path(env),
        provider=translator.provider,
        model=translator.model,
    )
    transformer = RequestTransformer(
        cached, cache, logger=logger, translate_input=cfg["translate_input"], tracker=tracker
    )
    server, _thread, url = start_proxy(
        upstream,
        request_transformer=transformer,
        cached_translator=cached,
        cache=cache,
        logger=logger,
        translate_output=cfg["translate_output"],
        host=args.host,
        port=args.port,
        tracker=tracker,
    )
    print(f"claude-cn-cli proxy listening on {url} -> {upstream}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        cache.close()
        tracker.cleanup()
    return 0


def cmd_statusline(args: argparse.Namespace) -> int:
    return run_statusline(args.wrap_b64)


def cmd_dashboard(args: argparse.Namespace) -> int:
    return run_dashboard(
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        events_path=config.events_path(),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-cn",
        description="claude-cn-cli 管理工具（透明包装命令是 claude-cn-cli，参数原样传给 claude）",
    )
    parser.add_argument("--version", action="version", version=f"claude-cn-cli {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    cfg_p = sub.add_parser("config", help="查看/修改翻译配置")
    cfg_sub = cfg_p.add_subparsers(dest="config_command", required=True)
    cfg_sub.add_parser("show", help="显示生效配置（密钥脱敏）")
    init_p = cfg_sub.add_parser("init", help="写入默认配置（deepseek / deepseek-chat）")
    init_p.add_argument("--force", action="store_true")
    set_p = cfg_sub.add_parser("set", help="设置配置项，如 `config set provider deepseek`")
    set_p.add_argument("key")
    set_p.add_argument("value")
    cfg_sub.add_parser("path", help="显示配置文件路径")
    cfg_p.set_defaults(func=cmd_config)

    tr_p = sub.add_parser("translate", help="直接调用翻译器测试")
    tr_p.add_argument("--direction", choices=("zh2en", "en2zh"), default=None)
    tr_p.add_argument("--to", choices=("en", "zh"), default=None, help="目标语言（en=中译英，zh=英译中）")
    tr_p.add_argument("--json", action="store_true")
    tr_p.add_argument("text", nargs="*")
    tr_p.set_defaults(func=cmd_translate)

    doc_p = sub.add_parser("doctor", help="检查 claude/配置/翻译模型连通性")
    doc_p.add_argument("--no-network", action="store_true")
    doc_p.set_defaults(func=cmd_doctor)

    proxy_p = sub.add_parser("proxy", help="前台运行本地翻译代理（调试用）")
    proxy_p.add_argument("--host", default="127.0.0.1")
    proxy_p.add_argument("--port", type=int, default=0)
    proxy_p.set_defaults(func=cmd_proxy)

    sl_p = sub.add_parser("statusline", help="Claude Code statusLine 输出（由 claude-cn-cli 自动注入）")
    sl_p.add_argument("--wrap-b64", default=None)
    sl_p.set_defaults(func=cmd_statusline)

    dash_p = sub.add_parser("dashboard", help="启动实时翻译可视化看板（本机浏览器）")
    dash_p.add_argument("--host", default="127.0.0.1")
    dash_p.add_argument("--port", type=int, default=8787)
    dash_p.add_argument("--no-open", action="store_true")
    dash_p.set_defaults(func=cmd_dashboard)
    return parser


def main_admin(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return int(args.func(args))
