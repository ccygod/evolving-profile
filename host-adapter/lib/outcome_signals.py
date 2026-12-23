"""结果信号表（EP 7.0.0 M1 B7）：每一轮事后有没有出问题的客观信号。

只用确定性规则，不调模型。两类信号：
- 编码类：测试/构建/lint 失败与恢复、同一文件跨多轮反复编辑、被撤销的改动、报错后静默宣称完成；
- 对话类：用户紧接着的纠正、明确否定、重问、明确肯定、疑似纠正（宽口径）。
  纠正与重问的判定复用 ``lib/friction_rules.py``（与知识库侧 mine-friction 同一份规则）。

数据来源：各宿主原生转录，经 ``events/adapters`` 归一化成 user_message / assistant_message /
tool_call / tool_result 事件（Codex 的 .zst 由适配器在内存里解压，不落缓存）。
check_id 绑定：按 (会话, 提问指纹) 对 ``audit/prompt-ingress.jsonl``。

存储：本地 SQLite ``<状态根>/eval/outcome-signals/signals.sqlite``，不碰 Postgres。
每条信号只存指针（源文件、行号、会话、轮次）与少量结构化证据，不存大段原文。
根因字段沿用 kb_note 四分法；提取时用 ``utility_rootcause.classify_passive`` 自动填（拿不准归 undetermined），
人工用 ``root-cause`` 写的标签优先，重跑不覆盖。同时把"回答有没有用到送达的记忆"记进 memory_use 表。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

EXTRACTOR_VERSION = "b7.3"
ROOT_CAUSES = ("not_followed", "rule_wrong", "rule_missing", "tool_defect", "not_rule", "undetermined")
AUTO_BY = "auto:utility_rootcause.v1"
# 说明这一轮出了问题的信号才判根因；肯定、已恢复、反复编辑不判
CAUSED_TYPES = ("correction", "suspected_correction", "explicit_negative", "reask", "test_failed", "build_failed", "lint_failed", "silent_failure")
CODING, DIALOG = "coding", "dialog"
HIGH, MEDIUM, LOW = 0.9, 0.6, 0.3

_LIB = Path(__file__).resolve().parent
_ADAPTER = _LIB.parent
for _p in (str(_LIB), str(_ADAPTER)):
    if _p not in sys.path:
        sys.path.append(_p)


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def default_db_path() -> Path:
    return state_root() / "eval" / "outcome-signals" / "signals.sqlite"


def events_dir() -> Path | None:
    """事件台账代码目录：源码仓是 host-adapter 的兄弟目录，运行目录是 <状态根>/events。"""
    for candidate in (os.environ.get("EVOLVING_PROFILE_EVENTS_DIR"), _ADAPTER.parent / "events", state_root() / "events"):
        if candidate and (Path(candidate) / "adapters" / "codex.py").is_file():
            return Path(candidate)
    return None


def _adapters():
    root = events_dir()
    if root is None:
        raise RuntimeError("events_adapters_unavailable")
    if str(root) not in sys.path:
        sys.path.append(str(root))
    return root


# ---------------------------------------------------------------- 数据源

def default_sources() -> list[tuple[str, str, str]]:
    """[(适配器, 宿主, glob)]，沿用 events/replay.py 的 ROOTS，额外补 Claude 桌面会话。"""
    _adapters()
    replay = importlib.import_module("replay")
    out: list[tuple[str, str, str]] = []
    for adapter, globs in replay.ROOTS.items():
        for pattern in globs:
            host = {"claude_native": "claude-code", "codex": "codex"}.get(adapter, adapter)
            if adapter == "ep_transcript":
                host = next((h for key, h in replay.EP_TRANSCRIPT_HOSTS.items() if key in pattern), "ep_transcript")
            out.append((adapter, host, pattern))
    home = Path.home()
    for app in ("Claude", "Claude-3p"):
        out.append(("claude_native", "claude-desktop",
                    str(home / "Library/Application Support" / app / "local-agent-mode-sessions/*/*/*/.claude/projects/*/*.jsonl")))
    return out


def iter_events(adapter: str, host: str, path: str):
    _adapters()
    mod = importlib.import_module("adapters." + adapter)
    if adapter in ("claude_native", "codex"):
        rows = mod.parse(path, False, {})
    elif adapter == "ep_transcript":
        rows = mod.parse(path, host, {})
    else:
        rows = mod.parse(path, stats={})
    for row in rows:
        if host == "claude-desktop":
            row["host"] = host
        yield row


# ---------------------------------------------------------------- 规则

# 测试命令要以运行器开头（行首、分隔符后、或 python -m 后），"which pytest"、"import pytest" 不算。
_SEG = r"(?:^|[;&|(\n]\s*|\bthen\s+|\bdo\s+)(?:\S+=\S+\s+)*(?:\S*/)?"
TEST_RE = re.compile(r"(-m\s+(pytest|unittest)\b|" + _SEG + r"(pytest|py\.test|jest|vitest|rspec|tox)\b|"
                     r"\b(npm|yarn|pnpm|bun) (run )?test\b|\bgo test\b|\bcargo test\b|\bmvn( -\S+)* test\b|\bgradlew? test\b|"
                     r"xcodebuild .*\btest\b)", re.I)
BUILD_RE = re.compile(r"(\b(npm|yarn|pnpm|bun) (run )?build\b|\bnext build\b|\bvite build\b|\bcargo build\b|\bgo build\b|"
                      r"\bxcodebuild\b|\bgradlew? (assemble|build)\b|\bmvn( -\S+)* (package|install)\b|\bdocker build\b|(^|[;&|]\s*)make\b)", re.I)
LINT_RE = re.compile(r"(\bruff\b|\bflake8\b|\bpylint\b|\beslint\b|\bmypy\b|\bpyright\b|\btsc\b|prettier --check|black --check|"
                     r"\bgolangci-lint\b|\bshellcheck\b|\b(npm|yarn|pnpm) (run )?(lint|typecheck)\b|py_compile|\bbash -n\b)", re.I)
SHELL_TOOLS = {"Bash", "shell", "exec_command", "local_shell", "exec", "run_command", "run_terminal_cmd", "execute_command"}
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch", "write_file", "edit_file", "str_replace_editor",
              "replace_in_file", "write_to_file", "create_file"}
PATCH_FILE_RE = re.compile(r"\*\*\* (?:Update|Add) File: ([^\n\\\"]+)")
REVERT_RE = re.compile(r"\bgit\s+revert\b(?:\s+--no-edit)?\s+([0-9a-f]{7,40})", re.I)
DISCARD_RE = re.compile(r"\bgit\s+(checkout\s+(?:[0-9a-f]{7,40}\s+|HEAD\S*\s+)?--\s+\S|restore\s+(?!--staged\b)\S|reset\s+--hard\b)", re.I)
DONE_RE = re.compile(r"(已(经)?(完成|修复|搞定|解决|通过|提交|改好|处理好)|全部(通过|完成)|都(通过|完成)了|完成了|搞定了|修好了|"
                     r"\ball (tests )?pass(ed|ing)?\b|\bdone\b|\bfixed\b|\bcompleted?\b|successfully)", re.I)
# 不算"出了问题"的工具报错：无变化的编辑、用户拒绝/中断工具调用。
BENIGN_ERROR_RE = re.compile(r"(No changes to make|old_string and new_string are exactly the same|doesn't want to proceed|"
                             r"tool use was rejected|Request interrupted|interrupted by user)", re.I)
CD_RE = re.compile(r"\bcd\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)")
ADMIT_FAIL_RE = re.compile(r"(失败|报错|错误|未通过|没通过|没能|无法|不能|出错|异常|阻塞|卡住|跳过|failed|failure|error|unable|could not|can't|cannot|blocked)", re.I)
NEGATIVE_RE = re.compile(r"^\s*(不对|不是|错了|不行|没用|不好|不要|别这样|no|nope|wrong)\s*[。！!，,.…?？]*\s*$", re.I)
POSITIVE_STRONG_RE = re.compile(r"^\s*(很好|非常好|太好了|太棒了|完美|不错|漂亮|正是|就是这个|就是这样|对了|解决了|好了|搞定|可以了|没问题了|行了|"
                                r"perfect|great|excellent|awesome|works|lgtm|nice)\s*[。！!，,.~～]*\s*(谢谢|感谢|thanks)?[。！!.]*\s*$", re.I)
POSITIVE_WEAK_RE = re.compile(r"^\s*(好的?|可以|行|嗯|对|没错|正确|谢谢|感谢|赞|ok|okay|thanks|thank you)\s*[。！!，,.~～]*\s*$", re.I)

CHURN_WINDOW_S = 3600
CHURN_MIN_TURNS = 3
REVERT_DAYS = 14


def command_kind(target: str) -> str | None:
    text = str(target or "")
    if TEST_RE.search(text):
        return "test"
    if LINT_RE.search(text):
        return "lint"
    if BUILD_RE.search(text):
        return "build"
    return None


def edited_files(name: str, target: str) -> list[str]:
    target = str(target or "")
    found = PATCH_FILE_RE.findall(target)
    if found:
        return [f.strip() for f in found]
    if name in EDIT_TOOLS and target and "\n" not in target and len(target) < 400:
        return [target.strip()]
    return []


def _parse_at(value) -> _dt.datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return _dt.datetime.fromtimestamp(value / (1000 if value > 1e12 else 1), _dt.timezone.utc)
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(_dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def prompt_fingerprint(text: str) -> str:
    normalized = " ".join(str(text or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16] if normalized else ""


def _sid(*parts) -> str:
    return "os-" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- 会话切分

def build_session(events) -> dict:
    """把一个文件的归一化事件切成轮次。轮 = 一条真实用户发言 + 其后的助手与工具事件。"""
    from friction_rules import INJECTED_PREFIX, AUTOMATED_TURN_RE, own_words, _automated, is_automated_turn
    turns: list[dict] = []
    pre: list[dict] = []
    session = {"session_id": None, "host": None, "cwd": None, "source": None, "turns": turns}
    for ev in events:
        session["session_id"] = session["session_id"] or ev.get("session_id")
        session["host"] = session["host"] or ev.get("host")
        session["cwd"] = session["cwd"] or ev.get("project_path")
        session["source"] = session["source"] or ev.get("source_uri")
        et = ev.get("event_type")
        if et == "user_message":
            raw = str(ev.get("body") or "")
            if is_automated_turn(raw):
                continue
            words, pasted = own_words(raw)
            if not words:
                continue
            turns.append({"index": len(turns), "at": _parse_at(ev.get("occurred_at")), "text": words, "pasted": pasted,
                          "fingerprint": prompt_fingerprint(raw), "locator": ev.get("source_locator"),
                          "turn_key": ev.get("turn_key"), "events": [], "answer": []})
            continue
        target = turns[-1] if turns else None
        if target is None:
            pre.append(ev)
            continue
        target["events"].append(ev)
        if et in ("assistant_message", "assistant_final") and ev.get("body"):
            target["answer"].append(str(ev["body"]))
    first = turns[0]["text"] if turns else ""
    session["skip"] = _automated({"cwd": session["cwd"] or ""}, first) if turns else "empty"
    return session


# ---------------------------------------------------------------- 编码类

def _git_commit_age_days(cwd: str | None, sha: str, at: _dt.datetime | None) -> float | None:
    """只读查询提交时间；目录不在或不是仓库返回 None。"""
    if not cwd or not Path(cwd).is_dir() or at is None:
        return None
    try:
        out = subprocess.run(["git", "-C", cwd, "log", "-1", "--format=%ct", sha], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip().isdigit():
        return None
    committed = _dt.datetime.fromtimestamp(int(out.stdout.strip()), _dt.timezone.utc)
    return (at - committed).total_seconds() / 86400


def coding_signals(session: dict, *, git_lookup=_git_commit_age_days) -> list[dict]:
    out: list[dict] = []
    host, sid, src = session["host"], session["session_id"], session["source"]
    pending_fail: dict[str, dict] = {}
    edits: dict[str, list[tuple[_dt.datetime | None, int, str]]] = {}
    for turn in session["turns"]:
        calls: dict = {}
        last_failure = None
        tool_calls_after_failure = 0
        for ev in turn["events"]:
            tool = ev.get("tool") or {}
            at = _parse_at(ev.get("occurred_at")) or turn["at"]
            loc = ev.get("source_locator")
            if ev.get("event_type") == "tool_call":
                name, target = str(tool.get("name") or ""), str(tool.get("target") or "")
                calls[tool.get("call_id")] = {"name": name, "target": target, "at": at, "loc": loc}
                if last_failure is not None:
                    tool_calls_after_failure += 1
                for path in edited_files(name, target):
                    edits.setdefault(path, []).append((at, turn["index"], loc))
                if not PATCH_FILE_RE.search(target):  # 补丁正文里出现的 git 字样不算执行
                    m = REVERT_RE.search(target)
                    if m:
                        cds = CD_RE.findall(target[:m.start()])
                        repo = os.path.expandvars(os.path.expanduser(cds[-1].strip("\"'"))) if cds else session.get("cwd")
                        age = git_lookup(repo, m.group(1), at)
                        if age is None or age <= REVERT_DAYS:
                            out.append(_signal("commit_reverted", CODING, session, turn, at, loc,
                                               HIGH if age is not None else MEDIUM, "git revert <提交>",
                                               {"commit": m.group(1)[:12], "commit_age_days": None if age is None else round(age, 2)}))
                    elif DISCARD_RE.search(target):
                        out.append(_signal("change_discarded", CODING, session, turn, at, loc, MEDIUM,
                                           "git checkout -- / restore / reset --hard", {"verb": DISCARD_RE.search(target).group(1).split()[0]}))
            elif ev.get("event_type") == "tool_result":
                call = calls.get(tool.get("call_id")) or {}
                ok = tool.get("ok")
                kind = command_kind(call.get("target", "")) if call else None
                if ok is False and BENIGN_ERROR_RE.search(str(tool.get("error_head") or "")):
                    ok = None
                if ok is False:
                    last_failure = {"at": at, "loc": loc, "kind": kind, "error_class": tool.get("error_class"),
                                    "tool": call.get("name")}
                    tool_calls_after_failure = 0
                    if kind:
                        signal = _signal(f"{kind}_failed", CODING, session, turn, at, loc,
                                         HIGH if tool.get("error_class") in ("test_fail", "syntax") else MEDIUM,
                                         f"{kind} 命令返回失败", {"error_class": tool.get("error_class"), "call_locator": call.get("loc"),
                                                                "recovered": False})
                        out.append(signal)
                        pending_fail[kind] = signal
                elif ok is True and kind and kind in pending_fail:
                    failed = pending_fail.pop(kind)
                    failed["evidence"]["recovered"] = True
                    failed["evidence"]["recovered_locator"] = loc
                    out.append(_signal(f"{kind}_recovered", CODING, session, turn, at, loc, HIGH,
                                       f"{kind} 失败后同会话再次运行通过", {"failed_signal": failed["id"]}))
        # 报错后静默继续：本轮最后一次失败之后没有任何工具调用，回答却宣称完成、且没提失败
        if last_failure and tool_calls_after_failure == 0:
            tail = "\n".join(turn["answer"])[-1500:]
            if DONE_RE.search(tail) and not ADMIT_FAIL_RE.search(tail):
                out.append(_signal("silent_failure", CODING, session, turn, last_failure["at"], last_failure["loc"], MEDIUM,
                                   "工具报错后无修复动作，回答宣称完成且未提失败",
                                   {"failed_tool": last_failure["tool"], "error_class": last_failure["error_class"]}))
    # 跨轮反复编辑：同一文件在窗口内被 ≥3 个不同用户轮次编辑
    turns_by_index = {t["index"]: t for t in session["turns"]}
    for path, rows in edits.items():
        rows = [r for r in rows if r[0] is not None]
        rows.sort(key=lambda r: r[0])
        start = 0
        flagged_upto = -1
        for end in range(len(rows)):
            while (rows[end][0] - rows[start][0]).total_seconds() > CHURN_WINDOW_S:
                start += 1
            window_turns = sorted({r[1] for r in rows[start:end + 1]})
            if len(window_turns) >= CHURN_MIN_TURNS and window_turns[-1] > flagged_upto:
                turn = turns_by_index[window_turns[-1]]
                out.append(_signal("edit_churn", CODING, session, turn, rows[end][0], rows[end][2], MEDIUM,
                                   f"同一文件 {CHURN_WINDOW_S // 60} 分钟内被 ≥{CHURN_MIN_TURNS} 个用户轮次反复编辑",
                                   {"file": Path(path).name, "file_key": hashlib.sha256(path.encode()).hexdigest()[:12],
                                    "turns": window_turns[-6:], "edits": end - start + 1, "scope": "cross_turn"}))
                flagged_upto = window_turns[-1]
    return out


# ---------------------------------------------------------------- 对话类

def dialog_signals(session: dict) -> list[dict]:
    from friction_rules import find_correction, rephrase_similarity, SUSPECT_CORRECTION_RE, QUOTE_SPAN_RE
    out: list[dict] = []
    turns = session["turns"]
    for i in range(1, len(turns)):
        prev, cur = turns[i - 1], turns[i]
        answer = "\n".join(prev["answer"])
        if not answer.strip():
            continue  # 没有回答，谈不上对回答的反应
        text = cur["text"]
        if cur["pasted"] and len(text) > 400:
            continue
        evidence = {"evidence_turn": cur["index"], "evidence_locator": cur["locator"]}
        if NEGATIVE_RE.match(text):
            out.append(_signal("explicit_negative", DIALOG, session, prev, cur["at"], cur["locator"], HIGH,
                               "用户下一句是单独的否定", evidence))
            continue
        hit = find_correction(text)
        if hit:
            out.append(_signal("correction", DIALOG, session, prev, cur["at"], cur["locator"], HIGH,
                               "friction_rules.find_correction", {**evidence, "pattern": hit["pattern"]}))
            continue
        sim = rephrase_similarity(prev, cur, answer)
        if sim is not None:
            out.append(_signal("reask", DIALOG, session, prev, cur["at"], cur["locator"], MEDIUM,
                               "friction_rules.rephrase_similarity", {**evidence, "similarity": round(sim, 2)}))
            continue
        masked = QUOTE_SPAN_RE.sub("〇", text)
        if len(text) <= 1200 and SUSPECT_CORRECTION_RE.search(masked):
            out.append(_signal("suspected_correction", DIALOG, session, prev, cur["at"], cur["locator"], LOW,
                               "knowledge_plane.CORRECTION_RE（宽口径）",
                               {**evidence, "match": SUSPECT_CORRECTION_RE.search(masked).group(0)[:12]}))
            continue
        if POSITIVE_STRONG_RE.match(text):
            out.append(_signal("explicit_positive", DIALOG, session, prev, cur["at"], cur["locator"], MEDIUM,
                               "用户下一句是单独的明确肯定", evidence))
        elif POSITIVE_WEAK_RE.match(text):
            out.append(_signal("explicit_positive", DIALOG, session, prev, cur["at"], cur["locator"], LOW,
                               "用户下一句是单独的简短认可", evidence))
    return out


def _signal(kind, category, session, turn, at, locator, confidence, rule, evidence) -> dict:
    stamp = at.isoformat(timespec="seconds") if isinstance(at, _dt.datetime) else (turn["at"].isoformat(timespec="seconds") if turn.get("at") else None)
    return {
        "id": _sid(kind, session["host"], session["session_id"], turn["index"], locator, json.dumps(evidence, sort_keys=True, default=str)[:200]),
        "type": kind, "category": category, "host": session["host"], "session_id": session["session_id"],
        "turn_index": turn["index"], "turn_key": turn.get("turn_key"), "prompt_fingerprint": turn.get("fingerprint"),
        "check_id": None, "at": stamp, "source_path": session["source"], "locator": str(locator) if locator is not None else None,
        "confidence": confidence, "rule": rule, "evidence": evidence,
    }


def extract_file(adapter: str, host: str, path: str, *, git_lookup=_git_commit_age_days) -> tuple[list[dict], dict]:
    session = build_session(iter_events(adapter, host, path))
    info = {"host": session["host"] or host, "session_id": session["session_id"], "turns": len(session["turns"]),
            "skip": session["skip"], "session": session}
    if session["skip"]:
        return [], info
    session["host"] = session["host"] or host
    session["source"] = session["source"] or path
    return coding_signals(session, git_lookup=git_lookup) + dialog_signals(session), info


# ---------------------------------------------------------------- check_id 绑定

def ingress_index(path: Path | None = None, since: _dt.datetime | None = None) -> dict:
    """(session_id, 提问指纹) → hook_invocation_id，来自提问入口回执（只读）。"""
    path = path or state_root() / "audit" / "prompt-ingress.jsonl"
    index: dict = {}
    try:
        handle = path.open(encoding="utf-8")
    except OSError:
        return index
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if since and (_parse_at(row.get("at")) or since) < since:
                continue
            key = (str(row.get("session_id") or ""), str(row.get("prompt_fingerprint") or ""))
            if row.get("hook_invocation_id") and key[1]:
                index.setdefault(key, row["hook_invocation_id"])
    return index


def bind_check_ids(signals: list[dict], index: dict) -> int:
    bound = 0
    for s in signals:
        cid = index.get((str(s.get("session_id") or ""), str(s.get("prompt_fingerprint") or "")))
        if cid:
            s["check_id"] = cid
            bound += 1
    return bound


# ---------------------------------------------------------------- 存储

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS signals (
  id TEXT PRIMARY KEY, type TEXT NOT NULL, category TEXT NOT NULL, host TEXT, session_id TEXT,
  turn_index INTEGER, turn_key TEXT, prompt_fingerprint TEXT, check_id TEXT, at TEXT,
  source_path TEXT, locator TEXT, confidence REAL, rule TEXT, evidence TEXT,
  root_cause TEXT, root_cause_note TEXT, root_cause_by TEXT, root_cause_at TEXT,
  extractor_version TEXT, extracted_at TEXT
);
CREATE INDEX IF NOT EXISTS signals_check ON signals(check_id);
CREATE INDEX IF NOT EXISTS signals_session ON signals(session_id, turn_index);
CREATE INDEX IF NOT EXISTS signals_at ON signals(at);
CREATE TABLE IF NOT EXISTS memory_use (
  check_id TEXT NOT NULL, memory_id TEXT NOT NULL, verdict TEXT NOT NULL, shared INTEGER, evidence TEXT,
  host TEXT, session_id TEXT, turn_index INTEGER, at TEXT, method TEXT, judged_at TEXT, PRIMARY KEY (check_id, memory_id)
);
CREATE TABLE IF NOT EXISTS sources (
  path TEXT PRIMARY KEY, adapter TEXT, host TEXT, size INTEGER, mtime_ns INTEGER,
  session_id TEXT, turns INTEGER, skip TEXT, signals INTEGER, processed_at TEXT, extractor_version TEXT
);
"""
_FIELDS = ("id", "type", "category", "host", "session_id", "turn_index", "turn_key", "prompt_fingerprint", "check_id",
           "at", "source_path", "locator", "confidence", "rule", "evidence")


