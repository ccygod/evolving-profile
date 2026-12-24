"""盘点类提问的"枚举加对账"（D8）。

问题：user_research 与 user_recall 走同一个 evidence_workspace.search，对上游只发一次语义召回，
上游按 token 预算只给 50–60 条；"列出全部某类事项"这类问题没有任何全量通道，漏项只能靠运气。

做法：识别盘点意图后，除语义检索外并行走两条全量通道，与语义结果合并去重，返回里带 coverage：
  1. memory_units 通道：ep_exhaustive_search 的同一实现（lib/exhaustive_query.exhaustive_search），
     按题面里的对象词全量取 total_matched，只取第一页紧凑行，其余用 next_offset 翻页；
  2. 实体通道：与对象词共现的实体名清单（名称加出现次数），一行给出，体积很小。
两条通道都默认隐藏已被取代的记忆（superseded_by_id 非空），include_superseded=true 时不隐藏。
紧凑行：编号、日期、首句（最多 COMPACT_CHARS 字），不给长正文；要原文用 read_source。

本模块不改 recall / coverage_intent，只读调用它们的公开函数；数据库只读。
开关：EP_RESEARCH_INVENTORY_RECONCILE（1 开 / 0 关），缺省值见 DEFAULT_ENABLED。
"""
from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

try:  # 作为 lib 包成员加载
    from . import coverage_intent, ep_time
    from .quiet_failures import note as _note_quiet
except ImportError:  # 作为顶层模块加载（测试）
    import coverage_intent  # type: ignore
    import ep_time  # type: ignore
    from quiet_failures import note as _note_quiet  # type: ignore

SWITCH_ENV = "EP_RESEARCH_INVENTORY_RECONCILE"
DEFAULT_ENABLED = True  # 按开发集评测定：总命中不降、盘点题漏项明显减少、P90 延迟约 1.3 倍（D8 报告）
# 默认页的体积与召回折中（MCP 适配器统一接线时按盘点 20 题重放定：实体名清单每个名字约 10 字、贡献大部分额外命中，
# 记忆行每条约 150 字、贡献少；默认页 40 条 80 字记忆行加 600 个实体名，在命中与宿主可见体积（p50 约为纯语义的 1.4 倍）之间折中）
UNIT_PAGE = 40             # 默认页最多放多少条记忆行；其余用 coverage.next_offset / page_with 翻页
PAGE_WITH_LIMIT = 100      # 交给 ep_exhaustive_search 翻页时建议的每页条数
UNIT_MAX_CHARS = 60000
ENTITY_LIMIT = 600         # 实体清单最多多少个名字
COMPACT_CHARS = 80         # 枚举行的首句上限
OUTPUT_BUDGET_CHARS = 20000  # 枚举追加部分（记忆行加实体清单）的字符上限；调用方可用 max_output_chars 收紧
SEMANTIC_COMPACT_CHARS = 200
SUPERSEDE_UNKNOWN_NOTE = "取代状态未核对（取代检查失败），可能是已被取代的旧值"
MIN_TERM_MATCHES = 3       # 对象词在库里命中少于这个数，换成更短的片段再试
CHANNEL_TIMEOUT = 45

# 盘点意图：复用覆盖意图模块的 INVENTORY 词表（只读），再补它没有的问法。
_EXTRA_INVENTORY = re.compile(r"哪些|有哪几|一共(有)?(多少|几)|总共(有)?(多少|几)|共有(多少|几)|有几(个|种|家|所|类|项)|分别(是|有)|都有谁|都有什么|涉及过|接触过哪")

