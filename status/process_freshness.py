"""进程生效检查：常驻进程是否已经加载了磁盘上最新的代码与配置。

背景：装好新代码不等于线上进程用上了它。进程只在启动时读入代码、环境变量与工具清单，
文件对齐检查（release-parity）看不出"文件已更新、进程还是旧的"。这里比的是进程启动时间与文件修改时间。

范围
- 常驻服务：读 LaunchAgents 里的 com.evolving-profile.*.plist（标签、启动脚本、环境变量、工作目录），
  再读启动脚本（source 的环境文件、PYTHONPATH、exec 的入口），不另外维护一份清单。
- MCP 适配器：从进程表里找运行 evolving_profile_controller_mcp.py 的进程。适配器按代码指纹热重载（exec 原地重启，
  进程启动时间不变，重载记录在 audit/mcp-adapter-reloads.jsonl），所以分开判断：
    代码  指纹范围内的文件会热重载（只算"待热重载"，不算未生效）；指纹范围外的代码文件、热重载不会重读。
    环境  启动脚本与环境文件只在进程启动时读入，热重载（exec）保留环境，改了只能让宿主重连。
    工具  宿主在连接时取一次工具清单，工具清单相关文件比进程启动晚就可能没更新。

判定是保守的目录级判断：进程加载的目录里任何非测试源文件比进程新，就算"可能没生效"（依赖目录）或"未生效"（入口所在目录）。
只读：不重启、不写任何文件、不连数据库、不调模型。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import plistlib
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = "ep.process-freshness.v1"
LABEL_PREFIX = "com.evolving-profile."
GRACE_SECONDS = 2.0          # 文件时间戳与进程启动时间的容差
SCAN_FILE_CAP = 40000
SKIP_DIRS = {"__pycache__", ".git", "node_modules", ".venv", "venv", "tests", "test", "fixtures", "python-3.11", ".pytest_cache"}
PY_EXT, NODE_EXT = (".py",), (".js", ".mjs", ".cjs", ".json")
MCP_SCRIPT = "evolving_profile_controller_mcp.py"
MCP_LAUNCHER = "evolving-profile-controller-mcp.zsh"
RELOAD_LOG = "audit/mcp-adapter-reloads.jsonl"
# 宿主连接时取一次工具清单；这些文件决定清单内容（相对适配器目录、guidance 目录）
TOOL_SURFACE = ((MCP_SCRIPT,), ("lib", "host_integration", "policy.py"))
TOOL_SURFACE_GUIDANCE = ("mcp_runtime.py",)
MCP_FIX = "宿主重连该 MCP（Claude Code 在 /mcp 里重连，其他宿主重启会话）；不要按进程名批量结束进程"


# ---------------------------------------------------------------- 外部世界（测试里换成假对象）

class Probe:
    def launchctl_pids(self) -> dict:
        """{标签: pid}，只含当前有 pid 的。launchctl 不可用时返回空。"""
        try:
            done = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        out = {}
        for line in done.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 3 and parts[0].strip().isdigit():
                out[parts[2].strip()] = int(parts[0])
        return out

    def processes(self) -> list:
        """[{pid, start(epoch 秒), command}]"""
        try:
            done = subprocess.run(["ps", "-axo", "pid=,lstart=,command="], capture_output=True, text=True, timeout=20,
                                  env={**os.environ, "LC_ALL": "C"})
        except (OSError, subprocess.TimeoutExpired):
            return []
        return parse_ps(done.stdout)


_PS_LINE = re.compile(r"^\s*(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+\d\d:\d\d:\d\d\s+\d{4})\s+(.*)$")


def parse_ps(text: str) -> list:
    rows = []
    for line in text.splitlines():
        m = _PS_LINE.match(line)
        if not m:
            continue
        try:
            start = time.mktime(time.strptime(" ".join(m.group(2).split()), "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        rows.append({"pid": int(m.group(1)), "start": start, "command": m.group(3)})
    return rows


# ---------------------------------------------------------------- 启动脚本解析

_VAR = re.compile(r"\$\{(\w+)(?::([-+])([^}]*))?\}|\$(\w+)")


def expand(text: str, variables: dict) -> str:
    def sub(m):
        if m.group(4):
            return variables.get(m.group(4), "")
        name, op, word = m.group(1), m.group(2), m.group(3)
        value = variables.get(name, "")
        if op == "-":
            return value or expand(word or "", variables)
        if op == "+":
            return expand(word or "", variables) if value else ""
        return value
    return _VAR.sub(sub, text)


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def parse_launcher(path: Path, base_env: dict | None = None) -> dict:
    """读一个 zsh/sh 启动脚本。返回 {vars, sources(source 进来的文件), exec(exec 后的词列表)}。
    只认单行的 NAME=值、export、source/.、exec；条件块里的行也读（缩进不影响），值里有 $(...) 的不展开。"""
    variables = dict(base_env or {})
    sources, exec_tokens = [], []
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"vars": variables, "sources": sources, "exec": exec_tokens}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(?:export\s+)?([A-Za-z_]\w*)=(.*)$", line)
        if m:
            variables[m.group(1)] = expand(_unquote(m.group(2)), variables)
            continue
        m = re.match(r"^(?:\[\[?\s.*?\s\]\]?\s*&&\s*)?(?:source|\.)\s+(.+)$", line)
        if m:
            sources.append(expand(_unquote(m.group(1)), variables))
            continue
        m = re.match(r"^exec\s+(.+)$", line)
        if m:
            try:
                exec_tokens = [expand(t, variables) for t in shlex.split(m.group(1))]
            except ValueError:
                exec_tokens = []
    return {"vars": variables, "sources": sources, "exec": exec_tokens}


def _entry_from_tokens(tokens: list) -> dict:
    """解释器命令行 -> {module, script, node}"""
    out = {"module": None, "script": None, "node": False}
    if not tokens:
        return out
    out["node"] = Path(tokens[0]).name.startswith("node")
    rest = tokens[1:]
    for i, tok in enumerate(rest):
        if tok == "-m" and i + 1 < len(rest):
            out["module"] = rest[i + 1]
            break
        if not tok.startswith("-") and tok.endswith((".py", ".js", ".mjs", ".cjs")):
            out["script"] = tok
            break
    return out


# ---------------------------------------------------------------- 文件扫描

def scan_newest(directory: Path, exts: tuple, *, recursive: bool = True, loaded_at: float = 0.0, exclude_dirs: tuple = ()) -> dict:
    """目录里（排除测试、缓存）最新的源文件；同时数出比 loaded_at 新的有几个。
    返回 {newest_mtime, newest_path, newer_count, newer_newest_mtime, newer_newest_path, files}"""
    best = {"newest_mtime": 0.0, "newest_path": None, "newer_count": 0, "newer_newest_mtime": 0.0,
            "newer_newest_path": None, "files": 0}
    seen = 0

    def visit(path: Path, mtime: float):
        best["files"] += 1
        if mtime > best["newest_mtime"]:
            best["newest_mtime"], best["newest_path"] = mtime, str(path)
        if mtime > loaded_at + GRACE_SECONDS:
            best["newer_count"] += 1
            if mtime > best["newer_newest_mtime"]:
                best["newer_newest_mtime"], best["newer_newest_path"] = mtime, str(path)

    directory = Path(directory)
    if directory.is_file():
        try:
            visit(directory, directory.stat().st_mtime)
        except OSError:
            pass
        return best
    if not directory.is_dir():
        return best
    skip_here = {Path(d) for d in exclude_dirs}
    for root, dirs, names in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        if Path(root) in skip_here:
            continue   # 这些目录自己的文件已在别处统计，只往下走子目录
        for name in names:
            if not name.endswith(exts) or name.startswith("test_") or name == "conftest.py":
                continue
            seen += 1
            if seen > SCAN_FILE_CAP:
                return best
            path = Path(root) / name
            try:
                visit(path, path.stat().st_mtime)
            except OSError:
                continue
        if not recursive:
            break
    return best


def _mtime(path) -> float | None:
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def _short(path, home: Path) -> str:
    text = str(path)
    h = str(home)
    return "~" + text[len(h):] if h and (text == h or text.startswith(h + "/")) else text


def _fmt_age(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds} 秒"
    if seconds < 5400:
        return f"{seconds // 60} 分钟"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} 小时"
    return f"{seconds / 86400:.1f} 天"


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 单个进程的判断

def _finding(kind, severity, scan_or_file, loaded_at, home, *, scope, hint, count=1):
    if isinstance(scan_or_file, dict):
        path, mtime, count = scan_or_file["newer_newest_path"], scan_or_file["newer_newest_mtime"], scan_or_file["newer_count"]
    else:
        path, mtime = scan_or_file
    return {"kind": kind, "severity": severity, "scope": scope, "file": _short(path, home),
            "newer_files": count, "newer_by_seconds": int(mtime - loaded_at), "newer_by": _fmt_age(mtime - loaded_at),
            "file_modified_at": _iso(mtime), "hint": hint}


def _status(findings: list) -> str:
    sev = {f["severity"] for f in findings}
    if "stale" in sev:
        return "stale"
    if "possible" in sev:
        return "possible"
    if "pending_hot_reload" in sev:
        return "pending_hot_reload"
    return "ok"


def _config_findings(files: list, loaded_at: float, home: Path, hint: str, kind: str = "config") -> list:
    out = []
    for label, path in files:
        mtime = _mtime(path)
        if mtime is not None and mtime > loaded_at + GRACE_SECONDS:
            out.append(_finding(kind, "stale", (path, mtime), loaded_at, home, scope=label, hint=hint))
    return out


def find_git_root(path) -> Path | None:
    """path 往上找第一个带 .git（目录或工作树文件）的祖先；找不到返回 None。"""
    current = Path(path)
    for candidate in [current, *current.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def git_info(root: Path) -> dict:
    """源码仓当前检出的分支与提交（只读 git 命令）。读不到的项为 None。"""
    def run(*args):
        try:
            done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    status = run("status", "--porcelain", "--untracked-files=no")
    return {"branch": run("rev-parse", "--abbrev-ref", "HEAD"), "commit": run("rev-parse", "--short", "HEAD"),
            "dirty": None if status is None else bool(status)}


def source_checkout_of(service: dict, home: Path, info=None, runtime: Path | None = None) -> dict | None:
    """服务的主代码目录若在 git 源码仓里（而不是 ~/.evolving-profile/runtime 这类安装副本），返回仓路径、分支与提交。
    这类服务在源码仓里切分支、合并、改文件后，下次重启就加载那份代码（复审 B8）。"""
    for entry in service.get("code", []):
        if entry.get("scope") != "primary":
            continue
        if runtime is not None and (Path(entry["path"]) == runtime or runtime in Path(entry["path"]).parents):
            continue  # 安装的运行副本：状态目录本身可能是个 git 仓，但那不是"直接从源码仓运行"
        root = find_git_root(entry["path"])
        if root is not None:
            return {"root": _short(root, home), **(info or git_info)(root)}
    return None


def check_service(service: dict, pid: int, start: float, home: Path, now: float | None = None, info=None, runtime: Path | None = None) -> dict:
    """service 是 read_services 的一项；返回一条进程结果。"""
    fix = f'launchctl kickstart -k "gui/$(id -u)/{service["label"]}"'
    findings = []
    files = [("plist", service["plist"])]
    if service.get("launcher"):
        files.append(("launcher", service["launcher"]))
    files += [("env_file", p) for p in service.get("env_files", [])]
    findings += _config_findings(files, start, home, f"启动脚本、环境文件与 plist 只在进程启动时读入：{fix}")
    code_checked = []
    for entry in service.get("code", []):
        scan = scan_newest(Path(entry["path"]), entry["exts"], recursive=entry["recursive"], loaded_at=start)
        code_checked.append({"path": _short(entry["path"], home), "scope": entry["scope"], "files": scan["files"]})
        if scan["newer_count"]:
            findings.append(_finding("code", "stale" if entry["scope"] == "primary" else "possible", scan, start, home,
                                     scope=entry["scope"],
                                     hint=f"进程比目录里 {scan['newer_count']} 个代码文件老" + ("" if entry["scope"] == "primary" else "（依赖目录，不一定被它导入）") + f"：{fix}"))
    return {"id": service["label"], "kind": "service", "name": service["label"].removeprefix(LABEL_PREFIX), "pid": pid,
            "started_at": _iso(start), "age": _fmt_age((now if now is not None else time.time()) - start), "status": _status(findings), "findings": findings,
            "fix": fix if findings else None, "source_checkout": source_checkout_of(service, home, info, runtime),
            "checked": {"code_dirs": code_checked, "config_files": [_short(p, home) for _, p in files]}}


def load_reload_times(state_root: Path) -> dict:
    """{pid: 最近一次热重载的时间(epoch)}，只读日志尾部。"""
    path = Path(state_root) / RELOAD_LOG
    out = {}
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            stream.seek(max(0, size - 512 * 1024))
            data = stream.read().decode("utf-8", "replace")
    except OSError:
        return out
    for line in data.splitlines():
        try:
            row = json.loads(line)
            at = dt.datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00")).timestamp()
            pid = int(row["pid"])
        except (ValueError, KeyError, TypeError):
            continue
        out[pid] = max(out.get(pid, 0.0), at)
    return out


def check_mcp(proc: dict, script: Path, state_root: Path, reloads: dict, home: Path, now: float | None = None) -> dict:
    pid, start = proc["pid"], proc["start"]
    last_reload = reloads.get(pid)
    loaded = max(start, last_reload or 0.0)
    adapter_dir = script.parent
    launcher = Path(state_root) / "bin" / MCP_LAUNCHER
    parsed = parse_launcher(launcher) if launcher.is_file() else {"vars": {}, "sources": [], "exec": []}
    variables = parsed["vars"]
    guidance = Path(variables.get("EVOLVING_PROFILE_GUIDANCE_SRC") or adapter_dir.parent / "guidance")
    findings = []

    # 环境：热重载 exec 保留环境，只有重启进程才重读
    env_files = [("launcher", launcher)] + [("env_file", Path(s)) for s in parsed["sources"]]
    findings += _config_findings([(l, p) for l, p in env_files if Path(p).is_file()], start, home,
                                 "环境变量由启动脚本在进程启动时设定，热重载（原地 exec）不会重读：" + MCP_FIX, kind="env")

    # 代码：指纹范围 = 适配器目录与其 lib、guidance 目录的顶层 *.py（排除 test_*）
    covered_dirs = [adapter_dir, adapter_dir / "lib", guidance]
    pending, pending_count = None, 0
    for d in covered_dirs:
        scan = scan_newest(d, PY_EXT, recursive=False, loaded_at=loaded)
        pending_count += scan["newer_count"]
        if scan["newer_count"] and (pending is None or scan["newer_newest_mtime"] > pending["newer_newest_mtime"]):
            pending = scan
    if pending:
        findings.append(_finding("code", "pending_hot_reload", pending, loaded, home, scope="hot_reload_covered", count=pending_count,
                                 hint="在热重载指纹范围内：该适配器下一次收到请求时会自己原地重载，无需操作（长时间空闲的适配器要等到下一次调用）"))
    # 指纹范围外的代码：热重载不监视（只有范围内的文件变了、触发一次重载时才被顺带重读）
    uncovered = []
    for d in (adapter_dir, guidance):
        scan = scan_newest(d, PY_EXT, recursive=True, loaded_at=loaded, exclude_dirs=tuple(covered_dirs))
        if scan["newer_count"]:
            uncovered.append(scan)
    if uncovered:
        best = max(uncovered, key=lambda x: x["newer_newest_mtime"])
        findings.append(_finding("code", "stale", {**best, "newer_count": sum(x["newer_count"] for x in uncovered)}, loaded, home,
                                 scope="not_hot_reloaded", hint="在子目录里，热重载指纹不监视，进程里还是旧代码：" + MCP_FIX))
    for dep in [Path(p) for p in (variables.get("PYTHONPATH") or "").split(":") if p]:
        if dep in (adapter_dir, guidance) or not dep.is_dir():
            continue
        scan = scan_newest(dep, PY_EXT, recursive=True, loaded_at=loaded)
        if scan["newer_count"]:
            findings.append(_finding("code", "possible", scan, loaded, home, scope="dependency",
                                     hint="依赖目录（controller、ham-os 等）不在热重载指纹内，不一定被适配器导入：" + MCP_FIX))

    # 工具清单：宿主连接时取一次，以进程启动时间（不是重载时间）为准
    surface = [adapter_dir.joinpath(*parts) for parts in TOOL_SURFACE] + [guidance / n for n in TOOL_SURFACE_GUIDANCE]
    changed = [(p, _mtime(p)) for p in surface if _mtime(p) and _mtime(p) > start + GRACE_SECONDS]
    if changed:
        path, mtime = max(changed, key=lambda x: x[1])
        findings.append(_finding("tools", "stale", (path, mtime), start, home, scope="tool_catalog", count=len(changed),
                                 hint="工具清单相关文件比进程启动晚：宿主连接时取到的清单可能是旧的，热重载不会让宿主重新取：" + MCP_FIX))
    return {"id": f"mcp:{pid}", "kind": "mcp", "name": "MCP 适配器", "pid": pid, "started_at": _iso(start),
            "last_hot_reload_at": _iso(last_reload) if last_reload else None, "age": _fmt_age((now if now is not None else time.time()) - start),
            "status": _status(findings), "findings": findings,
            "fix": MCP_FIX if any(f["severity"] == "stale" for f in findings) else None,
            "checked": {"adapter_dir": _short(adapter_dir, home), "guidance_dir": _short(guidance, home),
                        "launcher": _short(launcher, home) if launcher.is_file() else None}}


# ---------------------------------------------------------------- 服务清单（从 plist 与启动脚本读）

def read_services(agents_dir: Path) -> list:
    services = []
    for plist in sorted(Path(agents_dir).glob(LABEL_PREFIX + "*.plist")):
        try:
            data = plistlib.loads(plist.read_bytes())
        except Exception:
            continue
        label = data.get("Label") or plist.stem
        args = [str(a) for a in (data.get("ProgramArguments") or [])]
        env = {str(k): str(v) for k, v in (data.get("EnvironmentVariables") or {}).items()}
        workdir = data.get("WorkingDirectory")
        launcher = None
        if args and Path(args[0]).suffix in (".zsh", ".sh"):
            launcher = args[0]
        elif len(args) > 1 and Path(args[0]).name in ("zsh", "bash", "sh") and Path(args[1]).suffix in (".zsh", ".sh"):
            launcher = args[1]
        env_files, tokens, variables = [], args, dict(env)
        if launcher:
            parsed = parse_launcher(Path(launcher), env)
            variables, tokens = parsed["vars"], parsed["exec"]
            env_files = [s for s in parsed["sources"] if Path(s).is_file()]
        entry = _entry_from_tokens(tokens)
        code = []
        pythonpath = [p for p in (variables.get("PYTHONPATH") or "").split(":") if p]
        source_root = None
        if entry["module"]:
            top = entry["module"].split(".")[0]
            for p in pythonpath:
                if (Path(p) / top).is_dir():
                    code.append({"path": str(Path(p) / top), "scope": "primary", "recursive": True, "exts": PY_EXT})
                    source_root = p
                    break
        elif entry["script"] and entry["node"]:
            base = Path(workdir) if workdir else Path(entry["script"]).parent
            code.append({"path": str(base), "scope": "primary", "recursive": True, "exts": NODE_EXT})
        elif entry["script"]:
            script = Path(entry["script"])
            if not script.is_absolute() and workdir:
                script = Path(workdir) / script
            code.append({"path": str(script.parent), "scope": "primary", "recursive": bool(launcher), "exts": PY_EXT})
        for p in pythonpath:
            if p != source_root and not any(Path(c["path"]) == Path(p) for c in code):
                code.append({"path": p, "scope": "dependency", "recursive": True, "exts": PY_EXT})
        services.append({"label": label, "plist": str(plist), "launcher": launcher, "env_files": env_files, "code": code})
    return services


# ---------------------------------------------------------------- 总入口

def collect(probe=None, *, agents_dir=None, state_root=None, home=None, now=None, git_info=None) -> dict:
    probe = probe or Probe()
    home = Path(home or Path.home())
    state_root = Path(state_root or os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or home / ".evolving-profile")
    agents_dir = Path(agents_dir or os.environ.get("EP_STATUS_LAUNCHAGENTS_DIR") or home / "Library" / "LaunchAgents")
    now = now if now is not None else time.time()
    pids = probe.launchctl_pids()
    table = {p["pid"]: p for p in probe.processes()}
    results, not_running = [], []
    for service in read_services(agents_dir):
        pid = pids.get(service["label"])
        proc = table.get(pid) if pid else None
        if not proc:
            not_running.append(service["label"].removeprefix(LABEL_PREFIX))
            continue
        results.append(check_service(service, pid, proc["start"], home, now, git_info, state_root / "runtime"))
    reloads = load_reload_times(state_root)
    for proc in sorted(table.values(), key=lambda p: p["pid"]):
        tokens = proc["command"].split()
        script = next((Path(t) for t in tokens[1:3] if t.endswith(MCP_SCRIPT)), None)
        if script and "python" in Path(tokens[0]).name:
            results.append(check_mcp(proc, script, state_root, reloads, home, now))
    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("stale", "possible", "pending_hot_reload", "ok")}
    direct = [{"name": r["name"], "pid": r["pid"], **r["source_checkout"]} for r in results if r.get("source_checkout")]
    return {"schema": SCHEMA, "generated_at": _iso(now), "checked": len(results), "stale": counts["stale"],
            "possible": counts["possible"], "pending_hot_reload": counts["pending_hot_reload"], "ok": counts["ok"],
            "services_not_running": not_running, "processes": results, "source_checkout_services": direct,
            "note": "保守的目录级判断：进程加载目录里任何非测试源文件比进程新就列出；\"可能\"指依赖目录里的文件不一定被该进程导入。只读，不重启任何进程。"}


def render_text(report: dict) -> str:
    lines = [f"进程生效检查（{report['generated_at']}）：检查 {report['checked']} 个进程，未生效 {report['stale']}，可能未生效 {report['possible']}，"
             f"待热重载 {report['pending_hot_reload']}，已生效 {report['ok']}"]
    label = {"stale": "未生效", "possible": "可能未生效", "pending_hot_reload": "待热重载", "ok": "已生效"}
    for p in report["processes"]:
        lines.append(f"- [{label[p['status']]}] {p['name']}（pid {p['pid']}，已运行 {p['age']}）")
        for f in p["findings"]:
            lines.append(f"    {f['kind']}/{f['scope']}：{f['file']} 比进程新 {f['newer_by']}（改于 {f['file_modified_at']}）"
                         + (f"（共 {f['newer_files']} 个文件）" if f["newer_files"] > 1 else ""))
        if p.get("fix") and p["status"] in ("stale", "possible"):
            lines.append(f"    让它生效：{p['fix']}")
    for s in report.get("source_checkout_services", []):
        lines.append(f"- [直接从源码仓运行] {s['name']}（pid {s['pid']}）：{s['root']}，当前检出分支 {s.get('branch')}、提交 {s.get('commit')}"
                     + ("，工作区有未提交改动" if s.get("dirty") else "")
                     + "。在该仓切分支、合并或改文件，下次重启就加载那份代码；切分支前先停这个服务，或改成从运行副本运行。")
    if report["services_not_running"]:
        lines.append("未在运行（按计划任务触发或已停用，不检查）：" + "、".join(report["services_not_running"]))
    return "\n".join(lines)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="常驻进程是否加载了最新代码与配置（只读）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--agents-dir")
    ap.add_argument("--state-root")
    ap.add_argument("--strict", action="store_true", help="有未生效进程时退出码 1")
    args = ap.parse_args(argv)
    report = collect(agents_dir=args.agents_dir, state_root=args.state_root)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render_text(report))
    return 1 if args.strict and report["stale"] else 0


if __name__ == "__main__":
    sys.exit(main())
