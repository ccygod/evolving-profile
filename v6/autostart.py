"""Cross-platform OS Auto-Start Manager for Evolving Profile 6.1+ (macOS / Windows / Linux).

One entry, the supervisor (v6/services.py); it starts and restarts everything else:
- macOS:   ~/Library/LaunchAgents/com.evolving-profile.services.plist
- Windows: a hidden launcher in the user's Startup folder (a logon task would need administrator rights)
- Linux:   ~/.config/systemd/user/evolving-profile-services.service

Where none of these exists (a container, WSL without systemd) the supervisor is started once and the result says so.

Usage:
  python -m v6.autostart status
  python -m v6.autostart install [--dry-run] [--code-root PATH] [--data-root PATH]
  python -m v6.autostart uninstall [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from v6.services import python_of


def build_service_specs(code_root: Path, data_root: Path) -> list[dict[str, Any]]:
    py = python_of(data_root / "runtime")
    return [{
        "id": "services",
        "label": "com.evolving-profile.services",
        "program": [str(py if py.is_file() else sys.executable), "-m", "v6.services", "run", "--state-root", str(data_root)],
        "cwd": str(code_root),
        "env": {"PYTHONPATH": str(code_root), "PYTHONUTF8": "1", "PATH": os.environ.get("PATH", "")},
        "log": str(data_root / "logs" / "services.log"),
    }]


def render_macos_plist(spec: dict[str, Any]) -> str:
    args_xml = "\n".join(f"    <string>{escape(a)}</string>" for a in spec["program"])
    env_xml = "\n".join(f"    <key>{k}</key><string>{escape(v)}</string>" for k, v in spec["env"].items())
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n<dict>\n'
        f'  <key>Label</key><string>{spec["label"]}</string>\n'
        f'  <key>ProgramArguments</key>\n  <array>\n{args_xml}\n  </array>\n'
        f'  <key>WorkingDirectory</key><string>{escape(spec["cwd"])}</string>\n'
        f'  <key>EnvironmentVariables</key>\n  <dict>\n{env_xml}\n  </dict>\n'
        '  <key>RunAtLoad</key><true/>\n'
        # A clean exit is a requested stop; anything else is started again.
        '  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n'
        '  <key>ExitTimeOut</key><integer>90</integer>\n'
        '  <key>ThrottleInterval</key><integer>10</integer>\n'
        f'  <key>StandardOutPath</key><string>{spec["log"]}</string>\n'
        f'  <key>StandardErrorPath</key><string>{spec["log"]}</string>\n'
        '</dict>\n</plist>\n'
    )


def render_systemd_unit(spec: dict[str, Any]) -> str:
    exec_start = " ".join(f'"{a}"' if " " in a else a for a in spec["program"])
    env_lines = "\n".join(f'Environment="{k}={v}"' for k, v in spec["env"].items())
    return (
        "[Unit]\n"
        f"Description=Evolving Profile ({spec['id']})\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={spec['cwd']}\n"
        f"{env_lines}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "KillMode=mixed\n"
        f"StandardOutput=append:{spec['log']}\n"
        f"StandardError=append:{spec['log']}\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_windows_launcher_vbs(spec: dict[str, Any]) -> str:
    """Runs hidden: without this a console window stays open. Save as UTF-16, or a non-English user name breaks it."""
    command = " ".join(f'""{a}""' for a in spec["program"]) + f' >> ""{spec["log"]}"" 2>&1'
    env_set = "\n".join(f'WshEnv("{k}") = "{v}"' for k, v in spec["env"].items() if k != "PATH")
    return (
        'Set WshShell = CreateObject("WScript.Shell")\n'
        'Set WshEnv = WshShell.Environment("PROCESS")\n'
        f"{env_set}\n"
        f'WshShell.CurrentDirectory = "{spec["cwd"]}"\n'
        f'WshShell.Run "cmd /c ""{command}""", 0, False\n'
    )


def windows_startup_file() -> Path:
    base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "EvolvingProfile.vbs"