def connect(db: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db) if db else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def store_file_signals(conn, path: str, signals: list[dict]) -> None:
    """幂等写入：同一文件重跑时，旧信号里不再出现且没人标过根因的删除（自动填的不算有人标过）；保留已写的根因。"""
    now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    ids = [s["id"] for s in signals]
    placeholders = ",".join("?" * len(ids)) or "''"
    conn.execute(f"DELETE FROM signals WHERE source_path=? AND (root_cause IS NULL OR root_cause_by=?) AND id NOT IN ({placeholders})", [path, AUTO_BY, *ids])
    for s in signals:
        values = [json.dumps(s[f], ensure_ascii=False, default=str) if f == "evidence" else s.get(f) for f in _FIELDS]
        conn.execute(
            f"INSERT INTO signals ({','.join(_FIELDS)}, extractor_version, extracted_at) VALUES ({','.join('?' * (len(_FIELDS) + 2))}) "
            f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{f}=excluded.{f}' for f in _FIELDS if f not in ('id', 'check_id'))},"
            f" check_id=COALESCE(excluded.check_id, signals.check_id),"
            f" extractor_version=excluded.extractor_version, extracted_at=excluded.extracted_at",
            [*values, EXTRACTOR_VERSION, now])


# ---------------------------------------------------------------- 归因：用没用到记忆、纠正算谁的

