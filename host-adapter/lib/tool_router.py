"""EP 7.0 T2 内部路由器：一句话提问 -> 查哪几类来源、单点还是查全。

只用确定性规则和钩子已有的信号，不调模型：
- ``system_probe.plan_history``：钩子 memory_route 判定的本体（状态服务 /api/guidance/memory-check 也是调它），
  给出 recall / research / get_preference / multi_route / live_audit / skip 与记忆禁令；
- ``memory_turn_check.process_memory_route_hint``：过程经验（Agent 过去怎么做）信号；
- ``lib.coverage_intent.detect``：时间段盘点、"哪个会话谈过 X"的查全契约；
- 本模块补的几组字面信号：纪要、知识库、偏好、过程排障、个人记录、字面原话。

取向（用户定的）：路由器是默认值不是笼子。
1. 调用方显式给了 kinds / mode / exhaustive，一律照办，路由器只补"它没说的"部分；
2. 拿不准时多查几类并合并（宁多勿漏），不是挑一类；"事实"一类除非调用方明确排除，总是在内；
3. 主路径零返回时，按 T1 实测的"先空后换"样本自动并查邻近路径（fallback_kinds），调用方可用显式 kinds 关掉。

关闭开关（机制登记 tool_router）：EVOLVING_PROFILE_TOOL_ROUTER_MODE=all —— 不做判别，
未指定 kinds 时五类主来源全查（只保留记忆禁令这一条硬约束）。
"""
from __future__ import annotations

import os
import re
from typing import Any

ROUTER_VERSION = "tool-router.v1"
MAIN_KINDS = ("fact", "preference", "process", "kb", "scenario")
AUX_KINDS = ("catalog", "record", "rag")
ALL_KINDS = MAIN_KINDS + AUX_KINDS
# 事实类的几种取法：单点召回、深度研究、字面原话、全量盘点（SQL 扫描）
FACT_MODES = ("point", "research", "literal", "inventory")
KIND_ALIASES = {
    "facts": "fact", "memory": "fact", "history": "fact", "user_memory": "fact", "bank": "fact",
    "preferences": "preference", "pref": "preference", "guidance": "preference",
    "process_memory": "process", "agent_process": "process", "experience": "process", "agent": "process",
    "knowledge": "kb", "knowledge_base": "kb", "wiki": "kb",
    "scenarios": "scenario", "summary": "scenario", "summaries": "scenario", "session": "scenario", "episode": "scenario",
    "topics": "catalog", "topic": "catalog", "personal_record": "record", "records": "record", "external_rag": "rag",
}
ROUTER_MODE_ENV = "EVOLVING_PROFILE_TOOL_ROUTER_MODE"

# ---- 本模块补的字面信号（都只做"加一类"，从不排除）
_SCENARIO = re.compile(
    r"哪个(?:对话|会话|线程|窗口)|哪次(?:对话|会话|讨论)|在哪(?:个|次)?(?:对话|会话)里|(?:聊|谈|讨论|说)过|"
    r"来龙去脉|前因后果|经过|演变|怎么变|变化|最终(?:定|结论|状态|版本)|后来(?:怎么|定|改)|当时(?:怎么|为什么|是)|"
    r"阶段|进展|复盘|纪要|那次")
_KB = re.compile(
    r"知识库|方法论|说明书|操作手册|手册|规范|最佳实践|原子规则|规则卡|wiki|kb[-_]|沉淀|SOP|模板|经验库|通则", re.I)
_PREFERENCE = re.compile(
    r"偏好|习惯|喜欢|不喜欢|讨厌|风格|口吻|语气|格式|版式|排版|命名|规范|讲究|硬性要求|要求是|怎么称呼|"
    r"按我的|照我的|我一般|我通常|该怎么(?:给我|跟我|和我)|怎么(?:给我|跟我|和我)(?:讲|说|解释|汇报)|"
    # 协作约定类的泛化说法（"要不要、注意什么、看重什么、什么时候才"）：偏好查询便宜，宁多勿漏
    r"要不要|该不该|能不能(?:让你|替我|帮我)|注意什么|要注意|看重|在意|原则|要求|标准是|"
    r"怎么(?:组织|安排|分|选|写|排)|该(?:怎么|如何)|什么时候(?:才|该|可以)|"
    r"我(?:对|让你|给你|想|强调|提过|说过|要你)")
_PROCESS = re.compile(
    r"怎么(?:修|解决|处理|排查|绕过|恢复)的?|怎么回事|为什么(?:慢|卡|失败|报错|起不来|不生效)|起不来|"
    r"报错|故障|排查|踩坑|坑|bug|修复|回归|失败|超时|崩溃|卡住|不生效|没生效|调试|"
    r"之前(?:怎么|如何)(?:做|执行|跑)|过去(?:怎么|如何)|流程|行不行|为什么(?:没|不|换|改|从)|查出", re.I)
