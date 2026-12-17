"""EP 7.0 配置契约校验与迁移（PRD U6）。

读 config/config-contract.v7.json，对运行侧的配置目录逐个文件检查：
- 文件在不在、能不能解析、schema 版本对不对；
- 7.0 新增的键与段：缺了哪些、值与默认不同的有哪些；
- 7.0 新增的环境变量：在 API 的环境文件和当前进程环境里有没有设（只报"设了/没设"，从不输出值）。

默认只报告，不写任何文件。--write-missing 才补缺的段/键：每个要改的文件先备份成
<文件>.pre-config-contract-<时间戳>，再原子替换；只补"缺的"，已有的键即使与默认不同也不动；
整个文件不存在时不凭空造（要装随附文件用发布流程），只在报告里说明缺省行为。

用法：
  python3 -m lib.host_integration.config_contract [--state-root DIR] [--runtime-root DIR] [--shipped-root DIR]
        [--contract FILE] [--only ID[,ID]] [--json] [--write-missing] [--now YYYYmmddHHMMSS]
退出码：0 一切与契约一致；1 有缺项或差异（报告模式也是 1，便于 CI/运维脚本判断）；2 契约本身读不了。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

CONTRACT_NAME = "config-contract.v7.json"
BACKUP_SUFFIX = ".pre-config-contract-"
_MISSING = object()


# ------------------------------------------------------------------ 路径

def default_roots(env=None):
    env = os.environ if env is None else env
    state = Path(env.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    repo_config = Path(__file__).resolve().parents[3] / "config"
    return {"state": state, "runtime": state / "runtime", "shipped": repo_config}


def resolve_location(location: str, roots: dict) -> Path:
    prefix, _, rest = str(location).partition(":")
    if prefix not in ("state", "runtime") or not rest:
        raise ValueError(f"bad location: {location}")
    return Path(roots[prefix]) / rest


# ------------------------------------------------------------------ 取值

def get_path(obj, path: str):
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def set_path(obj: dict, path: str, value) -> None:
    parts = path.split(".")
    cur = obj
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = copy.deepcopy(value)


def diff_leaves(expected, actual, prefix="") -> list[dict]:
    """段级比较：返回 [{path, state, expected, actual}]，state 为 missing / differs。actual 里多出的键不算差异。"""
    out = []
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key, value in expected.items():
            sub = f"{prefix}.{key}" if prefix else key
            if key not in actual:
                out.append({"path": sub, "state": "missing", "expected": value})
            else:
                out.extend(diff_leaves(value, actual[key], sub))
        return out
    if expected != actual:
        out.append({"path": prefix, "state": "differs", "expected": expected, "actual": actual})
    return out


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "missing_file"
    except (OSError, ValueError) as error:
        return None, f"unreadable:{type(error).__name__}"


def load_contract(path: Path) -> dict:
    data, error = load_json(path)
    if error or not isinstance(data, dict) or data.get("schema") != "ep.config-contract.v7":
        raise ValueError(f"contract unreadable ({error or 'bad schema'}): {path}")
    return data


def expected_default(change: dict, entry: dict, roots: dict):
    """契约里的默认值；default_from=shipped 时取随附文件同路径的值。取不到返回 _MISSING。"""
    if "default" in change:
        return change["default"]
    if change.get("default_from") == "shipped" and entry.get("shipped"):
        shipped, error = load_json(Path(roots["shipped"]) / entry["shipped"])
        if error:
            return _MISSING
        return get_path(shipped, change["path"])
    return _MISSING


# ------------------------------------------------------------------ 检查

def schema_ok(entry: dict, actual) -> bool:
    expected = entry.get("schema")
    if not expected:
        return True
    got = actual.get("schema") if isinstance(actual, dict) else None
    if not isinstance(got, str):
        return False
    return got.startswith(expected) if entry.get("schema_match") == "prefix" else got == expected


def check_file(entry: dict, roots: dict) -> dict:
    path = resolve_location(entry["location"], roots)
    report = {"id": entry["id"], "path": str(path), "file": "ok", "schema": "ok", "items": [], "absent_file_behavior": entry.get("absent_file_behavior")}
    data, error = load_json(path)
    if error:
        report["file"] = error
        report["required"] = bool(entry.get("required"))
        report["new_in_7_0"] = bool(entry.get("new_file"))
        return report
    if not isinstance(data, dict):
        report["file"] = "not_an_object"
        return report
    report["schema"] = "ok" if schema_ok(entry, data) else f"mismatch:{data.get('schema')!r}"
    for change in entry.get("changes") or []:
        expected = expected_default(change, entry, roots)
        actual = get_path(data, change["path"])
        item = {"path": change["path"], "kind": change.get("kind", "key"), "absent_behavior": change.get("absent_behavior")}
        if expected is _MISSING:
            item.update(state="unknown_default")
        elif actual is _MISSING:
            item.update(state="missing", default=expected)
        elif item["kind"] == "section":
            leaves = diff_leaves(expected, actual, change["path"])
            missing = [x for x in leaves if x["state"] == "missing"]
            differs = [x for x in leaves if x["state"] == "differs"]
            item.update(state="same" if not leaves else ("partial" if missing else "differs"),
                        missing_keys=[x["path"] for x in missing], differing_keys=[x["path"] for x in differs])
        else:
            item.update(state="same" if actual == expected else "differs", default=expected, actual=actual)
        report["items"].append(item)
    return report


def parse_env_file(path: Path) -> set[str]:
    """只取变量名（不读也不输出值——环境文件里有密钥）。"""
    names = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                names.add(line.split("=", 1)[0].strip().removeprefix("export ").strip())
    except OSError:
        pass
    return names


def check_env(group: dict, roots: dict, environ) -> dict:
    file_names, file_state = set(), "n/a"
    if group.get("file"):
        path = resolve_location(group["file"], roots)
        file_state = "ok" if path.is_file() else "missing_file"
        file_names = parse_env_file(path)
    rows = []
    for var in group.get("vars") or []:
        full = group.get("prefix", "") + var["name"]
        rows.append({"name": full, "default": var.get("default", ""), "in_env_file": full in file_names,
                     "in_process_env": full in environ})
    return {"scope": group.get("scope"), "file": group.get("file"), "file_state": file_state, "vars": rows}


def run_check(contract: dict, roots: dict, only=None, environ=None) -> dict:
    environ = os.environ if environ is None else environ
    entries = [e for e in contract["files"] if not only or e["id"] in only]
    files = [check_file(entry, roots) for entry in entries]
    return {"schema": "ep.config-contract-report.v1", "contract_revision": contract.get("revision"), "roots": {k: str(v) for k, v in roots.items()},
            "files": files, "env": [check_env(group, roots, environ) for group in contract.get("env") or []],
            "summary": summarize(files)}


def summarize(files: list[dict]) -> dict:
    counts = {"files_ok": 0, "files_missing": 0, "files_unreadable": 0, "schema_mismatch": 0, "keys_missing": 0, "keys_differ": 0}
    for f in files:
        if f["file"] == "ok":
            counts["files_ok"] += 1
        elif f["file"] == "missing_file":
            counts["files_missing"] += 1
        else:
            counts["files_unreadable"] += 1
        if f["schema"] != "ok":
            counts["schema_mismatch"] += 1
        for item in f["items"]:
            if item["state"] in ("missing", "partial"):
                counts["keys_missing"] += 1
            if item["state"] in ("differs",) or (item["state"] == "partial" and item.get("differing_keys")):
                counts["keys_differ"] += 1
    counts["clean"] = not any(counts[k] for k in ("files_missing", "files_unreadable", "schema_mismatch", "keys_missing", "keys_differ"))
    return counts


# ------------------------------------------------------------------ 迁移

def write_missing(contract: dict, roots: dict, only=None, now=None) -> list[dict]:
    """只补缺的键与段。已有的键不动；文件不存在或解析不了时不写。返回每个文件的动作。"""
    stamp = now or time.strftime("%Y%m%d%H%M%S")
    actions = []
    for entry in contract["files"]:
        if only and entry["id"] not in only:
            continue
        path = resolve_location(entry["location"], roots)
        data, error = load_json(path)
        if error or not isinstance(data, dict):
            actions.append({"id": entry["id"], "action": "skipped", "reason": error or "not_an_object"})
            continue
        added = []
        updated = copy.deepcopy(data)
        for change in entry.get("changes") or []:
            expected = expected_default(change, entry, roots)
            if expected is _MISSING:
                continue
            actual = get_path(updated, change["path"])
            if actual is _MISSING:
                set_path(updated, change["path"], expected)
                added.append(change["path"])
            elif change.get("kind") == "section" and isinstance(expected, dict) and isinstance(actual, dict):
                for leaf in diff_leaves(expected, actual, change["path"]):
                    if leaf["state"] == "missing":
                        set_path(updated, leaf["path"], leaf["expected"])
                        added.append(leaf["path"])
        if not added:
            actions.append({"id": entry["id"], "action": "unchanged"})
            continue
        backup = path.with_name(path.name + BACKUP_SUFFIX + stamp)
        shutil.copy2(path, backup)
        fd, tmp = tempfile.mkstemp(prefix=".config-contract-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(updated, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.chmod(tmp, path.stat().st_mode & 0o777)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        actions.append({"id": entry["id"], "action": "written", "added": added, "backup": str(backup)})
    return actions


def restore_from_backup(path: Path, backup: Path) -> None:
    """回退：把备份放回原位（调用方指定备份文件）。"""
    shutil.copy2(backup, path)


# ------------------------------------------------------------------ 命令行

def render_text(report: dict) -> str:
    lines = [f"配置契约 {report['contract_revision']}；状态根 {report['roots']['state']}"]
    for f in report["files"]:
        head = f"- {f['id']}: 文件 {f['file']}，schema {f['schema']}"
        if f["file"] == "missing_file":
            head += "（7.0 新文件）" if f.get("new_in_7_0") else ("（必需）" if f.get("required") else "")
        lines.append(head)
        if f.get("absent_file_behavior") and f["file"] == "missing_file":
            lines.append(f"    缺省行为：{f['absent_file_behavior']}")
        for item in f["items"]:
            if item["state"] == "same":
                continue
            detail = item["state"]
            if item["state"] == "partial":
                detail += f"（缺 {len(item['missing_keys'])} 个键" + (f"，{len(item['differing_keys'])} 个与默认不同）" if item["differing_keys"] else "）")
            if item["state"] == "differs" and "actual" in item:
                detail += f"（现 {item['actual']!r}，默认 {item['default']!r}）"
            lines.append(f"    {item['path']}: {detail}" + (f" —— 缺失时：{item['absent_behavior']}" if item["state"] in ('missing', 'partial') and item.get('absent_behavior') else ""))
    for group in report["env"]:
        unset = [v["name"] for v in group["vars"] if not v["in_env_file"] and not v["in_process_env"]]
        lines.append(f"- 环境变量 [{group['scope']}]（文件 {group['file_state']}）：{len(group['vars']) - len(unset)}/{len(group['vars'])} 个显式设置，其余取默认")
    s = report["summary"]
    lines.append(f"小结：文件正常 {s['files_ok']}，缺文件 {s['files_missing']}，解析失败 {s['files_unreadable']}，schema 不符 {s['schema_mismatch']}，缺键/段 {s['keys_missing']}，与默认不同 {s['keys_differ']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    roots = default_roots()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root", default=str(roots["state"]))
    ap.add_argument("--runtime-root", default=None)
    ap.add_argument("--shipped-root", default=str(roots["shipped"]))
    ap.add_argument("--contract", default=None)
    ap.add_argument("--only", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write-missing", action="store_true", help="补缺的键与段（先备份）；默认只报告")
    ap.add_argument("--now", default=None, help="备份文件名里的时间戳（测试用）")
    args = ap.parse_args(argv)
    state = Path(args.state_root)
    roots = {"state": state, "runtime": Path(args.runtime_root) if args.runtime_root else state / "runtime", "shipped": Path(args.shipped_root)}
    contract_path = Path(args.contract) if args.contract else roots["shipped"] / CONTRACT_NAME
    try:
        contract = load_contract(contract_path)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    only = {x for x in args.only.split(",") if x}
    actions = write_missing(contract, roots, only or None, args.now) if args.write_missing else None
    report = run_check(contract, roots, only or None)
    if actions is not None:
        report["write_missing"] = actions
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render_text(report))
    if actions is not None and not args.json:
        for action in actions:
            if action["action"] == "written":
                print(f"已写入 {action['id']}：补 {len(action['added'])} 项，备份 {action['backup']}")
    return 0 if report["summary"]["clean"] else 1


if __name__ == "__main__":
    sys.exit(main())