_STOP = re.compile(
    r"我们|我|你们|你|用过|接触过|评估或|评估|讨论过|发布过|涉及过|做过|常处理|平时|常|对比或调研过|调研过|对比|会经过|经过|"
    r"有哪些|有哪几|哪些|哪个|各个|每个|所有|全部|一共|总共|多少|列出|罗列|盘点|梳理|汇总|分别|本机|系统里|系统|"
    r"的|和|或|及|与|在|里|方向|用|做|处理|会|是|有|都|吗|呢|请|帮|给|下|并|将|了|过"
)
# 对象词到实体类别的粗映射：只用来缩小实体通道，不替模型判断；映射不到就不限类别。
_CATEGORY_HINTS = {
    "location": re.compile(r"城市|地区|地点|省份|国家"),
    "client_org": re.compile(r"高校|学校|大学|学院|公司|客户|机构|单位|服务商|厂商"),
    "product_tech": re.compile(r"工具|软件|模型|平台|数据库|向量库|语言|宿主|智能体|版本|系统|框架|机制|服务|端口|协议|格式"),
    "person": re.compile(r"职务|人员|老师|领导|同事|联系人"),
}


# 名字里最常见、单独拿来查等于没查的词；题面里有更具体的名字时不用它们。
_GENERIC_NAMES = frozenset(
    "项目 时间 方案 学校 大学 学院 天津 北京 公司 客户 老师 工作 内容 系统 会话 对话 文件 文档 资料 材料 记录 用户 助手 信息 问题 需求 数据 "
    "平台 工具 软件 模型 课程 培训 合同 会议 领导 人员 单位 机构 城市 地区 产品 服务 时间线 学生 教师 高校 任务 进展 情况 报告 汇报 "
    "assistant user".split())
_NAME_KEEP = 6
# 未分类的实体按名字的样子归类：分类表是一次性写入的，新实体不在里面。
_ORG_NAME = r"(大学|学院|学校|中学|小学|公司|集团|医院|研究院|研究所|实验室|中心|协会|局|委员会|银行)$"
_PERSON_NAME = r"^[\u4e00-\u9fff]{1,3}(老师|总|院长|主任|校长|处长|书记|教授|经理|博士|科长|局长|会长)$"


