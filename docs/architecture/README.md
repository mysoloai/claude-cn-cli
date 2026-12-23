# 架构说明

## 模块映射

| 模块 | 职责 |
|---|---|
| `backend/config.py` | 配置预设/合并、环境变量覆盖、Claude settings 与原始上游解析、`--settings` 注入构造、API key 解析 |
| `backend/text_utils.py` | CJK 检测、wrapper 标签保护、fenced code 切分、whitespace 保留翻译、`StreamingMarkdownSplitter` |
| `backend/cache.py` | SQLite + 内存 KV 缓存（翻译缓存 `tr:`、反向映射 `rev:`），所有错误 fail-open |
| `backend/translator.py` | Anthropic/OpenAI 协议客户端、提示词、重试与降级选项、`CachedTranslator` |
| `backend/request_transformer.py` | 请求体转换：用户中文→英文、assistant 历史中文→原始英文 |
| `backend/streaming.py` | `StreamSession`：消费 SSE 事件，翻译文本块，缓冲翻译 `AskUserQuestion`/`ExitPlanMode` 工具入参，其它 tool/thinking 透传，维护反向映射 |
| `backend/tool_inputs.py` | 交互式工具入参翻译：AskUserQuestion 问题/标题/选项 label+description、ExitPlanMode plan（保护 fenced code/空白），失败回退原文 |
| `backend/proxy.py` | 本地 `ThreadingHTTPServer` 代理：转发、SSE 泵、透传非主请求/错误、健康端点 |
| `backend/launcher.py` | 查找真实 claude、层级复用、启动代理、注入 child env/`--settings`、等待子进程与清理 |
| `backend/events.py` | `EventTracker`：单会话状态文件（原子写 600）+ 全局事件日志（JSONL，5MB 轮转 600），记录 input/output_chunk/output_done |
| `backend/statusline.py` | Claude Code statusLine 徽标格式化与原始 statusLine 命令串接执行（`--wrap-b64`） |
| `backend/dashboard.py` | 本地回环实时看板（单页 HTML + `/api/events?offset=` 增量读取事件文件） |
| `backend/cli.py` | 两个入口：`main_wrapper`（透明包装）与 `main_admin`（config/translate/doctor/proxy/statusline/dashboard） |
| `bin/claude-cn-cli` / `bin/claude-cn` | 可执行脚本，按 realpath 定位项目根并调用 backend.cli |

## 启动与配置解析

```
claude-cn-cli args...
  ├─ 找真实 claude：CLAUDE_CN_CLAUDE_BIN 或 PATH 中首个非自身 claude
  ├─ 读取配置（config.json + env + preset）
  ├─ 解析原始上游：
  │    CLAUDE_CN_ORIGINAL_BASE_URL / CLAUDE_CN_UPSTREAM_BASE_URL
  │    > 最后一个 --settings 的 env.ANTHROPIC_BASE_URL
  │    > 项目 .claude/settings(.local).json > 用户 ~/.claude/settings(.local).json
  │    > 进程 env ANTHROPIC_BASE_URL > https://api.anthropic.com
  │    （实测 Claude Code 2.1.346：settings env 优先于进程 env，故按此顺序）
  ├─ 起代理 127.0.0.1:随机端口 → proxy_url
  ├─ 解析用户已有 statusLine（managed > CLI 最后 --settings > 项目 local/project > 用户 local/user）
  │    有 command 类型则包装为 `<admin_bin> statusline --wrap-b64 <原命令>`，保留 refreshInterval/padding；
  │    无 statusLine 则注入 `claude-cn statusline`（refreshInterval=300）；非 command 类型不覆盖
  ├─ EventTracker(state/session-<pid>-<rand>.json, cache/events.jsonl, provider, model)
  ├─ child_args = 原参数 + 注入/合并 --settings {"env":{"ANTHROPIC_BASE_URL": proxy_url}, "statusLine": ...}
  │    · 用户已有 --settings：解析最后一项（JSON 或文件）合并 env + 额外 statusLine 后作为 JSON 字符串替换
  │    · 无 --settings：在裸 `--` 前或末尾插入
  │    · 用户 --settings 非法：把我们的插在它前面，原错误仍由 claude 报出
  │    · CLAUDE_CN_STATUSLINE_DISABLE=1 跳过 statusLine 注入
  ├─ child_env: ANTHROPIC_BASE_URL=proxy_url, CLAUDE_CN_ORIGINAL_BASE_URL=upstream, CLAUDE_CN_ACTIVE=1,
  │             CLAUDE_CN_STATE_FILE=<本次会话状态文件>
  └─ Popen(claude, child_args) 等退出；finally shutdown 代理 + 关缓存 + 删除本次状态文件
```

