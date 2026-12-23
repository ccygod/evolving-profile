"""Which user statements only asked for something once, and which set something that lasts.

"Look at it again", "is it done?", "write me a report" were useful in the turn they were said in.
Stored as memories they resemble the next question on the same subject more than any answer does,
so they come back instead of the answer. "From now on ...", "never ..." look alike but are the most
valuable thing a user says, so a statement is only called a one-off request when every sentence of
it is a question, an instruction to act or filler, and nothing in it states a rule, a reason, a
decision, a figure, a name to keep or a correction. Everything else gets no label at all.

This file exists twice, byte for byte: retention writes the label with it
(api/evolving_profile_api/engine/retain/speech_act_rules.py) and recall judges older rows with it
(host-adapter/lib/speech_act_rules.py). host-adapter/test_speech_act.py fails when they differ.
"""
from __future__ import annotations

import re

META_KEY = "speech_act"
ONE_SHOT = "one_shot_request"
STANDING = "standing_instruction"
MAX_CHARS = 160
MAX_TOLD_CHARS = 40

_WRAPPER = re.compile(r"^\s*Source repetition \(not new user testimony\):\s*")
_OTHER_SPEAKER = re.compile(r"^\s*(?:Assistant statement|【助手|【不确定|助手|助理)|\S \| \S")

# Said once, meant for good.
_STANDING = re.compile(
    r"以后|今后|往后|未来|从现在(?:开始|起)|从今|下次|每一?次|每回|每当|凡是|只要.{0,20}(?:就|都)|永远|始终|一直(?:要|都)|一律|长期|"
    r"(?:必须|务必|严禁|禁止|不许|不准|不得)|(?:都|全)(?:要|得|应该|必须)|规则|原则|规范|约定|底线|记住|记得|记好|别忘|"
    r"\b(?:always|never|from now on|every time|must(?:n't)?|do not|don't)\b", re.I)
# The clearest of these also earn the positive label.
_STANDING_CLEAR = re.compile(
    r"(?:^|[，,。；;：:\s]|那|你|我|咱们?|另外|但是?)以后(?:都|就|要|不|别|只|凡|再(?:有|遇|出|做|写)|每|所有|你|使用|积累|遇到|只要)|(?:未来|往后)(?:只要|凡是|所有|每次|都(?:要|按))|今后|从现在(?:开始|起)|每次(?:都|你)?(?:要|得|必须|先|应该)|永远(?:不|别|要|都)|一律|"
    r"\b(?:from now on|always (?:use|write|reply|ask|run|keep)|never (?:use|write|reply|ask|run|push|delete))\b", re.I)
# States a limit, a preference, a reason, a correction, a choice or a fact.
_KEEP = re.compile(
    r"(?<!要)不要|(?<!用)不用|不需要|不应|(?<!能)不能|(?<!是)不是|这不|不适合|不对|不想|没必要|没有必要|没有?关系|(?<![分区特个类级性])别(?!的|人|处|墅|名|称)|(?<!什么)(?<!哪些)(?<!是否)(?<!没有)(?<!还有)应该(?!怎么|如何|优化|修复|修改)|"
    r"只(?:要|用|保留|需|能|做|写|留)|就(?:行|可以|够|按|用|是|选|定|这么|这样)|因为|所以|原因|否则|不然|由于|毕竟|"
    r"决定|确定用|确认|同意|采用|选(?:择|用|第|[A-Da-d]\b)|改成|改为|换成|代替|替换成|定为|叫做|"
    r"我(?:觉得|认为|喜欢|希望|更|偏好|习惯|想要|的意思|的本意|说的)|需要(?!怎么|什么|多少|哪|我|你|修复|优化|处理|改)|要更|(?:就|直接)要|要.{0,8}(?:风格|字体|字号|样式|口径|语气)|格式|字体|保证|保持|默认|平时|密码|账号|地址是|认可|再说|按(?:你|它|他|这个|那个|推荐|照)|(?:就|直接)写|我要(?!你|了解|看|等|问|求|怎么|如何|学|查|找)|我这(?:是|次)|要有|是[一两三四]个|要(?:明显|跟|能|体现|一样|统一|区分)|要考虑|我们要|也要|(?:说|用|讲|写)(?:中文|英文)|自己开发|^(?:那)?可以(?:[啊呀的]|[，,。])|当然|起码|至少|最多|至多|最少|上限|临时|(?:^|[，,。\s])叫(?!我|你|什么)|全部(?:采纳|按)|都按|最(?:重要|核心|在乎)|尤其|重点|关键|首选|优先|宁(?:可|愿)|"
    r"已经|(?:买|装|租|下载|发|改|做|写|测|试)(?:完|好|过)?了(?!吗|没|么|嘛)|"
    r"\b(?:because|prefer|instead|decided|only|should|not|both)\b", re.I)