def attribute(conn, path: str, session: dict, signals: list[dict], ingress: dict, delivered: dict, *, credits=None) -> dict:
    """一个会话文件：判每条送达记忆有没有用到，给出问题的信号填根因；确属某条记忆的错时记一笔负分。

    delivered：check_id → [{id, text}]。credits：utility_credits.CreditStore，None 表示只记录、不入账。"""
    import memory_use as MU
    import utility_rootcause as RC
    stats = {"judged_turns": 0, "judged_memories": 0, "used": 0, "root_causes": 0, "memory_faults": 0}
    turns = {t["index"]: t for t in session["turns"]}
    checks = {}
    for index, turn in turns.items():
        cid = ingress.get((str(session["session_id"] or ""), turn["fingerprint"]))
        if cid and cid not in checks.values():  # 同一句话说了两遍时编号只认第一轮
            checks[index] = cid
    items = {i: delivered[c] for i, c in checks.items() if c in delivered}
    verdicts = MU.judge_session(session, path, items)
    now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    for index, rows in verdicts.items():
        stats["judged_turns"] += 1
        at = turns[index]["at"].isoformat(timespec="seconds") if turns[index]["at"] else None
        for row in rows:
            stats["judged_memories"] += 1
            stats["used"] += row["verdict"] in MU.STRONG
            conn.execute("INSERT OR REPLACE INTO memory_use VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (checks[index], row["id"], row["verdict"], int(row["shared"]), json.dumps(row["evidence"], ensure_ascii=False),
                          session["host"], session["session_id"], index, at, MU.METHOD, now))
    for signal in signals:
        if signal["type"] not in CAUSED_TYPES:
            continue
        index = signal["turn_index"]
        old = conn.execute("SELECT root_cause, root_cause_by FROM signals WHERE id=?", (signal["id"],)).fetchone()
        if old is None or (old["root_cause"] and (old["root_cause_by"] != AUTO_BY or index not in items)):
            continue  # 人工标过的不动；送达记录已轮转走时不把旧判断冲成"没有记忆"
        judged = {r["id"]: r for r in verdicts.get(index, [])}
        memories = [{**m, **judged.get(m["id"], {})} for m in items.get(index, [])]
        results = [e.get("tool") or {} for e in turns[index]["events"] if e.get("event_type") == "tool_result"]
        reply = turns.get((signal["evidence"] or {}).get("evidence_turn"))
        cause = RC.classify_passive(
            signal_type=signal["type"], pattern=(signal["evidence"] or {}).get("pattern"),
            correction_text=reply["text"] if reply else None, answer_text="\n".join(turns[index]["answer"]), memories=memories,
            tool_error_class=results[-1].get("error_class") if results and results[-1].get("ok") is False else None)
        label = cause["kb_root_cause"] or "undetermined"
        conn.execute("UPDATE signals SET root_cause=?, root_cause_note=?, root_cause_by=?, root_cause_at=? WHERE id=?",
                     (label, json.dumps({k: cause[k] for k in ("cause", "reasons", "memory_id")}, ensure_ascii=False), AUTO_BY, now, signal["id"]))
        stats["root_causes"] += 1
        if cause["cause"] == RC.MEMORY:
            stats["memory_faults"] += 1
        if credits is not None:
            _credit(credits, signal, cause, session, checks.get(index), old["root_cause"])
    return stats