## 翻译可观测性（events / statusline / dashboard）

- `RequestTransformer` 只对「当前（最后一条）user 消息」记录输入事件：`ok`（原中文 + 实际英文译文 + 耗时/缓存命中）、`skipped`（无可译中文直发）、`fail`（回退原文）；历史 replay 与 assistant 历史还原不产生事件。
- `StreamSession` 在首个 text block 开始时 `begin_output()`；每个翻译后的 prose 块调用 `output_chunk(original, translated, changed, failure)`（代码围栏不记录）；`message_stop`/`finalize()` 调 `finish_output()` 得出 `ok / partial / noop / fail`。
- 状态文件每次事件更新即原子替换，`claude-cn statusline` 读取 `CLAUDE_CN_STATE_FILE`（缺省回退 state 目录最新文件）输出一行徽标；带 `--wrap-b64` 时原样把 statusLine stdin JSON 传给用户原命令并保留其输出（第二行）。
- 事件日志由 `claude-cn dashboard` 通过 `/api/events?offset=` 增量轮询（初始取尾部 256KB，文件截断/轮转返回 `reset:true`），页面每 400ms 拉取渲染；不提供外部 CDN，绑定 127.0.0.1，API 校验 `Host` 仅允许回环来源（防 DNS rebinding），拒绝 OPTIONS 预检。`CLAUDE_CN_EVENTS_DISABLE=1` 时 tracker 不写事件日志（状态栏仍生效）。
- `statusline` 无 `CLAUDE_CN_STATE_FILE` 时按 mtime 取最新会话状态并忽略 30 分钟前的陈旧文件；显式 env 文件缺失时不回退到其他会话。

嵌套调用（在已包装会话里再次运行 `claude-cn-cli`）：检测 `CLAUDE_CN_ACTIVE=1` 且 `ANTHROPIC_BASE_URL` 本地代理，复用外层代理，仅注入 settings。

## 请求转换（`POST /v1/messages`）

主对话门禁 `is_main_request`：`stream is True` 且满足以下之一：
- `tools` 非空（常规主对话）；
- `tools` 为空/缺失时，必须 system 含强主提示标记（`You are Claude Code` / `Claude Agent SDK` / `You are a Claude agent`）且用户文本不含辅助请求标记（`write the title in the predominant language` / `<tools-used-before-summary>` / `generate a concise title` / `create a detailed summary` / `summarize the conversation`）。

> 实测（2.1.346）：交互式会话的标题生成请求也是 `stream=true` 且 system 带 `cc_version=` 账单头，但无 tools，用户文本含 `<tools-used-before-summary>` + `Write the title...`；不能仅凭 `cc_version=` 判为主对话，否则会翻译标题请求并污染状态栏/看板事件。

- 非门禁请求（非流式分类器、count_tokens、models 等）：原始字节直通，响应直通。
- 门禁请求：
  - `translate_input` 开启时遍历 `messages`：
    - `role=user`：仅处理 `type=text` 块/字符串。先按 `split_wrappers` 拆出 `<system-reminder>` 等受保护块；其余再按 `split_fenced_segments` 拆出代码围栏；仅对含 CJK 的 prose 调 `translate_preserving_ws(zh2en)`（保留首尾空白，缓存）。`tool_result` 等非 text 块不动。
    - `role=assistant`：对含 CJK 的 text 块先查 `rev:` 反向缓存还原原始英文；缺失则按 zh2en 回译并写入反向缓存。
    - 其它 role（包括 harness 注入的 `system`）不动。
  - 有变化才重新序列化，否则原字节转发。
  - `translate_output` 为真且 `stream=true`：走 SSE 翻译路径；否则响应直通。

## 响应流式转换（`StreamSession`）

对上游每个 SSE 事件：

- `content_block_start`：`type=text` 时注册 `_TextBlockState`（`StreamingMarkdownSplitter` + original/translated 累计），把起始事件中的初始文本移到 buffer，先发 `text=""` 的 start；其它块原样。
- `content_block_delta`：仅 `text_delta` 进 splitter：
  - prose 块 → `translate_preserving_ws(en2zh)`（失败回退原文）→ 合成 `content_block_delta` 事件；
  - 代码围栏行/空白 → 原样合成 `text_delta`。
  - 其它 delta（`thinking_delta`、`input_json_delta`、`signature_delta` 等）原样。
