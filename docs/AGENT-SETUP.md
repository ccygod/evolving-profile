# Installation and troubleshooting guide for AI agents

[简体中文](AGENT-SETUP-中文.md) · [Installation guide for people](DEPLOYMENT.md)

**You are a person**: send this to an assistant that can work on your computer (Claude Code, Codex, …) and leave the rest to it.

```text
Install Evolving Profile on this computer: https://github.com/ccygod/evolving-profile
After cloning, read docs/AGENT-SETUP.md completely and follow it to install and check. If something does not pass, use
its table; at the end report to me in its format.
```

It is installed already and something is wrong:

```text
Evolving Profile on my computer has a problem. Read ~/.evolving-profile/AGENT-GUIDE-EN.md completely, check and repair
it as described there, then tell me the cause and the result.
```

**You are the AI agent**: start here and go in order. EP's own output is in Chinese; the messages are quoted below as they appear.

## Rules

1. Use only the installer and the `ep` command. Do not do any step by hand and do not change ports, code, the database or files in `~/.evolving-profile`. The installer writes all settings together; one changed by hand no longer fits the others.
2. **Never delete `~/.evolving-profile` or `~/.pg0`**: they hold the user's memories. Installing again does not need it.
3. Never have the user paste a key into the chat. Never show the contents of `profiles/`, `state/setup.json`, `state/local-env.json` or `backups/`: passwords, keys and memories are in there.
4. No `sudo`, no root. Do not close other programs to free a port; the installer takes another one.
5. Do not run `scripts/verify-install.py`: it writes made-up memories and is for test machines. `ep doctor` is the check and leaves nothing behind.
6. When everything the matching row of the table says has been tried and the problem is still there, stop and report. Do not invent a way around it.
7. Run whatever takes longer than a minute or two (the installer, `ep doctor`) with your own background feature, so that a command time limit does not cut it off.

`ep` means `~/.evolving-profile/bin/ep`, on Windows `%USERPROFILE%\.evolving-profile\bin\ep.cmd`.

## Step 1: what is there

| You find | Then |
| --- | --- |
| `~/.evolving-profile/state/runtime-deploy.json` | Stop. This is the maintainer's own installation; the installer leaves it alone |
| `~/.evolving-profile/state/setup.json` | Installed. To update go to step 3; to repair start with step 4 |
| `~/.evolving-profile` without either file | An old version or half an installation. Delete nothing and install as usual from step 2; the former bank name and database are kept |
| nothing | A new installation. Go to step 2 |

**Your own permissions**: the installer needs the network, the user's home folder and start-at-login. If you run in a sandbox (Codex does by default), **first** ask the user for permission to run the installer outside it, and stop if they refuse. Otherwise you get `Operation not permitted`, `Permission denied` or failed name lookups, which are not EP's fault.

## Step 2: ask the user two things

1. **Configure a chat model now?** It distils conversations into conclusions; any OpenAI-compatible endpoint works. EP is usable without one: conversations are recorded and can be found, and a model can be added in the console later.
   **Better not now**: afterwards the user fills it in on the console's settings page, and the key never passes through you.
   Give the installer the model options only when `EP_LLM_API_KEY` is already in your own environment.
   If the user has sent you the key: do not use, repeat or store it. Have them enter it in the console and advise them to replace it with a new one.
2. **Are they in mainland China?** Then add `--mirror cn`.

## Step 3: install

A rehearsal first. It takes seconds and does not install EP (it installs uv when that is missing). On Windows use the Windows command below with `--dry-run` added:

```bash
./scripts/install.sh --yes --dry-run
```

Then the installation. The first time takes 5 to 15 minutes: **run it in the background with its output in a file**. Use your own background feature if you have one; otherwise these lines return at once:

```bash
nohup ./scripts/install.sh --yes > ep-install.log 2>&1 &
```

Windows (no administrator, no WSL):

```powershell
Start-Process cmd -WindowStyle Hidden -ArgumentList '/c powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 --yes > ep-install.log 2>&1'
```

The log is UTF-8; read it in PowerShell with `Get-Content ep-install.log -Encoding UTF8 -Tail 40`.

Add `--mirror cn` or `--llm-base-url URL --llm-model NAME` after `--yes` when needed. Other options: [Deployment](DEPLOYMENT.md).

Progress goes from `[1/6]` to `[6/6]`. Steps 2 and 3 download and may be slow. Step 6 prints `等待：…` (waiting for) with the parts that are not up yet; creating the database takes some minutes the first time.

Look at the end of the log every half minute until one of these appears:

