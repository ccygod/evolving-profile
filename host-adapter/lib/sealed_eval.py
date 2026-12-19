"""封印组评测（WP-814，7.0 后 R1 的“静态封印集”）：只出聚合数字、记暴露账本、用满上限提醒换批。

为什么要有封印组：留出集被反复逐题查看后，按它的涨跌决定改动去留本身就在泄漏信息，分数会慢慢偏高。
封印组是另一批从较新对话里出的题，规则是：
- 题目在题库目录下的独立文件（缺省 sealed-v1.jsonl），不进 golden.jsonl；评测默认不跑，要显式 --group sealed。
- 跑完只输出聚合数字：答对数、比例、Wilson 区间、与上一次的配对差值和精确 McNemar、按题型的小计
  （每格少于 MIN_CELL 题不单列）。终端、结果文件、compare、stats 都不出题号、题面、出处、错因。
- 逐题结果另存一个文件（文件头注明不得用于调试），只给本模块的统计函数读，用来做下一次的配对比较。
- 暴露账本：每跑一次记一行（时间、标签、代码版本、分数）。用满上限（缺省 12 次，环境变量
  EP_EVAL_SEALED_LIMIT 可改）后醒目提示“这批封印题该换了”，每日健康检查（ep-health-watch.py）也会发通知；
  超过上限仍可跑，但结果标为“已过期批次”。

题目格式与 golden.jsonl 相同，group 固定为 "sealed"。“库里没有”的孪生题用 check=abstain、source_ids 为空，
可带 twin = {"pair": 配对键, "role": "answerable"|"absent", "type": TWIN_TYPES 之一}。
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

try:
    from . import eval_stats as stats
    from . import memory_eval as me
except ImportError:  # 作为顶层模块加载
    import eval_stats as stats  # type: ignore
    import memory_eval as me  # type: ignore

SEALED_GROUP = me.SEALED_GROUP
DEFAULT_BANK = "sealed-v1.jsonl"
LEDGER_FILE = "sealed-ledger.jsonl"
RESULTS_SUBDIR = "sealed"
LIMIT_ENV = "EP_EVAL_SEALED_LIMIT"
DEFAULT_LIMIT = 12
MIN_CELL = 10
RESULT_KIND = "sealed_run"
ROWS_SCHEMA = "ep.memory-eval.sealed-rows.v1"
ROWS_WARNING = ("不得用于调试：这是封印组的逐题结果，只供 memory-eval.py compare / stats 的统计函数读取聚合数字。"
                "按单题对错去改检索或改题，等于把封印题变成练习题，这批题就作废了。")
RETIRE_MESSAGE = "这批封印题该换了"
TWIN_ROLES = me.TWIN_ROLES
# R1 的六类“库里没有”：近邻缺位、错误前提、主体归属、临时或已撤回状态、跨助手未决冲突、删掉唯一证据后重问
TWIN_TYPES = me.TWIN_TYPES


# ---------------------------------------------------------------- 路径与配置

def bank_path(arg: str | None = None) -> Path:
    """封印题库：--bank 给了就用它（路径或题库目录下的名字），否则 <题库目录>/sealed-v1.jsonl。"""
    return me.resolve_bank(arg) if arg else me.eval_root() / DEFAULT_BANK


def ledger_path(root: Path | None = None) -> Path:
    return (root or me.eval_root()) / LEDGER_FILE


def results_dir(base: Path) -> Path:
    return Path(base) / RESULTS_SUBDIR


def limit(env=None) -> int:
    raw = str((os.environ if env is None else env).get(LIMIT_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LIMIT
    return value if value > 0 else DEFAULT_LIMIT


def is_sealed_selection(groups) -> bool:
    return bool(groups) and SEALED_GROUP in set(groups)


def role_of(question_or_row: dict) -> str:
    twin = question_or_row.get("twin") if isinstance(question_or_row.get("twin"), dict) else {}
    if twin.get("role") in TWIN_ROLES:
        return twin["role"]
    return "absent" if question_or_row.get("check") == "abstain" else "answerable"


# ---------------------------------------------------------------- 暴露账本

def read_ledger(path: Path, batch: str | None = None) -> list[dict]:
    if not Path(path).is_file():
        return []
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (batch is None or row.get("batch") == batch):
            rows.append(row)
    return rows


def status(bank: Path, ledger: Path, cap: int | None = None) -> dict:
    """本批题数、已用次数、剩余次数。只读，不出题目内容。"""
    cap = cap or limit()
    questions = []
    if Path(bank).is_file():
        questions = [q for q in me.load_bank(bank)[0] if q["group"] == SEALED_GROUP]
    used = len(read_ledger(ledger, Path(bank).name))
    return {"batch": Path(bank).name, "bank_exists": Path(bank).is_file(), "questions": len(questions),
            "answerable": sum(1 for q in questions if role_of(q) == "answerable"),
            "absent": sum(1 for q in questions if role_of(q) == "absent"),
            "used": used, "limit": cap, "remaining": max(0, cap - used),
            "retire_due": used >= cap, "expired": used > cap}


def append_ledger(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 聚合

def _cell(rows: list[dict], key: str = "outcome") -> dict:
    det = [r for r in rows if r.get(key) is not None]
    k = sum(1 for r in det if r[key])
    return {"questions": len(rows), "scored": len(det), "pass": k,
            "rate": round(k / len(det), 4) if det else None, "ci95": stats.wilson(k, len(det))}


def _cells(rows: list[dict], field: str, key: str = "outcome") -> dict:
    """按 field 分格；少于 MIN_CELL 题的格不单列，并进“其他（合并）”，合并后仍不足也只报题数。"""
    values = sorted({str(r.get(field)) for r in rows})
    out, small = {}, []
    for v in values:
        part = [r for r in rows if str(r.get(field)) == v]
        if len(part) >= MIN_CELL:
            out[v] = _cell(part, key)
        else:
            small += part
    if small:
        out["其他（合并）" if len(small) >= MIN_CELL else "未单列"] = (
            _cell(small, key) if len(small) >= MIN_CELL else {"questions": len(small)})
    return out


def aggregate(rows: list[dict]) -> dict:
    """封印组的全部对外数字。rows：run_questions 的逐题记录或 minimal_rows 的结果（都只读这里用到的字段）。"""
    ans = [r for r in rows if role_of(r) == "answerable"]
    absent = [r for r in rows if role_of(r) == "absent"]
    twin_ans = [r for r in ans if isinstance(r.get("twin"), dict)]
    out = {"questions": len(rows), "answerable": _cell(ans),
           "needs_judge": sum(1 for r in ans if r.get("check") == "judge"),
           "read_errors": sum(1 for r in rows if r.get("error")),
           "by_kind": _cells(ans, "kind"), "min_cell": MIN_CELL}
    scores = [r["point_score"] for r in ans if r.get("point_score") is not None]
    with_points = [r for r in ans if r.get("has_points")]
    if with_points:
        out["points"] = {"questions_with_points": len(with_points),
                         "mean_point_score": round(sum(scores) / len(scores), 4) if scores else None}
    if len(absent) >= MIN_CELL:
        out["absent"] = {"strict": _cell(absent), "v2": _cell(absent, "outcome_v2")}
    elif absent:
        out["absent"] = {"questions": len(absent)}
    if len(twin_ans) >= MIN_CELL:
        cell = _cell(twin_ans)
        out["twin_answerable"] = {**cell, "false_refusal_rate": round(1 - cell["rate"], 4) if cell["rate"] is not None else None}
    elif twin_ans:
        out["twin_answerable"] = {"questions": len(twin_ans)}
    return out


def minimal_rows(rows: list[dict], questions: list[dict]) -> list[dict]:
    """逐题结果只留统计要用的字段：题号、题型、角色、对错（含逐次）、要点分。不留题面、出处、错因、候选。"""
    by_id = {q["id"]: q for q in questions}
    out = []
    for r in rows:
        q = by_id.get(r["id"], {})
        item = {"id": r["id"], "kind": r["kind"], "check": r["check"], "role": role_of(q or r),
                "outcome": r["outcome"], "outcome_v2": r.get("outcome_v2"),
                "runs": [x.get("outcome") for x in r.get("runs") or []],
                "error": any(x.get("status") == "error" for x in r.get("runs") or []),
                "has_points": r.get("point_recall") is not None,
                "point_score": me.point_score(r)}
        if isinstance(q.get("twin"), dict):
            item["twin"] = {"role": q["twin"].get("role")}
        out.append(item)
    return out


def _outcomes(rows: list[dict]) -> dict:
    return {r["id"]: r.get("outcome") for r in rows if role_of(r) == "answerable"}


def paired_vs(prev_rows: list[dict] | None, rows: list[dict], alpha: float = stats.DEFAULT_ALPHA) -> dict | None:
    """与上一次的配对比较：只出修好数、改坏数、精确 McNemar 与三态裁决，不出是哪几题。"""
    if not prev_rows:
        return None
    pairs = stats.pair_outcomes(_outcomes(prev_rows), _outcomes(rows))
    now = {r["id"]: r for r in rows}
    stable, unknown = 0, False
    for qid in pairs["broken"]:
        runs = [o for o in now[qid].get("runs") or [] if o is not None]
        if len(runs) < 2:
            unknown = True
        elif not any(runs):
            stable += 1
    v = stats.verdict(len(pairs["fixed"]), len(pairs["broken"]), stable_regressions=None if unknown else stable)
    test = stats.mcnemar_exact(len(pairs["fixed"]), len(pairs["broken"]))
    prev_rate = _cell([r for r in prev_rows if role_of(r) == "answerable"])["rate"]
    now_rate = _cell([r for r in rows if role_of(r) == "answerable"])["rate"]
    return {"paired": pairs["paired"], "fixed": len(pairs["fixed"]), "broken": len(pairs["broken"]),
            "difference": round(now_rate - prev_rate, 4) if None not in (now_rate, prev_rate) else None,
            "mcnemar": test, "significant_two_sided": test["p_two_sided"] <= alpha, "decision": v["decision"]}


# ---------------------------------------------------------------- 落盘与读取

def _ts() -> str:
    return dt.datetime.now().strftime("%Y%m%dT%H%M%S")


def _free_stem(directory: Path) -> str:
    stem, n = _ts(), 1
    while (directory / f"{stem}.json").exists():
        n += 1
        stem = f"{_ts()}-{n}"
    return stem


def write_rows(directory: Path, stem: str, rows: list[dict], bank_sha: str) -> Path:
    path = directory / f"{stem}.rows.json"
    path.write_text(json.dumps({"_warning": ROWS_WARNING, "schema": ROWS_SCHEMA, "bank_sha256": bank_sha, "rows": rows},
                               ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def load_rows(result: dict, directory: Path) -> list[dict]:
    name = result.get("rows_file")
    if not name:
        raise ValueError("sealed result has no rows_file")
    data = json.loads((Path(directory) / name).read_text(encoding="utf-8"))
    if data.get("schema") != ROWS_SCHEMA:
        raise ValueError("not a sealed rows file")
    return data["rows"]


def latest(directory: Path, batch: str) -> tuple[dict | None, list[dict] | None]:
    """同一批次最近一次封印结果及其逐题记录（用于配对比较与补跑触发）。"""
    if not Path(directory).is_dir():
        return None, None
    for path in sorted(Path(directory).glob("*.json"), reverse=True):
        if path.name.endswith(".rows.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("kind") == RESULT_KIND and data.get("meta", {}).get("batch") == batch:
                return data, load_rows(data, directory)
        except (OSError, ValueError, KeyError):
            continue
    return None, None


def is_sealed_result(result: dict) -> bool:
    return result.get("kind") == RESULT_KIND


# ---------------------------------------------------------------- 一次封印评测

def run(questions: list[dict], readers: dict, *, bank: Path, results_base: Path, ledger: Path | None = None,
        baseline=None, repeats: int = me.DEFAULT_REPEATS, k: int = me.DEFAULT_BASELINE_K, label: str | None = None,
        source_aliases=None, derived_aliases=None, progress=None, cap: int | None = None, notify=None) -> dict:
    """跑封印组并返回只含聚合数字的结果；逐题记录另存 rows 文件；账本记一行。"""
    cap = cap or limit()
    directory = results_dir(results_base)
    directory.mkdir(parents=True, exist_ok=True)
    ledger = ledger or ledger_path()
    batch = Path(bank).name
    _, prev_rows = latest(directory, batch)
    previous = {r["id"]: r.get("outcome") for r in prev_rows or []}
    full = me.evaluate(questions, readers, bank_path=bank, results_dir=directory, baseline=baseline, repeats=repeats,
                       k=k, label=label, source_aliases=source_aliases, derived_aliases=derived_aliases,
                       progress=progress, write=False, use_previous=False, previous=previous, equivalents="off")
    rows = minimal_rows(full["questions"], questions)
    used_before = len(read_ledger(ledger, batch))
    run_no = used_before + 1
    agg = aggregate(rows)
    meta = {k2: full["meta"].get(k2) for k2 in ("commit", "code_hash", "bank_sha256", "config_hash", "synthetic_type",
                                                "seconds", "as_of_mode")}
    meta.update(batch=batch, run_no=run_no, limit=cap, expired=run_no > cap)
    stem = _free_stem(directory)
    rows_file = write_rows(directory, stem, rows, meta["bank_sha256"])
    result = {"schema": "ep.memory-eval.sealed-result.v1", "kind": RESULT_KIND, "at": full["at"], "label": label,
              "meta": meta, "rows_file": rows_file.name, "summary": agg, "vs_previous": paired_vs(prev_rows, rows),
              "exposure": {"used": run_no, "limit": cap, "remaining": max(0, cap - run_no),
                           "retire_due": run_no >= cap, "expired": run_no > cap}}
    path = directory / f"{stem}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    result["file"] = path.name
    ans = agg["answerable"]
    append_ledger(ledger, {"at": result["at"], "label": label, "batch": batch, "bank_sha256": meta["bank_sha256"],
                           "commit": meta["commit"], "code_hash": meta["code_hash"], "run_no": run_no, "limit": cap,
                           "expired": run_no > cap, "pass": ans["pass"], "scored": ans["scored"], "rate": ans["rate"],
                           "result_file": path.name})
    if run_no >= cap and notify is not None:
        try:
            notify("EP：" + RETIRE_MESSAGE, f"封印题 {batch} 已用 {run_no} 次（上限 {cap}），请换一批新题。")
        except Exception:  # noqa: BLE001 — 通知失败不影响评测
            pass
    return result


def compare(a: dict, b: dict, directory: Path) -> dict:
    """两次封印结果（A 旧、B 新）的配对比较：只出聚合数字。"""
    if not (is_sealed_result(a) and is_sealed_result(b)):
        raise ValueError("compare needs two sealed results")
    out = paired_vs(load_rows(a, directory), load_rows(b, directory)) or {}
    return {"a": {k: a.get(k) for k in ("at", "label")}, "b": {k: b.get(k) for k in ("at", "label")},
            "same_batch": a["meta"].get("batch") == b["meta"].get("batch"),
            "same_version": all(a["meta"].get(k) == b["meta"].get(k) for k in ("code_hash", "bank_sha256", "config_hash")),
            "expired": bool(a["meta"].get("expired") or b["meta"].get("expired")), **out}


def paired_stats(a: dict, b: dict, directory: Path) -> dict:
    """配对统计（精确 McNemar、Wilson、配对差值区间）；只出计数与区间，不出题号。"""
    ra, rb = load_rows(a, directory), load_rows(b, directory)
    report = stats.paired_binary_report(_outcomes(ra), _outcomes(rb), None)
    pa = {r["id"]: r.get("point_score") for r in ra if role_of(r) == "answerable"}
    pb = {r["id"]: r.get("point_score") for r in rb if role_of(r) == "answerable"}
    report["point_score"] = stats.paired_difference_ci(pa, pb, None)
    report["expired"] = bool(a["meta"].get("expired") or b["meta"].get("expired"))
    return report


# ---------------------------------------------------------------- 终端输出

def format_summary(result: dict) -> list[str]:
    s, m, e = result["summary"], result["meta"], result["exposure"]
    ans = s["answerable"]
    lines = []
    if e["expired"]:
        lines.append(f"!!! 已过期批次：{m['batch']} 已用 {e['used']} 次，超过上限 {e['limit']}。本次结果仅供参考。{RETIRE_MESSAGE}。")
    elif e["retire_due"]:
        lines.append(f"!!! {RETIRE_MESSAGE}：{m['batch']} 已用满 {e['used']}/{e['limit']} 次。")
    lines.append(f"封印组 {m['batch']}（第 {e['used']} 次，剩余 {e['remaining']} 次）：可答题 {ans['pass']}/{ans['scored']}"
                 f" = {ans['rate']}  95%区间 {ans['ci95']}  待模型裁判 {s['needs_judge']}  读路径出错 {s['read_errors']}")
    for kind, cell in s["by_kind"].items():
        if "pass" in cell:
            lines.append(f"  [{kind}] {cell['pass']}/{cell['scored']} = {cell['rate']}  95%区间 {cell['ci95']}")
        else:
            lines.append(f"  [{kind}] {cell['questions']} 题（少于 {s['min_cell']} 题，不单列）")
    if s.get("points"):
        lines.append(f"  要点口径平均分 {s['points']['mean_point_score']}（带要点 {s['points']['questions_with_points']} 题）")
    ab = s.get("absent")
    if ab and "strict" in ab:
        lines.append(f"  库里没有的题：严格弃答 {ab['strict']['pass']}/{ab['strict']['scored']}，"
                     f"新口径弃答 {ab['v2']['pass']}/{ab['v2']['scored']}")
    elif ab:
        lines.append(f"  库里没有的题 {ab['questions']} 道（少于 {s['min_cell']} 题，不单列）")
    tw = s.get("twin_answerable")
    if tw and "pass" in tw:
        lines.append(f"  孪生题里的可答题：{tw['pass']}/{tw['scored']}，误拒率 {tw['false_refusal_rate']}")
    v = result.get("vs_previous")
    if v:
        lines.append(f"  与上一次相比：修好 {v['fixed']}，改坏 {v['broken']}，差值 {v['difference']:+}，"
                     f"精确 McNemar 双侧 p={v['mcnemar']['p_two_sided']:.4f}（{'显著' if v['significant_two_sided'] else '不显著'}），"
                     f"裁决 {v['decision']}" if v["difference"] is not None else
                     f"  与上一次相比：修好 {v['fixed']}，改坏 {v['broken']}，裁决 {v['decision']}")
    lines.append(f"  结果文件 {result.get('file')}（只含聚合数字）")
    return lines
