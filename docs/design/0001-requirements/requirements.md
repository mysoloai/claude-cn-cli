# 需求基线：claude-cn-cli

> 本项目走 new-project-starter 轻量路径：用户需求（做法、命名、默认模型、可切换、透明升级、MVP 交付）已明确并要求直接开干，未单独做 brainstorming / grill-me 立项问答。

## 一句话定位

包装 Claude Code 原始 CLI：用户中文输入自动译英、英文输出自动译中（默认 DeepSeek，可切换任意模型）。

## 解决谁的什么问题

- 用户：怀疑 Claude 对中文输入「降智」、希望用中文交互但让模型看到英文上下文的 Claude Code 使用者。
- 痛点：手动中译英/英译中繁琐；直接改 Claude CLI 或重建 UI 会随上游升级失效；终端级截屏翻译无法处理流式 TUI 与上下文。
- 不解决会怎样：无法低成本验证「英文输入是否更好」；或做出一个升级即坏的脆弱包装。

## 首个可用版本（最小闭环）

- 输入：`claude-cn-cli` 后跟任意 claude 参数（交互式、`-p`、`--resume`、`--output-format json` 等）。
- 处理：
  1. 启动本地 HTTP 代理，原版 `claude` 二进制不变，只通过 `--settings` 注入 `env.ANTHROPIC_BASE_URL` 指向代理。
  2. 请求 `POST /v1/messages`（主对话、stream=true）：用户中文文本块译成英文；历史 assistant 中文译文块按反向缓存还原为原始英文；wrapper/代码围栏/工具块/system/tools 不动。
  3. 响应 SSE：assistant 文本增量按段落/句子分块英译中并流式回传；代码围栏、tool_use、thinking、非文本事件原样透传；记录完整块的原始英文↔中文反向映射。
  4. 默认翻译器 DeepSeek（`https://api.deepseek.com/v1`，`deepseek-chat`，OpenAI 兼容协议）；支持切换预设（DeepSeek / SiliconFlow / OpenAI / Anthropic / OpenRouter / Ollama）与任意 OpenAI/Anthropic 兼容端点。
- 输出：原版 claude 的表现 + 中文用户输入/中文回答；原版 claude 能升级即用。
- 何时算「能用」：`claude-cn-cli -p` 中文提问得到中文回答且代码原样保留；英文输出经代理译成中文并落反向缓存；`--resume` 两轮对话上下文衔接正常；单元/回归测试通过。

## 明确不做（边界）

- 不改 Claude CLI 二进制、不 hook 其内部模块、不解析终端 TUI 输出。
- 不做逐 token/同声传译级翻译（段落/句子级流式）。
- 不翻译 thinking、tool_use 入参、tool_result、CLI 界面文字与代码。
- MVP 不覆盖 `claude --bg` 等脱离父进程常驻的后台会话。
- 不自动提交上游 Claude CLI 升级；协议层代理天然兼容升级。

## 备选方案与取舍

| 方案 | 核心思路 | 代价 / 风险 | 结论 |
|---|---|---|---|
| A. 终端 PTY 代理 + 屏幕翻译 | 截获 stdin/stdout，用 pyte 还原屏幕，屏幕级替换文本 | TUI 全屏重绘/光标/输入法/审批弹窗极易坏；与 claude 升级强耦合；代码与 UI 难以区分 | 放弃 |
| B. API HTTP 代理（选中） | 包装进程起本地代理，原 claude 通过 `--settings` 指向代理；在 Messages API 请求/SSE 层双向翻译 | 需要正确处理 Anthropic SSE/工具块/历史一致性；settings env 优先级需显式覆盖 | **采用** |
| C. Claude Agent SDK 自建 UI | 直接调 SDK 自己渲染中文对话 | 不再是「原 claude CLI」体验；需重做终端 UI/权限系统，违背要求 | 放弃 |

## 硬约束（3-6 条）

1. **原版 CLI 零改动 + 参数原样透传**：绝不 monkey-patch / 重写 claude；只额外注入 `--settings`（合并进用户已有 `--settings`，保留其设置），保证原行为与静默升级。
2. **代码/命令/工具不翻译**：fenced code 由结构切分保证原样；inline code/URL/path/flag 靠严格翻译提示词保留；tool_use/tool_result/thinking/system/tools 不触碰。
3. **默认翻译器 = DeepSeek，可切换**：`provider` 预设 + 任意自定义 `api_style=openai|anthropic` 端点；配置支持文件与 env 覆盖。
4. **失败必须降级原文**：翻译错误/超时/缺凭证只记日志并回退原文，不能阻断 Claude 或破坏 SSE 事件序列。
5. **不误伤辅助请求**：非流式请求（自动模式安全分类器等）和明显非主对话请求完全透传，避免破坏权限与 CLI 内部逻辑。
6. **密钥/个人路径不进仓**：配置与缓存只落 `~/.config` / `~/.cache`；仓库仅示例与占位符。

## 验收标准

- [x] 单元测试 85 用例全绿：`venv/bin/python -m unittest discover -s tests -v`（含文本切分、配置/上游解析、翻译器协议与重试、请求转换、SSE 流式、代理端到端、launcher、CLI）。
- [x] 默认 DeepSeek 实测：`claude-cn doctor` 返回 `结果：OK`，中英双向翻译保留 `` `inline code` ``、代码围栏、Markdown 结构、URL。
- [x] `claude-cn-cli -p` 中文提问输出中文并保留代码块（实测 `print(sum([1, 2, 3]))` 代码块原样）。
- [x] 英文输出自动译中：英文提问得到中文回答，反向缓存写入 `rev:` 记录原始英文；`--resume` 多轮追问命中历史上下文。
- [x] 干净环境（仅 HOME/PATH，凭证仅在 `~/.claude/settings.json`）下 wrapper 可运行，证明 `--settings` 合并未丢原 env。
- [x] 回归脚本 `bash scripts/regression.sh` 通过。

## 数据 / 外部依赖 / 密钥

- 外部依赖：本机 `claude` CLI；翻译模型端点（默认 DeepSeek 官方 API `https://api.deepseek.com/v1`，`deepseek-chat`，凭证 `DEEPSEEK_API_KEY`；其他 provider 见 README）。
- 本地数据：`~/.cache/claude-cn-cli/translations.sqlite3`（翻译缓存 + assistant 反向映射）、`~/.cache/claude-cn-cli/claude-cn-cli.log`。
- 无新增数据库/平台配置/MQ/定时任务；无仓库内密钥。

## 失败与回滚

- 翻译失败/超时：自动回退原文（fail-open），exit code 仍为 claude 的退出码。
- 配置非法/代理启动失败：打印单行警告后以原始 claude 启动。
- 一键停用：`CLAUDE_CN_DISABLE=1 claude-cn-cli` 或 `claude-cn config set enabled false`。
- 回滚代码：git revert 合并提交；删除软链即恢复原命令，未改动 `~/.claude/settings.json` 或 `claude` 安装。
