"""WP-209 真值对照：30 条查询（15 变体 x scope turns/facts）+ 3 条翻页。

真值 SQL 全部手写，只依赖 SPEC-inventory-tool.md 与 SPEC-work-ledger.md 的语义，
不读、不复用 inventory.py 的任何实现；这里只 `import inventory` 去调用 run()。
全程只读：独立只读连接 + 可重复读只读事务，不写任何表。
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import envelope  # noqa: E402  只用它的 connect() 取只读连接
import inventory  # noqa: E402  只调用 run()

H = "codex"
FROM, TO = "2026-11-02", "2026-11-09"          # [11-02, 11-09) 上海时区
TS_FROM, TS_TO = "2026-11-02 00:00:00+08", "2026-11-09 00:00:00+08"
TZ = "Asia/Shanghai"
UNKNOWN = "未知"
# 备选口径开关（只用于“若评审选这个口径会怎样”的条件性复算，官方通过判定只看默认字面口径）
ALT = set(filter(None, os.environ.get("TRUTH_ALT", "").split(",")))
# 假设 A1（规格未写明 bank，按 log 里 WP-207 起沿用的约定取这一个 bank；见 WP-209-report.md）
BANK = os.environ.get("EVOLVING_PROFILE_BANK_ID", "default")


def connect_ro():
    conn = envelope.connect()
    conn.rollback()
    conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
    return conn


def pick_pj(cur):
    cur.execute("select project_key from ep_events.work_ledger where project_key is not null "
                "group by 1 order by count(*) desc limit 1")
    return cur.fetchone()[0]


def snapshot(cur):
    cur.execute("select count(*), max(ledger_version), min(ledger_version), "
                "count(*) filter (where is_automated) from ep_events.work_ledger")
    led = cur.fetchone()
    cur.execute("select count(*) from public.memory_units")
    mem = cur.fetchone()[0]
    return {"ledger_rows": led[0], "ledger_max_ver": led[1], "ledger_min_ver": led[2],
            "ledger_automated": led[3], "memory_units": mem}


# ---------------------------------------------------------------- 条件片段（手写）
# turns 用别名 w，facts 用别名 f。
def cond(scope, kind, pj):
    t = scope == "turns"
    a = "w" if t else "f"
    tcol = "w.started_at" if t else "f.effective_at"
    if kind == "time":
        return f"{tcol} >= '{TS_FROM}' and {tcol} < '{TS_TO}'"
    if kind == "project":
        if t:
            return f"w.project_key = '{pj}'"
        # 裁定 A2（调度会话，2026-11-16）：路径末段大小写不敏感精确相等
        return f"lower(regexp_replace(regexp_replace(f.project, '/+$', ''), '^.*/', '')) = lower('{pj}')"
    if kind == "host":
        if not t:   # 裁定 A3：逗号列表按元素匹配
            return f"'{H}' = any(string_to_array(f.host, ','))"
        return f"{a}.host = '{H}'"
    if kind == "types":
        return "'Bash' = any(w.tools_used)" if t else "f.fact_type = 'world'"
    if kind == "roles":
        # turns：角色过滤按设计不适用（回合不是单个发言角色），真值写成不过滤
        return "true" if t else "f.role = 'user'"
    raise KeyError(kind)


def null_cond(scope, kind):
    t = scope == "turns"
    return {
        "time": "w.started_at is null" if t else "false",   # facts 的时间一定有值（兜底入库时间）
        "project": "w.project_key is null" if t else "f.project is null",
        "host": "w.host is null" if t else "f.host is null",
        "types": "w.tools_used is null" if t else "f.fact_type is null",
        "roles": "false" if t else "f.role is null",
    }[kind]


def group_expr(scope, g):
    t = scope == "turns"
    tcol = "w.started_at" if t else "f.effective_at"
    if g == "day":
        return f"coalesce(to_char(({tcol} at time zone '{TZ}')::date, 'YYYY-MM-DD'), '{UNKNOWN}')"
    if g == "week":
        return (f"coalesce(to_char(date_trunc('week', {tcol} at time zone '{TZ}')::date, 'YYYY-MM-DD'), "
                f"'{UNKNOWN}')")
    if g == "project":
        return f"coalesce({'w.project_key' if t else 'f.project'}, '{UNKNOWN}')"
    if g == "host":
        return f"coalesce({'w' if t else 'f'}.host, '{UNKNOWN}')"
    raise KeyError(g)


def build(scope, pj, kinds, group=None, policy="separate"):
    """返回 (params, total_sql, group_sql, unknown_sqls)。kinds 是过滤字段（顺序无关）。"""
    t = scope == "turns"
    frm = "ep_events.work_ledger w where not w.is_automated" if t else f"ep_events.facts_view f where f.bank_id = '{BANK}'"
    cnt = "count(*)" if t else "count(distinct f.text_hash)"

    params = {"scope": [scope], "detail": "counts"}
    if "time" in kinds:
        params["time"] = {"from": FROM, "to": TO}
    if "project" in kinds:
        params["projects"] = [pj]
    if "host" in kinds:
        params["hosts"] = [H]
    if "types" in kinds:
        params["types"] = ["Bash"] if t else ["world"]
    if "roles" in kinds:
        params["roles"] = ["user"]
    if group:
        params["group_by"] = [group]
    if policy != "separate":
        params["unknown_policy"] = policy

    def where(extra_unknown_kind=None):
        parts = []
        for k in kinds:
            if k == extra_unknown_kind:
                parts.append(null_cond(scope, k))
            else:
                parts.append(cond(scope, k, pj))
        return " and ".join(parts) if parts else "true"

    main_where = where()
    if policy == "include":
        # 字段缺失的数据并入主结果
        ors = [f"({cond(scope, k, pj)} or {null_cond(scope, k)})" for k in kinds]
        main_where = " and ".join(ors) if ors else "true"

    total_sql = f"select {cnt} from {frm} and {main_where}"
    group_sql = None
    if group:
        ge = group_expr(scope, group)
        if t:
            group_sql = f"select {ge} as k, count(*) as c from {frm} and {main_where} group by 1"
        else:
            # A4：同一文本哈希只算一次且只归一组（归到匹配行里最早的那条，同刻按 id），保证各组之和等于去重总数
            group_sql = (f"select k, count(*) from (select distinct on (f.text_hash) {ge} as k from {frm} "
                         f"and {main_where} order by f.text_hash, f.effective_at, f.id) d group by 1")

    unknown_sqls = {}
    # 每个用到的过滤字段：其余条件都满足、只有该字段缺失的条数（turns 的 roles 不适用，跳过）
    for k in kinds:
        if scope == "turns" and k == "roles":
            continue
        unknown_sqls[{"time": "time", "project": "project", "host": "host",
                      "types": "type", "roles": "role"}[k]] = (
            f"select {cnt} from {frm} and {where(extra_unknown_kind=k)}")
    return params, total_sql, group_sql, unknown_sqls


VARIANTS = [
    ("V1", ["time"], None, "separate"),
    ("V2", ["project"], None, "separate"),
    ("V3", ["host"], None, "separate"),
    ("V4", ["time", "project"], None, "separate"),
    ("V5", ["host", "types"], None, "separate"),
    ("V6", ["roles"], None, "separate"),
    ("V7", [], "day", "separate"),
    ("V8", [], "week", "separate"),
    ("V9", [], "project", "separate"),
    ("V10", [], "host", "separate"),
    ("V11", ["time"], "day", "separate"),
    ("V12", ["host", "time"], "project", "separate"),
    ("V13", ["project"], None, "separate"),
    ("V14", ["project"], None, "include"),
    ("V15", ["project"], None, "exclude"),
]


def make_cases(pj):
    cases = []
    for scope in ("turns", "facts"):
        for name, kinds, group, policy in VARIANTS:
            params, tsql, gsql, usql = build(scope, pj, kinds, group, policy)
            cases.append({"id": f"{name}-{scope}", "params": params, "truth_total_sql": tsql,
                          "truth_group_sql": gsql, "truth_unknown_sql": usql, "scope": scope})
    return cases


def nz(d):
    return {k: v for k, v in (d or {}).items() if v}


def compare(case, cur):
    scope = case["scope"]
    r = inventory.run(case["params"])
    tool_total = (r.get("total_matched") or {}).get(scope)
    tool_groups = {g["key"]: g["count"] for g in (r.get("groups") or [])}
    tool_unknown = nz(r.get("unknown_buckets"))

    cur.execute(case["truth_total_sql"])
    t_total = cur.fetchone()[0]
    t_groups = {}
    if case["truth_group_sql"]:
        cur.execute(case["truth_group_sql"])
        t_groups = {k: c for k, c in cur.fetchall() if c}
    t_unknown = {}
    for field, sql in case["truth_unknown_sql"].items():
        cur.execute(sql)
        t_unknown[field] = cur.fetchone()[0]
    t_unknown = nz(t_unknown)

    diffs = []
    if tool_total != t_total:
        diffs.append(f"total tool={tool_total} truth={t_total}")
    if nz(tool_groups) != t_groups:
        bad = {k: (nz(tool_groups).get(k), t_groups.get(k))
               for k in set(nz(tool_groups)) | set(t_groups) if nz(tool_groups).get(k) != t_groups.get(k)}
        diffs.append(f"groups(tool,truth) {len(bad)} 组不同: " + json.dumps(dict(list(bad.items())[:6]), ensure_ascii=False))
    if tool_unknown != t_unknown:
        diffs.append(f"unknown tool={tool_unknown} truth={t_unknown}")
    return diffs, tool_total, t_total


def alt_options(cur, pj):
    """只供评审裁决的备选口径计数，不计入通过判定。"""
    out = {}
    b = f"f.bank_id = '{BANK}'"
    qs = {
        "A2a facts.project = PJ（精确）": f"count(distinct text_hash) from ep_events.facts_view f where {b} and f.project = '{pj}'",
        "A2b facts.project 末段 = PJ": f"count(distinct text_hash) from ep_events.facts_view f where {b} and regexp_replace(f.project,'/+$','') ~ ('/' || '{pj}' || '$')",
        "A2c facts.project 含 PJ（子串）": f"count(distinct text_hash) from ep_events.facts_view f where {b} and f.project like '%{pj}%'",
        "A3a facts.host = codex（精确）": f"count(distinct text_hash) from ep_events.facts_view f where {b} and f.host = 'codex'",
        "A3b facts.host 逗号列表含 codex": f"count(distinct text_hash) from ep_events.facts_view f where {b} and 'codex' = any(string_to_array(f.host, ','))",
        "A3c facts.host 含 codex（子串）": f"count(distinct text_hash) from ep_events.facts_view f where {b} and f.host like '%codex%'",
    }
    for k, q in qs.items():
        cur.execute("select " + q)
        out[k] = cur.fetchone()[0]
    return out


def paging(label, params, expected_scope):
    p = dict(params)
    seen, n, pages, nxt = set(), 0, 0, None
    first = inventory.run(p)
    total = first["total_matched"][expected_scope]
    r = first
    while True:
        pages += 1
        for row in r.get("rows") or []:
            n += 1
            seen.add(row["source"] if not isinstance(row["source"], (dict, list)) else json.dumps(row["source"], sort_keys=True))
        nxt = r.get("next_cursor")
        if not nxt:
            break
        r = inventory.run({"cursor": nxt})
        if pages > 5000:
            return False, f"{label}: 超过 5000 页"
    ok = (n == total) and (len(seen) == n)
    return ok, f"{label}: pages={pages} rows={n} distinct_source={len(seen)} total_matched={total}"


def main():
    conn = connect_ro()
    cur = conn.cursor()
    pj = pick_pj(cur)
    snap0 = snapshot(cur)
    print("PJ(project_key) 已取，H=%s 窗=[%s,%s) 上海时区" % (H, FROM, TO))
    print("snapshot_before", json.dumps(snap0))
    cases = make_cases(pj)
    passed = 0
    for c in cases:
        diffs, tt, tr = compare(c, cur)
        if diffs:
            print("FAIL", c["id"], "; ".join(diffs))
        else:
            passed += 1
            print("ok  ", c["id"], "total=", tr)

    pg = [
        ("P1 turns 无过滤 page_size=7", {"scope": ["turns"], "detail": "titles", "page_size": 7}, "turns"),
        ("P2 facts 时间窗 page_size=13", {"scope": ["facts"], "detail": "titles", "page_size": 13,
                                           "time": {"from": FROM, "to": TO}}, "facts"),
        ("P3 turns 项目 page_size=50", {"scope": ["turns"], "detail": "titles", "page_size": 50,
                                         "projects": [pj]}, "turns"),
    ]
    pg_ok = 0
    for label, params, sc in pg:
        ok, msg = paging(label, params, sc)
        pg_ok += ok
        print("PAGE", "ok" if ok else "FAIL", msg)

    for k, v in alt_options(cur, pj).items():
        print("ALT", k, v)
    snap1 = snapshot(cur)
    print("snapshot_after ", json.dumps(snap1))
    stable = (snap0 == snap1)
    print("STABLE" if stable else "UNSTABLE: 快照前后不同，本次结果作废")
    print(f"PAGING {pg_ok}/3")
    print(f"PASS {passed}/30")
    conn.rollback()
    conn.close()


if __name__ == "__main__":
    main()