def enabled(env: dict | None = None) -> bool:
    raw = (os.environ if env is None else env).get(SWITCH_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ENABLED
    return str(raw).strip().casefold() in {"1", "true", "on", "yes"}


def is_inventory_question(question: str) -> bool:
    """题面是不是在要一个集合（全部、所有、哪些、列出、一共多少）。"""
    text = " ".join(str(question or "").split())
    if not text:
        return False
    return bool(coverage_intent.INVENTORY.search(text) or _EXTRA_INVENTORY.search(text))


def question_terms(question: str, count_fn: Callable[[str], int] | None = None) -> list[str]:
    """从题面取对象词：去掉盘点问法后按空白与虚词切开；某个词在库里命中太少时，换成 2 字片段。"""
    pieces = [p for p in re.split(r"\s+", _STOP.sub(" ", str(question or ""))) if len(p) >= 2]
    terms: list[str] = []
    for piece in pieces:
        if count_fn is None or count_fn(piece) >= MIN_TERM_MATCHES:
            terms.append(piece)
            continue
        for i in range(0, len(piece) - 1, 2):
            sub = piece[i:i + 2]
            if count_fn(sub) >= MIN_TERM_MATCHES:
                terms.append(sub)
    return list(dict.fromkeys(terms))[:8]


def pick_names(question: str, names: list[str]) -> list[str]:
    """题面里出现的实体名，取最长、互不重叠、够具体的几个；同一处的短名（"城建大学"）让给长名。"""
    text = str(question or "").casefold()
    taken: list[tuple[int, int]] = []
    chosen: list[str] = []
    for name in sorted({n.strip() for n in names if n and n.strip()}, key=lambda n: (-len(n), n)):
        low = name.casefold()
        if low in _GENERIC_NAMES or len(low) < 2:
            continue
        at = text.find(low)
        while at >= 0:
            end = at + len(low)
            # 英文名要整词："ep" 不能从 "keep" 里取出来
            inside = low.isascii() and ((at and text[at - 1].isascii() and text[at - 1].isalnum())
                                        or (end < len(text) and text[end].isascii() and text[end].isalnum()))
            if not inside and all(end <= a or at >= b for a, b in taken):
                taken.append((at, end))
                chosen.append(name)
                break
            at = text.find(low, at + 1)
    longer = [n for n in chosen if len(n) >= 3]
    return (longer or chosen)[:_NAME_KEEP]


def without_window(question: str, window: dict | None) -> str:
    expression = str((window or {}).get("expression") or "")
    return str(question or "").replace(expression, " ") if expression else str(question or "")


def entity_categories(question: str) -> list[str]:
    return [name for name, pattern in _CATEGORY_HINTS.items() if pattern.search(question or "")]


def compact_text(text: Any, limit: int = COMPACT_CHARS) -> str:
    """首句（或前 limit 字）；折叠空白。"""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    stop = max(cut.rfind(mark) for mark in ("。", "！", "？", "；", ". ", "\n"))
    return (cut[: stop + 1] if stop >= limit // 2 else cut).rstrip() + "…"


def _dedupe_key(row: dict) -> str:
    return re.sub(r"\s+", "", compact_text(_row_text(row), COMPACT_CHARS)).casefold()


def _day(value: Any) -> str | None:
    return ep_time.day_of(value) or str(value)[:10] if value else None


# ------------------------------------------------------------------ 数据库通道（只读）

def _connect():
    import sys
    from pathlib import Path
    events = Path(os.environ.get("EVOLVING_PROFILE_HOME") or Path.home() / ".evolving-profile") / "events"
    if str(events) not in sys.path:
        sys.path.insert(0, str(events))
    import envelope  # type: ignore
    conn = envelope.connect(connect_timeout=5, statement_timeout_ms=20000)
    with conn.cursor() as cur:
        cur.execute("SET default_transaction_read_only = on")
    return conn


def _like(term: str) -> str:
    try:
        from .exhaustive_query import like_pattern  # type: ignore
    except ImportError:
        from exhaustive_query import like_pattern  # type: ignore
    return like_pattern(term)


def sql_count_term(bank_id: str) -> Callable[[str], int]:
    conn = _connect()
    cache: dict[str, int] = {}

    def count(term: str) -> int:
        if term not in cache:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.memory_units WHERE bank_id=%s AND superseded_by_id IS NULL "
                            "AND text ILIKE %s", (bank_id, _like(term)))
                cache[term] = int(cur.fetchone()[0])
        return cache[term]

    count.close = conn.close  # type: ignore[attr-defined]
    return count


def sql_names_in(bank_id: str, question: str) -> list[str]:
    """题面里原样出现的实体名（两万多个名字里找，几毫秒）。"""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT canonical_name FROM public.entities WHERE bank_id = %s AND length(canonical_name) BETWEEN 2 AND 60 "
                        "AND mention_count >= 2 AND strpos(lower(%s), lower(canonical_name)) > 0 "
                        "ORDER BY length(canonical_name) DESC LIMIT 60", (bank_id, str(question or "")[:600]))
            return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def _window_clause(window: dict | None) -> tuple[str, list[Any]]:
    """与 ep_exhaustive_search 的 start_date/end_date 同一口径（北京时间整天）。"""
    if not window:
        return "", []
    try:
        from .exhaustive_query import MU_TIME_COLS, _parse_date  # type: ignore
    except ImportError:
        from exhaustive_query import MU_TIME_COLS, _parse_date  # type: ignore
    column = MU_TIME_COLS["either"]
    return (f" AND {column} >= %s AND {column} <= %s",
            [_parse_date(window["start"]), _parse_date(window["end"], end_of_day=True)])


