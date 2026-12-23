"""G6：从六栏纪要确定性生成结构化交接卡（不调模型），供 C5 在上下文压缩后重新注入。

接口：
  build_card(doc, max_chars=None) -> dict      纯函数
  render_card(card) -> str                      注入用的短文本
  handoff_card(session_id, ...) -> dict         按会话 id 找纪要并生成；找不到返回 found=False
命令行：python handoff.py --session <host:id | id 前缀> [--format json|text] [--max-chars N]

卡片字段（约定，读路径按这些键取）：
  found, session_key, source("episode_v1"|"legacy"), degraded(bool, 旧格式降级)
  goal            [str]  当前目标（意图不变量里 kind=goal 且 active）
  prohibitions    [str]  不许做的事（kind=prohibition 且 active；永远优先保留，不被长度上限截掉）
  decisions       [str]  已做决定（含理由，最近回合优先）
  recent          [str]  纪要写成之后的新回合（直接取自工作账本，新的在前）；recent_note 说明纪要落后多少。
                         纪要已跟上时只给最后一轮，recent_note 为空
  progress        [str]  进行到哪（timeline 按回合从新到旧；之后已有别的事项落定的"进行中"注明记于第几轮）
  next_steps      [str]  下一步（blockers_next.kind=next 且 active）与阻塞
  rejected        [str]  已否决的路（短）
  constraints     [str]  上限/约束（纪要里 kind=constraint；raw_events 回退时为"别超过 6 个""最多 3 次"一类用户原话）
  source_ids      [str]  卡上所列条目的来源 id（去重）
  chars, truncated
长度上限：参数 max_chars，缺省取环境变量 EP_HANDOFF_MAX_CHARS，再缺省 1200。禁令不截断。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import episode_schema as es  # noqa: E402

def _note_quiet(where, exc):
    """Recorded only inside a host hook, which has loaded the recorder already. Importing ``lib`` from here would
    claim that name for whatever directory happens to be on the path."""
    recorder = sys.modules.get("lib.quiet_failures")
    if recorder is not None:
        recorder.note(where, exc)


try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

DEFAULT_MAX_CHARS = 1200
SUMMARY_ROOT = os.path.expanduser(os.environ.get("EP_SUMMARY_ROOT") or "~/.evolving-profile/summaries")


def max_chars_default() -> int:
    try:
        return max(200, int(os.environ.get("EP_HANDOFF_MAX_CHARS", DEFAULT_MAX_CHARS)))
    except ValueError:
        return DEFAULT_MAX_CHARS


def _active(items):
    return [it for it in items if it.get("status", "active") == "active"]


def _line(it: dict, with_reason=False) -> str:
    t = (it.get("text") or "").strip()
    if with_reason and it.get("reason"):
        t += "（%s）" % it["reason"]
    if it.get("when_abs"):
        t += "（%s）" % it["when_abs"][:16].replace("T", " ")
    return t


def _turn_no(it: dict) -> int:
    """条目最后一次有证据的回合号（取锚点里最大的）；没有回合锚点时为 0。"""
    nums = [int(m.group(1)) for m in (re.search(r"/(\d+)$", a) for a in es.item_anchors(it)) if m]
    return max(nums, default=0)


def _by_recent(items):
    """按所属回合从新到旧。不能只看 updated_at：整篇生成时所有条目盖同一个时间戳，排序会退回模型的书写顺序（最旧在前）。"""
    return sorted(items, key=lambda x: (_turn_no(x), x.get("updated_at") or ""), reverse=True)


STALE_TURNS = 20  # 比纪要覆盖到的最后一轮早这么多，就提示可能已经过时


def _aged(item: dict, last_turn: int) -> str:
    """目标与下一步常常做完了也没人说"完成"，模型不敢关；不替它下结论，只标明是第几轮的旧条目。"""
    turn = _turn_no(item)
    return "（第%d轮提出，之后未更新，可能已完成）" % turn if turn and last_turn - turn > STALE_TURNS else ""


_STATE_NAMES = {"in_progress": "进行中", "done": "已完成", "paused": "暂停", "abandoned": "放弃"}
MAX_LINE_CHARS = 160


def _progress_items(timeline, limit=4):
    """时间线从新到旧。未关闭的"进行中"若之后又有别的事项落定，多半已过时：照给，但注明记于第几轮。"""
    live = [i for i in timeline if i.get("status", "active") != "superseded"]
    settled = max((_turn_no(i) for i in live if i.get("state") != "in_progress"), default=0)
    out = []
    for it in _by_recent(live)[:limit]:
        label = _STATE_NAMES.get(it.get("state"), "已记")
        if it.get("state") == "in_progress":
            if it.get("status", "active") != "active":
                label = "已关闭"
            elif _turn_no(it) < settled:
                label = "第%d轮时进行中，之后未见更新" % _turn_no(it)
        out.append((label + "：" + _line(it), it))
    return out


def build_card(doc: dict, max_chars: int | None = None, tail: dict | None = None) -> dict:
    """tail（见 fetch_tail）：纪要写成之后的新回合，直接取自工作账本；没有时卡片只反映纪要。"""
    cap = max_chars or max_chars_default()
    legacy = bool(doc.get("legacy"))
    inv = _by_recent(_active(doc.get("intent_invariants", [])))
    tl = doc.get("timeline", [])
    if legacy:
        progress = [("%s：%s" % (_STATE_NAMES.get(i.get("state"), "已记"), _line(i)), i) for i in tl[-3:]]
        # 旧格式没有分栏：不猜哪条是决定，只给最后几条要点当"进行到哪"的线索，并明说降级
        progress += [("（旧格式纪要，未分栏）" + p["text"], p) for p in (doc.get("legacy_points") or [])[-3:]]
    else:
        progress = _progress_items(tl)
    last = covered_to(doc)
    rows = {
        "goal": [(_aged(i, last) + _line(i), i) for i in inv if i.get("kind", "goal") == "goal"],
        "prohibitions": [(_line(i), i) for i in inv if i.get("kind") == "prohibition"],
        "constraints": [(_line(i), i) for i in inv if i.get("kind") == "constraint"],
        "decisions": [(_line(i, True), i) for i in _by_recent(_active(doc.get("decisions", [])))],
        "progress": progress,
        "next_steps": [(_aged(i, last) + ("阻塞：" if i.get("kind") == "blocker" else "") + _line(i), i)
                       for i in _by_recent(_active(doc.get("blockers_next", [])))],
        "rejected": [(_line(i), i) for i in _by_recent(_active(doc.get("rejected_paths", [])))],
    }
    card = {"found": True, "source": "legacy" if legacy else "episode_v1", "degraded": legacy, "recent": [], "recent_note": ""}
    if tail and tail.get("turns"):
        card["recent"] = [_tail_line(t, n) for n, t in enumerate(tail["turns"])]
    if tail and tail.get("turns") and not tail.get("in_summary"):
        card["recent_note"] = "纪要只写到第 %s 轮，其后又有 %d 轮；下面各栏的旧条目可能已完成或改变，以“最近回合”为准" % (
            tail.get("covered_to") or "?", tail.get("total") or len(tail["turns"]))
    return _fit(card, cap, rows)


def _tail_line(turn: dict, index: int) -> str:
    """最新一轮多给些结果正文，其余只给一句。"""
    text = "第%s轮 用户：%s" % (turn.get("turn_seq"), _clip(turn.get("request"), 100 if index == 0 else 60))
    if turn.get("answer"):
        text += " ｜答复：" + _clip(turn["answer"], 220 if index == 0 else 60)
    elif turn.get("status") in ("open", "no_answer", "aborted"):
        text += " ｜（还没有答复）"
    return text


# 各栏至少保留几条；禁令不在此列，永不截掉。超长时每次从剩余条数最多的一栏去掉最旧的一条，不让任何一栏先被清空。
_KEEP = {"rejected": 0, "decisions": 1, "constraints": 1, "progress": 1, "next_steps": 1, "goal": 1, "recent": 2}


def _size(card):
    return len(render_card(card))


def _fit(card, cap, rows=None):
    rows = rows or {}
    pairs = {k: [(t if k == "prohibitions" else _clip(t, MAX_LINE_CHARS), it) for t, it in v] for k, v in rows.items()}

    def fill():
        for key, values in pairs.items():
            card[key] = [t for t, _ in values]
        if pairs:  # 来源只列卡上还在的条目，不为被截掉的条目占字数
            shown = [a for v in pairs.values() for _, it in v for a in es.item_anchors(it)]
            card["source_ids"] = list(dict.fromkeys(shown))

    card["truncated"] = False
    fill()
    while _size(card) > cap:
        spare = {k: len(card.get(k) or []) - keep for k, keep in _KEEP.items()}
        key = "rejected" if spare["rejected"] > 0 else max(spare, key=spare.get)
        if spare[key] > 0:
            (pairs[key] if key in pairs else card[key]).pop()
        elif card.get("source_ids") and not card.get("sources_hidden"):
            card["sources_hidden"] = True   # 各栏都到底了才不显示来源；source_ids 字段仍在
        else:
            break  # 只剩禁令与各栏最少条数：不再砍，宁可略超
        card["truncated"] = True
        fill()
    card["chars"] = _size(card)
    _fire("handoff_card_cap", card["truncated"])
    return card


def _render_sources(ids) -> str:
    """同一会话的来源合写一次前缀：[T:宿主/会话/3] [T:宿主/会话/14] -> T:宿主/会话/{3,14}。"""
    groups: dict[str, list[str]] = {}
    for a in ids:
        head, sep, turn = str(a).rpartition("/")
        groups.setdefault(head if sep and turn.isdigit() else str(a), []).append(turn if sep and turn.isdigit() else "")
    parts = []
    for head, turns in groups.items():
        nums = sorted({int(t) for t in turns if t})
        parts.append("[%s]" % head if not nums else "[%s/%d]" % (head, nums[0]) if len(nums) == 1
                     else "[%s/{%s}]" % (head, ",".join(map(str, nums))))
    return " ".join(parts)


def render_card(card: dict) -> str:
    if not card.get("found"):
        return ""
    note = "（无纪要，由原始事件确定性拼出，信息有限；禁令与约束只是从用户原话里规则匹配出的，请以用户原话为准）" if card.get("source") == "raw_events" else "（旧格式，信息有限）" if card.get("degraded") else ""
    lines = ["【交接卡】" + note]
    if card.get("recent_note"):
        lines.append("注意：" + card["recent_note"])
    sect = (("最近回合", "recent"), ("当前目标", "goal"), ("不许做", "prohibitions"), ("约束", "constraints"), ("已做决定", "decisions"),
            ("进行到哪", "progress"), ("下一步", "next_steps"), ("已否决", "rejected"))
    for title, key in sect:
        for v in card.get(key) or []:
            lines.append("%s：%s" % (title, v))
    if card.get("source_ids") and not card.get("sources_hidden"):
        lines.append("来源：" + _render_sources(card["source_ids"]))
    return "\n".join(lines)


# ------------------------------------------------------------------ 按会话 id 取纪要
def _db_path_lookup(session_id: str) -> str | None:
    """用 summaries 表里的路径定位（按 key 取，不扫目录）。连库失败或没有行时返回 None，由调用方退回扫描。"""
    try:
        import summarize as sm
        conn = sm._open_readonly()
    except Exception as quiet_exc:  # noqa: BLE001 - 读路径不能因库不可用而失败
        _note_quiet("handoff._db_path_lookup", quiet_exc)
        return None
    try:
        want = session_id.split(":", 1)[-1]
        cur = conn.cursor()
        cur.execute("SELECT path FROM ep_events.summaries WHERE level = 'session' AND (key = %s OR key = split_part(key, ':', 1) || ':' || %s "
                    "OR split_part(key, ':', 2) LIKE %s || '%%') AND status <> 'rejected' ORDER BY (key = %s) DESC, generated_at DESC LIMIT 1",
                    (session_id, want, want, session_id))
        row = cur.fetchone()
        return row[0] if row else None
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("handoff._db_path_lookup", quiet_exc)
        return None
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def find_summary_file(session_id: str, root: str | None = None, path_lookup=None) -> str | None:
    """先按 summaries 表的路径定位；用默认根目录时才连库（给了 root 的调用方如测试不连库），
    库里没有再退回线性扫描。path_lookup(session_id) 可注入（返回相对 root 的路径）。"""
    use_default_root = root is None
    root = root or SUMMARY_ROOT
    lookup = path_lookup if path_lookup is not None else (_db_path_lookup if use_default_root else None)
    if lookup is not None:
        rel = lookup(session_id)
        if rel:
            full = rel if os.path.isabs(rel) else os.path.join(root, rel)
            if os.path.isfile(full):
                return full
    base = os.path.join(root, "session")
    if not os.path.isdir(base):
        return None
    want = session_id.split(":", 1)[-1]
    hits = []
    for d, _dirs, files in os.walk(base):
        for f in files:
            if not f.endswith(".md"):
                continue
            p = os.path.join(d, f)
            try:
                with open(p, encoding="utf-8") as fh:
                    head = fh.read(600)
            except OSError:
                continue
            key = next((l[5:].strip() for l in head.splitlines() if l.startswith("key: ")), "")
            if key == session_id or key.split(":", 1)[-1] == want or key.split(":", 1)[-1].startswith(want):
                hits.append((p, key))
    if not hits:
        return None
    exact = [h for h in hits if h[1] == session_id or h[1].split(":", 1)[-1] == want]
    return (exact or hits)[0][0]


# ------------------------------------------------------------------ 没有纪要时：从原始事件确定性拼最小交接卡（不调模型）
RAW_WINDOW = 60          # 最多取最近多少条相关事件
RAW_BODY_CHARS = 400     # 每条正文最多取多少字符
RAW_DEADLINE_S = 1.5     # 整个回退路径的耗时上限（连接、查询都受限）
# 禁令线索：只认"不要做 X / 别做 X / 不许 / 禁止"一类祈使。疑问、惯用语、双重否定、叙述里的 never 都不算（见 classify_clause）。
_NEG_CUE = re.compile(r"(?:不要|不许|禁止|严禁|不准|不得|不能|千万别|切勿|(?<![区特分告离辨差类派])别(?![人的处样家名想说扭墅致提无]))")
# 上限/约束线索：数量或范围的限制（"别超过 6 个""最多 3 次""不少于 2 条"）。命中即归"约束"，不进"不许做"。
_CAP_CUE = re.compile(r"(?:(?:不要|别|不能|不得|不可|切勿|千万别)?(?:超过|多于|高于|少于|低于|大于|小于|多出)|不超过|不多于|不少于|不低于|最多|至多|最少|至少|上限|下限|控制在|限制在|以内|以下|\bat most\b|\bat least\b|\bno more than\b|\bno fewer than\b)", re.I)
_CAP_NUM = re.compile(r"(?:\d|[零〇一二两三四五六七八九十百千万几多]|\b(?:one|two|three|four|five|six|seven|eight|nine|ten)\b)", re.I)
# 疑问：句末问号（_clauses 带回终止符），或疑问语气词/正反问/疑问代词。
_QUESTION_CUE = re.compile(r"(?:吗|呢$|是不是|能不能|可不可以|行不行|好不好|对不对|要不要|该不该|有没有|会不会|可否|能否|是否|难道|为什么|为啥|怎么办|怎么样|如何|何必|何不)")
_EN_QUESTION_START = re.compile(r"^\W*(?:can|could|should|would|will|do|does|did|is|are|am|why|how|what|which|who|when|where|shall|may|might)\b(?!\s*not\b)", re.I)
# 惯用语、双重否定、认知类"不能 X"（"不能确定"=没法确定）：整段抹掉后再看有没有真的禁令线索。
_IDIOMS = re.compile(
    r"(?:要不要|能不能|可不可以|行不行|该不该|是不是|好不好|有没有|会不会|"
    r"不得不|不能不|不要不|不许不|不准不|不可不|别不|不得已|不得了|不得而知|不得劲|不得要领|"
    r"不要紧|不要命|不要脸|不要太|不能说|不能算|不能想象|不能理解|不能肯定|不能确定|不能保证|不能断定|不能判断|不能排除|不能忽视|"
    r"不禁止|不是不|并非不|无需|不必|不用|用不着|没必要|"
    r"别说(?:是)?|别提|别人|别的|别处|别无|别扭|别致|别墅|"
    r"never\s+(?:mind|been|seen|had|used|ran|got|heard|really)|"
    r"(?:i|we|he|she|they|it|you)\s+(?:have\s+|had\s+|has\s+)?never\b)", re.I)
# 以 never / don't 起头的英文才算祈使；句中的 never 多半是叙述。
_EN_IMPERATIVE = re.compile(r"^\W*(?:(?:please|pls)\s+)?(?:never|don'?t|do not)\b", re.I)
_NEXT_CUE = re.compile(r"(?:接下来|然后再|之后(?:要|再)|还要|还得|待办|\bTODO\b|记得|别忘了|回头)", re.I)
_CLAUSE_END = "。！？!?\n；;"
_QUESTION_MARKS = "？?"


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _clauses(text: str, cue):
    """按句末标点切句，返回命中 cue 的句子（兼容旧调用：只返回文本）。"""
    return [c for c, _q in _clauses_q(text, cue)]


def _clauses_q(text: str, cue):
    out, buf = [], ""
    for ch in text + "\n":
        if ch in _CLAUSE_END:
            if buf.strip() and cue.search(buf):
                out.append((_clip(buf.strip(), 80), ch in _QUESTION_MARKS))
            buf = ""
        else:
            buf += ch
    return out


def classify_clause(clause: str, ended_with_question: bool = False):
    """把一句用户话归类："prohibition"（禁令）、"constraint"（数量/范围上限）、None（都不是）。

    补的短板：规则匹配分不清"不要做 X"和"要不要做 X？"。疑问、惯用语、双重否定、英文叙述里的 never 一律不算禁令；
    "别超过 N / 最多 N"这类上限归约束，不放进"不许做"。拿不准时取 None（不写进交接卡，卡片本来就只是线索）。
    """
    text = (clause or "").strip()
    if not text or ended_with_question:
        return None
    if _EN_QUESTION_START.search(text) and not re.search(r"[\u4e00-\u9fff]", text):
        return None
    if _QUESTION_CUE.search(text):
        # 疑问语气词出现在句里：正反问（要不要/能不能）和 吗/呢 都是问，不是令
        return None
    if _CAP_CUE.search(text) and _CAP_NUM.search(text):
        return "constraint"
    rest = _IDIOMS.sub(" ", text)
    ascii_only = not re.search(r"[\u4e00-\u9fff]", rest)
    if ascii_only:
        return "prohibition" if _EN_IMPERATIVE.search(rest) else None
    if _NEG_CUE.search(rest):
        return "prohibition"
    # 中英混写：英文禁令词只在句首才算祈使
    return "prohibition" if _EN_IMPERATIVE.search(rest) else None


# 宿主塞进用户角色、但不是用户写的文字：续接摘要、任务通知、子智能体交回的报告、被截断的注入块。
_HOST_TEXT_PREFIX = ("This session is being continued from a previous conversation", "<task-notification", "<system-reminder",
                     "<command-", "<local-command", "<ep_", "<evolving_profile", "<relevant_memories", "<agent-message ",
                     "Another Claude session sent a message:", "<side-sessions-event", "<ci-monitor-event")
_STRIP_MODULE = None


def _block_strip():
    """按路径加载 host-adapter/lib/host_block_strip.py（取不到就返回 None，调用方只按前缀判断）。"""
    global _STRIP_MODULE
    if _STRIP_MODULE is not None:
        return _STRIP_MODULE or None
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", "host-adapter", "lib", "host_block_strip.py"),
                 os.path.join(here, "..", "runtime", "host-adapter", "lib", "host_block_strip.py"),
                 os.path.expanduser("~/.evolving-profile/runtime/host-adapter/lib/host_block_strip.py")):
        if os.path.isfile(path):
            try:
                spec = importlib.util.spec_from_file_location("ep_host_block_strip_handoff", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if hasattr(module, "has_unclosed_leading_block"):
                    _STRIP_MODULE = module
                    return module
            except Exception as quiet_exc:  # noqa: BLE001
                _note_quiet("handoff._block_strip", quiet_exc)
                continue
    _STRIP_MODULE = False
    return None


def user_authored_text(body) -> str:
    """用户消息正文里真正由用户写的部分；宿主信封、续接摘要、被截断的注入块返回空串。

    开头的 EP 注入块与 system-reminder 先剥掉（中段的块这里没有送达记录，原样保留）；
    剥完仍以宿主标记起头（含被取前 N 字符截断而没闭合的块）就不是用户写的。
    """
    text = str(body or "").strip()
    module = _block_strip()
    if module is not None:
        try:
            text = module.strip_host_blocks(text, delivered=None, stats={}).strip()
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("handoff.user_authored_text", quiet_exc)
    if not text or text.startswith(_HOST_TEXT_PREFIX):
        return ""
    return text


def build_raw_card(events: list[dict], key: str, max_chars: int | None = None) -> dict:
    """events：按时间正序的 [{event_id, event_type, body, at}]（user_message / assistant_final / turn_end / turn_abort）。
    只做规则：最近的用户目标、没答完/被中断的请求与"接下来…"类话、用户明说的禁令与上限（出现过就记，最近的优先）。
    只看真正由用户写的消息：续接摘要、任务通知、子智能体报告、EP 注入块不算（见 user_authored_text）。"""
    users = []
    for i, e in enumerate(events):
        if e.get("event_type") != "user_message":
            continue
        authored = user_authored_text(e.get("body"))
        if authored:
            users.append((i, {**e, "body": authored}))
    card = {"found": True, "source": "raw_events", "degraded": True, "session_key": key, "goal": [], "prohibitions": [],
            "constraints": [], "decisions": [], "progress": [], "next_steps": [], "rejected": [], "source_ids": []}
    if not users:
        return _fit(card, max_chars or max_chars_default())
    ids = []
    last = next(((i, e) for i, e in reversed(users) if len((e["body"] or "").strip()) >= 8), users[-1])
    card["goal"].append(_clip(last[1]["body"], 120))
    ids.append(last[1].get("event_id"))
    if len(users) > 3 and users[0][1] is not last[1]:
        card["goal"].append("起始请求：" + _clip(users[0][1]["body"], 80))
    seen = set()
    for _, e in reversed(users):
        for c, question in _clauses_q(e["body"] or "", re.compile(".")):
            kind = classify_clause(c, question)
            if kind is None or c in seen:
                continue
            bucket = card["prohibitions"] if kind == "prohibition" else card["constraints"]
            if len(bucket) < (8 if kind == "prohibition" else 5):
                seen.add(c)
                bucket.append(c)
                ids.append(e.get("event_id"))
    li = users[-1][0]
    tail = events[li + 1:]
    answered = any(e.get("event_type") in ("assistant_final", "turn_end") for e in tail)
    aborted = any(e.get("event_type") == "turn_abort" for e in tail)
    if aborted:
        card["next_steps"].append("上一回合被中断：" + _clip(users[-1][1]["body"], 80))
    elif not answered:
        card["next_steps"].append("最近一条请求还没有得到回答：" + _clip(users[-1][1]["body"], 80))
    for _, e in reversed(users[-10:]):
        for c in _clauses(e["body"] or "", _NEXT_CUE):
            if len(card["next_steps"]) < 4 and c not in card["next_steps"]:
                card["next_steps"].append(c)
    at = events[-1].get("at")
    card["progress"].append("共 %d 条用户请求；最近活动 %s" % (len(users), str(at)[:16].replace("T", " ") if at else "时间未知"))
    for _, e in list(reversed(users[:-1]))[:2]:
        card["progress"].append("较早请求：" + _clip(e["body"], 60))
    card["source_ids"] = ["E:%s" % i[:12] for i in dict.fromkeys(x for x in ids if x)]
    return _fit(card, max_chars or max_chars_default())


def fetch_raw_events(session_id: str, deadline_s: float = RAW_DEADLINE_S):
    """只读库取最近的相关事件；连接与单条语句都带超时。失败或超时返回 (None, 原因)。"""
    t0 = time.monotonic()
    try:
        import envelope
        conn = envelope.connect(connect_timeout=max(1, int(deadline_s)), statement_timeout_ms=int(deadline_s * 1000))
    except Exception as e:  # noqa: BLE001
        return None, "db_unavailable:" + type(e).__name__
    try:
        cur = conn.cursor()
        cur.execute("SET TRANSACTION READ ONLY")
        want = session_id.split(":", 1)[-1]
        cur.execute("SELECT host, session_id, authoritative_source FROM ep_events.sessions WHERE host || ':' || session_id = %s "
                    "OR session_id = %s OR (length(%s) >= 8 AND session_id LIKE %s || '%%') ORDER BY (session_id = %s) DESC, last_at DESC LIMIT 1",
                    (session_id, want, want, want, want))
        row = cur.fetchone()
        if not row:
            return None, "no_such_session"
        host, sid, src = row
        cur.execute("SELECT event_id, event_type, left(body, %s), occurred_at FROM (SELECT event_id, event_type, body, occurred_at, seq "
                    "FROM ep_events.events WHERE host = %s AND session_id = %s AND source_kind = %s AND NOT is_automated AND NOT is_sidechain "
                    "AND event_type IN ('user_message','assistant_final','turn_end','turn_abort') ORDER BY seq DESC LIMIT %s) x ORDER BY seq",
                    (RAW_BODY_CHARS, host, sid, src, RAW_WINDOW))
        evs = [{"event_id": a, "event_type": b, "body": c, "at": d.isoformat() if d else None} for a, b, c, d in cur.fetchall()]
        if time.monotonic() - t0 > deadline_s:
            return None, "deadline_exceeded"
        return {"key": "%s:%s" % (host, sid), "events": evs}, None
    except Exception as e:  # noqa: BLE001
        return None, "query_failed:" + type(e).__name__
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def covered_to(doc: dict) -> int:
    """纪要覆盖到的最大回合号。"""
    return _turn_no({"anchors": doc.get("covered") or []})


def fetch_tail(session_key: str, after_turn: int, after_time: str | None = None, limit: int = 5, deadline_s: float = RAW_DEADLINE_S):
    """纪要之后的真实用户回合（工作账本，每小时更新，不调模型）。返回 {turns: 新的在前, total, covered_to} 或 None。

    会话一直活跃时纪要不会重写（静默后才写），而压缩恰恰发生在长时间活跃的会话里：只读纪要会把十几小时前的状态说成现状。
    after_turn 为 0（旧格式纪要没有覆盖清单）时按纪要生成时间 after_time 截取。"""
    if not after_turn and not after_time:
        return None
    host, _, sid = session_key.partition(":")
    try:
        import envelope
        conn = envelope.connect(connect_timeout=max(1, int(deadline_s)), statement_timeout_ms=int(deadline_s * 1000))
    except Exception as quiet_exc:  # noqa: BLE001 - 读路径不能因库不可用而失败
        _note_quiet("handoff.fetch_tail", quiet_exc)
        return None
    try:
        cur = conn.cursor()
        cur.execute("SET TRANSACTION READ ONLY")
        cond, value = ("turn_seq > %s", after_turn) if after_turn else ("started_at > %s::timestamptz", after_time)
        cur.execute("SELECT turn_seq, left(user_request, %s), left(final_answer, %s), status FROM ep_events.work_ledger "
                    "WHERE host = %s AND session_id = %s AND NOT is_automated AND " + cond + " ORDER BY turn_seq DESC",
                    (RAW_BODY_CHARS, RAW_BODY_CHARS, host, sid, value))
        rows = [{"turn_seq": n, "request": user_authored_text(q), "answer": a, "status": st} for n, q, a, st in cur.fetchall()]
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("handoff.fetch_tail", quiet_exc)
        return None
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    rows = [r for r in rows if r["request"]]
    return {"turns": rows[:limit], "total": len(rows), "covered_to": after_turn or None} if rows else None


def raw_fallback_enabled() -> bool:
    return os.environ.get("EP_HANDOFF_RAW_FALLBACK", "1").strip().lower() not in ("0", "false", "off", "no")


def handoff_card(session_id: str, root: str | None = None, max_chars: int | None = None, path_lookup=None,
                 events_fetch=None, tail_fetch=None) -> dict:
    """有纪要读纪要；没有纪要时（默认根目录，或调用方给了 events_fetch）从原始事件确定性拼最小卡（source="raw_events"，
    degraded=True，不调模型，耗时 <= RAW_DEADLINE_S）。EP_HANDOFF_RAW_FALLBACK=0 可关闭回退。仍拼不出则 found=False 并带 reason。"""
    p = find_summary_file(session_id, root, path_lookup)
    if not p:
        miss = {"found": False, "session_key": session_id}
        if events_fetch is None and (root is not None or not raw_fallback_enabled()):
            return miss
        try:
            got, why = (events_fetch or fetch_raw_events)(session_id)
        except Exception as e:  # noqa: BLE001
            return dict(miss, reason="fetch_failed:" + type(e).__name__)
        if not got or not got.get("events"):
            _fire("handoff_raw_fallback", False)
            return dict(miss, reason=why or "no_events")
        _fire("handoff_raw_fallback", True)
        return build_raw_card(got["events"], got.get("key") or session_id, max_chars)
    with open(p, encoding="utf-8") as fh:
        text = fh.read()
    doc = es.load_any(text)
    fm = _front_matter(text)
    key = fm.get("key") or session_id
    fetch = tail_fetch or (fetch_tail if root is None else None)   # 给了 root 的调用方（测试）不连库
    seen = covered_to(doc)
    tail = fetch(key, seen, fm.get("generated_at")) if fetch else None
    if fetch and not tail and seen > 1:  # 纪要已跟上：仍给出最后一轮原话，"现在在做什么"以它为准
        tail = fetch(key, seen - 1, None)
        tail = {**tail, "in_summary": True} if tail else None
    card = build_card(doc, max_chars, tail)
    card["session_key"] = key
    return card


def _front_matter(text: str) -> dict:
    head = text[:1200].split("\n---", 1)[0]
    return {k.strip(): v.strip() for k, sep, v in (l.partition(": ") for l in head.splitlines()) if sep}


def main(argv=None):
    ap = argparse.ArgumentParser(description="G6 handoff card")
    ap.add_argument("--session", required=True)
    ap.add_argument("--format", choices=("json", "text"), default="text")
    ap.add_argument("--max-chars", type=int)
    ap.add_argument("--root")
    a = ap.parse_args(argv)
    card = handoff_card(a.session, a.root, a.max_chars)
    print(json.dumps(card, ensure_ascii=False, indent=2) if a.format == "json" else (render_card(card) or "未找到该会话的纪要"))
    return 0 if card.get("found") else 1


if __name__ == "__main__":
    sys.exit(main())
