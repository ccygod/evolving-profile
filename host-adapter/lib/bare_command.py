"""A go-ahead that names no object of its own keeps to memories of the work in hand.

"Do it in that order", "change it to 31 December", "stop" act on something the conversation shows and
the assistant already sees. Searching the whole Bank with such words returns other times somebody said
"in that order". Of 106 real short turns (2026-12-08 to 12-23) the bare ones got almost nothing else.

``narrow`` runs on what recall already admitted, only for a bare command. It keeps a memory that
  * comes from this session or this project folder, or
  * shares a distinctive term with the question being answered or the last spelled-out request, or
  * is a deterministic rule rather than a search result,
and holds back the rest, whose ids stay in the receipt. A short message that names something
("stop Colima", "Li Hua is the deputy head") or asks a question is not a bare command and is untouched.

EVOLVING_PROFILE_BARE_COMMAND: on (default) / off.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

ENV_KEY = "EVOLVING_PROFILE_BARE_COMMAND"
MAX_CHARS = 24

_QUESTION = re.compile(r"[?？]|(?:吗|么|呢)\s*[。.!！]*$|什么|怎么|怎样|如何|为何|为啥|哪|谁|多少|几(?:个|条|天|点)|是不是|有没有|能不能|会不会|要不要|看不懂|没懂|没明白")
# Words that say what to do, in what order, or nothing at all.
_ACT = re.compile(
    r"继续|接着|开始|开工|启动|执行|进行|推进|实施|处理|完成|搞定|全部|全都|所有|一起|一次|依次|按照?|照着?|顺序|推荐|建议|方案|计划|步骤|"
    r"重新|再次|重跑|重做|重写|重来|写入|写进|写回|补进|补上|补齐|补|加进|加上|加|放进|放|改进|改成|改为|改回|改|修复|修|更新|替换|换成|换上|换|"
    r"删除|删掉|删|去掉|清理|移除|保留|留着|提交|推送|发布|发送|发|上线|部署|合并|同步|备份|下载|上传|安装|转写|导出|生成|输出|打开|关闭|"
    r"停下来|停止|暂停|停|取消|撤销|退回|回滚|不用|不要|不|别|先|再|后|然后|现在|马上|赶紧|赶快|快|立刻|今天|明天|等会儿?|一会儿?|"
    r"看看|看|试试|试|测试|检查|核实|核对|确认|同意|可以|好的|好|行|对|是的|嗯|ok|yes|go|do it|please|"
    r"做|弄|搞|写|跑|来|去|出|用|给|要|让|把|将|并且|并|和|跟|就|都|也|还|又|只|才|的|地|得|了|着|过|吧|啊|呀|呗|哦|哈|嘛|啦|哇|"
    r"你|我|他|它|咱们|我们|这样|那样|这么|那么|这些|那些|这|那|其他|另外|剩下|后面|前面|上面|下面|"
    r"第?[\d一二两三四五六七八九十百]+(?:\.\d+)?\s*(?:gb|mb|kb|%|年|月|日|号|天|个|件|项|条|处|步|份|版|次|页|张|套|批|种|台|轮|题)?|[个件项条处步份版次页张套批种进去完成件]", re.I)
# Before something is deleted, past warnings about deleting are worth reading wherever they come from.
_IRREVERSIBLE = re.compile(r"删|清(?:理|空|掉|除)|覆盖|抹掉|重置|\b(?:delete|remove|wipe|reset|overwrite)\b", re.I)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{2,}|\d{3,}|[㐀-鿿]{3,}")
# Common to nearly every conversation about work: sharing one of these says nothing.
_COMMON = re.compile(r"[的了是在和就都也很吗呢吧啊你我他它这那要把给让]|(?:用户|助手|内容|问题|项目|系统|文件|功能|修改|处理|完成|确认|推荐|建议|顺序|上线|测试|检查|继续|开始|需要|可以|没有|一个|两个|现在|本机|数据|记录|版本|更新|优化|方案|整理|执行|使用|相关|其他|全部|所有|直接)")

# Praise, impatience, "explain that again": about the last answer, which the assistant can see.
_SMALL_TALK = re.compile(r"问题解决|解决了|干得|漂亮|不错|厉害|谢谢|辛苦|通俗|举|一?点|例子?|具体|详细|解释|讲解?|说|懂|明白|忘|清楚|意思|事儿?|情况|怎么样|是不是|刚才|回事|时候|授权|没错|错了?|剩余|工作|升级|发现|运行|暂?停|后面|前面|中间|最后|结果|直接|问")


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "on").strip().lower()
    return value not in ("0", "off", "false", "no")


def is_bare(prompt: object) -> bool:
    """True when the message only says what to do, and nothing about what to do it to."""
    text = str(prompt or "").strip()
    if _IRREVERSIBLE.search(text):
        return False
    compact = re.sub(r"\s+", "", text)
    if not compact or len(compact) > MAX_CHARS or _QUESTION.search(text):
        return False
    left = re.sub(r"[\W_]+", "", _ACT.sub("", text.casefold()))
    return len(left) <= 2 and not re.search(r"[a-z]{2,}", left)


def names_something(prompt: object) -> bool:
    """True when, besides what to do and small talk, some words are left that say what it is about."""
    left = _COMMON.sub("", _ACT.sub("", _QUESTION.sub("", _SMALL_TALK.sub("", str(prompt or "").casefold()))))
    return len(re.sub(r"[\W_]+", "", left)) >= 2


def _terms(text: str) -> set[str]:
    """Distinctive terms: Latin words and codes whole, Chinese in runs of three characters."""
    terms: set[str] = set()
    for word in _WORD.findall(text or ""):
        if word.isascii():
            terms.add(word.casefold().strip(".-_"))
        else:
            for run in _COMMON.split(word):
                terms.update(run[i:i + 3] for i in range(len(run) - 2))
    return {t for t in terms if len(t) >= 3 and not re.fullmatch(r"(?:19|20)\d\d|\d{3}", t)}


def _record(metadata: dict[str, Any]) -> dict[str, Any]:
    record = metadata.get("source_record")
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except ValueError:
            return {}
    return record if isinstance(record, dict) else {}


def _same_folder(one: str, other: str) -> bool:
    one, other = one.rstrip("/"), other.rstrip("/")
    # The home folder and everything directly under it hold unrelated work.
    if min(one.count("/"), other.count("/")) < 4:
        return False
    return one == other or one.startswith(other + "/") or other.startswith(one + "/")


def belongs(item: dict[str, Any], *, session_id: str, cwd: str, terms: set[str]) -> str | None:
    """Why this memory is about the work in hand, or None."""
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    if str(item.get("type") or "") == "authority_snapshot" or metadata.get("constraint"):
        return "rule"
    if session_id and (_record(metadata).get("session_id") == session_id or session_id in str(metadata.get("session_ids") or "")):
        return "session"
    project = str(metadata.get("project") or _record(metadata).get("project") or "")
    if project and cwd and _same_folder(project, cwd):
        return "project"
    text = f"{item.get('text') or item.get('content') or ''} {metadata.get('model_gist') or ''}"
    return "topic" if terms & _terms(text) else None


def narrow(prompt: object, items: list[dict[str, Any]], *, session_id: str = "", cwd: str = "", about: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(kept, held_back)``; everything is kept unless the message is a bare command."""
    if not items or not enabled() or not is_bare(prompt):
        return items, []
    terms = _terms(about)
    kept, held = [], []
    for item in items:
        (kept if belongs(item, session_id=session_id, cwd=cwd, terms=terms) else held).append(item)
    return kept, held