def sql_entity_rollup(bank_id: str, terms: list[str], categories: list[str], include_superseded: bool,
                      limit: int = ENTITY_LIMIT, window: dict | None = None) -> dict:
    """与对象词共现的实体名（按出现的记忆条数排序）。total 是满足条件的实体总数；unclassified 是没有类别、
    名字也看不出类别的共现实体数——大于 0 时按类别给的清单不能当作已查全。"""
    where, params = "mu.bank_id = %s", [bank_id]
    if terms:
        where += " AND (" + " OR ".join(["mu.text ILIKE %s"] * len(terms)) + ")"
        params += [_like(t) for t in terms]
    if not include_superseded:
        where += " AND mu.superseded_by_id IS NULL"
    span, span_params = _window_clause(window)
    where, params = where + span, params + span_params
    join_cls = ""
    unclassified = 0
    if categories:
        join_cls = "LEFT JOIN ep_events.entity_classifications ec ON ec.entity_id = e.id AND ec.bank_id = mu.bank_id"
        looks = {"client_org": _ORG_NAME, "person": _PERSON_NAME}
        shapes = [looks[c] for c in categories if c in looks]
        guess = " OR ".join(["e.canonical_name ~ %s"] * len(shapes)) or "false"
        conn = _connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(DISTINCT e.id) FROM public.memory_units mu JOIN public.unit_entities ue ON ue.unit_id = mu.id "
                            f"JOIN public.entities e ON e.id = ue.entity_id {join_cls} WHERE {where} AND ec.category IS NULL AND NOT ({guess})",
                            params + shapes)
                unclassified = int(cur.fetchone()[0])
        finally:
            conn.close()
        where += f" AND (ec.category = ANY(%s) OR (ec.category IS NULL AND ({guess})))"
        params = params + [categories] + shapes
    base = ("FROM public.memory_units mu JOIN public.unit_entities ue ON ue.unit_id = mu.id "
            "JOIN public.entities e ON e.id = ue.entity_id " + join_cls + " WHERE " + where)
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(DISTINCT e.id) " + base, params)
            total = int(cur.fetchone()[0])
            cur.execute("SELECT e.canonical_name, COUNT(DISTINCT mu.id) AS c " + base +
                        " GROUP BY e.canonical_name ORDER BY c DESC, e.canonical_name LIMIT %s", params + [limit])
            rows = [(r[0], int(r[1])) for r in cur.fetchall()]
    finally:
        conn.close()
    return {"total": total, "names": rows, "unclassified": unclassified}


def sql_superseded_ids(ids: list[str]) -> set[str]:
    if not ids:
        return set()
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id::text FROM public.memory_units WHERE id = ANY(%s::uuid[]) AND superseded_by_id IS NOT NULL",
                        (ids,))
            return {r[0] for r in cur.fetchall()}
    finally:
        conn.close()


UNITS_BACKEND_ENV = "EP_RESEARCH_INVENTORY_UNITS_BACKEND"  # fast（默认）| exhaustive
_ITEM_TEXT = 200


def sql_units_page(bank_id: str, terms: list[str], *, offset: int = 0, limit: int = UNIT_PAGE, match_mode: str = "any",
                   window: dict | None = None) -> dict:
    """ep_exhaustive_search 的 memory_units 分区的同一匹配与排序（同一个 _keyword_clause、同一个时间列、按时间倒序），
    只跑这一个分区：整支工具要多扫工作台账与摘要，单次 6–17 秒，盘点包装里放不起。offset 与整支工具逐条一致，
    所以 coverage.next_offset 可直接交给 ep_exhaustive_search 翻页。已取代的行在这里不剔除（剔除在合并时做，计数不乱）。"""
    try:
        from .exhaustive_query import _keyword_clause, MU_TIME_COLS, mu_order_by  # type: ignore
    except ImportError:
        from exhaustive_query import _keyword_clause, MU_TIME_COLS, mu_order_by  # type: ignore
    kw_sql, kw_params = _keyword_clause(["mu.text", "mu.context"], terms, cjk_vector_col="mu.search_vector_cjk_v1", match_mode=match_mode)
    where = "mu.bank_id = %s" + (" AND " + kw_sql if kw_sql else "")
    params: list[Any] = [bank_id, *kw_params]
    span, span_params = _window_clause(window)
    where, params = where + span, params + span_params
    time_col = MU_TIME_COLS["either"]
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM public.memory_units mu WHERE {where}", params)
            total = int(cur.fetchone()[0])
            cur.execute(
                f"SELECT mu.id::text, mu.fact_type, ({time_col} AT TIME ZONE 'Asia/Shanghai')::text, "
                f"(mu.mentioned_at AT TIME ZONE 'Asia/Shanghai')::text, LEFT(mu.text, %s) "
                f"FROM public.memory_units mu WHERE {where} ORDER BY {mu_order_by(time_col)} LIMIT %s OFFSET %s",
                [_ITEM_TEXT] + params + [limit, offset])
            items = [{"id": r[0], "fact_type": r[1], "effective_at": r[2], "mentioned_at": r[3], "text": r[4]} for r in cur.fetchall()]
    finally:
        conn.close()
    nxt = offset + len(items)
    return {"total_matched": total, "returned": len(items), "offset": offset, "has_more": nxt < total,
            "next_offset": nxt if nxt < total else None, "items": items}