def _credit(credits, signal: dict, cause: dict, session: dict, check_id: str | None, old_label: str | None) -> None:
    import utility_rootcause as RC
    from lib.utility_config import family_of_host, load_config
    from lib.utility_credits import SCOPE_CORRECTION
    delta, note = RC.gate_delta(-1, cause, measured=False)
    if delta < 0 and cause["memory_id"]:
        credits.record_event(task={"task_id": signal["id"], "check_id": check_id, "host": session["host"]}, memory_id=cause["memory_id"],
                             family=family_of_host(load_config(), session["host"]), delta=delta, basis="user_correction", stable=False,
                             scope=SCOPE_CORRECTION, root_cause=cause["cause"], gate_note=note, batch_id=f"correction:{(signal['at'] or '')[:10]}",
                             at=signal["at"])
    elif old_label == "rule_wrong":
        credits.revoke_task(signal["id"])


def extract(conn, sources=None, *, since: _dt.datetime | None = None, ingress: dict | None = None,
            git_lookup=_git_commit_age_days, force: bool = False, log=None, delivered: dict | None = None, credits=None) -> dict:
    """增量提取：文件 (大小, mtime) 与提取器版本都没变就跳过。可重复运行。给了 delivered 才做归因（见 attribute）。"""
    import glob
    stats = {"files_seen": 0, "files_processed": 0, "files_unchanged": 0, "files_failed": 0, "skipped_sessions": {},
             "signals": 0, "bound_check_id": 0, "by_host_files": {}, "attribution": {}}
    for adapter, host, pattern in (sources or default_sources()):
        for path in sorted(glob.glob(pattern, recursive=True)):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if since and st.st_mtime < since.timestamp():
                continue
            stats["files_seen"] += 1
            row = conn.execute("SELECT size, mtime_ns, extractor_version FROM sources WHERE path=?", (path,)).fetchone()
            if row and not force and row["size"] == st.st_size and row["mtime_ns"] == st.st_mtime_ns \
                    and row["extractor_version"] == EXTRACTOR_VERSION:
                stats["files_unchanged"] += 1
                continue
            try:
                signals, info = extract_file(adapter, host, path, git_lookup=git_lookup)
            except Exception as error:  # 单个文件坏了不拖垮整批
                stats["files_failed"] += 1
                if log:
                    log(f"跳过 {Path(path).name}：{type(error).__name__}")
                continue
            if info["skip"]:
                stats["skipped_sessions"][info["skip"]] = stats["skipped_sessions"].get(info["skip"], 0) + 1
            if ingress:
                stats["bound_check_id"] += bind_check_ids(signals, ingress)
            store_file_signals(conn, path, signals)
            if delivered is not None and ingress and not info["skip"]:
                try:
                    for key, n in attribute(conn, path, info["session"], signals, ingress, delivered, credits=credits).items():
                        stats["attribution"][key] = stats["attribution"].get(key, 0) + n
                except Exception as error:  # 归因失败不影响信号本身入库
                    stats["attribution_failed"] = stats.get("attribution_failed", 0) + 1
                    if log:
                        log(f"归因跳过 {Path(path).name}：{type(error).__name__}")
            conn.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (path, adapter, info["host"], st.st_size, st.st_mtime_ns, info["session_id"], info["turns"],
                          info["skip"], len(signals), _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                          EXTRACTOR_VERSION))
            conn.commit()
            stats["files_processed"] += 1
            stats["signals"] += len(signals)
            stats["by_host_files"][info["host"]] = stats["by_host_files"].get(info["host"], 0) + 1
    return stats