_RECORD = re.compile(r"车牌|身份证|证件号|手机号|电话号|电话|住址|地址|生日|出生|账号|银行卡|护照|社保|学号|工号")
_LITERAL = re.compile(r"原话|原文|逐字|字面|一字不差|怎么说的|原句")
_QUOTED = re.compile(r"[“\"「『]([^”\"」』]{1,80})[”\"」』]")
_EXHAUSTIVE = re.compile(r"全部|所有|列出|盘点|一共|总共|多少次|哪些|清单|汇总|统计|完整|查全|都做了|分别")


def normalize_kinds(value) -> list[str] | None:
    """调用方给的 kinds：字符串或数组，别名归一；未知名字报调用契约错误。None 表示未指定。"""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, str):
        value = [part for part in re.split(r"[,\s，、]+", value) if part]
    if not isinstance(value, (list, tuple)):
        raise ValueError("kinds must be an array of: " + ", ".join(ALL_KINDS))
    out = []
    for item in value:
        name = KIND_ALIASES.get(str(item).strip().lower(), str(item).strip().lower())
        if name == "all":
            out.extend(MAIN_KINDS)
            continue
        if name not in ALL_KINDS:
            raise ValueError("kinds must be an array of: " + ", ".join(ALL_KINDS) + f" (got {str(item)[:40]!r})")
        out.append(name)
    return list(dict.fromkeys(out))


def _safe(fn, *args, default=None):
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 — 信号源不可用只是少一个提示，不影响路由
        return default


def hook_signals(query: str) -> dict[str, Any]:
    """复用钩子的判定；三处信号源任一不可用都只是少一个提示。"""
    from system_probe import plan_history  # 钩子 memory_route 的本体
    from memory_turn_check import process_memory_route_hint
    from lib.coverage_intent import detect as coverage_detect
    plan = _safe(plan_history, query, default={}) or {}
    process = _safe(process_memory_route_hint, query, default={}) or {}
    coverage = _safe(coverage_detect, query, default=None)
    return {"plan": plan, "process": process, "coverage": coverage}


def _router_mode(env=None) -> str:
    value = str((env if env is not None else os.environ).get(ROUTER_MODE_ENV) or "auto").strip().lower()
    return value if value in {"auto", "all"} else "auto"


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception:  # noqa: BLE001
        pass


