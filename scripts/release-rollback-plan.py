#!/usr/bin/env python3
"""回滚演练：只生成"回到某次上线之前"的计划，不执行任何恢复（EP 7.0 L4 / 通用约定的回退办法）。

输入：调度者每次上线（tools/deploy_diff.py --apply）留下的备份清单
  <备份根>/deploy-<时间戳>/manifest.json，字段 base、head、files[{live, backup, kind}]。
  kind=new 的文件上线前不存在（备份为空）；kind=patched / patched_fuzz / whole_file 的文件有上线前的副本。

输出：
  1. 逐文件恢复计划：同一个文件被多次上线改过，只恢复到"范围内最早一次上线之前"的样子；
     上线前不存在的文件移到隔离目录（不删除）；恢复前先把现有文件另存一份，回滚本身也能撤销。
  2. 需要重启的服务（按被改动文件所在目录映射到 launchd 标签）。
  3. 需要回关的开关：从 docs/CONFIG-REFERENCE.md 的开关表取，并读运行侧 config/*.json 里现在为开的布尔开关。
  4. 可执行的 shell 计划文件 rollback.sh（--emit 目录才会写；本脚本永远不运行它）。重启命令默认被环境变量 ROLLBACK_RESTART=1 守着。

用法：
  release-rollback-plan.py --list                          列出所有上线记录
  release-rollback-plan.py --to deploy-20261217-040153     回到该次上线之前（含该次及之后的全部上线）
  release-rollback-plan.py --last 3                        撤销最近 3 次上线
  release-rollback-plan.py --all                           回到第一次 7.0 上线之前
  加 --emit 目录 写出 rollback.sh、plan.json、PLAN.md；不加则只打印摘要（--dry-run 是默认且唯一行为，写在这里只为明确）
  --json 打印机器可读计划；--manifests 指定备份根；--live-flags/--no-live-flags 是否读运行侧配置里为开的开关
退出码：0 计划可执行；1 计划有阻塞问题（备份缺失等），仍会输出；2 用法错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

DEFAULT_MANIFESTS = Path.home() / "Projects" / "EP Memory" / "backups"
STATE = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")

# 被改动文件所在位置 -> (需要的动作, launchd 标签)。配置/代码被哪个常驻进程加载就要重启哪个。
SERVICE_MAP = (
    ("runtime/api/", "重启 API 与后台 worker", ("com.evolving-profile.api-shadow", "com.evolving-profile.worker")),
    ("runtime/controller/", "重启 controller", ("com.evolving-profile.query-controller-shadow",)),
    ("runtime/status/", "重启状态服务", ("com.evolving-profile.status-shadow",)),
    ("runtime/guidance/", "guidance worker 下次启动即用新代码（它由 evolving-profile-guidance-worker.zsh 按需启动，无常驻标签）", ()),
    ("runtime/host-adapter/", "钩子每次调用都是新进程；MCP 适配器下次请求前会自动重载；retention/context worker 若在跑需手动重启", ()),
    ("runtime/ham-os/", "钩子每次调用都是新进程；v6 守护进程如依赖请重启", ("com.evolving-profile.v6-daemon",)),
    ("runtime/config/", "契约配置：钩子下次调用即读；常驻进程（controller、status、API）启动时读取，需重启", ("com.evolving-profile.query-controller-shadow", "com.evolving-profile.status-shadow")),
    ("/.evolving-profile/events/", "事件同步脚本每次运行都是新进程，不需要重启", ()),
    ("/.evolving-profile/bin/", "launchd 定时任务每次运行都是新进程（健康巡检、轮转、备份），不需要重启", ()),
    ("runtime/console/", "重启控制台", ("com.evolving-profile.console",)),
)
ON_WORDS = {"on", "annotate", "true", "enabled", "yes"}   # 默认就处于"开"的取值；数字、名称之类的参数不算开关


def load_manifests(root: Path) -> list[dict]:
    out = []
    for path in sorted(Path(root).glob("deploy-*/manifest.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out.append({"name": path.parent.name, "dir": str(path.parent), "error": "清单无法读取", "files": []})
            continue
        out.append({"name": path.parent.name, "dir": str(path.parent), "base": data.get("base"), "head": data.get("head"),
                    "files": list(data.get("files") or [])})
    return sorted(out, key=lambda m: m["name"])


def select_range(manifests: list[dict], *, to: str | None = None, last: int | None = None, all_: bool = False) -> list[dict]:
    if all_:
        return list(manifests)
    if last:
        return manifests[-int(last):]
    if to:
        names = [m["name"] for m in manifests]
        if to not in names:
            raise ValueError(f"没有这次上线记录：{to}")
        return manifests[names.index(to):]
    raise ValueError("需要 --to、--last 或 --all 之一")


def file_plan(selected: list[dict]) -> tuple[list[dict], list[str]]:
    """每个被改动过的文件只出一条：范围内最早一次上线之前的样子。返回 (条目, 问题)。"""
    first: dict[str, dict] = {}
    touched: dict[str, list[str]] = {}
    for m in selected:                       # 从旧到新：第一次碰到某文件的清单决定它的目标状态
        for f in m["files"]:
            live = f.get("live")
            if not live:
                continue
            first.setdefault(live, {"manifest": m["name"], "kind": f.get("kind"), "backup": f.get("backup")})
            touched.setdefault(live, []).append(m["name"])
    items, problems = [], []
    for live in sorted(first):
        spec = first[live]
        entry = {"live": live, "first_changed_by": spec["manifest"], "changed_by": touched[live], "kind": spec["kind"]}
        if spec["backup"] is None:
            entry["action"] = "quarantine"           # 上线前不存在：移走，不删除
        else:
            backup = Path(spec["backup"])
            entry["action"] = "restore"
            entry["backup"] = str(backup)
            if not backup.is_file():
                problems.append(f"备份缺失：{backup}（{live}）")
                entry["blocked"] = True
            else:
                entry["backup_sha256"] = hashlib.sha256(backup.read_bytes()).hexdigest()
                entry["backup_bytes"] = backup.stat().st_size
        items.append(entry)
    return items, problems


def services_for(items: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for item in items:
        live = item["live"]
        for marker, note, labels in SERVICE_MAP:
            if marker in live:
                row = seen.setdefault(marker, {"area": marker.strip("/"), "note": note, "labels": list(labels), "files": 0})
                row["files"] += 1
                break
        else:
            seen.setdefault("other", {"area": "其他位置", "note": "不属于已知常驻进程；请人工判断是否需要重启", "labels": [], "files": 0})["files"] += 1
    return sorted(seen.values(), key=lambda r: r["area"])


def parse_switch_tables(text: str) -> list[dict]:
    """docs/CONFIG-REFERENCE.md：每个二级标题下的表格行 → {section, name, default, off_effect}。"""
    rows, section = [], ""
    for line in text.splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
        m = re.match(r"\|\s*(?:Env\s+)?`([^`]+)`[^|]*\|\s*([^|]*)\|\s*[^|]*\|\s*([^|]*)\|", line)
        if m and section and not line.startswith("| ---"):
            default = re.sub(r"[*`]", "", m.group(2)).strip()
            rows.append({"section": section, "name": m.group(1).strip(), "default": default, "off_effect": m.group(3).strip()[:200],
                         "default_is_on": (default.lower().split(" ") or [""])[0] in ON_WORDS})
    return rows


def live_flags_on(config_dir: Path) -> list[dict]:
    """运行侧 config/*.json 里现在为 true 的布尔开关（键名含 enabled / apply / auto）。只读。"""
    found = []

    def walk(node, path, file):
        if isinstance(node, dict):
            for key, value in node.items():
                here = f"{path}.{key}" if path else key
                if value is True and re.search(r"(?i)(enabled|apply|auto|annotate|live|on)$", key):
                    found.append({"file": file, "key": here})
                walk(value, here, file)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]", file)

    for path in sorted(Path(config_dir).glob("*.json")):
        try:
            walk(json.loads(path.read_text(encoding="utf-8")), "", path.name)
        except (OSError, ValueError):
            continue
    return found


def switches_for(repo_docs: Path | None, config_dir: Path | None, include_live: bool) -> dict:
    doc_rows = []
    if repo_docs and repo_docs.is_file():
        doc_rows = parse_switch_tables(repo_docs.read_text(encoding="utf-8"))
    out = {"documented": doc_rows, "documented_default_on": [r for r in doc_rows if r["default_is_on"]]}
    out["live_flags_on"] = live_flags_on(config_dir) if include_live and config_dir and Path(config_dir).is_dir() else []
    return out


def build_plan(manifests_root: Path, *, to=None, last=None, all_=False, docs: Path | None = None, config_dir: Path | None = None,
               include_live=True, now=None) -> dict:
    manifests = load_manifests(manifests_root)
    if not manifests:
        raise ValueError(f"{manifests_root} 下没有 deploy-*/manifest.json")
    selected = select_range(manifests, to=to, last=last, all_=all_)
    items, problems = file_plan(selected)
    for m in selected:
        if m.get("error"):
            problems.append(f"{m['name']}：{m['error']}")
    stamp = now or time.strftime("%Y%m%d-%H%M%S")
    return {"schema": "ep.rollback-plan.v1", "generated_at": stamp, "dry_run": True,
            "target": f"回到 {selected[0]['name']} 之前", "deploys_undone": [m["name"] for m in reversed(selected)],
            "range": {"from_base": selected[0].get("base"), "to_head": selected[-1].get("head")},
            "files": items, "counts": {"restore": sum(1 for i in items if i["action"] == "restore"),
                                       "quarantine": sum(1 for i in items if i["action"] == "quarantine"), "blocked": sum(1 for i in items if i.get("blocked"))},
            "services": services_for(items), "switches": switches_for(docs, config_dir, include_live), "problems": problems}


