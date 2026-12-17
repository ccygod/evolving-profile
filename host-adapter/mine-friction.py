#!/usr/bin/env python3
"""冷启动：从 EP 已存的各宿主历史对话里挖摩擦信号，补进知识库的“元认知待改进”。

找三类事件（依据 kb-20261216-003《从摩擦到规则》）：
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

REPHRASE_WINDOW_S = 600      # 同一会话里换说法重问：10 分钟内
CROSS_HOST_WINDOW_S = 900    # 换工具重问：前一个宿主答完后 15 分钟内
SIMILAR_JACCARD = 0.4        # 两次提问的词重合度门槛（与知识平面“换说法重查”的 REPAIR_JACCARD 一致）
MIN_QUESTION_CHARS = 12      # 太短的话（“继续”“好的”）不比相似度
ALREADY_NOTED_OVERLAP = 0.6  # 用户原话的词有六成出现在某条现有信号里，就当它已经记过
MAX_REPHRASE_CHARS = 400     # 重问比的是短问题；长段落重合多半是补充材料
MAX_OWN_WORDS = 1200         # 用户自己的话超过这个长度，多半夹着粘贴的材料，不当纠正句处理

# ---------------------------------------------------------------- 文本清洗

BLOCK_RE = re.compile(
    r"<(system-reminder|environment_context|user_instructions|INSTRUCTIONS|pasted_content|ep_[a-z_]+|evolving_profile_[a-z_]+|"
    r"persisted-output|turn_aborted|subagent_notification|command-[a-z]+|local-command-[a-z]+|task-notification|side-sessions-event|"
    r"ci-monitor-event|image|user_shell_command|in-app-browser-context|oai-mem-citation|heartbeat)\b[^>]*>.*?</\1[^>]*>", re.S)
PASTE_ONLY_RE = re.compile(r"^\s*<pasted_content\b[^>]*>(.*?)</pasted_content[^>]*>\s*$", re.S)
CODEX_FILES_RE = re.compile(r"^# Files mentioned by the user:.*?^## My request for Codex:\s*", re.S | re.M)
TRAILER_RE = re.compile(r"\[TRAINER_TRANSACTION_CONTEXT\].*$", re.S)
AUTOMATED_TURN_RE = re.compile(r"^\s*<(heartbeat|task-notification|side-sessions-event|ci-monitor-event|subagent_notification)\b")
SELF_CLOSING_RE = re.compile(r"<(ep_[a-z_]+|evolving_profile_[a-z_]+|image)\b[^>]*/>")
FENCE_RE = re.compile(r"```.*?```", re.S)
INJECTED_PREFIX = ("# AGENTS.md instructions", "<environment_context", "<user_instructions", "<turn_aborted", "<subagent_notification",
                   "Background (from the session that started this one)", "[Request interrupted", "Caveat: The messages below",
                   "This session is being continued from a previous conversation")
LOG_LINE_RE = re.compile(r"^\s*(Traceback|File \"|at [\w.$<>]+\(|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}|\[?(ERROR|WARN|INFO|DEBUG)\b|[\w./-]+:\d+:\d*|"
                         r"\$ |> |npm |pip |Error:|\w+Error\b|Exception\b|\{\"|\}|\s*at )", re.I)


def own_words(text: str) -> tuple[str, bool]:
    """去掉注入块、粘贴块、代码块和日志行，只留用户自己说的话。返回（文本，是否夹带粘贴材料）。"""
    raw = str(text or "")
    only = PASTE_ONLY_RE.match(raw)
    if only:  # 整条消息只有一个粘贴块（语音输入常这样进来）：没有别的话可依，块里的内容就是用户这一轮的话
        raw = only.group(1)
    raw = TRAILER_RE.sub("", CODEX_FILES_RE.sub("", raw))
    cleaned = SELF_CLOSING_RE.sub(" ", BLOCK_RE.sub(" ", raw))
    pasted = "<pasted_content" in raw or bool(FENCE_RE.search(cleaned))
    cleaned = FENCE_RE.sub(" ", cleaned)
    lines = []
    for line in cleaned.splitlines():
        if LOG_LINE_RE.match(line):
            pasted = True
            continue
        lines.append(line.rstrip())
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return out, pasted


# ---------------------------------------------------------------- 读转录

def _parse_ts(value) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
    except (ValueError, TypeError):
        return None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for c in content or []:
        if isinstance(c, dict) and c.get("type") in ("input_text", "output_text", "text"):
            parts.append(str(c.get("text") or ""))
    return "\n".join(parts)


PROBE_RE = re.compile(r"(只回复\s*OK|只回答\s*OK|连通测试|探针|不要调用任何工具。只根据|reply with ok|Reply only)", re.I)


def _automated(meta: dict, first_user: str) -> str:
    """不是用户亲手开的会话：返回跳过原因，否则空串。"""
    src = meta.get("source")
    if isinstance(src, dict) or meta.get("parent_thread_id") or meta.get("agent_role") or meta.get("agent_nickname"):
        return "subagent"
    if src == "exec":
        return "exec"
    ts = meta.get("thread_source")
    if ts and ts != "user":
        return f"thread_source:{ts}"
    if "probe-workspace" in str(meta.get("cwd") or "") or "/scratchpad" in str(meta.get("cwd") or ""):
        return "probe_cwd"
    head = first_user.lstrip()[:400]
    if PROBE_RE.search(head):
        return "probe_prompt"
    if head.startswith(("Background (from the session that started this one)", "You are a session started from another session")) \
            or "\nTask:\n" in first_user[:6000] and "Background (from the session" in first_user[:200]:
        return "side_session"
    return ""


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
                    if text.lstrip().startswith(INJECTED_PREFIX) or AUTOMATED_TURN_RE.match(text):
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
KB_STRONG_RE = re.compile(
    r"(知识库|经验库|kb[_-](search|read|propose|note|reflect|status|ledger)|kb-\d{8}-\d{3}|kb-meta-\d+|沉淀与提炼说明书|总控台|"
    r"元认知|黄金题|\bqmd\b|obsidian|知识平面|挂载点|AI培训资料|讲解协议|CV ?skill|踩坑(卡|库)|规则卡|来源卡|原子规则)", re.I)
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


# 明确纠正或要求重来。比钩子里的 CORRECTION_RE 窄：去掉了“用……了吗”“又是”这类常出现在正常提问里的句式。
CORRECT_PATTERNS = [
    ("wrong", r"(不对|错了|搞错了|弄错了|理解错了|说错了|写错了|(?<!是)不是这样|(?<!是)不是这个意思|(?<!是)我不是(这个意思|让你|要你|说)|我说的不是|我要的不是|我问的不是|答非所问|跑偏了|跑题了)"),
    ("missed", r"你(怎么|为什么|为啥)?(又|还是|根本|压根|完全)?(没有?|不)(用|读|查|按|看|搜|遵守|遵循|照|参考|调用)"),
    ("forgot", r"(你忘了|又忘了|(怎么|为什么)又(没|不|忘|错|是这样|这样|来)|又没|还是没(有)?(用|读|查|按|改|做)|说过多少次|说了多少遍|我(之前|刚才|前面|上面|已经)?(说过|讲过|强调过|要求过|告诉过你))"),
    ("should_not", r"(不应该|不该|不要再|别再|谁让你|没让你|(?<!是)不是让你|你(为什么|怎么)(要|会)?(直接|擅自|自己)就?)"),
    ("redo", r"(重新(来|做|写|生成|查|讲|整理|沉淀|提炼)|重来|重做|重写|再(来|做|写|讲)一(遍|次|版)|推倒重来|这(版|次|个)不行|不行[，,。！!]|不满意|没听懂|看不懂|太(啰嗦|长|乱|空|水|泛|抽象)了)"),
    ("unused", r"(没用上|没有用上|没用到|没起作用|没生效|白(写|做|沉淀|建)了)"),
    ("flawed", r"(你(这|那)(个|里|样|些)?.{0,14}(有问题|有点问题|弄偏了|做偏了)|你弄偏了|写得(也|都)?(有问题|不行|不好))"),
    # 点着库问“用了吗”：这位用户最常见的纠正方式，句式是问句但意思是“你没用”
    ("kb_asked", r"(用.{0,14}(知识库|经验库|说明书|讲解协议).{0,3}了(吗|没)|(知识库|经验库|说明书|讲解协议).{0,10}(用|查|读|搜|参考)(了|过)?(吗|没))"),
]
POINTED = ("missed", "kb_asked")  # 这两类本身就是质问句，不按“问句不算纠正”排除
CORRECT_RES = [(name, re.compile(p, re.M)) for name, p in CORRECT_PATTERNS]

# 不算纠正的几种情况（保守判定）
THIRD_PARTY_RE = re.compile(r"(豆包|gemini|gpt|chatgpt|codex|claude|kimi|deepseek|trae|workbuddy|antigravity|它|他们?|对方|客户|老师|学生|官方|文档|作者|这篇|报告|别人)"
                            r".{0,12}(不对|错了|搞错|说错|写错|不行|不应该)", re.I)
SELF_RE = re.compile(r"(我(刚才|之前|上面|前面)?(说|写|打|发|讲|记|想|理解|搞|弄|看)错了|是我(的问题|没说清|搞错|弄错|记错)|我(不小心|手滑)|"
                     r"(对不对|错了吗|错了没|是不是错了|有没有错|哪里错了|哪(儿|里)不对|对吗|不对吗)|如果(不对|错了)|(不对|错了)的话)")
# 反问、确认、同意对方建议后让它动手：都不是纠正
QUESTION_RE = re.compile(r"(吗|么|呢|是不是|对吧|是吧|有没有|能不能|可不可以|会不会)[？?。，,\s]*$|^(如果|要是|是否|是不是|有没有|可不可以|能不能)")
APPROVE_RE = re.compile(r"^(可以|好的?|行|嗯|对|没问题|同意|就这样|ok|OK)[，,。！!\s]")
REQ_CHANGE_RE = re.compile(r"(改成|换成|改为|换一个|换个|再加|加上|加一个|另外|顺便|还有一个|现在(我)?(想|要|需要)|我(又|改主意|想了想)|"
                           r"算了|先不|不用了|暂时不|改一下需求|需求变了)")
QUOTE_SPAN_RE = re.compile(r"[“\"「『][^”\"」』]{0,200}[”\"」』]")
APOLOGY_RE = re.compile(r"(抱歉|对不起|不好意思|我的错|你说得对|确实是我)")


def _sentence_at(text: str, start: int, end: int) -> str:
    a = max(text.rfind(ch, 0, start) for ch in "。！？!?\n；;") + 1
    ends = [i for i in (text.find(ch, end) for ch in "。！？!?\n；;") if i >= 0]
    b = min(ends) + 1 if ends else len(text)
    return text[a:b].strip()


def find_correction(text: str) -> dict | None:
    """用户这句话是不是明确纠正或要求重来。命中则返回 {pattern, quote}，quote 是逐字摘出的原句。"""
    if not text or len(text) > MAX_OWN_WORDS:
        return None
    masked = QUOTE_SPAN_RE.sub(lambda m: "〇" * len(m.group(0)), text)  # 引号里的是转述，不是用户此刻的话
    for name, rx in CORRECT_RES:
        for m in rx.finditer(masked):
            sent = _sentence_at(text, m.start(), m.end())
            msent = _sentence_at(masked, m.start(), m.end())
            if not (4 <= len(sent) <= 300):
                continue
            if SELF_RE.search(msent) or THIRD_PARTY_RE.search(msent):
                continue
            if name not in POINTED and QUESTION_RE.search(msent.strip()):
                continue  # “不应该……吗”“都重做了吗”是在问，不是在纠正；“你为什么没查……”这类质问除外
            if name == "redo" and (APPROVE_RE.match(text.strip()) or APPROVE_RE.match(msent.strip())):
                continue  # “可以，那你重写吧”是采纳建议
            if name in ("should_not", "redo") and REQ_CHANGE_RE.search(msent):
                continue  # “不要再加 X 了，改成 Y”是改需求
            return {"pattern": name, "quote": sent}
    return None


def _terms(text: str) -> set:
    from knowledge_plane import terms
    return set(terms(text[:800]))


def jaccard(a: str, b: str) -> float:
    sa, sb = _terms(a), _terms(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def event_id(cls: str, host: str, session: str, at: _dt.datetime | None, text: str) -> str:
    """稳定编号：同一宿主、同一会话、同一时刻的同一句话，无论哪次运行都得到同一个编号。"""
    stamp = at.astimezone(_dt.timezone.utc).isoformat(timespec="seconds") if at else ""
    return "f-" + hashlib.sha1("|".join([cls, host, session, stamp, text[:200]]).encode()).hexdigest()[:10]


# ---------------------------------------------------------------- 诊断初判（只看请求和回答）

# 请求或回答里出现这些说法时，可能涉及的条目。只是线索：一步到位指出“违反了哪条”本身不可靠（kb-20261216-003）。
RULE_HINTS = [
    (["g-04", "g-07", "g-12"], r"(kb_search|kb_read|查(一下|下|查)?.{0,6}(知识库|经验库)|搜.{0,6}(知识库|经验库)|知识库里(有没有|有吗|有什么)|检索.{0,6}(知识库|经验库))"),
    (["g-01", "g-02", "g-03"], r"((放|写|存|归|沉淀|进)(到|进|入)?哪个?库|各回各家|归属|ComfyUI.{0,10}(经验库|踩坑)|培训(卡片|资料).{0,10}(写|沉淀|放))"),
    (["g-14", "g-15"], r"(融合|合并进|并进|新建一篇|另起一篇|重复(了|的)?文档|已经有一篇)"),
    (["g-16", "r-02"], r"(draft|草稿|单一来源|单源|升格|status)"),
    (["g-19", "r-12"], r"(直接(改|写|动)(了)?.{0,6}(wiki|raw|正文)|wiki/|raw/|控制面|宪章|AGENTS\.md)"),
    (["g-17", "g-18", "r-05"], r"(kb_propose|提案|inbox/|沉淀|提炼|蒸馏|入库)"),
    (["g-21", "g-23"], r"(先给结论|结论先行|术语|全称|大白话|人话|太(啰嗦|长|抽象))"),
    (["g-24", "g-25", "g-26", "g-27"], r"(交差|汇报.{0,6}(沉淀|提案)|为什么值得沉淀|判断为不沉淀|已自动生效|撤销)"),
    (["g-28", "g-29"], r"(元认知(自检|待改进)|kb_note)"),
    (["g-30", "g-31", "g-33", "g-38", "r-11"], r"(kb_reflect|复盘|按条修订|元认知(文档|修订)|黄金题|调研依据|evidence_docs)"),
    (["g-32"], r"(钩子|触发词|点名|intent|请求类型路由)"),
    (["g-38"], r"(讲讲|讲解|解释一下|讲解协议|没听懂|通俗)"),
]
RULE_HINT_RES = [(ids, re.compile(p, re.I)) for ids, p in RULE_HINTS]
KB_TOOL_RE = re.compile(r"(kb_(search|read|propose|note|reflect)|已(读|查|检索)|读了《|查了知识库|命中|说明书第.{1,3}节)")
VAGUE_RE = re.compile(r"^(.{0,10}(这个|那个|它|继续|接着|然后呢|怎么办|怎么弄|好的|可以|行)[。？?！!，,]?)$")


def rule_birth_dates(kb_root: Path | None) -> dict:
    """每个条目编号第一次进 Git 的日期（判断“当时有没有这条规则”用）。读不到就返回空表。"""
    import subprocess
    out: dict[str, str] = {}
    if not kb_root or not (kb_root / ".git").exists():
        return out
    try:
        log = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(kb_root), "log", "--reverse", "--format=@@%cI", "-p", "-U0",
                              "--", "meta/沉淀与提炼说明书.md", "wiki/RSI_防退化与跨模型演进通则.md"],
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
            if (related and t["at"] and prev["at"] and 0 <= (t["at"] - prev["at"]).total_seconds() <= REPHRASE_WINDOW_S
                    and min(len(t["text"]), len(prev["text"])) >= MIN_QUESTION_CHARS and t["text"] != prev["text"]
                    and max(len(t["text"]), len(prev["text"])) <= MAX_REPHRASE_CHARS and answer.strip()
                    and not t["pasted"] and not prev["pasted"]):
                sim = jaccard(t["text"], prev["text"])
                if sim >= SIMILAR_JACCARD:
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