def route(query: str = "", *, kinds=None, mode: str | None = None, exhaustive: bool | None = None,
          time_range: dict | None = None, terms: list | None = None, scope=None,
          signals: dict | None = None, env=None) -> dict[str, Any]:
    """返回查询计划。

    kinds: 最终要查的来源类；fact_modes: 事实类用哪几种取法；process_mode: point|research；
    depth: point|exhaustive；fallback_kinds: 主路径全空时并查的邻近类；reasons: 每一类为什么在内；
    explicit: 调用方显式指定了哪些维度；uncertain: 信号弱/互相矛盾时为真（此时已多查几类）。
    """
    query = str(query or "")
    explicit_kinds = normalize_kinds(kinds)
    if isinstance(scope, str) and scope.strip():
        scope_kinds = normalize_kinds(scope)
        explicit_kinds = list(dict.fromkeys((explicit_kinds or []) + (scope_kinds or [])))
    if mode is not None and mode not in FACT_MODES:
        raise ValueError("mode must be one of: " + ", ".join(FACT_MODES))
    explicit = {"kinds": explicit_kinds is not None, "mode": mode is not None,
                "exhaustive": exhaustive is not None, "time_range": bool(time_range), "terms": bool(terms)}
    sig = signals if signals is not None else hook_signals(query) if query.strip() else {"plan": {}, "process": {}, "coverage": None}
    plan, process, coverage = sig.get("plan") or {}, sig.get("process") or {}, sig.get("coverage")
    route_name = plan.get("recommended_route")
    policy = plan.get("memory_policy") or {}
    history_forbidden = policy.get("history_allowed") is False
    preference_forbidden = policy.get("guidance_memory_policy") == "forbidden"
    reasons: dict[str, list[str]] = {}

    def add(kind, why):
        reasons.setdefault(kind, []).append(why)

    router_mode = _router_mode(env)
    if explicit_kinds is not None:
        for kind in explicit_kinds:
            add(kind, "调用方显式指定")
    elif router_mode == "all":
        for kind in MAIN_KINDS:
            add(kind, f"{ROUTER_MODE_ENV}=all：不做判别，主来源全查")
    else:
        add("fact", "事实是通用历史通道，未被显式排除时总在内")
        if route_name == "get_preference" or _PREFERENCE.search(query):
            add("preference", "钩子判定为偏好询问" if route_name == "get_preference" else "提问含偏好/格式/习惯信号")
        if process.get("required") or route_name == "multi_route" or _PROCESS.search(query):
            add("process", "钩子判定为 Agent 过程经验" if process.get("required") else
                "历史成因与执行过程并查（multi_route）" if route_name == "multi_route" else "提问含排障/修复/执行过程信号")
        if _SCENARIO.search(query) or (coverage or {}).get("locator"):
            add("scenario", "提问在找某次会话或来龙去脉、阶段演变")
        if _KB.search(query):
            add("kb", "提问含知识库/方法论/规范信号")
        if _RECORD.search(query):
            add("record", "提问含个人结构化记录信号（证件、号码、地址等）")
    if explicit_kinds is None and history_forbidden:
        for kind in ("fact", "process", "scenario", "record"):
            if kind in reasons:
                reasons.pop(kind)
        reasons.setdefault("_blocked", []).append("用户禁止读取历史记忆（memory_policy）")
    if explicit_kinds is None and preference_forbidden and "preference" in reasons:
        reasons.pop("preference")
        reasons.setdefault("_blocked", []).append("用户禁止使用偏好（memory_policy）")
    blocked = reasons.pop("_blocked", [])

    # ---- 单点还是查全
    if exhaustive is not None:
        depth = "exhaustive" if exhaustive else "point"
    elif coverage or route_name == "research" or plan.get("history_dependency") == "complex" or _EXHAUSTIVE.search(query):
        depth = "exhaustive"
    else:
        depth = "point"

    # ---- 事实类的取法
    fact_modes: list[str] = []
    window = None
    if isinstance(time_range, dict) and (time_range.get("start") or time_range.get("end")):
        window = {"start": time_range.get("start"), "end": time_range.get("end"), "source": "explicit"}
    elif coverage and coverage.get("window"):
        window = {**coverage["window"], "source": "coverage_intent"}
    if "fact" in reasons:
        if mode:
            fact_modes = [mode]
        else:
            fact_modes = ["research" if depth == "exhaustive" else "point"]
            if depth == "exhaustive" and window:
                fact_modes.append("inventory")
            if terms:
                fact_modes.append("literal")
            elif _LITERAL.search(query) and _QUOTED.search(query):
                fact_modes.append("literal")
    elif terms and explicit_kinds is None:
        fact_modes = ["literal"]
        add("fact", "调用方给了字面短语 terms")
    process_mode = "research" if depth == "exhaustive" or (process.get("primary_tool") == "agent_research") else "point"

    # ---- 主路径全空时的邻近并查（T1 4.1：召回<->纪要<->字面、个人记录->字面）
    fallback: list[str] = []
    if explicit_kinds is None and router_mode == "auto" and not history_forbidden:
        for kind in ("scenario", "process"):
            if kind not in reasons:
                fallback.append(kind)
    uncertain = explicit_kinds is None and router_mode == "auto" and len(reasons) <= 1 and route_name in {None, "recall", "agent_decides", "skip", "unknown"}
    literal_terms = [str(t) for t in terms] if terms else [m.group(1).strip() for m in _QUOTED.finditer(query)][:8]
    # 回退字面检索用钩子已抽好的焦点词（不另造分词），最多 4 个
    fallback_terms = [str(t) for t in (plan.get("focus_terms") or []) if str(t).strip()][:4]
    ordered = [kind for kind in ALL_KINDS if kind in reasons]
    if explicit_kinds is None:  # 调用方没指定来源时才是路由在做判断；没收窄（主来源全查）就算没改变
        _fire("tool_router", not set(MAIN_KINDS) <= set(ordered))
    return {
        "router": ROUTER_VERSION, "router_mode": router_mode, "kinds": ordered, "depth": depth,
        "fact_modes": list(dict.fromkeys(fact_modes)), "process_mode": process_mode,
        "time_window": window, "literal_terms": literal_terms,
        "fallback_kinds": fallback, "fallback_literal_terms": fallback_terms if (explicit_kinds is None and "fact" in reasons and "literal" not in fact_modes) else [],
        "fallback_trigger": "主路径零返回（定位条目不算）时，并查 fallback_kinds 与字面检索",
        "reasons": reasons, "blocked": blocked, "explicit": explicit, "uncertain": uncertain,
        "hook_route": route_name, "hook_history_dependency": plan.get("history_dependency"),
        "boundary": "路由是默认值不是笼子：调用方显式给 kinds/mode/exhaustive 时以显式为准；路由结论不是事实或覆盖判断。",
    }
