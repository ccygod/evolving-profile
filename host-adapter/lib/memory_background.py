"""What a short remark was about, delivered next to the remark itself.

People talk to an assistant in fragments: "agreed, download it", "change it to 31 December". The
Bank keeps those words exactly, and beside them the sentence the extractor wrote with the object
filled in (``metadata.model_gist``). Search has used that sentence since 2026-12-07; the reader was
still handed the bare fragment. This module decides when the sentence is worth its space and trims
it. It is always labelled as the model's paraphrase and never replaces or outranks the words said.

EVOLVING_PROFILE_MEMORY_BACKGROUND: on (default) / off.
"""
from __future__ import annotations

import os
import re
from typing import Any

ENV_KEY = "EVOLVING_PROFILE_MEMORY_BACKGROUND"
GIST_KEY = "model_gist"
MAX_TEXT_CHARS = 80
# A fragment this short says next to nothing alone: its background is delivered even in a full packet.
FRAGMENT_CHARS = 30
MAX_BACKGROUND_CHARS = 120
MIN_NEW_PAIRS = 6
LABEL = "背景（AI 概括，非原话）"
# The line ``ask_outcome`` adds under a request; kept here because the packet also runs without the package.
OUTCOME_FIELD = "_ep_outcome"
OUTCOME_LABEL = "当时的答复（AI 自述，未核实）"
# Set by ``delivery_value`` on a demand or a state that belonged to work in another folder.
ELSEWHERE_FIELD = "_ep_elsewhere"
ELSEWHERE_NOTE = "注意：这是另一项任务里的要求或当时的状态，未必适用于本轮"

_WRAPPER = re.compile(r"^\s*(?:（弱关联\d+[^）]*）)?\s*(?:Source repetition \(not new user testimony\):)?\s*")
# Classification chatter the extractor adds for itself; it says nothing about the subject.
_CHATTER = re.compile(
    r"[；;。，,]?\s*(?:分类(?:为|：|:)|(?:当前)?状态(?:为|：|:)|证据(?:为|来自|类型|：|:)|权威级别|适用范围(?:为|：|:)|"
    r"该(?:指令|要求|记录|陈述)(?:仅|只)?适用|不(?:推断|推定|代表|构成)|(?:完成|真实|落实)(?:状态|性).{0,8}(?:未知|未确认|待)|这是(?:一次性|项目|针对该|针对本))[^。；;（(]*")
_PREFIX = re.compile(r"^\s*(?:【[^】]{1,40}】|(?:项目)?(?:规则|要求|背景|任务|问题|指令|偏好|事实)[：:])\s*")
_NO_PLACE = re.compile(r"（\s*(?:n\s*/?\s*a|none|null|不适用|无|未知|未提及|未说明)[^）]{0,20}）\s*$", re.I)


# Words of reporting, not of subject.
_REPORTING = re.compile(r"用户|助手|明确|要求|询问|表示|希望|指示|认为|提出|指出|说明|当前|当次|本次|该次|一次性|指令|项目")


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "on").strip().lower()
    return value not in ("0", "off", "false", "no")


def _pairs(value: str) -> set[str]:
    value = re.sub(r"[^\w]+", "", value.casefold())
    return {value[i:i + 2] for i in range(len(value) - 1)}


def _trim(gist: str) -> str:
    gist = " ".join(gist.split())
    gist = _PREFIX.sub("", _NO_PLACE.sub("", gist))
    place = re.search(r"（[^（）]{2,40}）\s*$", gist)
    body = _CHATTER.sub("", gist[:place.start()] if place else gist).strip(" ，,；;。")
    tail = place.group(0).strip() if place else ""
    room = MAX_BACKGROUND_CHARS - len(tail)
    if len(body) > room:
        cut = max(body.rfind(mark, 0, room) for mark in "。；，")
        body = body[:cut if cut >= room // 2 else room - 1].rstrip("，；。 ") + "…"
    return body + tail


def background(item: Any) -> str:
    """The trimmed paraphrase when ``item`` is a short remark of the user's that needs it, else ``""``."""
    if not isinstance(item, dict) or not enabled():
        return ""
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    gist = metadata.get(GIST_KEY)
    if not isinstance(gist, str) or not gist.strip() or metadata.get("source_role") != "user":
        return ""
    text = _WRAPPER.sub("", " ".join(str(item.get("text") or item.get("content") or "").split()))
    if not text or len(text) > MAX_TEXT_CHARS:
        return ""
    trimmed = _trim(gist)
    return trimmed if len(_pairs(_REPORTING.sub("", trimmed)) - _pairs(text)) >= MIN_NEW_PAIRS else ""


def is_fragment(text: Any) -> bool:
    return len(_WRAPPER.sub("", " ".join(str(text or "").split()))) <= FRAGMENT_CHARS