- `content_block_start`（`tool_use`）：若工具名是 `AskUserQuestion` / `ExitPlanMode`，登记工具块状态；其它工具原样流式透传。
- `content_block_delta`（工具块）：`input_json_delta.partial_json` 全部缓冲、暂不下发；到 stop 时解析完整 JSON → 批量翻译用户可见字段（`tool_inputs` 一次 JSON-in/JSON-out 批调用，fenced code/其它字段/中文原值保留）→ 作为单个 `input_json_delta` 下发，再发 stop；解析/翻译失败或未变化则原样回显原始 JSON。普通工具（Bash/Edit/Write/…）不缓冲不改写。
- `content_block_stop`：文本块 `splitter.flush()` 输出剩余翻译；若 `translated != original` 写 `rev:sha256(translated) -> original`；原样发 stop。
- `message_stop` / EOF：兜底 flush 未闭合块，发 stop 后收尾。
- 非文本事件、错误事件、未知 JSON：原样透传。

Splitter 规则：按行处理；行首围栏（≤3 空格 + ≥3 个 `` ` `` 或 `~`）进入 raw 模式直到闭合围栏（字符相同、长度≥开启长度）；空行触发 prose flush；prose 累积 ≥ `min_chars`(260) 且句子结束触发 flush；无换行的长行 ≥ `min_chars` 且有句末标点/≥ `max_chars`(900) 时切分，保留 `_buf` 空白；`flush()` 对未闭合围栏全部 raw。

## 翻译器与缓存

- 提示词要求纯翻译，原样保留 inline code、命令、flag、路径、URL、XML 标签、JSON key、Markdown 结构；fenced code 在调用前已结构隔离。
- 批量翻译 `translate_batch(texts, en2zh)`：JSON 对象（数字 key → 字符串）进、JSON 对象出，一次调用翻译 AskUserQuestion 全部字段 / ExitPlanMode 计划片段；`CachedTranslator.translate_batch` 逐条查缓存、去重后批量请求、失败返回 `None` 由调用方回退原文。语言检测忽略 inline code / URL（避免中文里含 inline code（如修复某 `.py` 文件）被误判为英文）。
- Anthropic 风格：`{base_url}/v1/messages`，带 `anthropic-version: 2023-06-01`、`stream:false`、`temperature:0`、`max_tokens` 估算、默认 `thinking:{"type":"disabled"}`（400 提到 thinking 自动去字段重试；400 提到 temperature 同理）；解析 `content[].text`，兼容被错误标成 SSE 的响应。
- OpenAI 风格：`{base_url}/chat/completions`，system+user messages、`stream:false`、`temperature:0`；解析 `choices[0].message.content`（字符串或分片列表）。
- 重试：429/5xx/网络错误按 `max_retries` 退避一次；4xx 鉴权错误不重试。
- `CachedTranslator`：key = `tr:{provider}:{model}:{base_url hash}:{direction}:{sha256(text)}`；失败返回 `None` 并记日志，不缓存。
- 反向映射 key = `rev:{sha256(translated)}`；与模型无关，跨会话/跨 `--resume` 有效。

## 代理与 HTTP 细节

- 监听 `127.0.0.1` 随机端口；`/__claude_cn_health` 本地返回健康 JSON。
- 上游连接用 `http.client`，保留请求鉴权与 Anthropic beta 头、路径+query，剔除 hop-by-hop 与 `accept-encoding`（强制 identity，避免压缩 SSE 无法解析）。
- 响应统一 chunked 转发；保留上游状态码/错误体/rate-limit 头。
- 上游连接失败返回 502 Anthropic error JSON；流式中途异常写 `event: error` 后收尾。
- 线程模型：`ThreadingHTTPServer(daemon_threads=True)`，每请求独立线程；缓存 SQLite 用进程内锁串行写（WAL）。

## 安全与隐私

- 代理只绑定本地回环；不记录 Authorization/API key；日志仅记错误摘要和长度；密钥脱敏展示。
- 配置/缓存/日志均写用户目录，仓库内无私密信息。
- 不修改 `~/.claude/settings.json`，仅使用 `--settings` 注入本次子进程环境覆盖。
