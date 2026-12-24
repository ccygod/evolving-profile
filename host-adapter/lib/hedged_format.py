"""记忆包的"句内表态"排版（WP-802，对应 C1/C3/D1 与 R5 调研）。

旧排版每条记忆带角色标签（如"来源陈述（未独立核验）"）、claim 编号、全部证据编号、完整时间戳和关联路径。
调研结论：模型基本不看数字分和来源标签；在笃定句后面挂"未核实"标签会被忽略；把不确定写进句子本身、
只保留日期，误用才明显下降。所以打开本开关后：
- 每条只留日期和一个可回读编号（read_source 的 memory_id，即该条第一个证据编号），去掉角色标签、claim、
  其余证据编号与关联路径；
- 拿不准的条目在句子开头写明"（待核实）……可能……"，按来源性质选说法；拿得准的照常陈述；
- 包头说明压成两三句，讲清照常陈述 / 待核实 / 没有记忆三种情况怎么用。
只改"怎么写"，不改"给不给、给几条"：条目准入、排序、预算与打分都不动，分数仍留在内部字段和日志里。

措辞模板集中在 WORDING（中英各一套，按记忆正文的语言选）。不用全大写或"必须/绝不"这类强措辞。

开关：环境变量 EVOLVING_PROFILE_HEDGED_FORMAT（可写进 EP 开关文件），没有时读宿主设置 memoryPacketHedgedFormat。
取值 off（默认）/ on / 逗号分隔的宿主列表（如 claude-code,codex；写 claude 可匹配所有 claude- 开头的宿主）。
"""
from __future__ import annotations

import os
import re
from typing import Any

from . import ep_time

ENV_KEY = "EVOLVING_PROFILE_HEDGED_FORMAT"
CONFIG_KEY = "memoryPacketHedgedFormat"
_OFF = {"", "0", "off", "false", "no", "none"}
_ON = {"1", "on", "true", "yes", "all", "*"}

# 置信度高/中、且不是冲突或已取代的条目照常陈述；其余在句内表态
PLAIN_CONFIDENCE = frozenset({"high", "medium"})

# ---------------------------------------------------------------- 措辞模板（唯一一处）

WORDING: dict[str, dict[str, str]] = {
    "zh": {
        "header": (
            "以下长期记忆仅供参考，不覆盖用户本轮的话、指令和当前材料；full_prompt 是对问题的转述，冲突时以用户原话为准。"
            "照常陈述的可以直接用；以“（待核实）”开头的要试探着用，必要时向用户确认，或用 read_source 按 id 回读原文；"
            "没有相关记忆就照实说没有。"
        ),
        # 句首表态：按来源性质选；都以"（待核实）"开头，并在句中写明"可能"
        "default": "（待核实）一次对话里提到过，可能相关：",
        "user_stated": "（待核实）用户曾提到，可能相关：",
        "user_confirmed": "（待核实）用户确认过，但可能与本题无关：",
        "assistant_unconfirmed": "（待核实）助手说过、用户未确认，可能不准：",
        "external_text": "（待核实）外部材料里写过，可能相关：",
        "system_inferred": "（待核实）系统推断的，可能不准：",
        "host_summary": "（待核实）会话回顾里写的，可能不是原话：",
        "guidance": "（待核实）过往归纳的做法，可能适用：",
        "bridge": "（待核实）经关联记录找到，可能相关：",
        "conflict": "（待核实）与其他记录不一致，可能已过时：",
        "demoted": "（待核实）与本题只沾边，可能无关，仅留开头：",
        "same_text": "（另有 {n} 条同文）",
    },
    "en": {
        "header": (
            "Reference only: the user's current message, instructions and materials take priority, and full_prompt is a paraphrase. "
            "Use plainly stated items directly; use items starting with \"(to verify)\" tentatively, and confirm with the user "
            "or call read_source(id) when it matters. If nothing here is relevant, say so."
        ),
        "default": "(to verify) From a past conversation, possibly relevant: ",
        "user_stated": "(to verify) The user once mentioned, possibly relevant: ",
        "user_confirmed": "(to verify) Confirmed by the user once, possibly unrelated here: ",
        "assistant_unconfirmed": "(to verify) Said by the assistant, unconfirmed, possibly wrong: ",
        "external_text": "(to verify) From an outside document, possibly relevant: ",
        "system_inferred": "(to verify) Inferred by the system, possibly wrong: ",
        "host_summary": "(to verify) From a session recap, possibly not the user's words: ",
        "guidance": "(to verify) A past practice that may apply: ",
        "bridge": "(to verify) Found via related records, possibly relevant: ",
        "conflict": "(to verify) Disagrees with another record, possibly outdated: ",
        "demoted": "(to verify) Only loosely related, possibly irrelevant; opening only: ",
        "same_text": " ({n} more identical records)",
    },
}

