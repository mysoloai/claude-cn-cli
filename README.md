# claude-cn-cli

> 透明包装 Claude Code 原始 CLI：**用户输入的中文自动译成英文**送给 Claude，**Claude 输出的英文自动译回中文**展示；代码、工具调用和原版 CLI 行为保持不变。
>
> English: A transparent wrapper around the original Claude Code CLI that translates Chinese prompts into English for the model and translates English replies back into Chinese for you — without modifying Claude Code.

默认使用 **DeepSeek**（`deepseek-chat`）做翻译；可切换 **硅基流动 SiliconFlow**、OpenAI、Anthropic、OpenRouter、Ollama 或任意 OpenAI / Anthropic 兼容模型。零第三方依赖（Python 3.10+ 标准库），底层 `claude` 升级后无需改本项目。

## 它怎么工作

```text
你输入中文
   │
   ▼
claude-cn-cli ──► 原版 claude CLI（参数原样传入，只注入 --settings 覆盖 API 地址）
                        │  HTTP /v1/messages（SSE）
                        ▼
                 本地翻译代理（127.0.0.1 随机端口）
                  ├─ 请求：用户中文 → 英文（缓存）；历史 assistant 中文 → 原始英文
                  ├─ 响应：英文文本增量 → 中文（段落/句子级流式）；代码块/工具调用原样透传
                  └─ 交互式 AskUserQuestion / ExitPlanMode 的用户可见文本批量译中
                        │
                        ▼
                 原 ANTHROPIC_BASE_URL 上游（Claude 原本使用的模型网关）
```

关键点：

- **原版 CLI 零改动**：启动真正的 `claude`，所有参数原样传入；只通过 `--settings` 注入 `env.ANTHROPIC_BASE_URL` 指向本地代理（Claude Code 的 settings env 优先级高于进程 env，必须这样覆盖）。
- **API 层翻译**：在 Anthropic Messages API 层做双向转换，TUI、快捷键、权限弹窗、`--resume`、`-p`、`--output-format json` 等全部沿用原版行为。
- **只译该译的**：用户输入与 assistant 文本块翻译；**交互式工具的用户可见文本**（`AskUserQuestion` 的问题/标题/选项 label 与描述、`ExitPlanMode` 的计划正文）批量译成中文；其它 tool_use 入参（命令/代码/JSON 参数）、tool_result、thinking、代码块（```` ``` ```` / `~~~` 围栏）、system/tools 原样保留；`<system-reminder>` 等 CLI 注入块不翻译。Claude Code 自身界面英文（权限确认按钮、`Type something else` 等）不在 API 层，保持原文。
- **流式输出**：按段落/句子边界分块翻译，保留代码围栏；翻译延迟约每次 0.7–1.5s。
- **上下文一致**：Claude CLI 存的是中文译文，下一轮请求里代理把 assistant 中文块按反向缓存还原成原始英文，把中文用户历史按缓存译回英文，模型看到的是连贯英文对话。
- **失败降级**：翻译超时、报错或缺少凭证时直接回退原文，绝不阻塞 Claude；非主对话请求（如自动模式安全分类器、count_tokens、标题生成等）完全透传不翻译。
- **不改 `~/.claude/settings.json`**，不写用户全局配置；配置、缓存和日志独立放在 `~/.config/claude-cn-cli/`、`~/.cache/claude-cn-cli/`。

## 快速开始

依赖：Python 3.10+（仅标准库）、本机已安装并登录的 Claude Code CLI（`claude`）、一个可用的翻译模型（默认 DeepSeek 官方 API）。

```bash
git clone https://github.com/mysoloai/claude-cn-cli.git
cd claude-cn-cli

# 安装两个命令（也可不安装，直接用 python3 bin/...）
mkdir -p ~/.local/bin
ln -sf "$PWD/bin/claude-cn-cli" ~/.local/bin/claude-cn-cli
ln -sf "$PWD/bin/claude-cn" ~/.local/bin/claude-cn
export PATH="$HOME/.local/bin:$PATH"