def exhaustive_units(bank_id: str, terms: list[str], *, offset: int = 0, limit: int = UNIT_PAGE,
                     match_mode: str = "any", search_fn: Callable[..., dict] | None = None, env: dict | None = None,
                     window: dict | None = None) -> dict:
    """memory_units 全量通道。默认走 sql_units_page（与 ep_exhaustive_search 同匹配同排序）；
    EP_RESEARCH_INVENTORY_UNITS_BACKEND=exhaustive 或显式传 search_fn 时直接调 ep_exhaustive_search 的实现。"""
    backend = str((os.environ if env is None else env).get(UNITS_BACKEND_ENV) or "fast").strip().casefold()
    if search_fn is None and backend != "exhaustive":
        return sql_units_page(bank_id, terms, offset=offset, limit=limit, match_mode=match_mode, window=window)
    if search_fn is None:
        try:
            from .exhaustive_query import exhaustive_search as search_fn  # type: ignore
        except ImportError:
            from exhaustive_query import exhaustive_search as search_fn  # type: ignore
    result = search_fn(bank_id=bank_id, keywords=terms, sections=["memory_units"], include_summaries=False,
                       limit=limit, offset=offset, match_mode=match_mode, group_by="month",
                       max_output_chars=UNIT_MAX_CHARS,
                       **({"start_date": window["start"], "end_date": window["end"]} if window else {}))
    return result.get("memory_units") or {}


# ------------------------------------------------------------------ 合并与对账

def _row_text(row: dict) -> str:
    return str(row.get("text") or row.get("preview") or row.get("snippet") or "")


def compact_line(index: int, day: str | None, text: Any, limit: int) -> str:
    """紧凑行正文：编号、日期、首句。宿主投影只保留 id/text/mentioned_at 等固定字段，所以编号和日期写进 text。"""
    return f"#{index} {day or '----------'} {compact_text(text, limit)}"


def compact_semantic_row(row: dict, index: int, limit: int = SEMANTIC_COMPACT_CHARS) -> dict:
    """语义行压成紧凑行：保留标识、日期、置信度，正文只留首句。"""
    day = _day(row.get("mentioned_at") or row.get("occurred_start"))
    keep = {"id": row.get("id"), "text": compact_line(index, day, _row_text(row), limit)}
    # 日期已写进 text（"#编号 日期 首句"），mentioned_at/type 不再逐行重复（宿主投影后每行约 50 字）
    for key in ("confidence", "document_id", "state", "source_authority", "lifecycle"):
        if row.get(key) is not None:
            keep[key] = row[key]
    return keep


