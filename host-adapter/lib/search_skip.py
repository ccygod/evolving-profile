"""Which prompts go without a search of the Bank: only those that surely need none.

Two older rules guessed. ``system_probe`` took "change it to 14 days" or "explain it to me in detail" for
self-contained requests, and the controller's ``working_set_decision`` took "with these PDFs do ..." for work
whose facts were all on the table. Of 1626 prompts typed in December 2026 they left 220 without the facts of
the Bank; read one by one, about 130 of those named a client, a project, a tool or a rule, and only a handful
(greetings, sums) could not have used a memory.

Since a model judges every candidate (``relevance_judge``), searching for nothing costs time, not noise. So the
search runs whenever that judge can work, and is left out for
  * a greeting, thanks or a sum; a text handed over to be translated or reworded; "use nothing but this";
  * a bare go-ahead ("continue", "do as you recommend"), which names nothing to search for;
  * a question about the progress of the work in hand.
A user's ban on memory (``memory_policy``) always holds.

EVOLVING_PROFILE_SEARCH_SKIP: certain (default) / guess (the older rules).
"""
from __future__ import annotations

import os
import re
from typing import Any

from . import bare_command, relevance_judge
from .memory_policy import classify_memory_policy

ENV_KEY = "EVOLVING_PROFILE_SEARCH_SKIP"

_SMALL = re.compile(r"(?:你好|您好|hi|hello|hey|早上好|晚上好|谢谢你?|多谢|thanks?|thank you|收到|好的?|ok|okay|嗯+|再见)[\s。.!！~～啊呀哈]*", re.I)
_SUM = re.compile(r"(?:请?(?:计算|算)(?:一下)?)?[\d.\s()（）]+(?:(?:乘以|加上?|减去?|除以|[×x*+\-/÷])[\d.\s()（）]+)+(?:=|等于|是)?(?:多少|几)?[\s？?。]*", re.I)
_ONLY_THIS = re.compile(
    r"不要(?:使用|用|参考|引入).{0,12}(?:以外|之外)的?(?:知识|资料|内容|信息|材料)|(?:只|仅)(?:根据|依据|看|对|按|用)(?:下面|以下|上述|上面|当前粘贴|这段|这份)|"
    r"\buse (?:only|nothing but) (?:the|this)\b", re.I)
# "Translate this: ..." with the text right there. "Change the last page to ..." is about something else.
_HANDED_OVER = re.compile(
    r"\s*(?:请|帮我|麻烦你?)*(?:把|将)?[^。！？!?，,\n]{0,16}?(?:"
    r"[“\"‘'「][^\n]+[”\"’'」](?:这[句段]话?)?(?:翻译|译)成?[^，,\n]{0,8}|"
    r"(?:这|下面|以下)[^。！？!?，,\n]{0,10}(?:翻译|译成|润色|改写|改成|转换成)[^。！？!?，,\n]{0,14}[：:]\s*(?![“\"@]*[~/])\S[\s\S]*|"
    r"(?:翻译|润色|改写)[^。！？!?，,\n]{0,14}[：:]\s*(?![“\"@]*[~/])\S[\s\S]*)")


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "certain").strip().lower()
    return value not in ("0", "off", "false", "no", "guess") and relevance_judge.enabled(env)


def self_contained(prompt: Any) -> bool:
    """Certainly nothing in the Bank could help."""
    text = str(prompt or "").strip()
    return (not re.search(r"\w", text) or any(rule.fullmatch(text) for rule in (_SMALL, _SUM, _HANDED_OVER))
            or bool(_ONLY_THIS.search(text)))


def search_anyway(raw: Any, resolved: Any = "") -> bool:
    """A rule guessed the conversation holds all the facts; search, unless there is nothing to search or judge."""
    return (enabled() and classify_memory_policy(str(raw or ""))["history_allowed"] and not self_contained(raw) and not bare_command.is_bare(raw)
            and relevance_judge.worth_judging(relevance_judge.asked(raw, resolved)))
