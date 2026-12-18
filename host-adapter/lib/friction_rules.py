"""对话摩擦的确定性判定规则（知识库侧挖掘与 B7 结果信号共用）。

从 ``mine-friction.py`` 抽出：用户原话清洗、自动化会话识别、明确纠正/要求重来、换说法重问。
两边共用同一套规则，避免各写一套而漂移。只有正则与词重合度，不调模型。
"""
from __future__ import annotations

import datetime as _dt
import re

REPHRASE_WINDOW_S = 600      # 同一会话里换说法重问：10 分钟内
SIMILAR_JACCARD = 0.4        # 两次提问的词重合度门槛（与知识平面“换说法重查”的 REPAIR_JACCARD 一致）
MIN_QUESTION_CHARS = 12      # 太短的话（“继续”“好的”）不比相似度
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
# 子代理交回报告的信封（<agent-message from=…>…</agent-message>）是模型输出，不是用户发言。
# 整条回合去掉信封后什么都不剩，就按自动回合处理；信封外还有用户自己的话时只去掉信封、保留那些话。
ENVELOPE_RE = re.compile(r"<(agent-message)\b[^>]*>.*?</\1\s*>", re.S)
SELF_CLOSING_RE = re.compile(r"<(ep_[a-z_]+|evolving_profile_[a-z_]+|image)\b[^>]*/>")
FENCE_RE = re.compile(r"```.*?```", re.S)
INJECTED_PREFIX = ("# AGENTS.md instructions", "<environment_context", "<user_instructions", "<turn_aborted", "<subagent_notification",
                   "Background (from the session that started this one)", "[Request interrupted", "Caveat: The messages below",
                   "This session is being continued from a previous conversation")
LOG_LINE_RE = re.compile(r"^\s*(Traceback|File \"|at [\w.$<>]+\(|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}|\[?(ERROR|WARN|INFO|DEBUG)\b|[\w./-]+:\d+:\d*|"
                         r"\$ |> |npm |pip |Error:|\w+Error\b|Exception\b|\{\"|\}|\s*at )", re.I)


def is_automated_turn(text: str) -> bool:
    """注入前缀、心跳 / 通知类回合，或整条只有子代理报告信封的回合：都不是用户发言。"""
    raw = str(text or "")
    if raw.lstrip().startswith(INJECTED_PREFIX) or AUTOMATED_TURN_RE.match(raw):
        return True
    return bool(ENVELOPE_RE.search(raw)) and not BLOCK_RE.sub(" ", ENVELOPE_RE.sub(" ", raw)).strip()


def own_words(text: str) -> tuple[str, bool]:
    """去掉注入块、粘贴块、代码块和日志行，只留用户自己说的话。返回（文本，是否夹带粘贴材料）。"""
    raw = str(text or "")
    only = PASTE_ONLY_RE.match(raw)
    if only:  # 整条消息只有一个粘贴块（语音输入常这样进来）：没有别的话可依，块里的内容就是用户这一轮的话
        raw = only.group(1)
    raw = TRAILER_RE.sub("", CODEX_FILES_RE.sub("", raw))
    cleaned = SELF_CLOSING_RE.sub(" ", BLOCK_RE.sub(" ", ENVELOPE_RE.sub(" ", raw)))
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
                     r"(对不对|错了吗|错了没|是不是错了|有没有错|哪里错了|哪(儿|里)不对|对吗|不对吗)|如果(不对|错了)|(不对|错了)的话|"
                     r"(怕|担心|以免|免得|防止).{0,6}(改|弄|搞|写|填|选)错|(?<!你)看错了[，,。!！\s]*没事)")
# “你不用……”是“你不需要……”，不是“你没用……”；只有前面带副词（怎么、根本……）时才算质问。
PLAIN_NO_NEED_RE = re.compile(r"^你不(用|看|查|按|搜|参考|照)")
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
            if name == "missed" and PLAIN_NO_NEED_RE.match(m.group(0)):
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
    try:
        from knowledge_plane import terms
    except ImportError:
        from lib.knowledge_plane import terms
    return set(terms(text[:800]))


def jaccard(a: str, b: str) -> float:
    sa, sb = _terms(a), _terms(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


# 知识平面钩子里的“疑似纠正”宽口径（与 lib.knowledge_plane.CORRECTION_RE 同源，导入失败时退回同一正则）。
try:
    from knowledge_plane import CORRECTION_RE as SUSPECT_CORRECTION_RE  # type: ignore
except Exception:  # pragma: no cover - 运行目录缺 knowledge_plane 时
    try:
        from lib.knowledge_plane import CORRECTION_RE as SUSPECT_CORRECTION_RE  # type: ignore
    except Exception:
        SUSPECT_CORRECTION_RE = re.compile(r"(不对|错了|又是|还是没|你没有?(用|读|查|按)|不应该|我不是这个意思|你忘了|怎么又|没用上|用.{0,6}了吗)")


def rephrase_similarity(prev: dict, turn: dict, answer: str) -> float | None:
    """同一会话里换说法重问：两句都够长、不夹粘贴、间隔在窗口内、之间有回答，返回词重合度（达门槛才返回）。

    prev / turn 是 {"at": datetime, "text": str, "pasted": bool}。
    """
    if not (turn.get("at") and prev.get("at")):
        return None
    gap = (turn["at"] - prev["at"]).total_seconds()
    a, b = turn["text"], prev["text"]
    if not (0 <= gap <= REPHRASE_WINDOW_S) or a == b or not (answer or "").strip():
        return None
    if min(len(a), len(b)) < MIN_QUESTION_CHARS or max(len(a), len(b)) > MAX_REPHRASE_CHARS:
        return None
    if turn.get("pasted") or prev.get("pasted"):
        return None
    sim = jaccard(a, b)
    return sim if sim >= SIMILAR_JACCARD else None