def build_coverage(*, terms: list[str], categories: list[str], semantic_returned: int, semantic_discovered: Any,
                   units: dict | None, units_error: str | None, hidden_superseded: int, units_added: int,
                   units_overlap: int, entities: dict | None, entities_error: str | None,
                   include_superseded: bool, page_limit: int, supersede_error: str | None = None,
                   semantic_compacted: int = 0, window: dict | None = None) -> dict:
    """supersede_error：取代检查失败时的原因。此时枚举行照样给（宁多勿漏），但逐行标"取代状态未核对"，
    通道标 error 与未完成，顶层 superseded_hidden=false、superseded_status=unknown，不带"已核对"标记送出。"""
    channels = []
    incomplete = []
    next_offset = None
    if units is not None:
        total = int(units.get("total_matched") or 0)
        returned = int(units.get("returned") or 0)
        nxt = units.get("next_offset")
        complete = nxt is None
        channel = {"name": "memory_units", "implementation": "ep_exhaustive_search", "terms": terms, "total_matched": total,
                   "fetched": returned, "hidden_superseded": hidden_superseded, "added_to_result": units_added,
                   "already_in_semantic": units_overlap, "complete": complete and not supersede_error,
                   "next_offset": nxt}
        if supersede_error:
            channel["error"] = supersede_error
            channel["superseded_status"] = "unknown"
        channels.append(channel)
        if supersede_error and complete:
            incomplete.append("memory_units")
        if not complete:
            incomplete.append("memory_units")
            next_offset = nxt
    else:
        channels.append({"name": "memory_units", "implementation": "ep_exhaustive_search", "terms": terms, "complete": False,
                         "error": units_error or "not_run"})
        incomplete.append("memory_units")
    if entities is not None:
        names = entities.get("names") or []
        unsorted = int(entities.get("unclassified") or 0)
        complete = len(names) >= int(entities.get("total") or 0) and not unsorted
        channels.append({"name": "entities", "total_matched": entities.get("total"), "returned": len(names),
                         "complete": complete, "categories": categories or None,
                         **({"unclassified": unsorted, "unclassified_note": "另有这么多共现实体没有类别，可能有漏；要查全按名称或时间段用 ep_exhaustive_search"}
                            if unsorted else {})})
        if not complete:
            incomplete.append("entities")
    else:
        channels.append({"name": "entities", "complete": False, "error": entities_error or "not_run"})
        incomplete.append("entities")
    total_hits = sum(int(c.get("total_matched") or 0) for c in channels if c["name"] == "memory_units")
    fetched = sum(int(c.get("fetched") or 0) for c in channels if c["name"] == "memory_units")
    return {
        "mode": "inventory_reconcile",
        "total_matched": total_hits,
        "returned": fetched - hidden_superseded,
        "not_returned": max(0, total_hits - fetched),
        "next_offset": next_offset,
        "window": window,
        "page_with": ({"tool": "ep_exhaustive_search", "keywords": terms, "sections": ["memory_units"],
                       **({"start_date": window["start"], "end_date": window["end"]} if window else {}),
                       "offset": next_offset, "limit": page_limit} if next_offset is not None else None),
        "channels": channels,
        "channels_incomplete": incomplete,
        "semantic": {"returned": semantic_returned, "discovered": semantic_discovered},
        "superseded_hidden": (not include_superseded) and not supersede_error,
        **({"superseded_status": "unknown"} if supersede_error and not include_superseded else {}),
        "semantic_compacted": semantic_compacted,
        "note": "total_matched 是对象词在记忆库里的字面命中总数；semantic 只是语义 Top-K，不能单独当作已查全。"
                "实体清单只列与对象词共现的名称，需要出处时按名称用 find_sources 或 read_source 回读。"
                + (f"语义结果 {semantic_compacted} 条已压成\"#编号 日期 首句\"（每条最多 {SEMANTIC_COMPACT_CHARS} 字），"
                   "要全文按 id 用 read_source 回读。" if semantic_compacted else "")
                + ("取代检查失败：枚举行里可能混有已被取代的旧值（逐行标了\"取代状态未核对\"），"
                   "用作现行结论前按 id 用 read_source 核对。" if supersede_error else ""),
    }


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception:  # noqa: BLE001
        pass


def _span(window: dict | None) -> dict:
    return {"window": window} if window else {}


