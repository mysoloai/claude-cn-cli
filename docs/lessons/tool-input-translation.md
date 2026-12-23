# 交互式工具入参翻译（AskUserQuestion / ExitPlanMode）

- **坑**：Claude Code 交互式提问/计划确认的文案在 `tool_use` 的 `input_json_delta` 里流式下发；逐块透传不会翻译，弹窗仍是英文。工具名与 schema 必须同时匹配（按名注册但按错 schema 取字段会「假兼容」静默不译）。
- **解法**：在 `StreamSession` 仅对白名单工具（`AskUserQuestion` / `ExitPlanMode`）缓冲 `partial_json` 到 `content_block_stop`，解析完整 JSON → `CachedTranslator.translate_batch` 一次 JSON-in/JSON-out 翻译用户可见字段（fenced code/planFilePath/中文原值保留）→ 作为单个 `input_json_delta` 下发后发 stop；其它工具继续流式透传。解析/翻译失败或未变化时按字节原样回发原始 JSON。多条/超长串按 `MAX_BATCH_CHARS` 分批保持顺序。
- **位置**：`backend/streaming.py`（tool block 状态机）、`backend/tool_inputs.py`（字段白名单/分批/代码保护）、`backend/translator.py`（`translate_batch` + `_parse_batch_json`）、`tests/test_tool_inputs.py`、`tests/test_streaming.py`、`tests/test_translator.py`。
- **验证**：单测 144（含 OpenAI 批量协议、超长分批、失败/坏 JSON 回退、其它工具透传）；真实交互式 PTY 触发 AskUserQuestion 弹窗显示「Ask · 午餐 / 午餐想吃什么？/ 1. 面条 / 2. 米饭」；DeepSeek 批量往返实测通过。
- **证据级别**：A；**边界**：Claude Code 自带 UI 文案（权限确认、`Type something else` 等）不在 API 流内，保持英文。
