"""Exhaustive, zero-truncation SQL query engine for Evolving Profile (EP).

Provides deterministic, 100%-coverage retrieval across:
1. public.memory_units (idx_memory_units_cjk_v1 GIN full-text + unit_entities + occurred/mentioned time)
2. ep_events.work_ledger (started_at + project_key + user_request + summary_line)
3. ep_events.summaries (period_start / period_end + project_keys)

Also returns an explicit `source_coverage` manifest showing which hosts have
data in the requested window and how many memory_units have true `occurred_start`
vs `mentioned_at` timestamps.
"""
from __future__ import annotations

import datetime as dt
from urllib.parse import unquote
import os
import re
import sys
from pathlib import Path
from typing import Any

EVENTS_DIR = Path(os.environ.get("EVOLVING_PROFILE_HOME") or Path.home() / ".evolving-profile") / "events"
ENV_BANK_ID = "EVOLVING_PROFILE_BANK_ID"
# 调用方不传 bank_id 时的缺省：只看环境变量，没设时为空串（= 跨全部非测试库扫描，知识库引用核查依赖这一点）。
# 主库编号的正式取法是下面的 resolve_bank_id()。
DEFAULT_BANK = os.environ.get(ENV_BANK_ID, "")


class BankNotConfigured(RuntimeError):
    """主库编号既没有环境变量，也没有状态目录里的 guidance-v1 配置。"""


