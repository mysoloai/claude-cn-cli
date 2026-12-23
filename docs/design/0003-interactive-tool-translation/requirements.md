# 需求：交互式提问翻译（AskUserQuestion / ExitPlanMode）

## 背景

用户反馈 Claude 使用 `AskUserQuestion` 弹窗询问时问题/选项仍是英文：文本块已翻译，但 tool_use 的 `input_json_delta` 按原样透传。

## 方案

- 在 `StreamSession` 识别可交互工具：`AskUserQuestion` 与 `ExitPlanMode`。
- 缓冲该 tool_use block 的全部 `input_json_delta.partial_json`，在 `content_block_stop` 解析完整 JSON：
  - `AskUserQuestion`：批量翻译 `questions[].question` / `header` / `options[].label` / `description`（保留 `multiSelect` 等字段与中文原值）；
  - `ExitPlanMode`：批量翻译 `plan` 的 prose 片段，fenced code 原样保留，`planFilePath` 不动。
- 用一次 JSON-in/JSON-out 的 `translate_batch` 完成全部字段翻译（失败回退原文）；翻译结果作为单个 `input_json_delta` 下发后发 stop。
- 其它 tool_use（Bash/Edit/Write/…）保持流式透传、不缓冲不改写。
- 语言检测忽略 inline code/URL，避免中文含 `` `config.py` `` 被误判为英文重复翻译。

## 边界

- Claude Code 自身 UI 文案（权限确认按钮、`Type something else`、帮助/状态栏）不在 API 流内，保持英文。
- 工具入参译成中文后由 Claude CLI 存储/回传，tool_result 与原问题/选项中文一致；不额外做反向映射。
- 翻译失败/JSON 解析失败 fail-open，弹窗仍显示英文原文。

## 验收

- 单测：批量翻译协议/缓存/失败、AskUserQuestion/ExitPlanMode 字段翻译与代码保护、其它工具透传、异常回退（含批量翻译/工具块/回退等完整用例集）。
- 真实交互式 PTY：`AskUserQuestion` 弹窗显示中文问题与中文选项/描述（如「午餐想吃什么？」「面条」「米饭」），原状态栏/输入翻译正常。
- 真实 DeepSeek 批量翻译：问题/选项约 1.2s，计划（含代码块）约 0.7s，代码与 inline code 保留。