def render_script(plan: dict) -> str:
    stamp = plan["generated_at"]
    q = shlex.quote
    lines = ["#!/bin/zsh", f"# EP 回滚计划 {stamp}：{plan['target']}（撤销 {len(plan['deploys_undone'])} 次上线：{', '.join(plan['deploys_undone'])}）",
             "# 本文件由 release-rollback-plan.py 生成，生成时没有执行任何恢复。逐步运行前请先读一遍。",
             "set -euo pipefail", f'STAMP="{stamp}"',
             'SAVE="${ROLLBACK_SAVE_DIR:-$HOME/.evolving-profile/state/rollback-$STAMP}"',
             'mkdir -p "$SAVE/before" "$SAVE/quarantine"', 'echo "回滚前现状另存到 $SAVE/before；上线前不存在的文件移到 $SAVE/quarantine（不删除）"', ""]
    lines.append("# --- 0. 预检：所有备份文件必须在")
    for item in plan["files"]:
        if item["action"] == "restore":
            lines.append(f'[[ -f {q(item["backup"])} ]] || {{ echo "备份缺失：{item["backup"]}" >&2; exit 1; }}')
    lines += ["", "# --- 1. 逐文件恢复（先另存现状，再用临时文件原子替换）"]
    for i, item in enumerate(plan["files"], 1):
        live = q(item["live"])
        lines.append(f"# {i}. {item['live']}  （首次被 {item['first_changed_by']} 改动，kind={item['kind']}）")
        lines.append(f'if [[ -e {live} ]]; then mkdir -p "$SAVE/before/{i}" && cp -p {live} "$SAVE/before/{i}/"; fi')
        if item["action"] == "restore":
            lines.append(f'cp -p {q(item["backup"])} {live}.rollbacktmp && mv {live}.rollbacktmp {live}')
        else:
            lines.append(f'if [[ -e {live} ]]; then mkdir -p "$SAVE/quarantine/{i}" && mv {live} "$SAVE/quarantine/{i}/"; fi')
    py = [i["live"] for i in plan["files"] if i["live"].endswith(".py") and i["action"] == "restore"]
    lines += ["", "# --- 2. 语法检查（恢复后的 Python 文件必须能编译）"]
    if py:
        lines.append('PY="$HOME/.evolving-profile/runtime/python-3.11/bin/python"; [[ -x "$PY" ]] || PY=python3')
        lines.append('"$PY" -m py_compile ' + " ".join(q(p) for p in py))
    lines += ["", "# --- 3. 需要回关的开关（手动：改对应配置后，才算回到上线前的行为）"]
    for row in plan["switches"]["documented_default_on"]:
        lines.append(f"#   [{row['section'][:40]}] {row['name']}  默认：{row['default'][:40]}  关闭后：{row['off_effect'][:80]}")
    for flag in plan["switches"]["live_flags_on"]:
        lines.append(f"#   运行侧配置 {flag['file']} 里 {flag['key']} 现在为 true")
    lines += ["", "# --- 4. 重启（默认不执行；确认后用 ROLLBACK_RESTART=1 运行）", 'if [[ "${ROLLBACK_RESTART:-0}" == "1" ]]; then']
    labels = sorted({label for s in plan["services"] for label in s["labels"]})
    for label in labels:
        lines.append(f'  launchctl kickstart -k "gui/$(id -u)/{label}"')
    if not labels:
        lines.append("  :  # 没有需要重启的常驻服务")
    lines += ["else", '  echo "未重启服务；需要重启的见 PLAN.md（ROLLBACK_RESTART=1 可一并执行）"', "fi", "",
              'echo "完成。之后请运行：python3 scripts/release-check.py --only parity,services"', ""]
    return "\n".join(lines)