def reconcile_value(question: str, value: dict, *, bank_id: str, include_superseded: bool = False,
                    units_fn: Callable[..., dict] | None = None, entity_fn: Callable[..., dict] | None = None,
                    superseded_fn: Callable[[list[str]], set[str]] | None = None,
                    terms_fn: Callable[[str], list[str]] | None = None, units_future=None, entities_future=None,
                    max_output_chars: int | None = None, window: dict | None = None) -> dict:
    """把枚举结果并进一份 research 的结果字典（原地改并返回）。语义行压成紧凑行，枚举行追加在后。

    枚举追加部分（记忆行与实体清单）不超过 max_output_chars（缺省 OUTPUT_BUDGET_CHARS）：超出时记忆行从尾部截断，
    coverage.next_offset 指向第一条没放进来的行（翻页不漏）；实体名按条数从少到多截掉，coverage 标未取完。"""
    budget = max(2000, int(max_output_chars)) if max_output_chars else OUTPUT_BUDGET_CHARS
    used = 0
    memories = [m for m in value.get("memories") or [] if isinstance(m, dict)]
    semantic = [compact_semantic_row(m, i + 1) for i, m in enumerate(memories)]
    seen_ids = {str(m.get("id")) for m in semantic if m.get("id")}
    seen_text = {_dedupe_key(m) for m in memories}
    terms = terms_fn(question) if terms_fn else []
    categories = entity_categories(question)
    units = entities = None
    units_error = entities_error = None
    supersede_error = None
    hidden = added = overlap = 0
    rows = list(semantic)
    if terms or window:
        try:
            units = units_future() if units_future else (units_fn or (lambda **kw: exhaustive_units(bank_id, **kw)))(terms=terms, **_span(window))
        except Exception as error:  # noqa: BLE001 — 通道失败不拖垮语义结果，写进 coverage
            units_error = f"{type(error).__name__}:{str(error)[:160]}"
        try:
            entities = entities_future() if entities_future else (entity_fn or (lambda **kw: sql_entity_rollup(bank_id, **kw)))(
                terms=terms, categories=categories, include_superseded=include_superseded, **_span(window))
        except Exception as error:  # noqa: BLE001
            entities_error = f"{type(error).__name__}:{str(error)[:160]}"
    else:
        units_error = entities_error = "no_terms_extracted"
    if units is not None:
        items = [i for i in units.get("items") or [] if isinstance(i, dict)]
        gone: set[str] = set()
        if not include_superseded and items:
            try:
                gone = (superseded_fn or sql_superseded_ids)([str(i.get("id")) for i in items if i.get("id")])
            except Exception as error:  # noqa: BLE001 — 不拖垮结果，但不能当作已核对
                supersede_error = f"supersede_check_failed:{type(error).__name__}"
        consumed = 0
        for item in items:
            uid = str(item.get("id") or "")
            if uid in gone:
                hidden += 1
                consumed += 1
                continue
            key = re.sub(r"\s+", "", compact_text(item.get("text"), COMPACT_CHARS)).casefold()
            if uid in seen_ids or key in seen_text:
                overlap += 1
                consumed += 1
                continue
            day = _day(item.get("effective_at") or item.get("mentioned_at"))
            # 枚举行只给编号、日期与首句（日期已写进 text；时间、类型字段宿主投影后每行多约 50 字，不重复给）
            row = {"id": uid, "text": compact_line(len(rows) + 1, day, item.get("text"), COMPACT_CHARS)}
            if supersede_error:
                row["lifecycle"] = [SUPERSEDE_UNKNOWN_NOTE]
            cost = len(row["id"]) + len(row["text"]) + 20
            if used + cost > budget:
                break
            used += cost
            consumed += 1
            seen_ids.add(uid)
            seen_text.add(key)
            added += 1
            rows.append(row)
        if consumed < len(items):  # 超出预算截断：翻页从第一条没放进来的行开始
            offset = int(units.get("offset") or 0)
            units = {**units, "returned": consumed, "next_offset": offset + consumed}
    if entities is not None and entities.get("names"):
        names = list(entities["names"])
        room = max(0, budget - used - 80)
        while names and sum(len(str(n)) + len(str(c)) + 2 for n, c in names) > room:
            names.pop()  # 按条数降序排的，先去掉出现最少的
        if len(names) < len(entities["names"]):
            entities = {**entities, "names": names}
    if entities is not None and entities.get("names"):
        listing = "、".join(f"{name}×{count}" for name, count in entities["names"])
        rows.append({"id": "entity-rollup", "text": "#%d 与题面对象词共现的实体名（名称×出现条数，按条数降序，共 %s 个）：%s"
                     % (len(rows) + 1, entities.get("total"), listing)})
    value["memories"] = rows
    value["coverage"] = build_coverage(
        terms=terms, categories=categories, semantic_returned=len(semantic),
        semantic_discovered=value.get("raw_discovered_reference_count"), units=units, units_error=units_error,
        hidden_superseded=hidden, units_added=added, units_overlap=overlap, entities=entities, entities_error=entities_error,
        include_superseded=include_superseded, page_limit=PAGE_WITH_LIMIT, supersede_error=supersede_error, window=window,
        semantic_compacted=sum(1 for m in memories if len(" ".join(_row_text(m).split())) > SEMANTIC_COMPACT_CHARS))
    value["inventory_reconcile"] = True
    _fire("research_inventory_reconcile", bool(added or (entities or {}).get("names")))
    return value


