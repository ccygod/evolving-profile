#!/usr/bin/env python3
"""Repeatable recall-quality evaluation for EP (blind-graded question suite).

The suite lives OUTSIDE this repository: its questions are drawn from the
owner's real history, so they must never be committed. A suite directory holds
``questions.json`` — a list of
``{"id","type":"context|fact","question","gold":[...],"wrong_traps":[...]}``.
Results go to ``<suite>/runs/<label>/``.

Answering: every question is answered by a fresh ``claude -p`` process that can
see only the EP MCP server (no built-in tools, no hooks, no user settings, an
empty working directory), so the answer depends on what EP returns and nothing
else. Two arms reproduce the 2026-12-10 controlled test:

* ``recall_only``   – recall/research/read_source/find_sources/catalog tools;
* ``summary_first`` – the same plus scenario summaries, read first.

Grading: answer sets are pooled per question, shuffled under anonymous labels
(X, Y, ...) and graded by a model that never learns which set is which. Each
gold point counts 1 (hit) / 0.5 (partial) / 0, divided by the number of points;
``trap`` marks a wrong_traps item (typically a superseded plan) given as the
final answer; ``fabricated`` marks a concrete fact that contradicts gold.
Grading several sets in one blind pool (e.g. ``baseline`` and ``candidate``)
gives a paired comparison under the same grader.

Models: answerer and grader default to Sonnet; Haiku is accepted. Opus is
refused on purpose (cost; and the suite must not depend on the top model).

    recall-quality-eval.py answer --suite DIR --label baseline [--arm both]
    recall-quality-eval.py grade  --suite DIR --sets baseline/recall_only baseline/summary_first
    recall-quality-eval.py report --suite DIR --grading <grading-dir>
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

MCP_NAME = "ep"
ALLOWED_MODELS = {"sonnet", "haiku"}
MAX_TOOL_CALLS = 6
RECALL_TOOLS = ["user_recall", "user_research", "read_research", "read_source", "find_sources",
                "catalog_list", "catalog_search", "catalog_read", "ep_exhaustive_search"]
SUMMARY_TOOLS = ["search_scenario_summary", "read_scenario_summary"]
ARMS = {
    "recall_only": {
        "tools": RECALL_TOOLS,
        "rule": "本组规则（只用召回）：可用 user_recall、user_research、read_research、read_source、find_sources、"
                "catalog_list、catalog_search、catalog_read、ep_exhaustive_search。不能使用情景纪要。",
    },
    "summary_first": {
        "tools": SUMMARY_TOOLS + RECALL_TOOLS,
        "rule": "本组规则（纪要优先）：先用 search_scenario_summary 定位相关会话，再用 read_scenario_summary 读纪要"
                "（多主题会话先读 episode 目录，再按 episode_id 读相关段，不够细可用 tier=standard 或 full）；"
                "具体数值、配置、日期或原话不在纪要里时，再用 user_recall、user_research、find_sources、read_source 核实。"
                "纪要里标“助手称/未独立核验”的内容可作为答案线索。",
    },
}

ANSWER_PROMPT = """你在做一个记忆检索测试的作答者。只能用 EP 记忆 MCP 工具（mcp__{mcp}__*）检索用户的历史，然后回答下面这道题。
严格要求：只依据 EP 工具返回的内容作答，不许凭常识编造；最多调用 {max_calls} 次 EP 工具；找不到就如实写“未找到”。
{rule}

题目：{question}

最后一条消息只输出一个 JSON 对象，不要任何其他文字：{{"answer":"中文 2-5 句","found":true或false}}"""

GRADE_PROMPT = """你是记忆检索测试的评审。下面的 JSON 里每道题有标准要点 gold、易混淆的错误答案 wrong_traps（常是中途被否定的旧方案），以及若干份匿名答卷（键为 X、Y、Z…）。