_LITERAL = re.compile(
    r"https?://|(?:^|[\s“\"'(（])[~/][\w.\-]+/|<pasted_content|```|`[^`]+`|[\w.+-]+@[\w-]+\.|=>|→|[A-Za-z0-9_\-]{20,}|"
    r"\d{5,}|\d+(?:\.\d+)?\s*(?:%|元|万|亿|G|T|M|K|字|页|条|个月|[Hh]z|天|分钟|小时|人|台|套|倍|度|点)|[:：].{12,}", re.I)
_QUESTION = re.compile(
    r"[?？]\s*$|(?:吗|么|呢|没有|没|对吧|是吧|行不行|好不好|可不可以|怎么样|怎么办|如何|咋样|咋办)\s*$|"
    r"^(?:什么|怎么|为什么|为啥|哪|谁|多少|几|是不是|是否|能不能|可不可以|有没有|会不会|要不要|该不该|现在怎么)|"
    r"有(?:什么|哪些|没有)|哪(?:个|些|里|种)|多少|是不是|是否|能不能|能否|会不会|要不要|怎么(?:样|办|回事|用|做|改|弄)|为什么", re.I)
_ACTION = re.compile(
    r"^(?:(?:那|那么|然后|现在|接着|再|先|另外|还有|顺便|好的?|行|嗯|ok|正好|赶紧|快|你|请|麻烦|给我|帮我|那你|你就|你再|你先|你给我|你帮我|继续|重新|把|去)[，,、\s]*)*"
    r"(?:看(?:看|下|一下|一看)|检查|查(?:一下|下|查|找)|搜|找(?:找|一下|下)|研究|分析|调研|核对|核实|审查|审计|排查|测试|试(?:试|一下|下)|"
    r"继续|接着|重(?:新|做|写|试|跑|来)|处理|修复|修(?:一下|下)|优化|完善|整理|梳理|总结|汇总|执行|开始|停(?:下|止)|写(?:一|个|出|下|份)|画|生成|做(?:一|个|下|出)|"
    r"发(?:布|我|给)|给我|帮我|告诉我|说(?:说|一下|下)|讲(?:讲|一下|下)|解释|列(?:一|个|出|下)|打开|删(?:除|掉|了)|提交|部署|更新|沉淀|"
    r"(?:please|check|look|continue|go on|go ahead|fix|review|run|try|show|tell|write|find|search|explain|summarize)\b)", re.I)
# "you" plus something to do, wherever it stands in the sentence.
_ASK_ANYWHERE = re.compile(
    r"你.{0,6}(?:看看|看一下|看下|检查|查一下|查查|研究|分析|调研|优化|修复|处理|整理|梳理|改(?:一下|下|改)|想(?:想|办法|个办法)|搞)|"
    r"(?:给我|帮我|让你|麻烦你|请你).{0,30}(?:写|画|做|查|找|看|列|整理|改|出|弄|生成|优化|检查|处理|搞|发)|"
    r"(?:沉淀|整理|提炼|更新|提交|同步|发布|上传).{0,4}(?:到|进)")