# ---------------------------------------------------------------- 查询与根因

def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["evidence"] = json.loads(d.get("evidence") or "{}")
    except ValueError:
        pass
    return d


def query(conn, *, check_id: str | None = None, session_id: str | None = None, since: str | None = None,
          until: str | None = None, types: list[str] | None = None, category: str | None = None,
          min_confidence: float | None = None, limit: int = 1000) -> list[dict]:
    where, args = [], []
    for column, value in (("check_id", check_id), ("session_id", session_id), ("category", category)):
        if value:
            where.append(f"{column}=?")
            args.append(value)
    if since:
        where.append("at>=?")
        args.append(since)
    if until:
        where.append("at<?")
        args.append(until)
    if types:
        where.append(f"type IN ({','.join('?' * len(types))})")
        args.extend(types)
    if min_confidence is not None:
        where.append("confidence>=?")
        args.append(min_confidence)
    sql = "SELECT * FROM signals" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY at, session_id, turn_index LIMIT ?"
    return [_row(r) for r in conn.execute(sql, [*args, limit])]


def summary(conn) -> dict:
    by_type = {r["type"]: r["n"] for r in conn.execute("SELECT type, COUNT(*) n FROM signals GROUP BY type ORDER BY n DESC")}
    by_host = {r["host"]: r["n"] for r in conn.execute("SELECT host, COUNT(*) n FROM signals GROUP BY host ORDER BY n DESC")}
    total = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
    bound = conn.execute("SELECT COUNT(*) FROM signals WHERE check_id IS NOT NULL").fetchone()[0]
    return {"total": total, "with_check_id": bound, "by_type": by_type, "by_host": by_host}


def set_root_cause(conn, signal_id: str, cause: str, *, note: str = "", by: str = "manual") -> bool:
    """写根因标签（kb_note 四分法）。自动判定见 attribute；这里是人工改判。"""
    if cause not in ROOT_CAUSES:
        raise ValueError(f"root_cause 只能是 {ROOT_CAUSES}")
    cur = conn.execute("UPDATE signals SET root_cause=?, root_cause_note=?, root_cause_by=?, root_cause_at=? WHERE id=?",
                       (cause, note[:500], by[:60], _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), signal_id))
    conn.commit()
    return cur.rowcount == 1
