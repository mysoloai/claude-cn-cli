# claude-cn-cli — 贡献者指南

## 定位

透明包装 Claude Code 原始 CLI：用户中文输入自动译英、英文输出自动译中；默认 DeepSeek（`deepseek-chat`），可切换硅基流动 SiliconFlow 及任意 OpenAI / Anthropic 兼容模型。

- 技术栈：Python 3 标准库 CLI + 本地 HTTP/SSE 代理，无第三方依赖
- 入口：`bin/claude-cn-cli`（透明包装）、`bin/claude-cn`（管理配置/测试）
- 设计文档：`docs/architecture/README.md`、`docs/design/`

## 核心约束

- **原版 CLI 零改动**：不修改 `claude` 二进制、不重写 TUI；参数原样透传，只通过 `--settings` 注入代理地址与串接后的 statusLine。
- **代码/命令/工具不误译**：只翻译用户文本、assistant 文本块，以及 `AskUserQuestion` / `ExitPlanMode` 的用户可见文本；其它 tool_use 入参、tool_result、thinking、代码块、system/tools 必须原样保留。
- **fail-open**：翻译、观测、上游转发任何失败都回退原文并写日志，不得阻塞 Claude 或向 TUI stderr 打印 traceback。
- **不误伤辅助请求**：非流式请求与标题/摘要/分类器等辅助请求透传不翻译。
- **本地隐私**：配置、缓存、事件日志、状态文件权限 600/700；不记录密钥/鉴权头；代理与看板只绑定回环地址。
- **密钥与个人路径不进仓库**：凭据只走环境变量或本地 600 权限文件；仓库只保留 `.env.example`。

## 架构速记

| 模块 | 职责 |
|---|---|
| `backend/config.py` | provider 预设/环境变量合并、Claude settings 上游解析、`--settings`/statusLine 合并注入、API key 解析 |
| `backend/text_utils.py` | CJK 检测（忽略 inline code/URL）、wrapper/代码围栏保护、流式 markdown 切分 |
| `backend/tool_inputs.py` | 交互式工具入参翻译：AskUserQuestion 问题/选项、ExitPlanMode plan（批量 JSON 翻译） |
| `backend/cache.py` | SQLite 翻译缓存 `tr:` 与反向映射 `rev:`（fail-open） |
| `backend/translator.py` | Anthropic/OpenAI 风格翻译客户端、提示词、批量翻译、重试与 `CachedTranslator` |
| `backend/request_transformer.py` | 中文用户输入→英文、assistant 历史中文→原始英文 |
| `backend/streaming.py` | `StreamSession`：SSE 文本块英译中、可交互 tool_use 入参缓冲翻译、其它事件透传、反向映射 |
| `backend/proxy.py` | 本地回环 HTTP 代理：主请求门禁、转发、SSE 泵、错误透传、静默断连异常 |
| `backend/launcher.py` | 查找真实 claude、注入 `--settings`/env、代理生命周期、嵌套复用 |
| `backend/events.py` | 实时翻译事件：单会话状态文件 + 全局事件日志（JSONL 轮转） |
| `backend/statusline.py` | statusLine 徽标格式化 + 用户原 statusLine 命令串接（`--wrap-b64`） |
| `backend/dashboard.py` | 本地回环实时看板（单页 HTML + `/api/events` 增量读取） |
| `backend/cli.py` + `bin/` | 透明包装入口 `claude-cn-cli`；管理入口 `claude-cn`（config/translate/doctor/proxy/statusline/dashboard） |
| `tests/` | 离线单测 145 用例（mock upstream + fake translator） |

## 开发与自测

```bash
# 零依赖，直接运行（无需安装）
python3 bin/claude-cn doctor --no-network
python3 bin/claude-cn translate --to en "你好，世界"
python3 bin/claude-cn-cli -p "你好"        # 真实包装原版 claude

# 离线单测（不消耗模型 token）
python3 -m unittest discover -s tests -v

# 回归门禁（编译 + 单测 + git diff 检查）
bash scripts/regression.sh
```

Python 3.10+，无需 `pip install`。如本机有 venv 也可用 `venv/bin/python`。

## 修改指引