def _loads_reply(reply: dict) -> tuple[dict | None, int]:
    parts = [p for p in reply.get("content") or [] if isinstance(p, dict) and p.get("type") == "text"]
    if not parts:
        return None, -1
    try:
        parsed = json.loads(parts[0].get("text") or "")
    except ValueError:
        return None, -1
    return (parsed, 0) if isinstance(parsed, dict) else (None, -1)


def research_with_inventory(args: dict, semantic_fn: Callable[[dict], dict], *, bank_id: str, env: dict | None = None,
                            units_fn=None, entity_fn=None, superseded_fn=None, count_fn_factory=None, names_fn=None) -> dict:
    """research 的盘点包装：不是盘点题、开关关、或出任何错，都原样返回语义结果。

    语义检索与两条枚举通道并行；枚举失败只在 coverage 里记录，不影响语义结果。MCP 的 research() 一行接入：
        return inventory_reconcile.research_with_inventory(args, <原来的 research>, bank_id=BANK)"""
    question = str((args or {}).get("query") or "")
    if getattr(semantic_fn, "_inventory_wrapped", False):
        return semantic_fn(args)  # 已是接好对账的 research（MCP 适配器），不再包第二层
    if not enabled(env) or not (args or {}).get("query") or (args or {}).get("research_id") or not is_inventory_question(question):
        return semantic_fn(args)
    include_superseded = bool((args or {}).get("include_superseded", False))
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        sem_future = pool.submit(semantic_fn, args)  # 先发语义检索，对象词在它运行时并行计算
        window = coverage_intent.resolve_window(question)
        about = without_window(question, window)
        count_fn = None
        terms: list[str] = []
        try:
            terms = pick_names(about, (names_fn or sql_names_in)(bank_id, about))
        except Exception as quiet_exc:  # noqa: BLE001 — 取不到实体名就按旧办法切词
            _note_quiet("inventory_reconcile.names", quiet_exc)
            terms = []
        try:
            if not terms:
                count_fn = (count_fn_factory or sql_count_term)(bank_id)
                terms = question_terms(about, count_fn)
        except Exception:  # noqa: BLE001
            terms = question_terms(about, None)
        finally:
            if window:  # 有时间段时，"工作""项目"这类词只会把范围缩错
                terms = [t for t in terms if t.casefold() not in _GENERIC_NAMES]
            closer = getattr(count_fn, "close", None)
            if closer:
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass
        categories = entity_categories(question)
        units_future = pool.submit((units_fn or (lambda **kw: exhaustive_units(bank_id, **kw))), terms=terms,
                                   **_span(window)) if terms or window else None
        ent_future = pool.submit((entity_fn or (lambda **kw: sql_entity_rollup(bank_id, **kw))), terms=terms, categories=categories,
                                 include_superseded=include_superseded, **_span(window)) if terms or window else None
        reply = sem_future.result()
        value, _ = _loads_reply(reply)
        if value is None:
            return reply
        reconcile_value(question, value, bank_id=bank_id, include_superseded=include_superseded,
                        superseded_fn=superseded_fn, terms_fn=lambda _q: terms, window=window,
                        max_output_chars=(args or {}).get("max_output_chars"),
                        units_future=(lambda: units_future.result(timeout=CHANNEL_TIMEOUT)) if units_future else None,
                        entities_future=(lambda: ent_future.result(timeout=CHANNEL_TIMEOUT)) if ent_future else None)
        out = dict(reply)
        out["content"] = [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]
        return out
    finally:
        pool.shutdown(wait=False)