def render_text(plan: dict) -> str:
    c = plan["counts"]
    lines = [f"回滚计划（只生成，未执行）  {plan['target']}", f"撤销的上线（新到旧）：{', '.join(plan['deploys_undone'])}",
             f"文件：恢复 {c['restore']}，隔离移走 {c['quarantine']}，阻塞 {c['blocked']}"]
    for s in plan["services"]:
        lines.append(f"需要处理的服务：{s['area']}（{s['files']} 个文件）：{s['note']}" + (f" -> {', '.join(l.rsplit('.', 1)[-1] for l in s['labels'])}" if s["labels"] else ""))
    sw = plan["switches"]
    lines.append(f"开关：文档里默认就是开的 {len(sw['documented_default_on'])} 项；运行侧配置里现在为 true 的 {len(sw['live_flags_on'])} 项")
    for row in sw["documented_default_on"][:12]:
        lines.append(f"  - {row['name']}（默认 {row['default'][:30]}）")
    for p in plan["problems"]:
        lines.append(f"问题：{p}")
    return "\n".join(lines)


def render_markdown(plan: dict) -> str:
    lines = [f"# 回滚计划：{plan['target']}", "", f"生成于 {plan['generated_at']}；**只是计划，没有执行任何恢复。**", "",
             f"- 撤销的上线（新到旧）：{', '.join(plan['deploys_undone'])}", f"- 代码范围：{plan['range']['from_base']} → {plan['range']['to_head']}", "", "## 文件", "",
             "| # | 文件 | 动作 | 首次被改 |", "| --- | --- | --- | --- |"]
    for i, item in enumerate(plan["files"], 1):
        lines.append(f"| {i} | `{item['live']}` | {'恢复' if item['action'] == 'restore' else '移到隔离目录'}{'（备份缺失）' if item.get('blocked') else ''} | {item['first_changed_by']} |")
    lines += ["", "## 需要重启的服务", ""]
    for s in plan["services"]:
        lines.append(f"- {s['area']}（{s['files']} 个文件）：{s['note']}" + (f"；标签 {', '.join(s['labels'])}" if s["labels"] else ""))
    lines += ["", "## 需要回关的开关", "", "来源：docs/CONFIG-REFERENCE.md 的开关表；运行侧 config/*.json 里现在为 true 的布尔开关。", ""]
    for row in plan["switches"]["documented_default_on"]:
        lines.append(f"- `{row['name']}`（{row['section'][:50]}）默认：{row['default'][:40]}；关闭后：{row['off_effect'][:100]}")
    for flag in plan["switches"]["live_flags_on"]:
        lines.append(f"- 运行侧 `{flag['file']}`：`{flag['key']}` = true")
    if plan["problems"]:
        lines += ["", "## 阻塞问题", ""] + [f"- {p}" for p in plan["problems"]]
    return "\n".join(lines) + "\n"