- 新功能独立成文件，入口只做注册/追加；避免把无关逻辑堆进 `cli.py` / `proxy.py`。
- 涉及协议/流式状态机改动（SSE、tool_use、statusLine、代理）必须补离线单测：覆盖正常路径、失败回退、事件顺序与透传不变性。
- 提交前跑 `bash scripts/regression.sh` 与 `git diff --check`；PR 请说明改动动机、行为变化、测试证据。
- 文档同步：行为/配置变更同时更新 `README.md` 与相关 `docs/`；可复用的排障经验写入 `docs/lessons/`。

## 已知陷阱（改动前必读）

| 现象 | 真实原因 | 正确做法 |
|---|---|---|
| 设置进程 env `ANTHROPIC_BASE_URL` 但请求没进代理 | Claude Code 的 settings.json `env` 优先于进程 env | 必须通过 `--settings` 注入/合并 `env.ANTHROPIC_BASE_URL`（`config.build_claude_args_with_proxy_settings`） |
| 自动模式权限判断/分类器异常 | 非流式辅助请求被当成主对话翻译会破坏分类器 JSON 语义 | 只翻译 `stream=true` 且带 tools 的主请求；非流式一律原字节透传 |
| 状态栏/看板出现「Write the title…」等噪音事件 | 标题生成请求也是 `stream=true` 且 system 带 `cc_version=`，但无 tools | 无 tools 时必须排除 `AUXILIARY_MARKERS` 才走主对话；禁止用 `cc_version=` 当主请求证据 |
| 翻译貌似「没生效」但无报错 | 翻译失败 fail-open 回退原文，日志只写文件不污染 TUI | 看 `~/.cache/claude-cn-cli/claude-cn-cli.log`，跑 `claude-cn doctor` |
| 历史 assistant 中文未还原英文 | `rev:` 缓存按「完整助手文本块」精确匹配；CLI 改写/截断历史时 miss | miss 时 fallback zh2en 回译并写回 `rev:`；排查前备份缓存 |
| 包装后 `claude --bg` 后台会话断 | 本地代理生命周期跟随本次 `claude-cn-cli` 包装进程，父进程退出代理即停 | 已知边界；后台常驻需求需持久化 daemon 方案 |
| 把 `claude` alias 到 `claude-cn-cli` 后找不到 claude | 包装器需启动真实 claude | PATH 中保留真实 `claude` 或用 `CLAUDE_CN_CLAUDE_BIN` 指定 |
| `claude` 子命令参数被 `--settings` 破坏 | 无 `--` 时 `--settings` 追加在末尾，用户已有则合并最后一项 | 参数含裸 `--` 时插入到 `--` 之前；保留 `build_claude_args_with_proxy_settings` 的合并逻辑 |
| 注入 statusLine 覆盖了用户原状态行 | `--settings` 的 statusLine 会覆盖 settings 文件里的同名键 | `resolve_claude_statusline` 取用户原命令，用 `statusline --wrap-b64` 串接并保留 refreshInterval/padding；非 command 类型不覆盖 |
| 用户 statusLine 原命令递归调用自己 | 已有 statusLine 已是包装命令时再次包装 | `build_statusline_setting` 检测 `--wrap-b64` 直接复用；`statusline.py` 运行期也拒绝执行递归包装 |
| 事件日志含对话文本被误传 | 实时看板/状态源包含原文与译文 | `events.jsonl`、状态文件、state 目录权限 600/700，仅本机回环；不记录密钥/鉴权头；轮转 5MB |
| AskUserQuestion 弹窗还是英文 | tool_use input 走 `input_json_delta` 流式下发，逐块透传不会翻译 | 识别工具名后缓冲全部 partial_json 到 stop，解析后批量翻译字段并作为单个 `input_json_delta` 下发；其它工具不要缓冲；失败必须回退原始 JSON |
| 中文问题/计划被误判英文送去翻译 | 语言检测把 inline code/URL 里的拉丁字母算进英文比例 | `mostly_cjk`/`needs_translation` 先剥离 inline code 与 URL |
| Claude 会话 TUI 里冒出 `Exception occurred during processing of request` / `ConnectionResetError` traceback | `socketserver.BaseServer.handle_error` 默认把线程异常 traceback 打到 stderr，而 claude 子进程共享该终端 | `ProxyServer`/`DashboardServer` 必须覆盖 `handle_error`：连接类异常仅 debug 写文件，其它 warning 写文件，绝不写 stderr |

## 文档索引

- 架构与模块：`docs/architecture/README.md`
- 方案与取舍：`docs/design/`
- UI 示例：`docs/ui/README.md`
- 经验教训：`docs/lessons/`
- 导航：`docs/README.md`
