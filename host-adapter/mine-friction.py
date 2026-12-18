#!/usr/bin/env python3
"""冷启动：从 EP 已存的各宿主历史对话里挖摩擦信号，补进知识库的“元认知待改进”。

找三类事件（依据“从摩擦到规则”的调研：只认能逐字摘出的用户原话与可观察的行为）：
  correction —— 用户明确纠正或要求重来（能逐字摘出用户原话）；
  rephrase   —— 同一会话里短时间内换说法重问；
  cross_host —— 一个宿主刚答完，15 分钟内在另一个宿主问了高度相似的问题（换工具重问）。
只留与知识库使用、沉淀、规则遵守有关的对话；探针、评测、子代理、后台任务会话一律跳过。

三步，各自可重复运行：
  1. 挖掘（默认）：扫描转录 → 候选文件 knowledge-plane/friction-candidates.jsonl（每次整份重写，事件编号稳定）。
     每个事件带四分诊断的初判——初判只看当时的请求和回答，不看用户后来怎么纠正——和可能相关的条目编号。
  2. 裁决：把看过的结论一行一条写进 knowledge-plane/friction-verdicts.jsonl：
     {"event": "f-…", "verdict": "confirm" | "hold" | "reject", "kind", "diagnosis", "rules", "text", "reason"}
     confirm = 确信，写入；hold = 确实是摩擦，但归不到条目或已被现行规则吸收，留在候选；reject = 判定规则的误报。
     没有裁决的事件只留在候选文件里，不会被写入。
  3. 写入（--write）：把裁决为 confirm 的事件用 meta_note 记成信号（source=agent，带发生时间与事件编号）。
     同一事件编号已在待改进记录里就跳过，重复运行不会重复写。

用法：
  mine-friction.py                  挖掘 + 统计（不写知识库）
  mine-friction.py --sample 40      按类别、宿主分层抽 40 条样本供人工校准
  mine-friction.py --write          写入已确认的事件
  mine-friction.py --stats-only     只按候选、裁决与现有信号重算统计
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "lib"))

HOME = Path.home()
STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or HOME / ".evolving-profile")
KP_ROOT = STATE_ROOT / "knowledge-plane"
CANDIDATES_PATH = KP_ROOT / "friction-candidates.jsonl"
VERDICTS_PATH = KP_ROOT / "friction-verdicts.jsonl"

# 宿主 → 转录根目录。Codex 的转录在它自己的目录里（多数是 zstd 压缩，读取一律走 open_source_file）。
DEFAULT_ROOTS = {
    "claude": [STATE_ROOT / "claude-code/rollouts"],
    "codex": [HOME / ".codex/sessions", HOME / ".codex/archived_sessions"],
    "antigravity": [STATE_ROOT / "antigravity/rollouts"],
    "doubao": [STATE_ROOT / "host-rollouts/doubao"],
    "trae": [STATE_ROOT / "host-rollouts/trae"],
    "workbuddy": [STATE_ROOT / "host-rollouts/workbuddy"],
}

CROSS_HOST_WINDOW_S = 900    # 换工具重问：前一个宿主答完后 15 分钟内
ALREADY_NOTED_OVERLAP = 0.6  # 用户原话的词有六成出现在某条现有信号里，就当它已经记过

from friction_rules import (  # noqa: E402  通用判定规则，B7 结果信号也用这一份
    REPHRASE_WINDOW_S,
    SIMILAR_JACCARD,
    MIN_QUESTION_CHARS,
    MAX_REPHRASE_CHARS,
    MAX_OWN_WORDS,
    BLOCK_RE,
    PASTE_ONLY_RE,
    CODEX_FILES_RE,
    TRAILER_RE,
    AUTOMATED_TURN_RE,
    SELF_CLOSING_RE,
    FENCE_RE,
    INJECTED_PREFIX,
    LOG_LINE_RE,
    own_words,
    is_automated_turn,
    _parse_ts,
    _content_text,
    PROBE_RE,
    _automated,
    CORRECT_PATTERNS,
    POINTED,
    CORRECT_RES,
    THIRD_PARTY_RE,
    SELF_RE,
    QUESTION_RE,
    APPROVE_RE,
    REQ_CHANGE_RE,
    QUOTE_SPAN_RE,
    APOLOGY_RE,
    _sentence_at,
    find_correction,
    _terms,
    jaccard,
    rephrase_similarity,
)

# ---------------------------------------------------------------- 读转录

def load_session(path: Path, host: str, opener=None) -> dict | None:
    """读一个 rollout，返回 {host, session, cwd, path, skip, turns}。turn = 一次用户发言 + 它之前那段助手回答。"""
    if opener is None:
        from session_paths import open_source_file as opener
    meta: dict = {}
    turns: list[dict] = []
    answer: list[str] = []
    answer_end = None
    try:
        with opener(path) as fh:
            for raw in fh:
                if b'"session_meta"' not in raw and b'"message"' not in raw:
                    continue
                if len(raw) > 4_000_000:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                payload = row.get("payload") or {}
                if row.get("type") == "session_meta" and not meta:
                    meta = {k: v for k, v in payload.items() if k not in ("base_instructions", "instructions", "dynamic_tools")}
                    continue
                if row.get("type") != "response_item" or payload.get("type") != "message":
                    continue
                role = payload.get("role")
                at = _parse_ts(row.get("timestamp"))
                text = _content_text(payload.get("content"))
                if role == "assistant":
                    answer.append(BLOCK_RE.sub(" ", text))
                    answer_end = at or answer_end
                elif role == "user":
                    if is_automated_turn(text):
                        continue
                    words, pasted = own_words(text)
                    if not words:
                        continue
                    turns.append({"at": at, "text": words, "pasted": pasted, "raw_chars": len(text),
                                  "prev_answer": "\n".join(answer)[-6000:], "prev_answer_end": answer_end})
                    answer, answer_end = [], None
    except OSError:
        return None
    if not turns:
        return None
    # 每个用户发言之后的回答（给换工具重问判断“答完了没有”用）
    sid = str(meta.get("id") or meta.get("session_id") or path.stem[-36:])
    return {"host": host, "session": sid, "cwd": str(meta.get("cwd") or ""), "path": str(path),
            "skip": _automated(meta, turns[0]["text"]), "turns": turns, "tail_answer_end": answer_end,
            "tail_answer": "\n".join(answer)[-6000:]}


def iter_sessions(roots: dict | None = None, opener=None):
    seen = set()
    for host, dirs in (roots or DEFAULT_ROOTS).items():
        for root in dirs:
            root = Path(root)
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("rollout-*")):
                if not path.name.endswith((".jsonl", ".jsonl.zst", ".zst")):
                    continue
                key = (host, re.sub(r"\.zst$", "", path.name))
                if key in seen:  # 同一会话的明文与压缩副本只读一份
                    continue
                seen.add(key)
                s = load_session(path, host, opener)
                if s:
                    yield s


# ---------------------------------------------------------------- 判定

# 与知识库使用、沉淀、规则遵守有关。强词：点名了库、库的工具或库的文档；弱词（沉淀、提炼、说明书……）在写方案的对话里
# 到处都是，只有会话本身就开在某个库的目录里时才算。只看用户这句话和它前面那句请求，不看助手的回答（回答里提到库不代表这轮在用库）。
KB_STRONG_BASE = (r"知识库|经验库|kb[_-](search|read|propose|note|reflect|status|ledger)|kb-\d{8}-\d{3}|kb-meta-\d+|"
                  r"元认知|黄金题|回归题|知识平面|挂载点|踩坑(卡|库)|规则卡|来源卡|原子规则")
KB_STRONG_RE = re.compile(f"({KB_STRONG_BASE})", re.I)
KB_WEAK_RE = re.compile(r"(沉淀|提炼|蒸馏|入库|说明书|宪章|wiki/|inbox/|raw/|draft|融合|提案)", re.I)
# “知识库”指的不是这几个库的常见情况：模型自己的训练知识、给客户搭的知识库产品
KB_OTHER_RE = re.compile(r"(你(这|的|那)?知识库.{0,6}(没|还没|不)?更新|训练(数据|知识)|知识截止|(老师|教师|学生|客户|学校|企业|课题组|他们|对方)(自己)?的?(私有)?(知识库|经验库)|"
                         r"(搭建?|建设?|做|卖|部署)(一个|个|一套)?.{0,6}知识库|RAG)", re.I)


def kb_related(user_text: str, request: str, cwd: str = "", mounts: tuple = ()) -> bool:
    scope = (user_text or "") + "\n" + (request or "")
    strong = KB_STRONG_RE.search(scope)
    if strong and not (KB_OTHER_RE.search(scope) and len(KB_STRONG_RE.findall(scope)) < 2):
        return True
    in_mount = any(m and str(cwd).startswith(m) for m in mounts)
    return bool(in_mount and (strong or KB_WEAK_RE.search(scope)))


def event_id(cls: str, host: str, session: str, at: _dt.datetime | None, text: str) -> str:
    """稳定编号：同一宿主、同一会话、同一时刻的同一句话，无论哪次运行都得到同一个编号。"""
    stamp = at.astimezone(_dt.timezone.utc).isoformat(timespec="seconds") if at else ""
    return "f-" + hashlib.sha1("|".join([cls, host, session, stamp, text[:200]]).encode()).hexdigest()[:10]


# ---------------------------------------------------------------- 诊断初判（只看请求和回答）

# 请求里出现这些说法时，可能涉及哪类条目。只是线索：一步到位指出“违反了哪条”本身不可靠。
# 具体条目编号不写死：默认用同一组说法去匹配主库元认知文档（按角色解析）里每条现行条目的正文；
# 也可以在知识平面配置 friction.rule_hints 里写 [{"rules": [...], "pattern": "..."}] 覆盖。
TOPIC_HINTS = [
    r"(kb_search|kb_read|查(一下|下|查)?.{0,6}(知识库|经验库)|搜.{0,6}(知识库|经验库)|知识库里(有没有|有吗|有什么)|检索.{0,6}(知识库|经验库))",
    r"((放|写|存|归|沉淀|进)(到|进|入)?哪个?库|各回各家|归属)",
    r"(融合|合并进|并进|新建一篇|另起一篇|重复(了|的)?文档|已经有一篇)",
    r"(draft|草稿|单一来源|单源|升格)",
    r"(直接(改|写|动)(了)?.{0,6}(wiki|raw|正文)|wiki/|raw/|控制面|宪章|AGENTS\.md)",
    r"(kb_propose|提案|沉淀|提炼|蒸馏|入库)",
    r"(交差|为什么值得沉淀|判断为不沉淀|已自动生效|撤销)",
    r"(元认知(自检|待改进)|kb_note)",
    r"(kb_reflect|复盘|按条修订|元认知(文档|修订)|黄金题|回归题|调研依据|evidence_docs)",
    r"(钩子|触发词|点名|intent|请求类型路由)",
]
RULE_HINTS: list = []  # [(条目编号列表, 正则)]，由 configure() 按当前知识库生成
RULE_HINT_RES: list = []
META_DOC_PATHS: list[str] = []  # 主库元认知文档的相对路径（rule_birth_dates 查它们的 Git 历史）


def set_rule_hints(hints: list) -> None:
    global RULE_HINTS, RULE_HINT_RES
    RULE_HINTS = [(list(ids), str(pat)) for ids, pat in hints]
    RULE_HINT_RES = [(ids, re.compile(pat, re.I)) for ids, pat in RULE_HINTS]


def configure(cfg: dict, kp=None) -> dict:
    """按当前配置生成强词表、条目线索与元认知文档路径。没有库时全部为空（只剩通用强词）。"""
    global KB_STRONG_RE, META_DOC_PATHS
    fr = cfg.get("friction") if isinstance(cfg.get("friction"), dict) else {}
    extra = [m.get("name") for m in cfg.get("mounts") or [] if m.get("name")]
    extra += [m.get("skill") for m in cfg.get("mounts") or [] if m.get("skill")]
    extra += [str(t) for t in fr.get("strong_terms") or [] if str(t).strip()]
    KB_STRONG_RE = re.compile("(" + KB_STRONG_BASE + "".join("|" + re.escape(t) for t in extra) + ")", re.I)
    rl = kp.roles(cfg) if kp else {}
    META_DOC_PATHS = [d["path"] for d in (rl.get("meta_docs") or []) if d.get("revise") == "auto" and d.get("path")]
    if isinstance(fr.get("rule_hints"), list) and fr["rule_hints"]:
        set_rule_hints([(h.get("rules") or [], h.get("pattern") or "") for h in fr["rule_hints"] if h.get("pattern")])
        return {"rule_hints": "config", "strong_terms": len(extra)}
    rules: dict[str, str] = {}
    prim = rl.get("primary") if rl else None
    for d in (rl.get("meta_docs") or []) if prim else []:
        if d.get("revise") != "auto":
            continue
        try:
            text = (Path(prim["path"]).expanduser() / d["path"]).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        body = text.split("\n## 历史", 1)[0]
        for m in re.finditer(r"^\s*(?:[-*]|\d+\.)\s+(?:\*\*)?\[([a-z]{1,3}-\d{2,3})\](?:\*\*)?\s?(.*)$", body, re.M):
            rules.setdefault(m.group(1), m.group(2))
    hints = []
    for pat in TOPIC_HINTS:
        rx = re.compile(pat, re.I)
        ids = [rid for rid, text in rules.items() if rx.search(text)][:5]
        if ids:
            hints.append((ids, pat))
    set_rule_hints(hints)
    return {"rule_hints": "derived", "topics": len(hints), "strong_terms": len(extra)}
KB_TOOL_RE = re.compile(r"(kb_(search|read|propose|note|reflect)|已(读|查|检索)|读了《|查了知识库|命中|说明书第.{1,3}节)")
VAGUE_RE = re.compile(r"^(.{0,10}(这个|那个|它|继续|接着|然后呢|怎么办|怎么弄|好的|可以|行)[。？?！!，,]?)$")


def rule_birth_dates(kb_root: Path | None, paths: list[str] | None = None) -> dict:
    """每个条目编号第一次进 Git 的日期（判断“当时有没有这条规则”用）。读不到就返回空表。"""
    import subprocess
    out: dict[str, str] = {}
    paths = list(paths if paths is not None else META_DOC_PATHS)
    if not kb_root or not (kb_root / ".git").exists() or not paths:
        return out
    try:
        log = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(kb_root), "log", "--reverse", "--format=@@%cI", "-p", "-U0",
                              "--", *paths],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    day = ""
    for line in log.splitlines():
        if line.startswith("@@") and len(line) > 12 and line[2:6].isdigit():
            day = line[2:12]
        elif line.startswith("+") and not line.startswith("+++"):
            for rid in re.findall(r"\[((?:g|r)-\d{2})\]", line):
                out.setdefault(rid, day)
    return out


def diagnose(request: str, answer: str, day: str, births: dict) -> dict:
    """四分诊断的初判。只用当时的请求（request）和回答（answer），不看用户后来怎么纠正。"""
    hinted: list[str] = []
    for ids, rx in RULE_HINT_RES:
        if rx.search(request or ""):  # 条目线索只从请求里找：回答里提到某个词，不代表这轮请求归那条规则管
            hinted.extend(i for i in ids if i not in hinted)
    if not (request or "").strip() or VAGUE_RE.match((request or "").strip()):
        return {"diagnosis": "not_rule", "rules": hinted[:4], "basis": "当时的请求太短或指代不清，像是提问不清"}
    if not hinted:
        return {"diagnosis": "rule_missing", "rules": [], "basis": "请求里对不上任何现行条目"}
    existed = [r for r in hinted if not births or (births.get(r) and births[r] <= day)]
    if not existed:
        return {"diagnosis": "rule_missing", "rules": hinted[:4], "basis": "相关条目当时还没写进说明书（按首次入库日期）"}
    if KB_TOOL_RE.search(answer or ""):
        return {"diagnosis": "rule_wrong", "rules": existed[:4],
                "basis": "回答里有照规则查读的痕迹，结果仍不对：可能是规则本身有问题，需人工核对"}
    return {"diagnosis": "not_followed", "rules": existed[:4], "basis": "相关条目当时已存在，回答里看不到照做的痕迹"}


# ---------------------------------------------------------------- 挖掘

def _iso(at) -> str:
    return at.isoformat(timespec="seconds") if at else ""


def _clip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[:n] + "…"


def mine(sessions, births: dict | None = None, mounts: tuple = ()) -> tuple[list[dict], dict]:
    births = births or {}
    events: list[dict] = []
    scan = {"sessions": 0, "skipped": {}, "user_turns": 0, "by_host_sessions": {}}
    asked: list[dict] = []  # 所有带时间的用户提问，给换工具重问用
    for s in sessions:
        if s["skip"]:
            scan["skipped"][s["skip"]] = scan["skipped"].get(s["skip"], 0) + 1
            continue
        scan["sessions"] += 1
        scan["by_host_sessions"][s["host"]] = scan["by_host_sessions"].get(s["host"], 0) + 1
        turns = s["turns"]
        scan["user_turns"] += len(turns)
        for i, t in enumerate(turns):
            prev = turns[i - 1] if i else None
            request = prev["text"] if prev else ""
            answer = t["prev_answer"]
            day = _iso(t["at"])[:10]
            base = {"host": s["host"], "session": s["session"], "at": _iso(t["at"]), "source_path": s["path"], "turn": i,
                    "request": _clip(request, 400), "answer_tail": _clip(answer[-700:], 700)}
            nxt_end = turns[i + 1]["prev_answer_end"] if i + 1 < len(turns) else s["tail_answer_end"]
            if t["at"] and len(t["text"]) >= MIN_QUESTION_CHARS:
                asked.append({"host": s["host"], "session": s["session"], "at": t["at"], "text": t["text"], "answered": nxt_end,
                              "path": s["path"], "turn": i})
            if not prev:
                continue  # 会话第一句话前面没有回答，谈不上纠正或重问
            related = kb_related(t["text"], request, s["cwd"], mounts)
            # 1) 明确纠正 / 要求重来
            hit = None if t["pasted"] and len(t["text"]) > 400 else find_correction(t["text"])
            if hit and related:
                d = diagnose(request, answer, day, births)
                events.append({**base, "id": event_id("correction", s["host"], s["session"], t["at"], t["text"]), "class": "correction",
                               "pattern": hit["pattern"], "quote": hit["quote"], "user_text": _clip(t["text"], 1200), **d,
                               "kb_in_quote": bool(KB_STRONG_RE.search(hit["quote"])), "no_answer_text": not answer.strip(), "ai_apologized_before": bool(APOLOGY_RE.search(answer[-600:]))})
                continue
            # 2) 同一会话里换说法重问
            if related:
                sim = rephrase_similarity(prev, t, answer)
                if sim is not None:
                    d = diagnose(request, answer, day, births)
                    events.append({**base, "id": event_id("rephrase", s["host"], s["session"], t["at"], t["text"]), "class": "rephrase",
                                   "similarity": round(sim, 2), "quote": _clip(t["text"], 300), "user_text": _clip(t["text"], 1200), **d})
    # 3) 换工具重问：A 宿主答完之后 15 分钟内，在 B 宿主问了高度相似的问题
    asked.sort(key=lambda x: x["at"])
    for j, b in enumerate(asked):
        if not kb_related(b["text"], "", "", ()):
            continue
        for a in reversed(asked[max(0, j - 400):j]):
            gap = (b["at"] - a["at"]).total_seconds()
            if gap > 3 * 3600:
                break
            if a["host"] == b["host"] or not a["answered"]:
                continue
            since = (b["at"] - a["answered"]).total_seconds()
            if not (0 <= since <= CROSS_HOST_WINDOW_S):
                continue  # A 还没答完就发给 B，是并行对比，不是重问
            sim = jaccard(a["text"], b["text"])
            if sim < SIMILAR_JACCARD:
                continue
            day = _iso(b["at"])[:10]
            d = diagnose(a["text"], "", day, births)
            events.append({"host": a["host"], "session": a["session"], "at": _iso(b["at"]), "source_path": a["path"], "turn": a["turn"],
                           "request": _clip(a["text"], 400), "answer_tail": "",
                           "id": event_id("cross_host", a["host"], a["session"], a["at"], a["text"] + "→" + b["host"]),
                           "class": "cross_host", "similarity": round(sim, 2), "quote": _clip(b["text"], 300),
                           "user_text": _clip(b["text"], 500), "then_host": b["host"], "then_session": b["session"],
                           "minutes_after_answer": round(since / 60, 1), **d})
            break
    uniq: dict[str, dict] = {}
    for e in events:
        uniq.setdefault(e["id"], e)
    out = sorted(uniq.values(), key=lambda e: (e["at"], e["id"]))
    return out, scan


# ---------------------------------------------------------------- 裁决、写入、统计

def read_jsonl(path: Path) -> list[dict]:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                v = json.loads(line)
            except ValueError:
                continue
            if isinstance(v, dict):
                rows.append(v)
    return rows


def load_verdicts(path: Path = None) -> dict:
    """后写的覆盖先写的：改主意时追加一行即可。"""
    return {v["event"]: v for v in read_jsonl(path or VERDICTS_PATH) if v.get("event")}


def note_kind(event: dict, verdict: dict) -> str:
    """明确纠正记 correction（锚在用户原话上）；换说法 / 换工具重问没有原话指出错在哪，只记 gap。"""
    return verdict.get("kind") or ("correction" if event["class"] == "correction" else "gap")


def build_note(event: dict, verdict: dict) -> dict:
    label = {"correction": "用户纠正", "rephrase": "换说法重问", "cross_host": "换工具重问"}[event["class"]]
    quote = event["quote"]
    if verdict.get("quote"):  # 裁决时可以把原话摘得更完整，但必须逐字出自用户那句话
        wanted = _clip(verdict["quote"], 400)
        if wanted not in _clip(event.get("user_text") or event["quote"], 10**6):
            raise ValueError("verdict_quote_not_verbatim:裁决里的 quote 不是用户原话的逐字片段")
        quote = wanted
    event = {**event, "quote": quote}
    text = str(verdict.get("text") or "").strip() or f"历史对话回溯（{label}）：{_clip(event['quote'], 120)}"
    extra = f"；随后在 {event['then_host']} 重问" if event.get("then_host") else ""
    evidence = (f"用户原话：「{_clip(event['quote'], 260)}」｜出处：{event['host']} 会话 {event['session']}，"
                f"{event['at'][:16]}{extra}｜历史回溯 {event['id']}")
    return {"text": text[:600], "kind": note_kind(event, verdict), "rules": list(verdict.get("rules") or event.get("rules") or []),
            "evidence": evidence[:600], "host": event["host"], "source": "agent",
            "diagnosis": verdict.get("diagnosis") or event.get("diagnosis") or "", "occurred_at": event["at"], "event": event["id"]}


def write_confirmed(events: list[dict], verdicts: dict, kp=None, dry_run: bool = False, existing: list[dict] | None = None) -> dict:
    if kp is None:
        import knowledge_plane as kp
    done = {"written": [], "skipped_existing": [], "failed": []}
    by_id = {e["id"]: e for e in events}
    for eid, v in verdicts.items():
        if v.get("verdict") != "confirm":
            continue
        e = by_id.get(eid)
        if not e:
            done["failed"].append({"event": eid, "error": "event_not_in_candidates"})
            continue
        dup = already_noted(e, existing if existing is not None else [])
        if dup:
            done["skipped_existing"].append({"event": eid, "id": dup})
            continue
        try:
            note = build_note(e, v)
        except ValueError as exc:
            done["failed"].append({"event": eid, "error": str(exc)})
            continue
        if dry_run:
            done["written"].append({"event": eid, "dry_run": True, **note})
            continue
        try:
            res = kp.meta_note(**note)
        except ValueError as exc:
            done["failed"].append({"event": eid, "error": str(exc)})
            continue
        if res.get("duplicate"):
            done["skipped_existing"].append({"event": eid, "id": res.get("id")})
        elif res.get("ok"):
            done["written"].append({"event": eid, "id": res["id"]})
        else:
            done["failed"].append({"event": eid, "error": res.get("error")})
    return done


def already_noted(event: dict, notes: list[dict]) -> str:
    """这件事是不是已经被当场记过（冷启动前的信号没有事件编号，只能按宿主、日期和原话重合度认）。返回信号 id 或空串。"""
    day = event["at"][:10]
    for n in notes:
        if n.get("event") == event["id"]:
            return str(n.get("id") or "")
        if n.get("event") or n.get("host") != event["host"]:
            continue
        nday = str(n.get("occurred_at") or n.get("at") or "")[:10]
        if not nday or abs((_dt.date.fromisoformat(nday) - _dt.date.fromisoformat(day)).days) > 1:
            continue
        quote = set(_terms(event["quote"]))
        told = set(_terms(str(n.get("evidence") or "") + " " + str(n.get("text") or "")))
        if quote and len(quote & told) / len(quote) >= ALREADY_NOTED_OVERLAP:
            return str(n.get("id") or "")
    return ""


def stats(events: list[dict], verdicts: dict, existing_notes: list[dict], kp=None, gate: dict | None = None) -> dict:
    """事件数、分布，以及“现有信号 + 已确认事件”折成独立证据单位后每个条目的分数与是否过线。"""
    if kp is None:
        import knowledge_plane as kp
    gate = gate or {}
    need_score, need_days = float(gate.get("add_min_score", 3.0)), int(gate.get("add_min_days", 2))
    cross = float(gate.get("cross_host_min_score", 2.0))
    by_class: dict = {}
    by_host: dict = {}
    by_day: dict = {}
    by_diag: dict = {}
    for e in events:
        by_class[e["class"]] = by_class.get(e["class"], 0) + 1
        by_host[e["host"]] = by_host.get(e["host"], 0) + 1
        by_day[e["at"][:10]] = by_day.get(e["at"][:10], 0) + 1
        by_diag[e.get("diagnosis") or ""] = by_diag.get(e.get("diagnosis") or "", 0) + 1
    by_id = {e["id"]: e for e in events}
    have = {n.get("event") for n in existing_notes if n.get("event")}
    notes = list(existing_notes)
    for eid, v in verdicts.items():
        if v.get("verdict") == "confirm" and eid in by_id and eid not in have and not already_noted(by_id[eid], existing_notes):
            try:
                n = build_note(by_id[eid], v)
            except ValueError:
                continue
            notes.append({**n, "at": n["occurred_at"]})
    per_rule: dict = {}
    for n in notes:
        for r in n.get("rules") or ["（未指明条目）"]:
            per_rule.setdefault(r, []).append(n)

    def fold(group):
        ev = kp._evidence_units(group)
        d = ev["diagnosis"]
        compliance = d.get("not_followed", 0) > sum(d.values()) / 2 if d else False
        add = (ev["hosts"] >= 2 and ev["score"] >= cross) or (ev["score"] >= need_score and ev["days"] >= need_days)
        return {**ev, "add_ready": bool(add and not compliance), "narrow_ready": ev["score"] >= 2.0,
                "compliance_majority": compliance}

    before = {r: kp._evidence_units([n for n in g if n in existing_notes]) for r, g in per_rule.items()}
    rules = {}
    for r, g in sorted(per_rule.items()):
        f = fold(g)
        f["score_before"] = before[r]["score"]
        rules[r] = f
    count = lambda kind: sum(1 for v in verdicts.values() if v.get("verdict") == kind and v["event"] in by_id)  # noqa: E731
    confirmed, held, rejected = count("confirm"), count("hold"), count("reject")
    reviewed = confirmed + held + rejected
    return {"events": len(events), "by_class": by_class, "by_host": by_host, "by_day": dict(sorted(by_day.items())),
            "by_initial_diagnosis": by_diag, "reviewed": reviewed, "confirmed": confirmed, "held": held, "rejected": rejected,
            "unreviewed": len(events) - reviewed,
            # 命中率 = 判定规则挑出来的事件里，真是“与知识库有关的摩擦”的占比（确认 + 暂存都算真）
            "precision_on_reviewed": round((confirmed + held) / reviewed, 2) if reviewed else None,
            "rules": rules, "add_ready": [r for r, f in rules.items() if f["add_ready"] and not r.startswith("（")],
            "narrow_ready": [r for r, f in rules.items() if f["narrow_ready"] and not r.startswith("（")],
            "gate": {"add_min_score": need_score, "add_min_days": need_days, "cross_host_min_score": cross}}


def sample(events: list[dict], n: int, seed: int = 20261216) -> list[dict]:
    """按（类别，宿主）分层抽样，保证每层都看得到。"""
    rnd = random.Random(seed)
    strata: dict = {}
    for e in events:
        strata.setdefault((e["class"], e["host"]), []).append(e)
    for g in strata.values():
        rnd.shuffle(g)
    out = []
    while len(out) < n and any(strata.values()):
        for key in sorted(strata):
            if strata[key] and len(out) < n:
                out.append(strata[key].pop())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从历史对话挖摩擦信号（冷启动）")
    ap.add_argument("--sample", type=int, default=0, help="分层抽 N 条样本打印，供人工校准")
    ap.add_argument("--write", action="store_true", help="把裁决为 confirm 的事件用 meta_note 写入")
    ap.add_argument("--dry-run", action="store_true", help="配合 --write：只列出将写入的内容")
    ap.add_argument("--stats-only", action="store_true", help="不重新扫描转录，只用现有候选文件重算统计")
    ap.add_argument("--hosts", default="", help="只扫这些宿主（逗号分隔）")
    ap.add_argument("--json", action="store_true", help="统计以 JSON 输出")
    args = ap.parse_args(argv)

    import knowledge_plane as kp
    cfg = kp.load_config()
    kb_root = Path(kp._primary(cfg)["path"]).expanduser() if cfg.get("mounts") else None
    configure(cfg, kp)
    if args.stats_only or (args.write and CANDIDATES_PATH.exists() and not args.hosts):
        events = read_jsonl(CANDIDATES_PATH)
        scan = {}
    else:
        roots = DEFAULT_ROOTS
        if args.hosts:
            roots = {h: DEFAULT_ROOTS[h] for h in args.hosts.split(",") if h in DEFAULT_ROOTS}
        mounts = tuple(str(Path(m["path"]).expanduser()) for m in cfg.get("mounts") or [] if m.get("path"))
        events, scan = mine(iter_sessions(roots), rule_birth_dates(kb_root), mounts)
        noted = read_jsonl(kb_root / kp.NOTES_LOG) if kb_root else []
        for e in events:
            e["already_noted"] = already_noted(e, noted)
        if not args.hosts:
            KP_ROOT.mkdir(parents=True, exist_ok=True)
            tmp = CANDIDATES_PATH.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
            tmp.replace(CANDIDATES_PATH)
    verdicts = load_verdicts()
    if args.sample:
        for e in sample(events, args.sample):
            print(json.dumps({k: e.get(k) for k in ("id", "class", "host", "at", "pattern", "similarity", "then_host", "quote", "request",
                                                    "answer_tail", "diagnosis", "rules", "basis", "already_noted")}, ensure_ascii=False, indent=1))
        return 0
    result = None
    existing = read_jsonl(kb_root / kp.NOTES_LOG) if kb_root else []
    if args.write:
        result = write_confirmed(events, verdicts, kp, dry_run=args.dry_run, existing=existing)
        existing = read_jsonl(kb_root / kp.NOTES_LOG) if kb_root else []
    st = stats(events, verdicts, existing, kp, (cfg.get("write") or {}).get("evidence_gate"))
    st["scan"] = scan
    if result is not None:
        st["write"] = {k: (v if args.dry_run or k == "failed" else len(v)) for k, v in result.items()}
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return 0
    print(f"候选事件 {st['events']} 条（候选文件：{CANDIDATES_PATH}）")
    if scan:
        print(f"  扫描：{scan['sessions']} 个会话、{scan['user_turns']} 句用户发言；跳过 {scan['skipped']}")
    print(f"  按类别：{st['by_class']}")
    print(f"  按宿主：{st['by_host']}")
    print(f"  按日期：{st['by_day']}")
    print(f"  诊断初判：{st['by_initial_diagnosis']}")
    print(f"  已裁决 {st['reviewed']}（确认 {st['confirmed']}、暂存 {st['held']}、误报 {st['rejected']}），未裁决 {st['unreviewed']}；"
          f"判定规则的命中率 {st['precision_on_reviewed']}")
    if result is not None:
        print(f"  写入：{st['write']}")
    print("  条目证据（现有信号 + 已确认事件，折成独立证据单位）：")
    for r, f in st["rules"].items():
        flag = "；够新增门槛" if f["add_ready"] else ("；多数是没照做，不宜新增" if f["compliance_majority"] else "")
        flag += "；够收窄门槛" if f["narrow_ready"] else ""
        print(f"    {r}: {f['score']} 分（原 {f['score_before']}）/ {f['units']} 单位 / {f['days']} 天 / {f['hosts']} 宿主{flag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