def emit(plan: dict, directory: Path) -> dict:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "rollback.sh"
    script.write_text(render_script(plan), encoding="utf-8")
    os.chmod(script, 0o750)
    (directory / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (directory / "PLAN.md").write_text(render_markdown(plan), encoding="utf-8")
    return {"script": str(script), "plan": str(directory / "plan.json"), "markdown": str(directory / "PLAN.md")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifests", default=str(DEFAULT_MANIFESTS))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--to")
    ap.add_argument("--last", type=int)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--emit", help="把 rollback.sh、plan.json、PLAN.md 写到这个目录（不会运行）")
    ap.add_argument("--dry-run", action="store_true", help="默认且唯一行为：只出计划")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--docs", default=str(Path(__file__).resolve().parents[1] / "docs" / "CONFIG-REFERENCE.md"))
    ap.add_argument("--config-dir", default=str(STATE / "runtime" / "config"))
    ap.add_argument("--no-live-flags", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.list:
            for m in load_manifests(Path(args.manifests)):
                kinds: dict[str, int] = {}
                for f in m["files"]:
                    kinds[f.get("kind") or "?"] = kinds.get(f.get("kind") or "?", 0) + 1
                print(f"{m['name']}  {str(m.get('base'))[:8]}..{str(m.get('head'))[:8]}  {len(m['files'])} 个文件  {kinds}")
            return 0
        plan = build_plan(Path(args.manifests), to=args.to, last=args.last, all_=args.all, docs=Path(args.docs),
                          config_dir=Path(args.config_dir), include_live=not args.no_live_flags)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    written = emit(plan, Path(args.emit)) if args.emit else None
    print(json.dumps({**plan, "emitted": written}, ensure_ascii=False, indent=1) if args.json else render_text(plan))
    if written and not args.json:
        print(f"已写出（未运行）：{written['script']}")
    return 1 if plan["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