# 1) 配置翻译模型（默认 provider=deepseek，需要 DEEPSEEK_API_KEY）
export DEEPSEEK_API_KEY=sk-...          # 由你自己在终端设置，勿提交到仓库
claude-cn config init                   # 可选：写入显式默认配置
claude-cn doctor                        # 检查 claude、配置、凭证并实测翻译

# 2) 像用 claude 一样用 claude-cn-cli（所有参数原样传给 claude）
claude-cn-cli
claude-cn-cli -p "用一句话解释这段代码：\`\`\`python\nprint(sum([1,2,3]))\n\`\`\`"
claude-cn-cli --resume
```

开发期不装链接也可直接运行：

```bash
python3 bin/claude-cn doctor
python3 bin/claude-cn-cli -p "你好"
```

> 把 `claude` alias 成 `claude-cn-cli` 时包装器会自动跳过自己，仍需真实 `claude` 在 PATH 中（或用 `CLAUDE_CN_CLAUDE_BIN` 指定真实路径）。

## 切换翻译模型

配置优先级：环境变量 > 配置文件（`~/.config/claude-cn-cli/config.json`）> provider 预设。

```bash
claude-cn config show                 # 查看生效配置（密钥脱敏）
claude-cn config init                 # 写入默认配置（deepseek / deepseek-chat）
claude-cn config path                 # 配置文件路径

# 内置 provider 预设
claude-cn config set provider deepseek    # 默认：OpenAI 兼容，deepseek-chat，需要 DEEPSEEK_API_KEY
claude-cn config set provider siliconflow # 硅基流动：默认 Qwen/Qwen2.5-7B-Instruct，需要 SILICONFLOW_API_KEY
claude-cn config set provider openai      # 默认 gpt-4o-mini，需要 OPENAI_API_KEY
claude-cn config set provider openrouter  # 默认 deepseek/deepseek-chat，需要 OPENROUTER_API_KEY
claude-cn config set provider anthropic   # 默认 claude-haiku-5-5，需要 ANTHROPIC_API_KEY
claude-cn config set provider ollama      # 本机 http://127.0.0.1:11434/v1，默认 qwen2.5:7b，无凭证
claude-cn config set provider custom      # 任意 OpenAI / Anthropic 兼容端点

# 覆盖任意字段
claude-cn config set model deepseek-reasoner
claude-cn config set base_url https://your-gateway.example.com/v1
claude-cn config set api_style openai          # openai | anthropic
claude-cn config set api_key_env MY_LLM_KEY    # 从该环境变量读密钥
claude-cn config set api_key sk-xxx            # 或直接写入配置（文件 600 权限；show 会脱敏）
claude-cn config set auth_header bearer        # bearer | x-api-key | both | none
claude-cn config set timeout 30                # 单次翻译超时（秒）
claude-cn config set translate_output false    # 只译输入，不译输出
claude-cn config set enabled false             # 等价于停用翻译
claude-cn config set debug true
```

不落配置文件的一次性切换（环境变量）：

```bash
CLAUDE_CN_PROVIDER=openai CLAUDE_CN_MODEL=gpt-4o-mini claude-cn-cli -p "你好"
CLAUDE_CN_PROVIDER=custom CLAUDE_CN_API_STYLE=openai CLAUDE_CN_BASE_URL=http://127.0.0.1:8000/v1 CLAUDE_CN_MODEL=qwen claude-cn-cli
CLAUDE_CN_DISABLE=1 claude-cn-cli      # 完全透传，等同原版 claude
```

### Provider 预设

| provider | 协议 | 默认 base_url | 默认 model | 默认凭证环境变量 |
|---|---|---|---|---|
| `deepseek`（默认） | openai | `https://api.deepseek.com/v1` | `deepseek-chat` | `DEEPSEEK_API_KEY` |
| `siliconflow` | openai | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` | `SILICONFLOW_API_KEY` |
| `openai` | openai | `https://api.openai.com/v1` | `gpt-4o-mini` | `OPENAI_API_KEY` |
| `openrouter` | openai | `https://openrouter.ai/api/v1` | `deepseek/deepseek-chat` | `OPENROUTER_API_KEY` |
| `anthropic` | anthropic | `https://api.anthropic.com` | `claude-haiku-5-5` | `ANTHROPIC_API_KEY` |
| `ollama` | openai | `http://127.0.0.1:11434/v1` | `qwen2.5:7b` | 无需 |
| `custom` | openai / anthropic | 需自行设置 | 需自行设置 | `api_key_env` 指定；无鉴权可 `auth_header none` |

