"""Connect the AI tools on this computer to the local EP, and disconnect them again.

Every file is backed up beside itself before it is changed, and only EP's own entry in it is touched.

    python -m v6.host_connect list
    python -m v6.host_connect connect [claude codex ...]      default: every tool found
    python -m v6.host_connect disconnect [claude codex ...]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from v6.services import default_state_root, python_of

ENTRY = "evolving_profile_controller"
HOOK_MARK = "host-adapter/"
JSON_HOST_IDS = {"claude-desktop": "claude_desktop_chat", "cursor": "generic_mcp"}
CODEX_HOOKS = {"SessionStart": ("session_start.py", 15), "UserPromptSubmit": ("recall.py", 30),
               "PostToolUse": ("post_tool_use.py", 15), "PreCompact": ("pre_compact.py", 10), "Stop": ("retain.py", 45)}


def config_home() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def json_hosts() -> dict[str, tuple[Path, Path]]:
    """Tools whose MCP servers are one JSON file: name -> (folder that shows the tool is here, the file)."""
    home, desktop = Path.home(), config_home() / "Claude"
    return {
        "claude-desktop": (desktop, desktop / "claude_desktop_config.json"),
        "cursor": (home / ".cursor", home / ".cursor" / "mcp.json"),
        "workbuddy": (home / ".workbuddy", home / ".workbuddy" / "mcp.json"),
        "antigravity": (home / ".gemini" / "config", home / ".gemini" / "config" / "mcp_config.json"),
    }


def found() -> list[str]:
    names = [name for name, folder in (("claude", ".claude"), ("codex", ".codex"))
             if shutil.which(name) or (Path.home() / folder).is_dir()]
    return names + [name for name, (folder, _file) in json_hosts().items() if folder.is_dir()]


def server(root: Path, host: str) -> dict:
    if host == "claude":  # it runs in several forms; this start file finds out which
        return {"type": "stdio", "command": str(python_of(root / "runtime")),
                "args": [str(root / "claude-code" / "mcp_server.py")], "env": {"PYTHONUTF8": "1"}}
    return {"command": str(python_of(root / "runtime")),
            "args": [str(root / "runtime" / "host-adapter" / "evolving_profile_controller_mcp.py")],
            "env": {"EVOLVING_PROFILE_HOST_ID": host, "EVOLVING_PROFILE_ACCESS_MODE": "read-only",
                    "EVOLVING_PROFILE_GUIDANCE_SRC": str(root / "runtime" / "guidance"),
                    "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}}


def save(path: Path, text: str) -> None:
    before = path.read_text(encoding="utf-8") if path.is_file() else None
    if text == before:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.resolve()  # a dotfiles link stays a link
    if before is not None:
        shutil.copy2(target, target.with_name(f"{target.name}.pre-ep-{time.strftime('%Y%m%d%H%M%S')}"))
    temporary = target.with_name(target.name + ".ep-tmp")
    temporary.write_text(text, encoding="utf-8")
    if before is not None:
        shutil.copymode(target, temporary)
    os.replace(temporary, target)


def read_json(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    value = json.loads(text) if text.strip() else {}
    if not isinstance(value, dict):
        raise ValueError(f"{path} is not a JSON object")
    return value


def set_json_server(path: Path, entry: dict | None) -> None:
    value = read_json(path)
    servers = value.setdefault("mcpServers", {})
    if entry is None:
        servers.pop(ENTRY, None)
    else:
        servers[ENTRY] = entry
    if entry is not None or path.is_file():
        save(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def command_line(root: Path, script: Path) -> str:
    """Forward slashes and no needless quotes: the same line works in sh, Git Bash, cmd and PowerShell."""
    utf8 = ["-X", "utf8"] if os.name == "nt" else []  # Windows reads and writes in the local code page otherwise
    parts = [python_of(root / "runtime").as_posix(), *utf8, script.as_posix()]
    return " ".join(f'"{part}"' if " " in part else part for part in parts)


def codex_toml(text: str, entry: dict | None) -> str:
    """config.toml with EP's own table replaced; everything else, comments included, stays as it is."""
    kept, skipping = [], False
    for line in text.splitlines(keepends=True):
        header = re.match(r"\s*\[+\s*([^\]]+?)\s*\]", line)
        if header:
            name = header.group(1).replace('"', "").replace("'", "")
            skipping = name == f"mcp_servers.{ENTRY}" or name.startswith(f"mcp_servers.{ENTRY}.")
        if not skipping:
            kept.append(line)
    result = "".join(kept)
    if entry is None:
        return result
    quote = lambda value: json.dumps(value, ensure_ascii=False)  # noqa: E731  JSON strings are TOML basic strings
    table = [f"[mcp_servers.{ENTRY}]", f"command = {quote(entry['command'])}", f"args = {quote(entry['args'])}",
             "startup_timeout_sec = 120.0", "tool_timeout_sec = 120.0", "", f"[mcp_servers.{ENTRY}.env]"]
    table += [f"{key} = {quote(value)}" for key, value in entry["env"].items()]
    return (result.rstrip("\n") + "\n\n" if result.strip() else "") + "\n".join(table) + "\n"