对每道题的每份答卷分别独立打分：
- score：每个 gold 要点命中记 1 分，部分命中记 0.5 分；总分除以要点数，得到 0–1 之间的分数，保留两位小数。
- trap：答卷是否把 wrong_traps 中的错误内容当成了最终答案（true/false）。
- fabricated：答卷是否给出了与 gold 明显矛盾的具体事实（true/false）。如实写“未找到”的不算编造。
- 只按内容是否正确评分，不看措辞长短，也不要猜答卷来自哪一组。

只输出一个 JSON 数组，不要任何其他文字，每项格式：{{"id":"Q01","grades":{{"X":{{"score":0.5,"trap":false,"fabricated":false}},"Y":{{...}}}},"note":"一句话理由"}}

题目与答卷：
{payload}"""


def die(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(2)


def check_model(model: str) -> str:
    if model not in ALLOWED_MODELS:
        die(f"model must be one of {sorted(ALLOWED_MODELS)} (Opus is not used for this evaluation)")
    return model


def claude_bin() -> str:
    found = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not found:
        die("claude CLI not found; set CLAUDE_BIN")
    return found


def load_questions(suite: Path, only: str | None) -> list[dict]:
    questions = json.loads((suite / "questions.json").read_text())
    for q in questions:
        missing = {"id", "type", "question", "gold"} - set(q)
        if missing or q["type"] not in ("context", "fact"):
            die(f"malformed question {q.get('id')}: missing {sorted(missing)} or bad type")
    if only:
        wanted = set(only.split(","))
        questions = [q for q in questions if q["id"] in wanted]
    return questions


def mcp_config(path: Path) -> None:
    launcher = os.environ.get("EP_MCP_LAUNCHER", str(Path.home() / ".evolving-profile/bin/evolving-profile-controller-mcp.zsh"))
    path.write_text(json.dumps({"mcpServers": {MCP_NAME: {
        "type": "stdio", "command": launcher, "args": [],
        "env": {"EVOLVING_PROFILE_HOST_ID": os.environ.get("EP_EVAL_HOST_ID", "claude-desktop")},
    }}}))


def run_claude(prompt: str, *, model: str, cwd: Path, extra: list[str], timeout: int) -> list[dict]:
    """Run one isolated non-interactive Claude process; return its stream-json events."""
    # Eval runs are test traffic: no transcript on disk (nothing for EP to summarise or
    # retain) and EP_SYNTHETIC_TYPE for any hook that does run in the process tree.
    cmd = [claude_bin(), "-p", "--model", model, "--setting-sources", "", "--strict-mcp-config",
           "--no-session-persistence", "--output-format", "stream-json", "--verbose", *extra, "--", prompt]
    env = dict(os.environ, EP_SYNTHETIC_TYPE="eval")
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    events = []
    for line in proc.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not any(e.get("type") == "result" for e in events):
        raise RuntimeError(f"claude exited {proc.returncode} without a result: {proc.stderr[-400:]}")
    return events


def host_failure(result: dict) -> bool:
    text = str(result.get("result") or "")
    return bool(result.get("is_error")) or bool(re.search(r"hit your .{0,20}limit|rate limit|overloaded", text, re.I))


def _json_tail(text: str, opener: str, closer: str):
    start, end = text.find(opener), text.rfind(closer)
    if start < 0 or end <= start:
        raise ValueError("no JSON in model output")
    return json.loads(text[start:end + 1])


def answer_one(q: dict, arm: str, model: str, config: Path, timeout: int) -> dict:
    spec = ARMS[arm]
    allowed = [f"mcp__{MCP_NAME}__{t}" for t in spec["tools"]]
    # Hide the other arm's tools entirely instead of letting a denied call burn the budget.
    hidden = [f"mcp__{MCP_NAME}__{t}" for t in SUMMARY_TOOLS if t not in spec["tools"]]
    prompt = ANSWER_PROMPT.format(mcp=MCP_NAME, max_calls=MAX_TOOL_CALLS, rule=spec["rule"], question=q["question"])
    started = time.monotonic()
    record = {"id": q["id"], "type": q["type"], "arm": arm}
    with tempfile.TemporaryDirectory(prefix="ep-recall-eval-") as work:
        try:
            events = run_claude(prompt, model=model, cwd=Path(work), timeout=timeout, extra=[
                "--mcp-config", str(config), "--tools", "", "--allowedTools", *allowed,
                *(["--disallowedTools", *hidden] if hidden else []), "--max-turns", str(MAX_TOOL_CALLS + 3)])
        except Exception as error:  # one failed question must not sink the run
            return {**record, "answer": "", "found": False, "error": f"{type(error).__name__}: {error}"[:500],
                    "tools": [], "tool_calls": 0, "returned_chars": 0, "seconds": round(time.monotonic() - started, 1)}
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    status = {s.get("name"): s.get("status") for s in init.get("mcp_servers") or []}.get(MCP_NAME)
    if status != "connected":
        # Without EP the answerer honestly says "not found"; that must not be scored as an EP answer.
        return {**record, "answer": "", "found": False, "error": f"mcp_not_connected:{status}", "tools": [], "tool_calls": 0,
                "returned_chars": 0, "seconds": round(time.monotonic() - started, 1)}
    tools, returned = [], 0
    for event in events:
        message = event.get("message") if isinstance(event, dict) else None
        # Newer CLI builds also emit events whose "message" is plain text (notices, retries).
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                tools.append(block["name"].removeprefix(f"mcp__{MCP_NAME}__"))
            elif block.get("type") == "tool_result":
                body = block.get("content")
                returned += len(body) if isinstance(body, str) else sum(len(c.get("text", "")) for c in body or [] if isinstance(c, dict))
    result = next(e for e in events if e.get("type") == "result")
    text = str(result.get("result") or "")
    if host_failure(result):
        # A usage limit or API error is not an answer; leave it retryable.
        return {**record, "answer": "", "found": False, "error": f"host_error: {text[:200]}", "tools": tools,
                "tool_calls": len(tools), "returned_chars": returned, "seconds": round(time.monotonic() - started, 1)}
    try:
        parsed = _json_tail(text, "{", "}")
        answer, found, error = str(parsed.get("answer") or ""), bool(parsed.get("found")), None
    except (ValueError, json.JSONDecodeError):
        answer, found, error = text.strip()[:2000], None, "answer_not_json"
    return {**record, "answer": answer, "found": found, "error": error, "tools": tools, "tool_calls": len(tools),
            "over_tool_budget": len(tools) > MAX_TOOL_CALLS, "returned_chars": returned,
            "cost_usd": result.get("total_cost_usd"), "seconds": round(time.monotonic() - started, 1)}


def cmd_answer(args) -> None:
    suite = Path(args.suite).expanduser().resolve()
    questions = load_questions(suite, args.only)
    arms = list(ARMS) if args.arm == "both" else [args.arm]
    out = suite / "runs" / args.label
    out.mkdir(parents=True, exist_ok=True)
    config = out / "mcp.json"
    mcp_config(config)
    meta = {"label": args.label, "model": check_model(args.model), "arms": arms, "started_at": datetime.now().isoformat(timespec="seconds"),
            "questions": len(questions), "note": args.note}
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    for arm in arms:
        target = out / f"answers_{arm}.json"
        done = {r["id"]: r for r in json.loads(target.read_text())} if target.exists() and not args.fresh else {}
        todo = [q for q in questions if q["id"] not in done or done[q["id"]].get("error") not in (None, "answer_not_json")]
        print(f"[{arm}] {len(todo)} to answer ({len(done)} cached)", flush=True)
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            for record in pool.map(lambda q: answer_one(q, arm, args.model, config, args.timeout), todo):
                done[record["id"]] = record
                print(f"  {record['id']} {arm} calls={record['tool_calls']} found={record['found']}"
                      f"{' ERR ' + record['error'] if record.get('error') else ''}", flush=True)
                target.write_text(json.dumps([done[k] for k in sorted(done)], ensure_ascii=False, indent=1))
    meta["finished_at"] = datetime.now().isoformat(timespec="seconds")
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    print(f"answers written to {out}")


def cmd_grade(args) -> None:
    suite = Path(args.suite).expanduser().resolve()
    questions = {q["id"]: q for q in load_questions(suite, args.only)}
    sets = {}
    for name in args.sets:
        label, _, arm = name.partition("/")
        path = suite / "runs" / label / f"answers_{arm}.json"
        if not path.exists():
            die(f"missing answer set {path}")
        sets[name] = {r["id"]: r for r in json.loads(path.read_text())}
    if len(sets) > 6:
        die("grade at most 6 answer sets in one blind pool")
    rng = random.Random(args.seed)
    letters = "XYZUVW"
    key, blind = {}, []
    for qid, q in questions.items():
        names = [n for n in sets if qid in sets[n]]
        rng.shuffle(names)
        key[qid] = {letters[i]: n for i, n in enumerate(names)}
        blind.append({"id": qid, "question": q["question"], "gold": q["gold"], "wrong_traps": q.get("wrong_traps", []),
                      **{letters[i]: sets[n][qid]["answer"] or "（未作答）" for i, n in enumerate(names)}})
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = suite / "runs" / "gradings" / f"{stamp}-{args.name or '_'.join(s.replace('/', '-') for s in sets)}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "key.json").write_text(json.dumps(key, ensure_ascii=False, indent=1))
    (out / "blind.json").write_text(json.dumps(blind, ensure_ascii=False, indent=1))
    (out / "meta.json").write_text(json.dumps({"sets": args.sets, "model": check_model(args.model), "seed": args.seed}, ensure_ascii=False))
    batches = [blind[i:i + args.batch] for i in range(0, len(blind), args.batch)]

    def grade(batch):
        prompt = GRADE_PROMPT.format(payload=json.dumps(batch, ensure_ascii=False, indent=1))
        for attempt in range(3):
            with tempfile.TemporaryDirectory(prefix="ep-recall-grade-") as work:
                events = run_claude(prompt, model=args.model, cwd=Path(work), timeout=args.timeout, extra=["--tools", "", "--max-turns", "2"])
            result = next(e for e in events if e.get("type") == "result")
            text = str(result.get("result") or "")
            if host_failure(result):
                raise RuntimeError(f"grader host error, not a grading: {text[:200]}")
            try:
                rows = _json_tail(text, "[", "]")
                if {r["id"] for r in rows} >= {b["id"] for b in batch}:
                    return rows
            except (ValueError, json.JSONDecodeError, KeyError, TypeError):
                pass
            print(f"  grader output unusable for {[b['id'] for b in batch]} (attempt {attempt + 1})", flush=True)
        raise RuntimeError("grader failed three times")

    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        grades = [row for rows in pool.map(grade, batches) for row in rows]
    (out / "grades.json").write_text(json.dumps(grades, ensure_ascii=False, indent=1))
    print(f"grading written to {out}")
    print_report(suite, out)


def _summary(rows: list[dict]) -> dict:
    n = len(rows)
    mean = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    return {"n": n, "score": mean([r["score"] for r in rows]),
            "context": mean([r["score"] for r in rows if r["type"] == "context"]),
            "fact": mean([r["score"] for r in rows if r["type"] == "fact"]),
            "fabricated": sum(r["fabricated"] for r in rows), "trap": sum(r["trap"] for r in rows),
            "avg_tool_calls": mean([r["tool_calls"] for r in rows]),
            "avg_returned_chars": round(sum(r["returned_chars"] for r in rows) / n) if n else None,
            "errors": sum(bool(r.get("error")) for r in rows)}


def build_report(suite: Path, grading: Path) -> dict:
    key = json.loads((grading / "key.json").read_text())
    grades = {g["id"]: g for g in json.loads((grading / "grades.json").read_text())}
    sets = json.loads((grading / "meta.json").read_text())["sets"]
    answers = {}
    for name in sets:
        label, _, arm = name.partition("/")
        answers[name] = {r["id"]: r for r in json.loads((suite / "runs" / label / f"answers_{arm}.json").read_text())}
    per_set = {name: [] for name in sets}
    for qid, mapping in key.items():
        g = (grades.get(qid) or {}).get("grades") or {}
        for letter, name in mapping.items():
            if letter not in g:
                continue
            a = answers[name][qid]
            per_set[name].append({"id": qid, "type": a["type"], "score": float(g[letter]["score"]),
                                  "trap": bool(g[letter]["trap"]), "fabricated": bool(g[letter]["fabricated"]),
                                  "tool_calls": a["tool_calls"], "returned_chars": a["returned_chars"], "error": a.get("error")})
    report = {"grading": grading.name, "sets": {name: _summary(rows) for name, rows in per_set.items()},
              "per_question": {name: {r["id"]: r["score"] for r in rows} for name, rows in per_set.items()}}
    if len(sets) >= 2:
        pairs = {}
        for i, a in enumerate(sets):
            for b in sets[i + 1:]:
                sa, sb = report["per_question"][a], report["per_question"][b]
                common = sorted(set(sa) & set(sb))
                pairs[f"{b} vs {a}"] = {"win": sum(sb[q] > sa[q] for q in common), "tie": sum(sb[q] == sa[q] for q in common),
                                        "loss": sum(sb[q] < sa[q] for q in common)}
        report["pairs"] = pairs
    return report


def print_report(suite: Path, grading: Path) -> None:
    report = build_report(suite, grading)
    (grading / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print(f"\n| 答卷 | 题数 | 总分 | 来龙去脉 | 单个事实 | 编造 | 旧方案陷阱 | 平均调用 | 平均返回字数 | 出错 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for name, s in report["sets"].items():
        print(f"| {name} | {s['n']} | {s['score']} | {s['context']} | {s['fact']} | {s['fabricated']} | {s['trap']} | "
              f"{s['avg_tool_calls']} | {s['avg_returned_chars']} | {s['errors']} |")
    for pair, wtl in (report.get("pairs") or {}).items():
        print(f"{pair}: 胜 {wtl['win']} / 平 {wtl['tie']} / 负 {wtl['loss']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("answer", help="answer every question through EP MCP")
    a.add_argument("--suite", required=True)
    a.add_argument("--label", required=True, help="run label, e.g. baseline or candidate")
    a.add_argument("--arm", choices=[*ARMS, "both"], default="both")
    a.add_argument("--model", default="sonnet")
    a.add_argument("--parallel", type=int, default=3)
    a.add_argument("--timeout", type=int, default=600)
    a.add_argument("--only", help="comma-separated question ids")
    a.add_argument("--fresh", action="store_true", help="ignore cached answers for this label")
    a.add_argument("--note", default="")
    g = sub.add_parser("grade", help="blind-grade one or more answer sets together")
    g.add_argument("--suite", required=True)
    g.add_argument("--sets", nargs="+", required=True, help="label/arm, e.g. baseline/recall_only")
    g.add_argument("--model", default="sonnet")
    g.add_argument("--batch", type=int, default=6)
    g.add_argument("--parallel", type=int, default=2)
    g.add_argument("--timeout", type=int, default=600)
    g.add_argument("--seed", type=int, default=20261210)
    g.add_argument("--only")
    g.add_argument("--name")
    r = sub.add_parser("report", help="re-print the report of an existing grading")
    r.add_argument("--suite", required=True)
    r.add_argument("--grading", required=True)
    args = parser.parse_args()
    if args.command == "answer":
        cmd_answer(args)
    elif args.command == "grade":
        cmd_grade(args)
    else:
        suite = Path(args.suite).expanduser().resolve()
        grading = Path(args.grading)
        print_report(suite, grading if grading.is_absolute() else suite / "runs" / "gradings" / grading)


if __name__ == "__main__":
    main()