_FILLER = re.compile(
    r"^(?:好的?|行|嗯+|哦|可以(?:可以)?|对(?:对)?|是的?|谢谢|辛苦了?|ok(?:ay)?|yes|no|thanks?|明白(?:了)?|知道了|快点?|加油|就这样|举一反三|[\d一二三四五六七八九十]{1,3})[呀啊吧了哈]*$", re.I)
_TAIL = re.compile(r"^(?:包括|比如|例如|等等|以及|无论|尤其是里面)")
_NUMBERED = re.compile(r"(?m)^\s*(?:\d{1,2}[.、）)]|[-*•]|[（(][a-z\d][)）])\s*\S")
# The extractor's own paraphrase, when there is one, may know better than the wording does.
_GIST_KEEPS = re.compile(
    r"规则|决定|选择|确定|同意|批准|纠正|更正|今后|以后|长期|偏好|原则|不要|不得|禁止|必须|不再|认为|事实|计划|定为|采用|改为|有效|现行|约束|标准")

# The extractor often says so outright: "a one-off instruction for this draft".
_GIST_ONE_SHOT = re.compile(r"一次性(?:的)?(?:指令|要求|请求|操作|任务|修改|询问|提问)|\bone-off (?:instruction|request)\b", re.I)
_GIST_DENIES = re.compile(r"(?:不(?:代表|构成|属于|作为|推断|推定|视为|应|能|宜|得(?:推|视))|未(?:说明|表明|构成)|并?非)[^，。；）)]*")


def _sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.findall(r"[^。！!？?；;\n]+[。！!？?；;]*", text) if re.search(r"\w", p)]
    # "Including X and Y." only finishes the sentence before it.
    return [p for i, p in enumerate(parts) if not (i and _TAIL.match(p))]


def _told(sentence: str) -> int:
    """How many characters of the sentence neither ask nor instruct: what it tells besides the request."""
    clauses = [c.strip() for c in re.split(r"[，,、：:。！!？?；;]", sentence)]
    return sum(len(c) for c in clauses if not (_TAIL.match(c) or _ACTION.match(c) or _QUESTION.search(c) or _ASK_ANYWHERE.search(c) or _FILLER.match(c)))


def _asks_or_acts(sentence: str) -> bool:
    bare = sentence.rstrip("。！!；;，,呀啊哈 ")
    if _FILLER.match(bare.rstrip("？? ")) or _QUESTION.search(bare) or _ASK_ANYWHERE.search(bare):
        return True
    clauses = [c.strip() for c in re.split(r"[，,、]", bare) if re.search(r"\w", c)]
    return any(_ACTION.match(c) for c in clauses)


def classify(text: object, gist: object = None) -> str | None:
    """``one_shot_request``, ``standing_instruction``, or None when it is neither for certain."""
    body = _WRAPPER.sub("", str(text or "")).strip()
    if not body or _OTHER_SPEAKER.search(body):
        return None
    quoted = body != str(text or "").strip()
    if _STANDING.search(body):
        sentences = _sentences(body)
        asks = bool(sentences) and all(_QUESTION.search(s) for s in sentences)
        clear = _STANDING_CLEAR.search(body) and len(body) <= MAX_CHARS
        return STANDING if clear and not asks and not quoted else None
    said = _GIST_DENIES.sub("", gist) if isinstance(gist, str) else ""
    if _GIST_ONE_SHOT.search(said) and len(body) <= MAX_CHARS and not _LITERAL.search(body) and not _GIST_KEEPS.search(said):
        return ONE_SHOT
    if len(body) > MAX_CHARS or _KEEP.search(body) or _LITERAL.search(body) or len(_NUMBERED.findall(body)) > 1:
        return None
    if _GIST_KEEPS.search(said):
        return None
    if _told(body) > MAX_TOLD_CHARS:
        return None
    sentences = _sentences(body)
    return ONE_SHOT if sentences and all(_asks_or_acts(s) for s in sentences) else None