def _guidance_config_path() -> Path:
    explicit = os.environ.get("EVOLVING_PROFILE_GUIDANCE_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    try:
        from .ep_paths import state_root  # type: ignore
    except ImportError:
        from ep_paths import state_root  # type: ignore
    return state_root() / "guidance-v1" / "guidance-v1.json"


def resolve_bank_id(*, required: bool = True) -> str:
    """主库编号的唯一解析入口（适配器、控制器、盘点通道共用）。

    顺序：环境变量 EVOLVING_PROFILE_BANK_ID > EVOLVING_PROFILE_GUIDANCE_CONFIG 指向的文件
    （没设时为 <状态目录>/guidance-v1/guidance-v1.json，状态目录走 lib/ep_paths，调用时读取）的 bank_id。
    都没有时 required=True 抛 BankNotConfigured（不静默用默认值），required=False 返回空串。
    """
    value = str(os.environ.get(ENV_BANK_ID) or "").strip()
    if value:
        return value
    path = _guidance_config_path()
    try:
        import json
        value = str((json.loads(path.read_text(encoding="utf-8")) or {}).get("bank_id") or "").strip()
    except (OSError, ValueError, AttributeError):
        value = ""
    if value:
        return value
    if required:
        raise BankNotConfigured(
            f"EP 主库编号未配置：请设置环境变量 {ENV_BANK_ID}，"
            "或在状态目录的 guidance-v1/guidance-v1.json 里写 bank_id")
    return ""
DEFAULT_LIMIT = 10
SECTIONS = ("work_ledger", "memory_units", "summaries", "artifacts")
_ITEM_TEXT = 200
# Hard ceiling on one response.  Agents pass limit=200 and got 340K-char payloads
# that their host spilled to a file; items are trimmed to fit and paging resumes
# from each section's next_offset.
DEFAULT_MAX_OUTPUT_CHARS = 24000
MAX_OUTPUT_CHARS_CAP = 60000


# 评测、探针和自动任务的会话：问"我做过什么"时不算数。有些老的评测会话没打自动标记，按目录认。
_MACHINE_TURN = ("(w.is_automated OR COALESCE(w.project_path, '') ~ "
                 "'(/ep-recall-eval-|/ep-hook-replay-|/probe-workspace|/private/tmp/claude-)')")


HOST_FAMILIES = {"claude": "claude", "claude-code": "claude", "claude-desktop": "claude", "claude-cli": "claude",
                 "claude_code": "claude", "claude_desktop": "claude"}
_LEDGER_HOST_FAMILY_SQL = (
    "CASE WHEN w.host ILIKE 'claude%%' THEN 'claude' "
    "WHEN w.host ILIKE '%%,%%' THEN split_part(w.host, ',', 1) ELSE w.host END"
)


def host_family(host: str | None) -> str:
    h = str(host or "").strip().lower()
    return HOST_FAMILIES.get(h, h)


def _page(total: int, offset: int, returned: int, included: bool = True) -> dict[str, Any]:
    if not included:
        return {"total_matched": total, "returned": 0, "items_omitted": True,
                "has_more": total > 0, "next_offset": None}
    nxt = offset + returned
    return {"total_matched": total, "returned": returned, "offset": offset,
            "has_more": nxt < total, "next_offset": nxt if nxt < total else None}


def _group_page(total: int, offset: int, groups: list[dict[str, Any]]) -> dict[str, Any]:
    """分组的翻页信息。没给到的分组写明是哪段时间的，不能让人把第一页当成全部。"""
    nxt = offset + len(groups)
    more = nxt < total
    out: dict[str, Any] = {"group_offset": offset, "groups_truncated": more, "next_group_offset": nxt if more else None}
    if more and groups:
        out["groups_note"] = (f"分组共 {total} 个，本页到第 {nxt} 个，最早只到 {str(groups[-1].get('last_at') or '')[:16]}；"
                              f"更早的没列出，用同样条件加 group_offset={nxt} 继续")
    return out


def _summary_sessions(key: str | None) -> list[str]:
    body = str(key or "").split(":", 1)[-1]
    return [x for x in body.split(",") if x]


def _size(obj: Any) -> int:
    import json

    return len(json.dumps(obj, ensure_ascii=False, default=str))


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception:  # noqa: BLE001
        pass


def _fit_budget(result: dict[str, Any], offset: int, max_chars: int) -> dict[str, Any]:
    """Trim items (largest section first), then groups, until the payload fits."""
    trimmed: dict[str, int] = {}
    if _size(result) <= max_chars:
        _fire("exhaustive_output_cap", False)
        return result
    _fire("exhaustive_output_cap", True)
    while _size(result) > max_chars:
        candidates = [(sec, _size(result[sec]["items"])) for sec in SECTIONS if result[sec].get("items")]
        if not candidates:
            break
        sec = max(candidates, key=lambda c: c[1])[0]
        items = result[sec]["items"]
        drop = max(1, len(items) // 4) if len(items) > 8 else 1
        del items[-drop:]
        trimmed[sec] = trimmed.get(sec, 0) + drop
        page = _page(result[sec]["total_matched"], offset, len(items))
        result[sec].update(page)
    groups = result["work_ledger"].get("groups") or []
    while groups and _size(result) > max_chars:
        groups.pop()
        result["work_ledger"].update(_group_page(int(result["work_ledger"].get("groups_total") or 0),
                                                 int(result["work_ledger"].get("group_offset") or 0), groups))
        trimmed["work_ledger.groups"] = trimmed.get("work_ledger.groups", 0) + 1
    result["budget"] = {"max_output_chars": max_chars, "trimmed": trimmed,
                        "note": "输出超出字符预算，已截掉部分 items；total/groups_total 仍是全量。按各分区的 next_offset 加 sections 继续翻页。"}
    return result


def _connect():
    if str(EVENTS_DIR) not in sys.path:
        sys.path.insert(0, str(EVENTS_DIR))
    import envelope
    return envelope.connect()


def _parse_date(value: str | None, *, end_of_day: bool = False) -> dt.datetime | None:
    if not value or not str(value).strip():
        return None
    raw = str(value).strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        raw += "T23:59:59+08:00" if end_of_day else "T00:00:00+08:00"
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return parsed


def like_pattern(term: str) -> str:
    """ILIKE 的"包含"模式：先转义 \\、%、_（PostgreSQL LIKE 默认转义符是反斜杠），字面的百分号与下划线不再当通配符。"""
    escaped = str(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _keyword_clause(columns: list[str], keywords: list[str], *, cjk_vector_col: str | None = None, match_mode: str = "any") -> tuple[str, list[Any]]:
    cleaned = [k.strip() for k in (keywords or []) if isinstance(k, str) and k.strip()]
    if not cleaned:
        return "", []
    parts = []
    params: list[Any] = []
    for kw in cleaned[:16]:
        sub_ors = []
        # 分词会丢掉 % 和 _："对象_" 会变成 "对象"，把只含"对象"的全匹配上。这类词只按字面找。
        if cjk_vector_col and len(kw) >= 2 and not re.search(r"[%_]", kw):
            sub_ors.append(f"{cjk_vector_col} @@ plainto_tsquery('simple', %s)")
            params.append(kw)
        like = like_pattern(kw)
        for col in columns:
            sub_ors.append(f"COALESCE({col}, '') ILIKE %s")
            params.append(like)
        parts.append("(" + " OR ".join(sub_ors) + ")")
    joiner = " AND " if str(match_mode or "any").lower() == "all" else " OR "
    return "(" + joiner.join(parts) + ")", params


# memory_units 分区的时间列与排序：ep_exhaustive_search 与盘点通道（inventory_reconcile.sql_units_page）共用，
# 两边同一匹配子句、同一排序，盘点 coverage.next_offset 可直接交给 ep_exhaustive_search 续读。
MU_TIME_COLS = {
    "occurred": "COALESCE(mu.occurred_start, mu.event_date)",
    "mentioned": "mu.mentioned_at",
    "either": "COALESCE(mu.event_date, mu.occurred_start, mu.mentioned_at, mu.created_at)",
}


def mu_order_by(time_col: str) -> str:
    """时间倒序加唯一次排序键 mu.id：同一时间值的多行（主库约一半的行共享时间值）在翻页时顺序确定，不漏不重。
    写着未来日期的（"2028 年预算"）排在最后：问的是做过什么，不能让它们占满第一页。"""
    return f"({time_col} > now() + interval '1 day') NULLS LAST, {time_col} DESC NULLS LAST, mu.id"


def _has_table(cur, schema: str, table: str) -> bool:
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema=%s AND table_name=%s)",
        (schema, table),
    )
    return bool(cur.fetchone()[0])


def exhaustive_search(
    *,
    bank_id: str = DEFAULT_BANK,
    start_date: str | None = None,
    end_date: str | None = None,
    keywords: list[str] | None = None,
    project: str | None = None,
    host: str | None = None,
    fact_types: list[str] | None = None,
    entity_category: str | None = None,
    time_mode: str = "either",
    group_by: str = "project",
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    include_summaries: bool = True,
    match_mode: str = "any",
    include_all_banks: bool = False,
    sections: list[str] | None = None,
    group_limit: int = 30,
    group_offset: int = 0,
    include_automated: bool = False,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> dict[str, Any]:
    """Run an exhaustive SQL scan across memory_units, work_ledger, and summaries.

    Totals and group counts are always computed over the full match set; only the
    item lists are paged (``limit``/``offset`` apply to every section) so a single
    reply stays small enough for a host's tool-result budget.
    """
    t_start = _parse_date(start_date, end_of_day=False)
    t_end = _parse_date(end_date, end_of_day=True)
    limit = max(1, min(int(limit or DEFAULT_LIMIT), 200))
    offset = max(0, int(offset or 0))
    group_limit = max(1, min(int(group_limit or 30), 500))
    group_offset = max(0, int(group_offset or 0))
    wanted = {str(x).strip().lower() for x in (sections or []) if str(x).strip()} & set(SECTIONS)
    if not wanted:
        wanted = set(SECTIONS)
    kw_list = [k for k in (keywords or []) if isinstance(k, str) and k.strip()]
    time_mode = time_mode if time_mode in ("either", "occurred", "mentioned") else "either"

    conn = _connect()
    try:
        cur = conn.cursor()

        # 0. Honest Source Coverage Manifest for the requested window
        cov_where = ["1=1"]
        cov_params: list[Any] = []
        if t_start is not None:
            cov_where.append("started_at >= %s")
            cov_params.append(t_start)
        if t_end is not None:
            cov_where.append("started_at <= %s")
            cov_params.append(t_end)
        cur.execute(
            f"""
            SELECT {_LEDGER_HOST_FAMILY_SQL.replace('w.host', 'host')} AS host_family, COUNT(*) AS turns, COUNT(DISTINCT session_id) AS sessions,
                   MIN(started_at AT TIME ZONE 'Asia/Shanghai')::text,
                   MAX(started_at AT TIME ZONE 'Asia/Shanghai')::text
            FROM ep_events.work_ledger
            WHERE {' AND '.join(cov_where)}
            GROUP BY 1
            ORDER BY turns DESC
            """,
            cov_params,
        )
        host_coverage = [
            {"host": r[0], "turns": r[1], "sessions": r[2], "first_at": r[3], "last_at": r[4]}
            for r in cur.fetchall()
        ]

        # 1. Exhaustive scan on ep_events.work_ledger
        has_proj_alias = _has_table(cur, "ep_events", "project_aliases")
        wl_where = ["1=1"]
        wl_params: list[Any] = []
        if t_start is not None:
            wl_where.append("w.started_at >= %s")
            wl_params.append(t_start)
        if t_end is not None:
            wl_where.append("w.started_at <= %s")
            wl_params.append(t_end)
        family = host_family(host) if host and host.strip() else ""
        if family:
            # Ledger labels the same Claude session as claude-code and claude-desktop
            # (and some legacy rows as "claude-desktop,codex"); filter by family.
            wl_where.append(f"({_LEDGER_HOST_FAMILY_SQL}) = %s")
            wl_params.append(family)
        if project and project.strip():
            # Also match the canonical alias and the project named by the session summary (W4).
            wl_where.append(
                "(COALESCE(w.project_key,'') ILIKE %s OR COALESCE(w.project_path,'') ILIKE %s"
                " OR EXISTS (SELECT 1 FROM ep_events.summaries s WHERE s.level = 'session'"
                " AND s.key = w.host || ':' || w.session_id AND array_to_string(s.project_keys, ',') ILIKE %s))"
            )
            plike = like_pattern(project.strip())
            wl_params.extend([plike, plike, plike])
        kw_sql, kw_params = _keyword_clause(
            ["w.user_request", "w.final_answer", "w.project_key", "w.summary_line"], kw_list, match_mode=match_mode
        )
        if kw_sql:
            wl_where.append(kw_sql)
            wl_params.extend(kw_params)

        # W4: when the ledger has no project (no cwd, e.g. Antigravity), fall back to
        # the project the session summary names.
        sm_join = (
            "LEFT JOIN LATERAL (SELECT s.project_keys[1] AS project FROM ep_events.summaries s "
            "WHERE s.level = 'session' AND s.key = w.host || ':' || w.session_id "
            "AND s.status IN ('ok','active','rebuilt') LIMIT 1) smp ON true"
        )
        wl_join = (
            "LEFT JOIN ep_events.project_aliases pa ON pa.raw_project_key = w.project_key " + sm_join
            if has_proj_alias
            else sm_join
        )
        proj_col = (
            "COALESCE(NULLIF(pa.canonical_project, ''), NULLIF(w.project_key, ''), NULLIF(smp.project, ''), NULLIF(w.project_path, ''), '(未归类项目)')"
            if has_proj_alias
            else "COALESCE(NULLIF(w.project_key, ''), NULLIF(smp.project, ''), NULLIF(w.project_path, ''), '(未归类项目)')"
        )
        hidden_turns = hidden_sessions = 0
        if not include_automated:
            cur.execute(f"SELECT COUNT(*), COUNT(DISTINCT w.session_id) FROM ep_events.work_ledger w "
                        f"WHERE {' AND '.join(wl_where)} AND {_MACHINE_TURN}", wl_params)
            hidden_turns, hidden_sessions = (int(v) for v in cur.fetchone())
            wl_where.append("NOT " + _MACHINE_TURN)
        wl_cond = " AND ".join(wl_where)
        cur.execute(f"SELECT COUNT(*) FROM ep_events.work_ledger w WHERE {wl_cond}", wl_params)
        wl_total = int(cur.fetchone()[0])

        group_expr = {
            "project": proj_col,
            "month": "to_char(w.started_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM')",
            "week": "to_char(date_trunc('week', w.started_at AT TIME ZONE 'Asia/Shanghai'), 'YYYY-MM-DD')",
            "host": _LEDGER_HOST_FAMILY_SQL,
            "session": f"({_LEDGER_HOST_FAMILY_SQL}) || ':' || w.session_id",
        }.get(group_by, proj_col)
        title_sql = (
            "(array_agg(LEFT(regexp_replace(w.user_request, '\\s+', ' ', 'g'), 100) ORDER BY w.started_at, w.turn_seq)"
            " FILTER (WHERE length(btrim(COALESCE(w.user_request, ''))) >= 8))[1]"
            if group_by == "session" else "NULL"
        )

        cur.execute(
            f"""
            SELECT {group_expr} AS grp,
                   COUNT(*) AS turn_count,
                   COUNT(DISTINCT w.session_id) AS session_count,
                   MIN(w.started_at AT TIME ZONE 'Asia/Shanghai')::text AS first_at,
                   MAX(w.started_at AT TIME ZONE 'Asia/Shanghai')::text AS last_at,
                   array_agg(DISTINCT w.host) AS hosts,
                   {title_sql} AS title,
                   (array_agg(DISTINCT {proj_col}))[1:3] AS projects
            FROM ep_events.work_ledger w
            {wl_join}
            WHERE {wl_cond}
            GROUP BY grp
            ORDER BY last_at DESC NULLS LAST, grp
            """,
            wl_params,
        )
        wl_groups = [
            {
                "group": r[0],
                "turn_count": r[1],
                "session_count": r[2],
                "first_at": r[3],
                "last_at": r[4],
                "hosts": r[5],
                **({"title": r[6], "projects": r[7]} if group_by == "session" else {}),
            }
            for r in cur.fetchall()
        ]
        groups_total = len(wl_groups)
        wl_groups = wl_groups[group_offset:group_offset + group_limit]
        if "work_ledger" not in wanted:
            wl_items_sql_limit = 0
        else:
            wl_items_sql_limit = limit

        cur.execute(
            f"""
            SELECT w.host, w.session_id, w.turn_seq, {proj_col} AS project_key,
                   (w.started_at AT TIME ZONE 'Asia/Shanghai')::text AS started_at,
                   w.status, LEFT(COALESCE(w.user_request, ''), %s) AS user_request,
                   LEFT(COALESCE(w.summary_line, w.final_answer, ''), %s) AS summary_preview
            FROM ep_events.work_ledger w
            {wl_join}
            WHERE {wl_cond}
            ORDER BY w.started_at DESC NULLS LAST, w.turn_seq DESC, w.host, w.session_id
            LIMIT %s OFFSET %s
            """,
            [_ITEM_TEXT, _ITEM_TEXT] + wl_params + [wl_items_sql_limit, offset],
        )
        wl_items = [
            {
                "host": r[0],
                "session_id": r[1],
                "turn_seq": r[2],
                "project_key": r[3],
                "started_at": r[4],
                "status": r[5],
                "user_request": r[6],
                "summary_preview": r[7],
            }
            for r in cur.fetchall()
        ]

        # 2. Exhaustive scan on public.memory_units (with idx_memory_units_cjk_v1 + optional entity_category)
        time_col = MU_TIME_COLS[time_mode]

        _TEST_BANK_REGEX = r"^(test[_-]|pool-test-|md-|maint-|mmcron-|mmscope-|recon-|wh-retain-)"
        if bank_id and not include_all_banks:
            mu_where = ["mu.bank_id = %s"]
            mu_params: list[Any] = [bank_id]
        else:
            # Explicit opt-in (or no primary bank configured): every non-test bank.
            mu_where = ["mu.bank_id !~ %s"]
            mu_params = [_TEST_BANK_REGEX]
            include_all_banks = True
        if t_start is not None:
            mu_where.append(f"{time_col} >= %s")
            mu_params.append(t_start)
        if t_end is not None:
            mu_where.append(f"{time_col} <= %s")
            mu_params.append(t_end)
        if family:
            mu_where.append(
                """EXISTS (SELECT 1 FROM public.documents d WHERE d.bank_id = mu.bank_id AND d.id = mu.document_id
                       AND (%s = ANY(d.tags) OR EXISTS (SELECT 1 FROM unnest(d.tags) t WHERE t ILIKE %s)))"""
            )
            mu_params.extend([f"host_family:{family}", f"host:{family}%"])
        if fact_types:
            mu_where.append("mu.fact_type = ANY(%s)")
            mu_params.append(list(fact_types))
        if project and project.strip():
            mu_where.append("(COALESCE(mu.context,'') ILIKE %s OR COALESCE(mu.text,'') ILIKE %s)")
            plike = like_pattern(project.strip())
            mu_params.extend([plike, plike])
        mu_kw_sql, mu_kw_params = _keyword_clause(
            ["mu.text", "mu.context"], kw_list, cjk_vector_col="mu.search_vector_cjk_v1", match_mode=match_mode
        )
        if mu_kw_sql:
            mu_where.append(mu_kw_sql)
            mu_params.extend(mu_kw_params)

        has_ent_cls = _has_table(cur, "ep_events", "entity_classifications")
        if entity_category and entity_category.strip() and has_ent_cls:
            mu_where.append(
                """EXISTS (
                    SELECT 1 FROM public.unit_entities ue
                    JOIN ep_events.entity_classifications ec ON ec.entity_id = ue.entity_id
                    WHERE ue.unit_id = mu.id AND ec.category = %s
                )"""
            )
            mu_params.append(entity_category.strip())

        mu_cond = " AND ".join(mu_where)
        cur.execute(
            f"""
            SELECT COUNT(*),
                   COUNT(*) FILTER (WHERE mu.occurred_start IS NOT NULL)
            FROM public.memory_units mu
            WHERE {mu_cond}
            """,
            mu_params,
        )
        mu_total, mu_with_occurred = cur.fetchone()
        mu_total = int(mu_total)
        mu_with_occurred = int(mu_with_occurred)

        cur.execute(
            f"""
            SELECT mu.fact_type, COUNT(*)
            FROM public.memory_units mu
            WHERE {mu_cond}
            GROUP BY mu.fact_type
            ORDER BY COUNT(*) DESC
            """,
            mu_params,
        )
        mu_by_type = {r[0]: r[1] for r in cur.fetchall()}

        cur.execute(
            f"""
            SELECT mu.id::text, mu.fact_type, mu.document_id,
                   ({time_col} AT TIME ZONE 'Asia/Shanghai')::text AS effective_at,
                   (mu.occurred_start AT TIME ZONE 'Asia/Shanghai')::text AS occurred_at,
                   (mu.mentioned_at AT TIME ZONE 'Asia/Shanghai')::text AS mentioned_at,
                   LEFT(mu.text, %s) AS text,
                   mu.bank_id
            FROM public.memory_units mu
            WHERE {mu_cond}
            ORDER BY {mu_order_by(time_col)}
            LIMIT %s OFFSET %s
            """,
            [_ITEM_TEXT] + mu_params + [limit if "memory_units" in wanted else 0, offset],
        )
        mu_items = [
            {
                "id": r[0],
                "fact_type": r[1],
                "document_id": r[2],
                "effective_at": r[3],
                "occurred_at": r[4],
                "mentioned_at": r[5],
                "time_basis": "occurred" if r[4] else "mentioned",
                "text": r[6],
                **({"bank_id": r[7]} if include_all_banks else {}),
            }
            for r in cur.fetchall()
        ]

        # 3. Pre-computed summaries
        summaries = []
        summaries_total = 0
        if include_summaries:
            sm_where = ["status IN ('ok', 'active')"]
            sm_params: list[Any] = []
            if t_start is not None:
                sm_where.append("period_end >= %s")
                sm_params.append(t_start)
            if t_end is not None:
                sm_where.append("period_start <= %s")
                sm_params.append(t_end)
            if project and project.strip():
                sm_where.append("array_to_string(project_keys, ',') ILIKE %s")
                sm_params.append(like_pattern(project.strip()))
            if kw_list or family:
                # Summaries have no text column; keep the ones whose sessions the
                # keyword/host-filtered ledger actually matched.
                sm_where.append(
                    f"EXISTS (SELECT 1 FROM ep_events.work_ledger w {wl_join} WHERE {wl_cond} "
                    "AND position(w.session_id in ep_events.summaries.key) > 0)"
                )
                sm_params.extend(wl_params)
            cur.execute(f"SELECT key FROM ep_events.summaries WHERE {' AND '.join(sm_where)}", sm_params)
            all_keys = [r[0] for r in cur.fetchall()]
            summaries_total = len(all_keys)
            # R6: legacy summaries key several sessions together ("claude-desktop:a,b,c")
            # and the same session may also have its own summary; count sessions, not rows.
            single = {_summary_sessions(k)[0] for k in all_keys if len(_summary_sessions(k)) == 1}
            summary_sessions = {sid for k in all_keys for sid in _summary_sessions(k)}
            multi_keys = [k for k in all_keys if len(_summary_sessions(k)) > 1]
            cur.execute(
                f"""
                SELECT level, key, path,
                       (period_start AT TIME ZONE 'Asia/Shanghai')::text,
                       (period_end AT TIME ZONE 'Asia/Shanghai')::text,
                       project_keys
                FROM ep_events.summaries
                WHERE {' AND '.join(sm_where)}
                ORDER BY period_end DESC NULLS LAST, level, key
                LIMIT %s OFFSET %s
                """,
                sm_params + [limit if "summaries" in wanted else 0, offset],
            )
            summaries = []
            for r in cur.fetchall():
                sids = _summary_sessions(r[1])
                item = {
                    "level": r[0],
                    "key": r[1],
                    "path": r[2],
                    "period_start": r[3],
                    "period_end": r[4],
                    "project_keys": r[5],
                    "sessions": sids,
                }
                if len(sids) > 1:
                    item["multi_session"] = True
                    item["superseded_by_single_session_summaries"] = all(x in single for x in sids)
                summaries.append(item)

        artifacts_items = []
        artifacts_total = 0
        if _has_table(cur, "ep_events", "artifacts"):
            art_where = ["1=1"]
            art_params: list[Any] = []
            if t_start is not None:
                art_where.append("mentioned_at >= %s")
                art_params.append(t_start)
            if t_end is not None:
                art_where.append("mentioned_at <= %s")
                art_params.append(t_end)
            if project and project.strip():
                art_where.append("(COALESCE(project_key, '') ILIKE %s OR file_path ILIKE %s)")
                plike = like_pattern(project.strip())
                art_params.extend([plike, plike])
            art_kw_sql, art_kw_params = _keyword_clause(
                ["file_name", "file_path", "snippet"], kw_list, match_mode=match_mode
            )
            if art_kw_sql:
                art_where.append(art_kw_sql)
                art_params.extend(art_kw_params)
            cur.execute(f"SELECT COUNT(*) FROM ep_events.artifacts WHERE {' AND '.join(art_where)}", art_params)
            artifacts_total = int(cur.fetchone()[0])
            cur.execute(
                f"""
                SELECT file_name, file_path, ext, project_key, source_kind,
                       left(COALESCE(snippet, ''), 120),
                       (mentioned_at AT TIME ZONE 'Asia/Shanghai')::text
                FROM ep_events.artifacts
                WHERE {' AND '.join(art_where)}
                ORDER BY mentioned_at DESC NULLS LAST, id
                LIMIT %s OFFSET %s
                """,
                art_params + [limit if "artifacts" in wanted else 0, offset],
            )
            artifacts_items = [
                {
                    "file_name": unquote(r[0] or ""),
                    "file_path": r[1],
                    "ext": r[2],
                    "project_key": r[3],
                    "source_kind": r[4],
                    "snippet": r[5],
                    "mentioned_at": r[6],
                }
                for r in cur.fetchall()
            ]

        result = {
            "schema": "evolving-profile.exhaustive-search.v2",
            "mode": "exhaustive_sql_scan",
            "match_mode": match_mode,
            "source_coverage": {
                "work_ledger_hosts_in_window": host_coverage,
                "memory_units_with_occurred_start": mu_with_occurred,
                "memory_units_total": mu_total,
                "occurred_start_ratio": round(mu_with_occurred / mu_total, 4) if mu_total else 0.0,
                "entity_classifications_ready": has_ent_cls,
                "project_aliases_ready": has_proj_alias,
                "include_all_banks": include_all_banks,
                "time_zone": "Asia/Shanghai",
                "time_note": "日期按北京时间解释；memory_units 的 time_basis=mentioned 表示没有发生时间、按提及/入库时间计。",
            },
            "filters": {
                "bank_id": bank_id,
                "start_date": start_date,
                "end_date": end_date,
                "keywords": kw_list,
                "project": project,
                "host": host,
                "host_family": family or None,
                "fact_types": fact_types,
                "entity_category": entity_category,
                "time_mode": time_mode,
                "group_by": group_by,
            },
            "sections": sorted(wanted),
            "work_ledger": {
                **_page(wl_total, offset, len(wl_items), "work_ledger" in wanted),
                "groups_total": groups_total,
                **_group_page(groups_total, group_offset, wl_groups),
                **({"automated_hidden": {"turns": hidden_turns, "sessions": hidden_sessions,
                                         "note": "评测、探针和自动任务的会话已隐藏；要看传 include_automated=true"}} if hidden_turns else {}),
                "groups": wl_groups,
                "items": wl_items,
            },
            "memory_units": {
                **_page(mu_total, offset, len(mu_items), "memory_units" in wanted),
                "by_fact_type": mu_by_type,
                "items": mu_items,
            },
            "summaries": {
                **_page(summaries_total, offset, len(summaries), "summaries" in wanted),
                "matched_count": summaries_total,
                "distinct_sessions": len(summary_sessions) if include_summaries else 0,
                "multi_session_summaries": len(multi_keys) if include_summaries else 0,
                "items": summaries,
            },
            "artifacts": {
                **_page(artifacts_total, offset, len(artifacts_items), "artifacts" in wanted),
                "items": artifacts_items,
            },
            "paging_note": "total/groups 覆盖全量；items 只是第 offset 页。需要更多时用相同条件加 offset=next_offset，并用 sections 只取需要的分区。",
        }
        budget = max(4000, min(int(max_output_chars or DEFAULT_MAX_OUTPUT_CHARS), MAX_OUTPUT_CHARS_CAP))
        return _fit_budget(result, offset, budget)
    finally:
        conn.close()