- 硅基流动 SiliconFlow（OpenAI 兼容，国内站 `https://api.siliconflow.cn/v1`；国际站为 `https://api.siliconflow.com/v1`）：

  ```bash
  export SILICONFLOW_API_KEY=sk-...
  claude-cn config set provider siliconflow
  # 默认模型 Qwen/Qwen2.5-7B-Instruct；可换成任意 SiliconFlow 可用模型（区分大小写）
  claude-cn config set model deepseek-ai/DeepSeek-V3
  # 国际站账号：claude-cn config set base_url https://api.siliconflow.com/v1
  claude-cn doctor
  ```

  SiliconFlow 模型 ID 区分大小写，可用 `GET https://api.siliconflow.cn/v1/models?sub_type=chat` 查看当前可用列表；免费模型及额度以 SiliconFlow 控制台为准。

- 本地 Ollama：

  ```bash
  ollama serve && ollama pull qwen2.5:7b
  claude-cn config set provider ollama
  claude-cn config set model qwen2.5:7b
  ```

- 任意兼容网关（custom 需按顺序设置 `base_url` 和 `model` 才能通过校验，中间步骤返回“配置无效”属正常）：

  ```bash
  claude-cn config set provider custom
  claude-cn config set base_url https://gw.example.com/v1
  claude-cn config set model my-model                 # 校验通过
  claude-cn config set api_style anthropic            # 默认 openai；Anthropic 协议网关才需要
  claude-cn config set api_key_env MY_LLM_KEY         # 或 auth_header none
  claude-cn config set auth_header x-api-key          # 可选
  ```

- Anthropic 风格端点默认带 `thinking: {"type":"disabled"}` 降低延迟；上游不支持时会自动去掉该字段重试。

## 如何确认中文真的被翻译了（实时可视化）

### 1) TUI 状态栏（自动注入，无需配置）

`claude-cn-cli` 启动时会自动给本次会话注入 statusLine 可视化插件（不修改 `~/.claude/settings.json`；已有 statusLine 命令会被完整保留并串接，原状态行显示在下一行；默认 300ms 刷新）。交互式 TUI 底部实时显示：

```text
🌐 中→英 ✓ 24字 → "Fix the bug in config.py" │ 英→中 ⟳ 2 段
🌐 中→英 ✓ 24字 → "Fix the bug in config.py" │ 英→中 ✓ 3 段 1240ms
🌐 中→英 · 未检测到可译中文，原文直发 │ 英→中 · 无需翻译
🌐 中→英 ✗ 失败，已回退原文 │ 英→中 ✗ 失败，已回退原文
```

- `→ "..."` 就是**实际发给 Claude 的英文译文预览**——一眼看出中文有没有被翻译。
- `英→中 ⟳ N 段` 表示流式翻译中；`✓ N 段 xxxms` 完成；`⚠ 部分回退` / `✗ 失败，已回退原文` 表示 fail-open。
- 关闭状态栏：`CLAUDE_CN_STATUSLINE_DISABLE=1 claude-cn-cli ...`；已有 statusLine 若非 `command` 类型则保持原样、不注入。
- `-p` 非交互模式不显示状态栏，但事件仍会写入事件日志（见下）。

示例截图（红框为中文输入「查看下杭州的天气」的英文译文 `"Check the weather in Hangzhou."`，底部状态栏实时显示 `中→英 ✓ 8字 → "Check the weather in Hangzhou." │ 英→中 ✓ 4 段 10362ms`）：