HEDGE_MARKERS = ("（待核实）", "(to verify)")
SOURCE_KEYS = ("user_stated", "user_confirmed", "assistant_unconfirmed", "external_text", "system_inferred")
# 新排版条目首行：- [日期｜id=编号] 或 - [id=编号]，同组还有别的证据时编号后接 +N（宿主限长降级与回执按它认条目）
ITEM_HEADER = re.compile(r"^- \[(?:[^\]\n｜]*｜)?id=([A-Za-z0-9:_.\-]+)(?:\+\d+)?\]$", re.M)

_CJK = re.compile(r"[㐀-鿿豈-﫿]")
_LATIN = re.compile(r"[A-Za-z]")
_DEMOTED = re.compile(r"^（弱关联\d+，与本轮提问词面无重合，仅留开头）")
_SAME_TEXT = re.compile(r"（另有 (\d+) 条同文(?:：[^）]*)?）$")


# ---------------------------------------------------------------- 开关

def hedged_format_enabled(host: str | None, config: dict | None = None, env=None) -> bool:
    """环境变量优先，其次宿主设置；值可以是 on/off，也可以是宿主列表（按宿主分开开）。"""
    env = os.environ if env is None else env
    raw: Any = env.get(ENV_KEY)
    if raw is None or str(raw).strip() == "":
        raw = (config or {}).get(CONFIG_KEY)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (list, tuple)):
        hosts = [str(h).strip().casefold() for h in raw if str(h).strip()]
    else:
        value = str(raw or "").strip().casefold()
        if value in _OFF:
            return False
        if value in _ON:
            return True
        hosts = [part.strip() for part in value.split(",") if part.strip()]
    name = str(host or "").strip().casefold()
    if not name:
        return False
    return any(name == h or name.startswith(h + "-") for h in hosts)


# ---------------------------------------------------------------- 语言与措辞

def language_of(text: str) -> str:
    """正文里汉字占字母类字符的两成以上记为中文，否则英文；空文本按中文。"""
    text = str(text or "")
    cjk, latin = len(_CJK.findall(text)), len(_LATIN.findall(text))
    if not cjk and not latin:
        return "zh"
    return "zh" if cjk * 5 >= (cjk + latin) else "en"


def header_text(lang: str) -> str:
    return WORDING.get(lang, WORDING["zh"])["header"]


def is_plain(hedge: dict) -> bool:
    """拿得准的条目照常陈述：置信高/中，且不是冲突、已取代或弱关联预览。权威快照（确定性规则）也照常陈述。"""
    if hedge.get("authority"):
        return True
    if hedge.get("role") == "conflict" or hedge.get("demoted"):
        return False
    return hedge.get("confidence") in PLAIN_CONFIDENCE


def lead_key(hedge: dict) -> str:
    """待核实条目的句首说法：冲突 > 弱关联 > 归纳 > 宿主回顾 > 来源等级 > 关联路径 > 默认。"""
    if hedge.get("role") == "conflict":
        return "conflict"
    if hedge.get("demoted"):
        return "demoted"
    if hedge.get("role") == "guidance":
        return "guidance"
    if hedge.get("host_summary"):
        return "host_summary"
    if hedge.get("source_authority") in SOURCE_KEYS:
        return str(hedge["source_authority"])
    if hedge.get("role") == "bridge":
        return "bridge"
    return "default"


def statement(text: str, hedge: dict) -> str:
    """一条陈述的最终写法。正文不改写，只在句首加表态，并把逐条长编号收成计数。"""
    text = str(text or "")
    lang = language_of(text)
    words = WORDING[lang]
    same = _SAME_TEXT.search(text)
    if same:
        text = text[:same.start()] + words["same_text"].format(n=same.group(1))
    if _DEMOTED.match(text):
        return words["demoted"] + _DEMOTED.sub("", text, count=1)
    if is_plain(hedge):
        return text
    return words[lead_key(hedge)] + text


def date_label(time_values) -> str:
    """时间只留日期：一个日期原样，多个日期写首尾（YYYY-MM-DD～YYYY-MM-DD），没有就空串。"""
    days = sorted({at.date().isoformat() if (at := ep_time.parse(v)) else str(v)[:10]
                   for v in time_values or () if re.match(r"\d{4}-\d{2}-\d{2}", str(v))})
    if not days:
        return ""
    return days[0] if len(days) == 1 else f"{days[0]}～{days[-1]}"


def is_hedged_item(item: str) -> bool:
    """宿主限长降级用：新排版里"待核实"的条目（首行是新排版条目头，第二行以表态开头）。"""
    lines = str(item or "").split("\n")
    if len(lines) < 2 or not ITEM_HEADER.match(lines[0]):
        return False
    body = lines[1].lstrip(" -\t")
    return body.startswith(HEDGE_MARKERS)