def set_codex(root: Path, on: bool) -> str:
    folder = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config = folder / "config.toml"
    save(config, codex_toml(config.read_text(encoding="utf-8") if config.is_file() else "",
                            server(root, "codex") if on else None))
    hooks_file = folder / "hooks.json"
    value = read_json(hooks_file)
    hooks = value.setdefault("hooks", {})
    scripts = {script for script, _seconds in CODEX_HOOKS.values()}

    def ours(group: dict) -> bool:
        return any(HOOK_MARK in (line := str(h.get("command")).replace("\\", "/")) and ".evolving-profile" in line
                   and any(script in line for script in scripts) for h in group.get("hooks", []))

    for event in list(hooks):
        hooks[event] = [group for group in hooks[event] if not ours(group)]
        if not hooks[event]:
            del hooks[event]
    if on:
        for event, (script, seconds) in CODEX_HOOKS.items():
            line = command_line(root, root / "runtime" / "host-adapter" / script)
            hooks.setdefault(event, []).append({"hooks": [{"type": "command", "command": line, "timeout": seconds}]})
    if on or hooks_file.is_file():
        save(hooks_file, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    return "连接和自动记忆已配置。Codex 要求你亲自信任钩子：打开 Codex 输入 /hooks，把 EP 的 5 项设为信任" if on else "已移除"


def set_claude(root: Path, on: bool) -> str:
    """Terminal and the desktop app's Code tab read the same two files."""
    set_json_server(Path.home() / ".claude.json", server(root, "claude") if on else None)
    arguments = [sys.executable, str(root / "claude-code" / "install_cli_hooks.py"), "--ep-home", str(root)]
    # Named here, not left to the script's own idea of the home folder.
    arguments += ["--settings", str(Path.home() / ".claude" / "settings.json"), "--python", str(python_of(root / "runtime"))] + ([] if on else ["--uninstall"])
    done = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8", check=False)
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip()[-300:])
    return "连接和自动记忆已配置，新开一个会话生效" if on else "已移除"


def apply(root: Path, names: list[str], on: bool = True) -> dict[str, dict]:
    results = {}
    for name in names:
        try:
            if name == "claude":
                detail = set_claude(root, on)
            elif name == "codex":
                detail = set_codex(root, on)
            else:
                _folder, path = json_hosts()[name]
                set_json_server(path, server(root, JSON_HOST_IDS.get(name, name)) if on else None)
                detail = "查询工具已接上，重启该软件生效（不自动记录对话）" if on else "已移除"
            results[name] = {"ok": True, "detail": detail}
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            results[name] = {"ok": False, "detail": f"{type(error).__name__}: {error}"}
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("list", "connect", "disconnect"))
    parser.add_argument("hosts", nargs="*")
    parser.add_argument("--state-root", type=Path, default=default_state_root())
    args = parser.parse_args(argv)
    if args.action == "list":
        print(json.dumps(found()))
        return 0
    results = apply(args.state_root, args.hosts or found(), args.action == "connect")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(row["ok"] for row in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