![claude-cn-cli TUI 翻译示例截图](docs/ui/tui-translation-example.png)

### 2) 浏览器实时看板

```bash
claude-cn dashboard               # 自动打开 http://127.0.0.1:8787
claude-cn dashboard --no-open --port 8787
```

再在另一个终端运行 `claude-cn-cli`，看板每 400ms 拉取新事件并实时渲染：

- 每轮用户发言一张卡片：左侧「用户输入（中文原文）」，右侧「实际发给 Claude（英文译文）」；显示耗时、是否命中缓存。
- Claude 输出区实时流式显示译回的中文，结束后显示段数/耗时；模型直接输出中文或仅代码时标记「无需翻译」；失败时明确标注「已回退原文」。
- 顶部实时统计：输入事件、中→英成功数、英→中段数、失败/回退数；支持断线自动重连、事件文件轮转后重置。
- 纯本地回环（`127.0.0.1`）+ 无外部前端依赖；`Ctrl+C` 关闭看板不影响正在运行的 `claude-cn-cli`。
- 看板 API 校验 `Host` 仅允许本机回环来源（防 DNS rebinding）。

### 3) 命令行 / 文件核验

```bash
claude-cn translate --to en '你好，请运行 `pytest -q`。'   # 直接看当前模型的中→英结果
claude-cn doctor                                          # 实测翻译连通性
tail -n 5 ~/.cache/claude-cn-cli/events.jsonl             # 每次 input/output_chunk/output_done 的 JSON 事件
```

## 常用命令

| 命令 | 作用 |
|---|---|
| `claude-cn-cli [claude 参数...]` | 透明包装，启动原版 claude |
| `claude-cn doctor [--no-network]` | 检查 claude 可执行文件、配置、凭证、上游、实测翻译 |
| `claude-cn translate [--to en\|zh] [--json] [文本...]` | 直接测试当前翻译模型（无参数读 stdin） |
| `claude-cn dashboard [--port 8787] [--no-open]` | 启动本地实时翻译可视化看板 |
| `claude-cn statusline [--wrap-b64 ...]` | statusLine 输出（由 `claude-cn-cli` 自动注入，一般无需手工调用） |
| `claude-cn config show/init/set/path` | 查看/初始化/修改配置 |
| `claude-cn proxy` | 前台运行本地代理（调试用） |

## 配置文件与环境变量

配置文件 `~/.config/claude-cn-cli/config.json`（可用 `CLAUDE_CN_CONFIG` / `CLAUDE_CN_CONFIG_DIR` 覆盖）：

```json
{
  "enabled": true,
  "translate_input": true,
  "translate_output": true,
  "debug": false,
  "translator": {
    "provider": "deepseek",
    "model": null,
    "base_url": null,
    "api_style": null,
    "api_key_env": null,
    "api_key": "",
    "auth_header": null,
    "timeout_sec": 30,
    "max_retries": 1,
    "disable_thinking": true
  }
}
```

环境变量：`CLAUDE_CN_PROVIDER`、`CLAUDE_CN_MODEL`、`CLAUDE_CN_BASE_URL`、`CLAUDE_CN_API_STYLE`、`CLAUDE_CN_API_KEY_ENV`、`CLAUDE_CN_API_KEY`、`CLAUDE_CN_AUTH_HEADER`、`CLAUDE_CN_TIMEOUT`、`CLAUDE_CN_DISABLE`、`CLAUDE_CN_DEBUG`、`CLAUDE_CN_TRANSLATE_INPUT`、`CLAUDE_CN_TRANSLATE_OUTPUT`、`CLAUDE_CN_CLAUDE_BIN`、`CLAUDE_CN_UPSTREAM_BASE_URL`、`CLAUDE_CN_CONFIG`、`CLAUDE_CN_CONFIG_DIR`、`CLAUDE_CN_CACHE_DIR`、`CLAUDE_CN_CACHE_DB`、`CLAUDE_CN_LOG`、`CLAUDE_CN_STATUSLINE_DISABLE`、`CLAUDE_CN_EVENTS_DISABLE`。

