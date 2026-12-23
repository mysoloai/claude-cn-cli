# 需求：翻译实时可视化（translation visibility）

## 一句话定位

让用户在使用 `claude-cn-cli` 时实时看到「用户中文输入 → 实际发送给 Claude 的英文译文」以及「Claude 英文输出 → 流式中文译文」，确认翻译真的发生。

## 方案与取舍

| 方案 | 思路 | 代价 | 结论 |
|---|---|---|---|
| A. 仅日志/调试输出 | 写日志让用户事后查 | 不实时、不直观，TUI 中不易查看 | 不够 |
| B. TUI statusLine 插件 + 浏览器实时看板（选中） | 代理把翻译事件写入单会话状态文件与全局事件日志；`claude-cn-cli` 自动注入/串接 statusLine 显示徽标；`claude-cn dashboard` 在本地浏览器流式展示原文/译文 | 需处理已有 statusLine 串接、隐私权限、事件日志轮转 | **采用** |
| C. 重写 TUI / 终端截屏翻译 | 在终端层做可视化 | 破坏原版 CLI 行为，升级脆弱 | 放弃 |

## 硬约束

1. **不破坏原版 CLI / 已有 statusLine**：通过注入 `--settings.statusLine` 串接原有 command 状态行（原输出保留在下一行）；不写 `~/.claude/settings.json`；可用 `CLAUDE_CN_STATUSLINE_DISABLE=1` 关闭。
2. **只展示真实翻译结果**：事件来自真实请求/SSE 翻译路径（`input` / `output_chunk` / `output_done`），不伪造、不改写请求语义。
3. **失败可见**：失败/超时/回退原文以 `✗ / ⚠` 明确标注，不假装成功。
4. **只在本机、权限收紧、不含密钥**：状态/事件文件 600、目录 700，仅 loopback 看板；不记录鉴权头/API key。
5. **fail-open**：观测写文件/状态行/看板任何异常不得影响翻译与 Claude 主链路。

## 验收标准

- [x] 交互式 TUI 自动出现 `🌐 中→英 ✓ ... → "..." │ 英→中 ...` 实时徽标，原有 statusLine 保留在下一行。
- [x] `claude-cn dashboard` 展示每轮中文原文 ↔ 实际英文译文、输出流式中文、耗时/缓存/失败状态。
- [x] `-p` 冒烟事件写入 `events.jsonl` 与状态文件；状态文件会话结束清理。
- [x] `CLAUDE_CN_STATUSLINE_DISABLE=1` 可关闭状态栏注入；已有非 command 类型 statusLine 不被覆盖。
- [x] 离线单测覆盖 events/statusline/dashboard/request/streaming/proxy/launcher；回归脚本通过。
