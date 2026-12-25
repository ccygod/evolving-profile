# Connecting Claude Code, Codex and other apps

[简体中文](HOST-SETUP-中文.md) · [Installation](DEPLOYMENT.md) · [Let an AI agent install it](AGENT-SETUP.md)

The installer already connected the apps it found. For one you installed later:

```bash
~/.evolving-profile/bin/ep connect
```

Or name them: `ep connect claude codex`; `ep disconnect codex` undoes it. On Windows use `ep.cmd`.

| Name | App | Tools | Automatic capture and recall | What is left for you |
| --- | --- | --- | --- | --- |
| `claude` | Claude Code (CLI, and the Code tab of the desktop app) | yes | yes | Open a new session |
| `codex` | Codex (CLI and desktop) | yes | yes | Type `/hooks` and trust the 5 entries of EP; Codex lets no other program do that |
| `claude-desktop` | Ordinary chat in the Claude desktop app | yes | no, the app has no such entry point | Quit completely and open it again |
| `cursor`, `workbuddy`, `antigravity` | The app of that name | yes | not set up by the installer | Quit completely and open it again |

The command only adds EP's own entries. Your other settings stay, a copy named `.pre-ep-<time>` is left next to every file it changes, and running it twice adds nothing twice.

## Check that it works

`ep doctor` runs the hooks and tools with the real settings of every connected app. Then open a new session in the app and ask:

> Use EP's user_preference to see which of my preferences you know, and tell me how many it returned.

A new bank is empty, so 0 is right. Not seeing the tool at all means it is not connected.

## Any other app that speaks MCP

Add a stdio server, with your own home folder in the paths:

```json
{
  "mcpServers": {
    "evolving_profile_controller": {
      "command": "/your/home/.evolving-profile/runtime/python-3.11/bin/python",
      "args": ["/your/home/.evolving-profile/runtime/host-adapter/evolving_profile_controller_mcp.py"]
    }
  }
}
```

On Windows, Python is at `.evolving-profile\\runtime\\python-3.11\\Scripts\\python.exe`. No ports or addresses are needed: EP's own Python knows them.

## 7.0: what changed on the host side

- **Machine-readable capability matrix**: `config/host-capabilities.v1.json` records per host the injection limit, hooks and signals, what is verified and what is a known gap. Fill in the real limit of every host you use: a host that is missing from it is trimmed to a conservative default (9,000 characters unless `EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT` says otherwise).
- **Only Claude hosts report a compaction signal.** The Claude bridge marks the first prompt after a compaction so the read path can inject a handoff card; Codex reports `source=compact`; for other hosts there is nowhere to carry it, so no card appears after a compaction.
- **Recorded user text is cleaned the same way for Codex, WorkBuddy and Claude desktop**: EP's own blocks and host `system-reminder` blocks are stripped (a block in the middle or at the end of a message only when it matches this session's delivery record; `EP_STRIP_REMINDER_REQUIRES_DELIVERY` extends that to `system-reminder`); text inside code fences stays; a user message that is a compaction-continuation summary is not recorded. Codex injections sit in the `developer` role, which capture never reads.
- **Host identity**: the shared client and the controller send `X-EP-Host` and `X-EP-Host-Model`; MCP `clientInfo` is only recorded, not used to guess the host, unless `EVOLVING_PROFILE_MCP_CLIENTINFO_HOST=on`. An unidentifiable caller is `unidentified:<entry>`.
- **Verification is still manual per host.** `host-adapter/lib/host_integration/probes.py` prints the command for each host; a host counts as verified only after a person sent one message in it and the receipt shows up. Doubao, Antigravity and Trae use helper scripts that live outside this repository: their attribution and strip behaviour are not covered by this release, and whether Antigravity keeps the first injection in later calls is unverified. Claude Code CLI had no traffic in the observation window, so treat it as unverified in practice.
- **Memory extracted from a host's compaction summary** (the recap the host's model wrote, once recorded as if the user had said it) is no longer captured, and old rows can be marked with `api/tools/mark_host_generated_sources.py`; the marker is stored on each such row, but nothing in the read path displays it yet.
- **Windows and the other hosts**: unchanged; see [host-integrations](host-integrations/README.md).

## Official references, checked 2026-10-17

- [Codex MCP](https://developers.openai.com/codex/mcp), [Codex Hooks](https://developers.openai.com/codex/hooks)
- [Claude Code MCP](https://code.claude.com/docs/en/mcp), [Hooks](https://code.claude.com/docs/en/hooks)
- [Claude Code desktop shared configuration](https://code.claude.com/docs/en/desktop#shared-configuration)
- [Claude Desktop local MCP and extensions](https://support.claude.com/en/articles/10949351-getting-started-with-local-mcp-servers-on-claude-desktop)

These document host capabilities, not an EP end-to-end certification.