文件位置：

- 配置：`~/.config/claude-cn-cli/config.json`（`config init/set` 创建，权限 600）
- 翻译/反向映射缓存：`~/.cache/claude-cn-cli/translations.sqlite3`（SQLite WAL，可跨 `--resume` 会话复用）
- 实时事件日志：`~/.cache/claude-cn-cli/events.jsonl`（看板数据源，权限 600，5MB 轮转；含对话原文/译文，不含密钥）
- 单会话状态：`~/.cache/claude-cn-cli/state/session-*.json`（statusLine 数据源，会话结束清理）
- 日志：`~/.cache/claude-cn-cli/claude-cn-cli.log`（只写文件，不污染 TUI；`debug=true` 更详细）

## 已知边界

- **翻译范围**：主对话 assistant 文本、用户文本输入，以及交互式 `AskUserQuestion` / `ExitPlanMode` 的工具入参用户可见文本会翻译；Thinking 内容、其它工具入参、工具输出、代码块、CLI 界面文字（帮助/权限确认/`Type something else` 等）保持原样。
- **交互式提问翻译**：`AskUserQuestion` 的 `input_json_delta` 会缓冲到 block 结束，一次批量翻译全部问题/选项字段后作为单个 `input_json_delta` 下发（约多 0.7–1.5s 延迟）；翻译失败或 JSON 异常自动回退英文原文，不影响工具调用。超长单段 `ExitPlanMode` 计划（两代码围栏间 >~8k 英文字符）可能受输出 token 上限影响回退英文。
- **非流式辅助请求透传**：自动模式安全分类器、标题/摘要类非流式请求不翻译（避免破坏权限判断）；主对话请求均为流式。
- **流式延迟**：输出按段落或约 260 字符句子块翻译，不是逐 token 实时；长段落首字出现会比原版多一个翻译请求的延迟。
- **后台模式**：代理生命周期跟随本次 `claude-cn-cli` 进程；`claude --bg` / 脱离父进程常驻的后台会话暂未覆盖。
- **极端输入**：超长用户输入（>6000 字符）未做分段翻译，可能受模型 `max_tokens` 限制；代码围栏外的大段缩进代码（4 空格代码块）依赖提示词保留。
- **缓存与模型切换**：正向翻译缓存按 provider/model/base_url 隔离；反向映射独立保存，切换模型后仍可还原历史。
- **失败语义**：翻译失败或连接断开自动回退原文并写日志，不会让 Claude 请求失败，也不会向 TUI 打印 traceback。
- **可视化边界**：statusLine 只在交互式 TUI 显示；`-p` 模式用看板/事件日志核验。状态栏只展示译文预览（截断约 88 字符），完整原文/译文看 `claude-cn dashboard` 或 `events.jsonl`；事件日志包含对话文本，请勿外传。

## 开发与测试

零第三方依赖，测试完全离线（mock upstream + fake translator）：

```bash
bash scripts/regression.sh                          # 编译 + 单测 + diff 检查
python3 -m unittest discover -s tests -v            # 仅单测（145 用例）
python3 bin/claude-cn doctor                        # 实测翻译连通性
```

更详细设计见 `docs/architecture/README.md`、`docs/design/` 与项目贡献指南 `AGENTS.md`。

## 安全与隐私

- 本地代理仅监听 `127.0.0.1` 随机端口；看板 API 仅接受本机回环 Host。
- 配置、缓存、事件日志、状态文件均为本地私有权限（文件 600、目录 700）；不记录 API key / 鉴权头。
- 事件日志与看板包含对话文本（可按 `CLAUDE_CN_EVENTS_DISABLE=1` 停写，statusLine 仍可用）。
- 仓库不含任何密钥；请勿把 `.env`、真实 token 或含密钥的配置提交进版本库。

## License

[MIT](LICENSE)

本项目是社区第三方包装工具，非 Anthropic 官方项目；Claude、Claude Code 为其各自权利人商标。