def _call(*command: str) -> tuple[bool, str]:
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        return False, str(error)
    return done.returncode == 0, (done.stderr or done.stdout).strip()[:300]


def _start_detached(spec: dict[str, Any]) -> None:
    options: dict[str, Any] = {"start_new_session": True}
    if os.name == "nt":
        options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    Path(spec["log"]).parent.mkdir(parents=True, exist_ok=True)
    with open(spec["log"], "ab") as log:
        subprocess.Popen(spec["program"], cwd=spec["cwd"], env={**os.environ, **spec["env"]}, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, **options)


def install_autostart(
    code_root: str | Path,
    data_root: str | Path,
    *,
    system: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    os_name = (system or platform.system()).lower()
    c_root = Path(code_root).expanduser().resolve()
    d_root = Path(data_root).expanduser().resolve()
    specs = build_service_specs(c_root, d_root)
    spec = specs[0]
    entry: dict[str, Any] = {"service": spec["id"], "platform": os_name, "dry_run": dry_run}
    if os_name == "darwin":
        target, content, encoding = _macos_file(spec), render_macos_plist(spec), "utf-8"
    elif os_name == "windows":
        target, content, encoding = windows_startup_file(), render_windows_launcher_vbs(spec), "utf-16"
    else:
        target, content, encoding = _systemd_file(), render_systemd_unit(spec), "utf-8"
    entry["path"] = str(target)
    registered, detail = True, ""
    if not dry_run:
        (d_root / "logs").mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding=encoding)
        if os_name == "darwin":
            domain = f"gui/{os.getuid()}"
            _call("launchctl", "bootout", f"{domain}/{spec['label']}")
            for _ in range(10):  # the old job needs a moment to leave; until then bootstrap reports an I/O error
                registered, detail = _call("launchctl", "bootstrap", domain, str(target))
                if registered:
                    break
                time.sleep(2)
        elif os_name == "windows":
            registered, detail = _call("wscript.exe", "//B", str(target))
        else:
            registered, detail = _call("systemctl", "--user", "daemon-reload")
            if registered:
                registered, detail = _call("systemctl", "--user", "enable", unit_name := target.name)
                if registered:
                    registered, detail = _call("systemctl", "--user", "restart", unit_name)
        if not registered:
            _start_detached(spec)
    entry.update({"registered": registered, "detail": detail})
    return {"status": "ok", "platform": os_name, "autostart_enabled": registered, "services": [entry]}


def _macos_file(spec: dict[str, Any]) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{spec['label']}.plist"


def _systemd_file() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "evolving-profile-services.service"


def uninstall_autostart(data_root: str | Path, *, system: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    os_name = (system or platform.system()).lower()
    spec = build_service_specs(Path(__file__).resolve().parents[1], Path(data_root).expanduser().resolve())[0]
    target = {"darwin": _macos_file(spec), "windows": windows_startup_file()}.get(os_name, _systemd_file())
    if not dry_run:
        if os_name == "darwin":
            _call("launchctl", "bootout", f"gui/{os.getuid()}/{spec['label']}")
        elif os_name != "windows":
            _call("systemctl", "--user", "disable", "--now", target.name)
        target.unlink(missing_ok=True)
    return {"status": "ok", "platform": os_name, "removed": [str(target)], "dry_run": dry_run}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "uninstall", "status"])
    parser.add_argument("--code-root", default=os.environ.get("EP_CODE_ROOT", str(Path(__file__).resolve().parents[1])))
    parser.add_argument("--data-root", default=os.environ.get("EP_DATA_ROOT", str(Path.home() / ".evolving-profile")))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.action == "install":
        res = install_autostart(args.code_root, args.data_root, dry_run=args.dry_run)
    elif args.action == "uninstall":
        res = uninstall_autostart(args.data_root, dry_run=args.dry_run)
    else:
        res = install_autostart(args.code_root, args.data_root, dry_run=True)
        res["mode"] = "status_preview"
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
