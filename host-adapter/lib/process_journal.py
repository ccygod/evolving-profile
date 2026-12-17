"""过程记忆的增量写（追加式日志）与临时文件残留清理。

背景：`records.json` 约 65 MB，每次写入都要读全文、再缩进重写全文（实测 1.4-2 秒、峰值约 1.2 GB 内存）。
而每次 MCP 工具调用都会在回复之前写一条轨迹。12-17 在状态目录里留下两个写到一半的临时文件（16 MB、60 MB）：
宿主在工具调用途中结束会话、取消调用或回收子进程时，写入进程被杀，整文件重写停在半截。

做法（开关 EVOLVING_PROFILE_PROCESS_JOURNAL，默认关）：
- `records.json` 仍是权威基线。开关打开后，新增一条记录只往 `records.journal.jsonl` 追加一行并 fsync，
  不读也不重写基线。每行形如 {"v":1,"at":...,"records":[...],"profiles":{键:整条画像}}，一行一次提交。
- 读取（ProcessMemoryStore._read）= 基线 + 日志里"基线中还没有的记录"。日志先读、基线后读：
  压实恰好发生在两次读取之间时，只会看到重复（按 id 去重），不会漏。
- 任何不认识日志的旧代码只读基线：至多少最近几条，不会读到损坏。
- 压实（compact）= 取合并后的完整状态，走原有的"临时文件 + fsync + 原子替换"写回基线，
  再删除日志；两步之间被杀，只会留下已并入基线的日志（读时按 id 去重，画像按"整条覆盖"重放不变）。
  日志超过阈值（默认 8 MiB）时在下一次追加之后压实，也可用 process-journal.py compact 在后台做。
- 日志尾部若是被杀留下的半行：读取时丢弃；下一次追加先补一个换行再写，不会和新行粘连。
- 开关关闭且没有日志文件时，行为与此前逐字节一致。开关关闭但日志文件存在（回退场景）时，读取仍会合并它，
  下一次整库写入会把它并进基线并删除，数据不丢。

另：`process-memory-*.tmp` 残留清理（sweep_stale_tmp）——超过 1 小时且没有进程持有的，移到同目录
`quarantine-tmp/`（不删除），隔离目录最多 5 个文件、最多保留 7 天。默认开，EVOLVING_PROFILE_PROCESS_TMP_SWEEP=0 关闭。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

JOURNAL_VERSION = 1
QUARANTINE_DIR = "quarantine-tmp"
DEFAULT_COMPACT_BYTES = 8 * 1024 * 1024
DEFAULT_TMP_AGE_S = 3600
QUARANTINE_MAX_FILES = 5
QUARANTINE_MAX_AGE_S = 7 * 86400


def _truthy(name: str, default: str) -> bool:
    return str(os.environ.get(name, default)).strip().casefold() in {"1", "true", "on", "yes"}


def journal_enabled() -> bool:
    return _truthy("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")


def sweep_enabled() -> bool:
    return _truthy("EVOLVING_PROFILE_PROCESS_TMP_SWEEP", "1")


def compact_threshold_bytes() -> int:
    try:
        return max(1, int(os.environ.get("EVOLVING_PROFILE_PROCESS_JOURNAL_COMPACT_BYTES", DEFAULT_COMPACT_BYTES)))
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_BYTES


def journal_path(base: str | os.PathLike[str]) -> Path:
    base = Path(base)
    return base.with_name(base.stem + ".journal.jsonl")


def journal_size(base: str | os.PathLike[str]) -> int:
    try:
        return journal_path(base).stat().st_size
    except OSError:
        return 0


def combined_stat(base: str | os.PathLike[str]) -> tuple[int, int] | None:
    """（基线+日志的总字节数，较新的 mtime_ns）；基线不存在且没有日志时为 None。供检索视图判断是否过期。"""
    total, newest, seen = 0, 0, False
    for path in (Path(base), journal_path(base)):
        try:
            st = os.stat(path)
        except OSError:
            continue
        seen = True
        total += st.st_size
        newest = max(newest, st.st_mtime_ns)
    return (total, newest) if seen else None


# ---- 日志读写 ----

def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def base_mtime_ns(base: str | os.PathLike[str]) -> int:
    """基线 records.json 当前的 mtime_ns；不存在为 0。日志提交带着它，合并时用来判断基线是否在提交之后被别人重写过。"""
    try:
        return os.stat(base).st_mtime_ns
    except OSError:
        return 0


def append_commit(base: str | os.PathLike[str], records: list[dict[str, Any]], profiles: dict[str, Any] | None = None, *, at: str = "") -> None:
    """往日志追加一次提交（一行）并 fsync。调用方须持有存储锁。
    带画像的提交同时记下基线当时的 mtime_ns（base_mtime_ns），见 merge_into。"""
    path = journal_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {"v": JOURNAL_VERSION, "at": at, "records": records, "profiles": profiles or {}}
    if profiles:
        entry["base_mtime_ns"] = base_mtime_ns(base)
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    created = not path.exists()
    fd = os.open(str(path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data  # 上次被杀留下的半行：先收尾，免得和新行粘在一起
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if created:
        _fsync_dir(path.parent)


def read_commits(base: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """读出日志里所有完整的提交；半行、坏行丢弃。无锁。"""
    try:
        raw = journal_path(base).read_bytes()
    except OSError:
        return []
    commits = []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(entry, dict) and isinstance(entry.get("records", []), list):
            commits.append(entry)
    return commits


def _profile_stamp(profile: Any) -> str:
    """画像的最近观察时间（ISO 字符串，可直接比较）；取不到为空串。"""
    if not isinstance(profile, dict):
        return ""
    window = profile.get("time_window") if isinstance(profile.get("time_window"), dict) else {}
    return str(profile.get("last_observed_at") or window.get("end") or "")


def merge_into(value: dict[str, Any], commits: list[dict[str, Any]], base_mtime: int | None = None) -> dict[str, Any]:
    """把日志提交并进基线读出的字典：记录按 id 去重（基线里已有的跳过），画像按提交顺序整条覆盖。
    例外（旧代码整文件重写基线的场景）：提交带的 base_mtime_ns 早于基线现在的 mtime_ns，说明提交之后基线被重写过；
    此时若基线里这个键的画像观察时间不早于提交里的快照，以基线为准，不让更早的快照把新值盖回去。
    没有 base_mtime_ns 的旧格式提交、或调用方没给基线 mtime 时，行为与此前一致。"""
    if not commits:
        return value
    records = list(value.get("records") or [])
    known = {row.get("process_memory_id") for row in records if isinstance(row, dict) and row.get("process_memory_id")}
    original_profiles = dict(value.get("profiles") or {})
    profiles = dict(original_profiles)
    updated = value.get("updated_at")
    for commit in commits:
        for row in commit.get("records") or []:
            identity = row.get("process_memory_id") if isinstance(row, dict) else None
            if identity and identity in known:
                continue
            records.append(row)
            if identity:
                known.add(identity)
        committed_base = commit.get("base_mtime_ns")
        base_rewritten = bool(base_mtime) and isinstance(committed_base, int) and base_mtime > committed_base
        for key, profile in (commit.get("profiles") or {}).items():
            if base_rewritten and key in original_profiles and _profile_stamp(original_profiles[key]) >= _profile_stamp(profile):
                continue
            profiles[key] = profile
        updated = commit.get("at") or updated
    merged = dict(value)
    merged["records"] = records
    merged["profiles"] = profiles
    if updated:
        merged["updated_at"] = updated
    return merged


def remove_journal(base: str | os.PathLike[str]) -> None:
    try:
        os.unlink(journal_path(base))
    except FileNotFoundError:
        pass


# ---- 临时文件残留清理 ----

def _held_by_process(path: Path) -> bool:
    """有进程打开着这个文件？用 lsof；工具不可用或超时时按"没人持有"处理（调用方另有 1 小时的年龄门槛）。"""
    exe = shutil.which("lsof")
    if not exe:
        return False
    try:
        result = subprocess.run([exe, "-t", "--", str(path)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(result.stdout.strip())


def sweep_stale_tmp(directory: str | os.PathLike[str], *, max_age_s: float | None = None, now: float | None = None,
                    held=_held_by_process) -> dict[str, Any]:
    """把超过 max_age_s（默认 1 小时）且无进程持有的 process-memory-*.tmp 移进 quarantine-tmp/（不删除），
    再把隔离目录修剪到最多 5 个文件、最多 7 天。任何错误都不外抛。返回 {"moved": [...], "pruned": [...]}。"""
    result: dict[str, Any] = {"moved": [], "pruned": []}
    if max_age_s is None:
        try:
            max_age_s = float(os.environ.get("EVOLVING_PROFILE_PROCESS_TMP_SWEEP_AGE_S", DEFAULT_TMP_AGE_S))
        except (TypeError, ValueError):
            max_age_s = DEFAULT_TMP_AGE_S
    now = time.time() if now is None else now
    directory = Path(directory)
    try:
        candidates = [p for p in directory.glob("process-memory-*.tmp") if p.is_file()]
    except OSError:
        return result
    quarantine = directory / QUARANTINE_DIR
    for path in candidates:
        try:
            if now - path.stat().st_mtime < max_age_s or held(path):
                continue
            quarantine.mkdir(parents=True, exist_ok=True)
            target = quarantine / path.name
            if target.exists():
                target = quarantine / f"{path.stem}-{int(now)}{path.suffix}"
            os.replace(path, target)
            os.utime(target, (now, now))  # 隔离期限从移入时算起
            result["moved"].append(target.name)
        except OSError:
            continue
    try:
        kept = sorted((p for p in quarantine.glob("*.tmp") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return result
    for index, path in enumerate(kept):
        try:
            if index >= QUARANTINE_MAX_FILES or now - path.stat().st_mtime > QUARANTINE_MAX_AGE_S:
                path.unlink()
                result["pruned"].append(path.name)
        except OSError:
            continue
    return result
