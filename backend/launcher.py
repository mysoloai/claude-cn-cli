"""Launch the original claude CLI behind the local translation proxy."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from . import config
from .cache import TranslationCache
from .events import EventTracker
from .logging_utils import setup_logging
from .proxy import start_proxy
from .request_transformer import RequestTransformer
from .translator import CachedTranslator, Translator

SELF_MARKERS = ("claude-cn-cli", "claude-cn")


def _is_self_candidate(path: Path) -> bool:
    try:
        real = Path(path).resolve()
    except Exception:
        real = path
    name = real.name
    if name in SELF_MARKERS or any(marker in name for marker in SELF_MARKERS):
        return True
    try:
        if Path(sys.argv[0]).exists() and real == Path(sys.argv[0]).resolve():
            return True
    except Exception:
        pass
    return False


def find_claude_binary(env: dict[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_CN_CLAUDE_BIN")
    if explicit:
        expanded = str(Path(explicit).expanduser())
        if os.path.sep in expanded:
            return expanded if os.path.isfile(expanded) and os.access(expanded, os.X_OK) else None
        found = shutil.which(expanded, path=env.get("PATH"))
        return found
    path_env = env.get("PATH", os.defpath)
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "claude"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            if _is_self_candidate(candidate):
                continue
            return str(candidate)
    return None


def find_admin_bin(env: dict[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_CN_ADMIN_BIN")
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    candidate = Path(__file__).resolve().parent.parent / "bin" / "claude-cn"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return shutil.which("claude-cn", path=env.get("PATH"))


def _statusline_extra_settings(
    claude_args: list[str], env: dict[str, str], cwd_path: Path
) -> dict[str, Any]:
    if str(env.get("CLAUDE_CN_STATUSLINE_DISABLE", "")).strip().lower() in ("1", "true", "yes", "on"):
        return {}
    admin_bin = find_admin_bin(env)
    if not admin_bin:
        return {}
    try:
        existing = config.resolve_claude_statusline(claude_args, env, cwd_path)
        setting = config.build_statusline_setting(existing, admin_bin)
    except Exception:
        return {}
    return {"statusLine": setting} if setting else {}


def _launch_direct(claude_bin: str, args: list[str], env: dict[str, str], **popen_kwargs: Any) -> int:
    proc = subprocess.Popen([claude_bin] + list(args), env=dict(env), **popen_kwargs)
    return _wait_for_child(proc)


def _wait_for_child(proc: subprocess.Popen, on_interrupt=None) -> int:
    sighup = getattr(signal, "SIGHUP", None)
    old_term = None
    old_hup = None
    try:
        old_term = signal.getsignal(signal.SIGTERM)
        if sighup is not None:
            old_hup = signal.getsignal(sighup)
    except Exception:
        pass

    def _forward(signum, frame):  # pragma: no cover - signal timing
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except Exception:
                pass

    try:
        signal.signal(signal.SIGTERM, _forward)
        if sighup is not None:
            signal.signal(sighup, _forward)
    except Exception:
        pass
    try:
        while True:
            try:
                rc = proc.wait()
                break
            except KeyboardInterrupt:
                if on_interrupt is not None:
                    try:
                        on_interrupt()
                    except Exception:
                        pass
                continue
    finally:
        try:
            if old_term is not None:
                signal.signal(signal.SIGTERM, old_term)
            if sighup is not None and old_hup is not None:
                signal.signal(sighup, old_hup)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    if rc < 0:
        return 128 + (-rc)
    return int(rc)


def run_wrapper(
    claude_args: list[str],
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    warn_stream=None,
    **popen_kwargs: Any,
) -> int:
    """Run original claude CLI with translation proxy. Returns exit code."""
    env = os.environ if env is None else dict(env)
    warn_stream = warn_stream if warn_stream is not None else sys.stderr
    cwd_path = Path(cwd or os.getcwd())

    claude_bin = find_claude_binary(env)
    if not claude_bin:
        warn_stream.write(
            "claude-cn-cli: 未找到 claude 可执行文件（可将真实 claude 加入 PATH，或设置 CLAUDE_CN_CLAUDE_BIN）\n"
        )
        return 127

    try:
        cfg = config.load_effective_config(env)
    except config.ConfigError as exc:
        warn_stream.write(f"claude-cn-cli: 配置无效，翻译已禁用并以原始 claude 启动：{exc}\n")
        return _launch_direct(claude_bin, claude_args, env, **popen_kwargs)

    if not cfg["enabled"]:
        return _launch_direct(claude_bin, claude_args, env, **popen_kwargs)

    # Nested invocation inside an already-wrapped session: reuse outer proxy.
    active_proxy = env.get("ANTHROPIC_BASE_URL", "")
    if env.get("CLAUDE_CN_ACTIVE") == "1" and active_proxy.startswith("http://127.0.0.1:"):
        extra = _statusline_extra_settings(claude_args, env, cwd_path)
        child_args = config.build_claude_args_with_proxy_settings(
            claude_args, active_proxy, extra_settings=extra
        )
        return _launch_direct(claude_bin, child_args, env, **popen_kwargs)

    upstream = config.resolve_upstream_base_url(claude_args, env, cwd_path)
    settings_env = config.read_claude_settings_env(claude_args, env, cwd_path)
    logger = setup_logging(config.log_path(env), debug=bool(cfg.get("debug")))

    try:
        translator = Translator.from_config(cfg, env=env, claude_settings_env=settings_env, logger=logger)
    except Exception as exc:
        warn_stream.write(f"claude-cn-cli: 翻译器初始化失败，已回退为原始 claude：{exc}\n")
        return _launch_direct(claude_bin, claude_args, env, **popen_kwargs)

    if translator.auth_header != "none" and not translator.api_key:
        warn_stream.write(
            "claude-cn-cli: 未找到翻译模型凭证，翻译将自动回退为原文；运行 `claude-cn doctor` 检查配置。\n"
        )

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
    state_path = state_dir / f"session-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    tracker = EventTracker(
        state_path=state_path,
        events_path=config.event_log_path(env),
        provider=translator.provider,
        model=translator.model,
    )
    transformer = RequestTransformer(
        cached,
        cache,
        logger=logger,
        translate_input=bool(cfg.get("translate_input", True)),
        tracker=tracker,
    )

    server = None
    try:
        server, _thread, proxy_url = start_proxy(
            upstream,
            request_transformer=transformer,
            cached_translator=cached,
            cache=cache,
            logger=logger,
            translate_output=bool(cfg.get("translate_output", True)),
            tracker=tracker,
        )
    except Exception as exc:
        tracker.cleanup()
        cache.close()
        warn_stream.write(f"claude-cn-cli: 本地代理启动失败，已回退为原始 claude：{exc}\n")
        return _launch_direct(claude_bin, claude_args, env, **popen_kwargs)

    extra = _statusline_extra_settings(claude_args, env, cwd_path)
    child_args = config.build_claude_args_with_proxy_settings(
        claude_args, proxy_url, extra_settings=extra
    )
    child_env = dict(env)
    child_env["ANTHROPIC_BASE_URL"] = proxy_url
    child_env["CLAUDE_CN_ORIGINAL_BASE_URL"] = upstream
    child_env["CLAUDE_CN_ACTIVE"] = "1"
    child_env["CLAUDE_CN_STATE_FILE"] = str(state_path)
    logger.info(
        "launching claude-cn-cli proxy=%s upstream=%s provider=%s model=%s",
        proxy_url,
        upstream,
        translator.provider,
        translator.model,
    )

    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen([claude_bin] + child_args, env=child_env, **popen_kwargs)
        rc = _wait_for_child(proc)
        if _thread.is_alive():
            server.shutdown()
        return rc
    except OSError as exc:
        warn_stream.write(f"claude-cn-cli: 启动 claude 失败：{exc}\n")
        return 127
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        try:
            cache.close()
        except Exception:
            pass
        try:
            tracker.cleanup()
        except Exception:
            pass
        logger.debug(
            "proxy stopped: translator_calls=%d cache_hits=%d failures=%d",
            cached.calls,
            cached.cache_hits,
            cached.failures,
        )