- `装好了。`: done, go to step 4.
- `没有完成：` and the reason: look it up in the [table](#troubleshooting), then **run the same command again**. It continues; finished downloads are kept.
- The installer has ended without either: show the user the last 30 lines of the log.

When you **run the installer again**, to update or to repair, memories, password, ports, the chat model and the address of an own database are kept and need not be given. `--mirror cn`, `--hosts`, `--no-autostart` and `--no-console` are not remembered: add the ones used before, and ask the user if you do not know.

## Step 4: check

```bash
~/.evolving-profile/bin/ep doctor
```

One to two minutes; run it in the background. It writes a memory, finds it and deletes it (in a bank of its own, not the user's), and runs the hooks and tools once.

| Output | Meaning |
| --- | --- |
| `通过` | passed |
| `没通过 name：reason` | failed: look up name and reason below. For a service that is down, the telling lines of its log follow. When several failed, start with the first: the others often only depend on it |
| `要你做 codex：…` | not a fault: something only the user can do, see step 5 |
| last line `全部通过`, exit code 0 | everything passed |

`ep status` shows only which parts run, the version and the console's address (`web`).

`ep doctor` proves EP's side. To see that the app really uses it, have the user open a **new session** in Claude Code or Codex and ask:

> Use EP's user_preference to see which preferences you remember about me, and tell me how many it returned.

A new bank is empty, so 0 is right. Only a missing tool means it is not connected.

## Step 5: what the user has to do

Mention only what applies to this computer:

- **Codex**: enter `/hooks`, trust EP's entries, then open a new session. Run `ep doctor` again if you like: it worked when the line `要你做 codex` is gone. Without that the tools work, but nothing is recorded or delivered automatically. You cannot do it for them, and must not edit the trust records in `config.toml`.
- **Claude Code**: open a new session. Sessions already open do not change.
- **Ordinary chat in Claude Desktop, Cursor, WorkBuddy, Antigravity**: quit completely and open again. These get the query tools only; the installer sets up no automatic recording for them.
- **No chat model yet**: add one on the console's settings page to get conclusions distilled.

## Step 6: report

```text
Result: installed / not installed (stuck at which step)
Version: (~/.evolving-profile/runtime/VERSION)
Console: (address from ep status)
Check: ep doctor passed / what did not pass and why
Connected: claude, codex …
Problems handled: what happened and what solved it (or none)
You still have to: …
```

## Troubleshooting

The left column quotes what appears in the output or a log. Find the quote, then do what the right column says.

### While installing

| Message | Cause | What to do |
| --- | --- | --- |
| `uv 没有装上` or `uv could not be installed` | astral.sh cannot be reached; **in a sandbox, treat it as a sandbox problem first** | In a sandbox: ask to run outside it. Otherwise try with `--mirror cn`, or set `https_proxy`; failing that install uv: macOS `brew install uv`, Windows `winget install astral-sh.uv` |
| `Python 3.11 没有下载下来`, `多半是网络中断`, `下载不下来` | download interrupted or blocked | In mainland China add `--mirror cn` and run again. Elsewhere run again once, then set `https_proxy`. The embedding model is tried from two places either way; if it still fails a proxy is needed |
| `Operation not permitted`, `Permission denied` | you are in a sandbox, or the folder belongs to another user | Ask to run outside the sandbox. If `ls -ld ~/.evolving-profile` shows root, it was once installed with sudo: have the user change the owner back |
| `请不要用 root 或 sudo 安装` | the database refuses to run as root | Use the normal user. In a container create one first |
| `磁盘只剩` | less than about 6 GB free | Tell the user; they decide what to delete. `--no-console` saves about 1 GB |
| `自带数据库需要 macOS 14`, `自带数据库目前只有 64 位 x86 的 Windows`, `自带数据库需要 glibc` | no built-in database for this system | Ask the user: update the system, or give an own PostgreSQL with pgvector through `--database-url` |
| `已被别的程序占用` | a port is taken | Nothing: another one is already chosen. Use the address from `ep status` |
| `给了模型但没有密钥` | your process does not see `EP_LLM_API_KEY` | Install without the model options; the user adds it in the console |
| `大模型没有测通` | the reason follows: wrong key (密钥不对), no permission (没有权限), wrong address or model (地址或模型名不对), quota used up (额度用完) | The user corrects it. The address usually ends in `/v1`. Or install without a model first |
| `另一个安装正在进行` | the installation before was not really cut off and still runs | Do not start another; keep watching its log |
| `正在运行的 EP 停不下来` | an old process hangs | `ep stop`, then again; failing that the user restarts the computer |
| `一启动就退出，已经试了几次` | a service does not start | Its log is printed below the message; look its text up under "A service does not answer" |
| `但这个系统不能登记开机自启` | no systemd (often WSL or containers) | EP is running. Tell the user to run `ep start` after each restart |
| `没有接上` | an app's settings file cannot be written, often because it is not valid JSON to begin with | Show the user the reason, repair that file, then `ep connect`. Never empty a user's settings file |
| `由 scripts/deploy-runtime.py 维护` | the maintainer's computer | Stop |

### When `ep doctor` does not pass

| Failed | What to do |
| --- | --- |
| any service `没有应答` | If the log lines shown contain a text from the next section, do what that row says. Otherwise wait a minute and check again (a crashed service is started again), then `ep restart`, then the next section |
| `记忆读写` with `大模型没有回应` | The user checks address (usually ending in `/v1`), key and balance on the console's settings page. Saving restarts what is needed. `APIConnectionError` means it cannot be reached: background services do not see a terminal's proxy settings, so use an address reachable without one, or have the user switch the proxy program to global mode |
| `记忆读写`, other reasons | Read the last 30 lines of `logs/api.log` and use the next section |
| `hook_run`, `mcp_read` with `秒内没有返回` or `秒内没有答完` | The computer is busy or EP has just started. Wait two minutes and check again |
| `hook_run`, `mcp_read` with other reasons, or `contract`, `receipt`, `synthetic_mark` | Program files are incomplete. Run the installer again; memories stay |

### A service does not answer

Logs are in `~/.evolving-profile/logs/`, one file per service. `services.log` is the supervisor's: who was started and who ended when. Find the service there, then read its own log.

| In the log | What to do |
| --- | --- |
| `services.log` has nothing recent | The supervisor is not running: `ep start` |
| `ended with -9` again and again | Usually out of memory. The user closes large programs, then `ep restart` |
| `address already in use`, `WinError 10048` | Another program took the port later. Run the installer again: it changes the port everywhere. No need to find out which program it is |
| `No space left on device` | The disk is full. The user makes room, then `ep restart` |
| `ModuleNotFoundError`, `ImportError` | Incomplete packages. Run the installer again |
| `password authentication failed`, `connection refused` | The database is down, or settings were changed by hand. `ep restart`, then the installer again |
| Files quarantined or access denied on Windows | An antivirus program. The user allows `%USERPROFILE%\.evolving-profile` and `%USERPROFILE%\.pg0`, then the installer again. Do not turn the antivirus off yourself |

### Everything passes, but it does not work as expected

| The user says | Cause and remedy |
| --- | --- |
| The app shows no EP tools | No new session, or the app was not quit completely. Otherwise `ep connect` and open it again |
| In Codex the tools work but nothing is recorded | The hooks are not trusted, see step 5 |
| What was just said cannot be found | Check in order: (1) was this session opened **after** the installation? Earlier ones are not recorded; (2) are the Codex hooks trusted? (3) if both, it is normal: a conversation is stored after about ten quiet minutes |
| Quotes are found, but no conclusions or preferences | No chat model, or its quota is used up. See the console's settings page |
| The console does not open | The port may have changed: use the address from `ep status`. Installed with `--no-console` there is none; run the installer again without it. If the new address does not open either, see `console` in `ep doctor` |
| Claude Code or Codex was installed later | `ep connect` |
| Installed in WSL, but Windows apps cannot use it | WSL serves only WSL. Install it in Windows as well |

## Order of repair

When the table has the message, follow the table. Otherwise go from mild to strong. Run `ep doctor` after each and stop when it passes:

1. Wait a minute and check again.
2. `ep restart`.
3. Run the installer again; clone the source again if it is gone. Programs are replaced, **memories, settings and passwords stay**.
4. Stop and report as in step 6, with the failed lines and the last 30 lines of the matching log. If the user wants, file them as a [GitHub issue](https://github.com/ccygod/evolving-profile/issues). **Go through every line first**, remove names, keys, home paths and conversation text, and show the user what you will send.

## Update, back up, remove

- Update: `git pull` in the source folder, then the same installation command.
- Back up: `ep backup`; one is made every day, seven are kept, each with restore steps.
- Remove: the installation command with `--uninstall`. It stops the services and disconnects the apps; memories stay. Whether to delete `~/.evolving-profile` is for the user to decide and do.

How to use the memories afterwards is told to you by the hooks; see also the [usage guide](AGENT-USAGE.md).
