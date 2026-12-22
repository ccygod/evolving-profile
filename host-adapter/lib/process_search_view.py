"""过程记忆的"可检索视图"：派生的、可重建的检索候选集，不改原始记录。

背景：过程记忆库的记录里绝大多数是 `tool=…; outcome=…`、`Native tool invocation: …`
这类纯工具回执，没有任何自然语言内容。检索每次都要读整份（可能数十 MB 的）records.json、逐条规范化、
逐条分类，噪声既拖慢速度也稀释排序。

做法：
- 原始层（records.json）不动、不删、不改写。本模块只在旁边维护一个 sqlite 文件：
  每条原始记录一行（顺序号 seq、id、是否进入检索、内容指纹），进入检索的行带原始 JSON；
  被排除的噪声行只留 id，所以"指针可追"（来源链接检查、读回都仍按原始层）。
- 噪声判定保守且可解释：只有同时满足全部条件才算噪声（见 classify_record）。拿不准就保留。
- 视图随写入增量维护（ProcessMemoryStore 在 _write 后调 on_write），外部写入靠
  records.json 的（大小，mtime）对不上来发现，然后从原始层重建。
- 开关 EVOLVING_PROFILE_PROCESS_SEARCH_VIEW（默认开，见 view_enabled）。关闭时本模块不被调用，
  行为与此前完全一致。

规则版本号写入视图元数据；规则变了版本号变，旧视图自动重建。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from . import process_journal as _journal

RULES_VERSION = "noise-rules.v2"

# 规则 R1：形如 `tool=<工具名>; outcome=<结局>[; task_verification=<状态>]` 的整行回执。
_R1 = re.compile(r"^tool=(?P<tool>[^;\s]+); outcome=\w+(?:; task_verification=\w+)?$")
# 规则 R2：形如 `Native tool invocation: <工具名>` 的整行回执。
_R2 = re.compile(r"^Native tool invocation: (?P<tool>[^\s;]+)$")

NOISE_RULES = {
    "R1_tool_receipt": "kind=trace，正文整行就是 tool=X; outcome=Y[; task_verification=Z]，没有别的字；且无失败签名/修复动作/验证证据/自然语言前提",
    "R2_native_invocation": "kind=trace，正文整行就是 Native tool invocation: X，没有别的字；且无失败签名/修复动作/验证证据/自然语言前提",
}
# 报错→修法配对只放账本 error-fixes.jsonl（见 error_fix.py）；12-22 误写进来的约 1400 条不参与检索，原记录不删。
ERROR_FIX_DIMENSION = "tool_error_recovery"
NOISE_RULES["R3_error_fix_pair"] = "process_dimensions 含 tool_error_recovery：整段命令原文，检索走账本，不进通用过程记忆"
# 以下任何一项非空，就说明这条回执带了失败/修复/验证内容，不算噪声（保守）。
_CONTENT_FIELDS = ("failure_signature", "repair_actions", "counterevidence", "verification_evidence")
_IDENT = re.compile(r"^[A-Za-z0-9_.:\-]+$")


def _has_prose_preconditions(record: dict[str, Any]) -> bool:
    """preconditions 只是 ["check_id"] 这类参数名清单时不算内容；出现空格或非 ASCII（自然语言）才算。"""
    items = record.get("preconditions")
    if not items:
        return False
    if not isinstance(items, list):
        return True
    return any(not (isinstance(item, str) and _IDENT.match(item)) for item in items)


def is_error_fix_record(record: Any) -> bool:
    return isinstance(record, dict) and ERROR_FIX_DIMENSION in (record.get("process_dimensions") or [])


def view_enabled() -> bool:
    return str(os.environ.get("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")).strip().casefold() in {"1", "true", "on", "yes"}


def view_path_for(store_path: str | os.PathLike[str]) -> Path:
    override = os.environ.get("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW_PATH")
    if override:
        return Path(override)
    p = Path(store_path)
    return p.with_name(p.stem + ".search-view.sqlite")


def classify_record(record: Any) -> tuple[str, str]:
    """返回 (类别, 规则)。类别只有 retain / noise；规则 id 见 NOISE_RULES，保留时给出原因。"""
    if not isinstance(record, dict):
        return "retain", "not_a_dict"
    if is_error_fix_record(record):
        return "noise", "R3_error_fix_pair"
    if record.get("kind") != "trace":
        return "retain", "kind_not_trace"
    text = record.get("text")
    if not isinstance(text, str):
        return "retain", "no_text"
    stripped = text.strip()
    if any(record.get(field) for field in _CONTENT_FIELDS) or _has_prose_preconditions(record):
        return "retain", "has_failure_repair_or_verification"
    m = _R1.match(stripped)
    if m:
        return "noise", "R1_tool_receipt"
    m = _R2.match(stripped)
    if m:
        return "noise", "R2_native_invocation"
    return "retain", "has_natural_language_or_other_shape"


def record_id(record: Any, index: int) -> str:
    if isinstance(record, dict):
        value = record.get("process_memory_id")
        if isinstance(value, str) and value.strip():
            return value
    return f"__noid__:{index}"


def _tool_of(text: str) -> str:
    m = _R1.match(text.strip()) or _R2.match(text.strip())
    return m.group("tool") if m else ""


def _body(record: Any) -> str:
    return json.dumps(record, ensure_ascii=False)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
  seq INTEGER PRIMARY KEY,
  id TEXT NOT NULL,
  retained INTEGER NOT NULL,
  rule TEXT NOT NULL,
  body TEXT
);
CREATE INDEX IF NOT EXISTS records_id ON records(id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _stat_of(path: Path) -> tuple[int, int] | None:
    """源文件的（大小，mtime）。records.json 旁若有增量日志（process_journal），把日志算进去：
    日志追加后视图即视为过期，由写入方增量维护或下次检索重建。没有日志时与旧行为一致。"""
    return _journal.combined_stat(path)


class SearchView:
    """records.json 旁的 sqlite 派生视图。所有写入都由调用方持有存储锁，本类自己不加锁。"""

    def __init__(self, view_path: str | os.PathLike[str], source_path: str | os.PathLike[str]):
        self.path = Path(view_path)
        self.source = Path(source_path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.executescript(_SCHEMA)
        return conn

    # ---- 元数据 ----
    def _meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())

    def total(self) -> int | None:
        """视图当前记录的总行数；视图不存在或不可读时为 None。"""
        if not self.path.exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
            try:
                row = conn.execute("SELECT value FROM meta WHERE key='total'").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        return int(row[0]) if row and row[0] is not None else None

    def is_current(self) -> bool:
        """视图存在、规则版本一致、且记录的源文件（大小，mtime）与现在一致。无锁，只读。"""
        if not self.path.exists():
            return False
        try:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        except sqlite3.Error:
            return False
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error:
            return False
        finally:
            conn.close()
        stat = _stat_of(self.source)
        if stat is None or meta.get("rules_version") != RULES_VERSION:
            return False
        return meta.get("source_size") == str(stat[0]) and meta.get("source_mtime_ns") == str(stat[1])

    # ---- 写入（调用方持锁）----
    def rebuild(self, records: Iterable[Any], profiles: Any = None) -> dict[str, Any]:
        """用完整记录列表整体重建视图（一个事务）。返回统计。"""
        rows = []
        counts: Counter[str] = Counter()
        for index, record in enumerate(records):
            cls, rule = classify_record(record)
            counts[rule if cls == "noise" else "retained"] += 1
            rows.append((index, record_id(record, index), 0 if cls == "noise" else 1, rule, None if cls == "noise" else _body(record)))
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM records")
                conn.executemany("INSERT INTO records(seq, id, retained, rule, body) VALUES (?,?,?,?,?)", rows)
                self._set_meta(conn, total=len(rows), counts=counts, profiles=profiles)
        finally:
            conn.close()
        return {"total": len(rows), "counts": dict(counts)}

    def _set_meta(self, conn: sqlite3.Connection, *, total: int, counts: Counter[str] | dict[str, int], profiles: Any = None) -> None:
        stat = _stat_of(self.source) or (0, 0)
        values = {"rules_version": RULES_VERSION, "total": str(total), "counts": json.dumps(dict(counts), sort_keys=True),
                  "source_size": str(stat[0]), "source_mtime_ns": str(stat[1]), "built_at": str(time.time())}
        if profiles is not None:
            values["profiles"] = json.dumps(profiles, ensure_ascii=False)
        conn.executemany("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", list(values.items()))

    def append_one(self, record: Any, *, index: int, expected_prev: tuple[int, int] | None = None, profiles: dict[str, Any] | None = None) -> bool:
        """只追加了一条记录时的增量路径。要求视图在写入前与源文件一致，否则返回 False 让调用方全量重建。
        带 profiles 时（能力观察：一条记录加画像更新）把这些键整条覆盖进视图里存的画像聚合。"""
        conn = self._connect()
        try:
            meta = self._meta(conn)
            if meta.get("rules_version") != RULES_VERSION:
                return False
            if int(meta.get("total", "-1")) != index:
                return False
            if expected_prev is None or meta.get("source_size") != str(expected_prev[0]) or meta.get("source_mtime_ns") != str(expected_prev[1]):
                return False  # 写入前视图就不是最新的（有外部写入）：交给全量重建
            cls, rule = classify_record(record)
            counts = Counter(json.loads(meta.get("counts") or "{}"))
            counts[rule if cls == "noise" else "retained"] += 1
            with conn:
                conn.execute("INSERT INTO records(seq, id, retained, rule, body) VALUES (?,?,?,?,?)",
                             (index, record_id(record, index), 0 if cls == "noise" else 1, rule, None if cls == "noise" else _body(record)))
                merged_profiles = None
                if profiles:
                    row = conn.execute("SELECT value FROM meta WHERE key='profiles'").fetchone()
                    merged_profiles = json.loads(row[0]) if row and row[0] else {}
                    merged_profiles.update(profiles)
                self._set_meta(conn, total=index + 1, counts=counts, profiles=merged_profiles)
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()

    # ---- 读取 ----
    def profiles(self) -> dict[str, Any]:
        """能力画像聚合（原始层的 profiles 字段），随重建一起存进元数据，省得为它读整份大文件。"""
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='profiles'").fetchone()
        finally:
            conn.close()
        return json.loads(row[0]) if row and row[0] else {}

    def load(self) -> dict[str, Any]:
        """返回 {"records": [原始 JSON 解析出的字典，按原顺序], "all_ids": set, "total": n, "excluded": {规则: 数}}。"""
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            records = [json.loads(body) for (body,) in conn.execute("SELECT body FROM records WHERE retained=1 ORDER BY seq")]
            all_ids = {row[0] for row in conn.execute("SELECT id FROM records")}
        finally:
            conn.close()
        counts = json.loads(meta.get("counts") or "{}")
        return {"records": records, "all_ids": all_ids, "total": int(meta.get("total") or 0),
                "excluded": {k: v for k, v in counts.items() if k in NOISE_RULES}}


def dry_run_report(records: list[Any], *, sample: int = 40, seed: int = 7) -> dict[str, Any]:
    """只读统计：各规则排除数、按工具名分布、抽样（含正文，供人工看是否误伤）。不写任何文件。"""
    import random

    by_rule: Counter[str] = Counter()
    by_tool: Counter[str] = Counter()
    retained_kinds: Counter[str] = Counter()
    noise_rows: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        cls, rule = classify_record(record)
        if cls == "noise":
            by_rule[rule] += 1
            by_tool[_tool_of(record["text"])] += 1
            noise_rows.append({"id": record_id(record, index), "rule": rule, "text": record["text"][:120]})
        else:
            retained_kinds[str((record or {}).get("kind")) if isinstance(record, dict) else "invalid"] += 1
    retained_sources = {str(src) for record in records if isinstance(record, dict) and classify_record(record)[0] == "retain"
                        for field in ("source_trace_ids", "derived_from") for src in (record.get(field) or []) if isinstance(src, str)}
    pointed = sum(1 for row in noise_rows if row["id"] in retained_sources)
    rng = random.Random(seed)
    picked = rng.sample(noise_rows, min(sample, len(noise_rows)))
    return {"rules_version": RULES_VERSION, "total": len(records), "excluded": sum(by_rule.values()),
            "retained": len(records) - sum(by_rule.values()), "by_rule": dict(by_rule),
            "by_tool_top": by_tool.most_common(15), "retained_by_kind": dict(retained_kinds), "excluded_still_pointed_to_by_retained": pointed, "sample": picked,
            "rules": NOISE_RULES}
