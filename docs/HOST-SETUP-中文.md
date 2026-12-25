# 接入 Claude Code、Codex 和其他软件

[English](HOST-SETUP.md) · [安装](DEPLOYMENT-中文.md) · [让 AI 助手替你装](AGENT-SETUP-中文.md)

安装时已经自动接入电脑上有的软件。后来才装的软件，补一条命令：

```bash
~/.evolving-profile/bin/ep connect
```

也可以指定：`ep connect claude codex`；断开用 `ep disconnect codex`。Windows 把 `ep` 换成 `ep.cmd`。

| 名称 | 软件 | 工具 | 自动记录和自动送记忆 | 你还要做的 |
| --- | --- | --- | --- | --- |
| `claude` | Claude Code（命令行和桌面版的 Code 页） | 有 | 有 | 新开一个会话 |
| `codex` | Codex（命令行和桌面版） | 有 | 有 | 输入 `/hooks`，把 EP 的 5 项设为信任；Codex 不允许别的程序代劳 |
| `claude-desktop` | Claude 桌面版的普通聊天 | 有 | 没有，软件不提供这种入口 | 完全退出再打开 |
| `cursor`、`workbuddy`、`antigravity` | 对应软件 | 有 | 不由安装器配置 | 完全退出再打开 |

命令只往对应软件的设置里加入 EP 自己的条目，你原有的设置不动，改之前会在旁边留一份 `.pre-ep-时间` 的备份。重复运行不会重复添加。

## 确认接上了

`ep doctor` 会用每个已接入软件的真实设置跑一遍钩子和工具。然后在软件里新开会话问一句：

> 用 EP 的 user_preference 看看你记得我的哪些偏好，告诉我实际返回了几条。

新装的库是空的，返回 0 条就是正常；看不到这个工具才是没接上。

## 其他支持 MCP 的软件

用标准输入输出方式添加一个 MCP 服务，路径换成你自己的家目录：

```json
{
  "mcpServers": {
    "evolving_profile_controller": {
      "command": "/你的家目录/.evolving-profile/runtime/python-3.11/bin/python",
      "args": ["/你的家目录/.evolving-profile/runtime/host-adapter/evolving_profile_controller_mcp.py"]
    }
  }
}
```

Windows 的 Python 在 `.evolving-profile\\runtime\\python-3.11\\Scripts\\python.exe`。不需要写端口或地址，EP 自己的 Python 知道。

## 7.0：宿主侧有什么变化

- **机器可读的能力矩阵**：`config/host-capabilities.v1.json` 记录每个宿主的注入上限、钩子与信号、哪些验证过、哪些是已知缺口。请把你在用的每个宿主的真实上限填进去：矩阵里没有的宿主会被裁到保守默认（9000 字符，除非用 `EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT` 另设）。
- **只有 Claude 系宿主报告压缩信号。** Claude 桥接给压缩后的第一条提问打标记，读路径据此注入交接卡；Codex 报 `source=compact`；其他宿主没有地方承载它，所以压缩后不会出现交接卡。
- **Codex、WorkBuddy、Claude 桌面端记录的用户文字用同一套清理**：EP 自己的块与宿主的 `system-reminder` 块被剥掉（消息中段与结尾的块只在能对上本会话送达记录时才剥；`EP_STRIP_REMINDER_REQUIRES_DELIVERY` 把这一条也用到 `system-reminder`）；代码围栏里的文字保留；本身就是压缩续接摘要的用户消息不记录。Codex 的注入落在 `developer` 角色，捕获从不读它。
- **宿主身份**：共用客户端与控制器带 `X-EP-Host`、`X-EP-Host-Model`；MCP 的 `clientInfo` 只记录、不用来猜宿主，除非设 `EVOLVING_PROFILE_MCP_CLIENTINFO_HOST=on`。认不出的调用方是 `unidentified:<入口名>`。
- **验证仍然是每个宿主手动做。** `host-adapter/lib/host_integration/probes.py` 为每个宿主打印要执行的命令；只有一个人在该宿主里发了一句话、并且回执出现，才算验证过。豆包、Antigravity、Trae 用的辅助脚本在本仓库之外：它们的归因与剥离行为不在本版覆盖范围内，Antigravity 的第一次注入是否留在后续调用的上下文里没有验证。观察期内 Claude Code CLI 没有流量，实际上应当视为未验证。
- **从宿主压缩摘要抽出来的记忆**（宿主模型写的回顾，曾被当成用户说的话入库）现在不再被捕获，存量可以用 `api/tools/mark_host_generated_sources.py` 打标；标记会存在这类行上，但读路径目前还没有任何地方把它显示出来。
- **Windows 与其他宿主**：不变，见 [host-integrations](host-integrations/README-中文.md)。

## 官方参考（2026-10-17 核对）

- [Codex MCP](https://developers.openai.com/codex/mcp)、[Hooks](https://developers.openai.com/codex/hooks)
- [Claude Code MCP](https://code.claude.com/docs/en/mcp)、[Hooks](https://code.claude.com/docs/en/hooks)
- [Claude Code 桌面配置](https://code.claude.com/docs/en/desktop#shared-configuration)
- [Claude Desktop 本地 MCP 与扩展](https://support.claude.com/en/articles/10949351-getting-started-with-local-mcp-servers-on-claude-desktop)

以上说明宿主能力，不是 EP 完整适配证书。
