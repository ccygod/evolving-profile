#!/usr/bin/env python3
"""Ask the automatic recall real questions with the old code and the new code, before the new code is installed.

The memory benchmark tests the tools an agent calls. What reaches every prompt takes another way (hook,
controller, relevance rules), and a rule there can refuse the very memory asked for without any test
noticing: "find my exact words" delivered nothing for weeks. This replays past prompts through that way.

    python3 scripts/hook-replay.py collect          # take questions from the work ledger (once; adds, never removes)
    python3 scripts/hook-replay.py expect "PROMPT" "TEXT THAT MUST BE DELIVERED"
    python3 scripts/hook-replay.py labels FILE      # add memories somebody labelled useful or not (over_delivery.py)
    python3 scripts/hook-replay.py                  # installed code against HEAD
    python3 scripts/hook-replay.py --self           # installed code against itself: how much is chance

``deploy-runtime.py --apply`` runs the comparison itself when a commit touches this path, and writes nothing
if it fails. Questions are the owner's own words; they stay in <state root>/eval/hook-replay/questions.jsonl.

Each side gets a temporary home: links to the installation, copies of what recall writes (audit, control
plane, task state), its own controller on a free port. The API and database are the running ones and are only
read, so a change under api/ is not covered. Fails when, on the new side,
  * a hook crashes or returns nothing where the old one answered;
  * a memory listed with ``expect`` is no longer delivered;
  * a prompt loses all its memories although one was clearly on the subject;
  * clearly related memories (local reranker, STRONG or more, unless labelled otherwise) lost minus gained exceed MAX_NET_LOSS;
  * clearly more memories that do not help are delivered, by the labels in <state root>/eval/hook-replay/labels.jsonl
    and a text model fitted to them (over_delivery.py says how, and what it cannot see);
  * the typical hook takes far longer.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import over_delivery  # noqa: E402

LABELS = "eval/hook-replay/labels.jsonl"
LABELLED = 16  # labelled prompts asked besides the questions; each costs about two seconds
QUESTIONS = "eval/hook-replay/questions.jsonl"
API = "http://127.0.0.1:12088"
STRONG = 0.5
MAX_NET_LOSS = 3
MAX_UNSCORED = 0.1    # share of the prompts; above it the comparison says nothing and must be run again
COLLAPSE_FROM = 20    # fewer memories than this say nothing about a collapse
WORKERS = 3  # five made the machine busy enough for recalls to run out of time
# Code that decides what a prompt gets; the last part of the path under the state root.
CODE = {"host-adapter/": "runtime/host-adapter", "controller/": "runtime/controller", "guidance/": "runtime/guidance",
        "events/": "events", "config/": "runtime/config", "ham-os/": "runtime/ham-os"}
ALWAYS_COPIED = ("host-adapter/", "controller/", "guidance/")
COPIED = ("control-plane", "state")          # recall reads and writes these
EMPTY = ("audit", "task-state", "logs", "cache")  # written only; what they hold is not needed
_CLAIM = re.compile(r"claim=([\w:.-]+)[^\]\n]*\]\n\s*- ([^\n]*)")


def relevant(paths: list[str]) -> list[str]:
    """The changed files that can alter what a prompt gets."""
    return [p for p in paths if p.startswith(tuple(CODE)) and p.endswith((".py", ".json"))
            and "/tests/" not in p and not Path(p).name.startswith(("test_", "conftest"))]


def read_questions(state_root: Path) -> list[dict]:
    return read_lines(state_root / QUESTIONS)


def read_lines(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def add_questions(state_root: Path, rows: list[dict]) -> int:
    known = {row["prompt"] for row in read_questions(state_root)}
    fresh = [row for row in rows if row["prompt"] not in known]
    if fresh:
        path = state_root / QUESTIONS
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in fresh)
        path.chmod(0o600)
    return len(fresh)


def add_labels(state_root: Path, rows: list[dict]) -> int:
    """Labelled prompts not there yet; a prompt that is there keeps its line, with new memories appended."""
    path = state_root / LABELS
    kept = {row["prompt"]: row for row in read_lines(path)}
    added = 0
    for row in rows:
        if any(item["label"] not in "DENM" or not item["id"] or not item["text"] for item in row["items"]):
            raise SystemExit("every item needs an id, a text and a label D, E, N or M")
        items = kept.setdefault(row["prompt"], {"prompt": row["prompt"], "items": []})["items"]
        fresh = [item for item in row["items"] if item["id"] not in {i["id"] for i in items}]
        items += fresh
        added += len(fresh)
    if added:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists():
            shutil.copy2(path, path.with_suffix(".jsonl.bak"))
        temporary = path.with_suffix(".tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in kept.values()), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(path)
    return added


def with_labelled(questions: list[dict], labels: list[dict]) -> list[dict]:
    """The questions and some labelled prompts, always the same ones."""
    asked = {q["prompt"] for q in questions}
    spare = sorted((row["prompt"] for row in labels if row["prompt"] not in asked), key=lambda p: hashlib.md5(p.encode()).hexdigest())
    return questions + [{"prompt": prompt} for prompt in spare[:LABELLED]]


def blocks(text: str) -> dict[str, str]:
    """{memory id: its whole block as delivered}."""
    packet = re.search(r"<evolving_profile_memory_packet[\s\S]*?</evolving_profile_memory_packet>", text)
    out = {}
    for block in re.split(r"\n(?=- \[)", packet.group(0).rsplit("</", 1)[0])[1:] if packet else ():
        claim = _CLAIM.match(block[block.index("claim="):]) if "claim=" in block else None
        if claim:
            out[claim.group(1)] = block.strip()
    return out


def collect(limit: int) -> list[dict]:
    """Prompts a person typed in the last 75 days, picked by hash so that a second run picks the same."""
    import psycopg2
    with psycopg2.connect(port=int(os.environ.get("PGPORT", "15432")), dbname=os.environ.get("PGDATABASE", "evolving_profile"),
                          user=os.environ.get("PGUSER", "evolving_profile_admin"),
                          options="-c default_transaction_read_only=on -c statement_timeout=20000") as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT user_request FROM ep_events.work_ledger
                WHERE NOT is_automated AND length(user_request) BETWEEN 18 AND 260 AND user_request !~ '^[<\\[/@#]'
                  AND started_at > now() - interval '75 days'
                GROUP BY user_request ORDER BY md5(user_request) LIMIT %s
                """, (limit,))
            return [{"prompt": row[0]} for row in cur.fetchall()]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Side:
    """One version of the code with a home of its own."""

    def __init__(self, name: str, state_root: Path, home: Path, actions: list[dict] | None):
        self.name, self.home, self.state, self.port = name, home, home / ".evolving-profile", free_port()
        self.python = str(state_root / "runtime/python-3.11/bin/python")
        changed = {prefix for prefix in CODE for a in actions or () if a["path"].startswith(prefix)}
        own = {CODE[p] for p in changed.union(ALWAYS_COPIED)} if actions else set()
        self._build(state_root, own)
        for action in actions or ():
            if not action["path"].startswith(tuple(CODE)):
                continue
            target = self.state / action["live"].relative_to(state_root)
            if action["content"] is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(action["content"])
        self.env = {**os.environ, "HOME": str(home), "EVOLVING_PROFILE_STATE_ROOT": str(self.state),
                    "EP_CODE_ROOT": str(self.state / "runtime"), "EP_SYNTHETIC_TYPE": "eval",
                    "HAM_OS_STATE_ROOT": str(self.state / "memory-os"), "HAM_CONTRACT": str(self.state / "memory-contract-v5.json"),
                    "HAM_CAPTURE_STATE_DIR": str(self.state / "ham-capture"),
                    "PYTHONPATH": ":".join(str(self.state / "runtime" / m) for m in ("controller", "host-adapter", "guidance", "ham-os"))}
        self.process: subprocess.Popen | None = None

    def _build(self, state_root: Path, own: set[str]) -> None:
        self.state.mkdir(parents=True)
        for entry in state_root.iterdir():
            target = self.state / entry.name
            if entry.name in EMPTY:
                target.mkdir()
            elif entry.name in COPIED or entry.name in own:
                shutil.copytree(entry, target, symlinks=True)
            elif entry.name == "runtime":
                target.mkdir()
                for part in entry.iterdir():
                    if f"runtime/{part.name}" in own:
                        shutil.copytree(part, target / part.name, symlinks=True)
                    else:
                        (target / part.name).symlink_to(part)
            elif entry.name == "codex.json":
                text = entry.read_text(encoding="utf-8")
                target.write_text(text.replace("127.0.0.1:12079", f"127.0.0.1:{self.port}"), encoding="utf-8")
            else:
                target.symlink_to(entry)

    def start(self) -> None:
        log = (self.state / "logs/controller.log").open("wb")
        self.process = subprocess.Popen(
            [self.python, str(self.state / "runtime/controller/controller.py"), "--port", str(self.port), "--upstream", API],
            env=self.env, cwd=self.state / "runtime/controller", stdout=log, stderr=log, start_new_session=True)
        for _ in range(60):
            time.sleep(0.5)
            if self.process.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2):
                    return
            except OSError:
                continue
        tail = (self.state / "logs/controller.log").read_text(encoding="utf-8", errors="replace")[-600:]
        raise RuntimeError(f"the {self.name} controller did not start: {tail}")

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)

    def ask(self, prompt: str) -> dict:
        body = json.dumps({"session_id": str(uuid.uuid4()), "prompt": prompt, "cwd": str(self.state / "probe-workspace"),
                           "hook_event_name": "UserPromptSubmit", "memory_prompt_origin": "test_probe"})
        started = time.monotonic()
        try:
            done = subprocess.run([self.python, str(self.state / "runtime/host-adapter/recall.py")], input=body, env=self.env,
                                  capture_output=True, text=True, timeout=60, cwd=self.home)
        except subprocess.TimeoutExpired:
            return {"text": "", "memories": {}, "blocks": {}, "seconds": 60.0, "crash": "no answer in 60 s"}
        text = ""
        if done.stdout.strip():
            try:
                text = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
            except (ValueError, KeyError, TypeError):
                text = done.stdout
        crash = done.stderr.strip()[-200:] if done.returncode or "Unexpected error" in done.stderr else ""
        return {"text": text, "memories": dict(_CLAIM.findall(text)), "blocks": blocks(text), "seconds": time.monotonic() - started, "crash": crash}


def reranker():
    sys.path.insert(0, str(ROOT / "host-adapter"))
    from lib import relevance_judge
    return lambda prompt, texts: relevance_judge.ask_api(API, relevance_judge.question(prompt), texts)


def verdict(rows: list[dict], score, labels: list[dict] | None = None) -> dict:
    """``rows``: {prompt, expect, old, new} with the two answers. ``score(prompt, texts)`` gives 0..1 each or None."""
    fails, notes, lost, gained, unscored = [], [], [], [], 0
    # The reranker calls an old request "clearly related" to a new one like it; a person's label outranks it.
    no_loss = {(row["prompt"], item["id"]) for row in labels or () for item in row["items"] if item["label"] != "D"}
    for row in rows:
        old, new, short = row["old"], row["new"], " ".join(row["prompt"].split())[:40]
        if new["crash"] and not old["crash"]:
            fails.append(f"crash: {short} | {new['crash']}")
        elif old["text"] and not new["text"]:
            fails.append(f"empty answer: {short}")
        for wanted in row.get("expect") or ():
            if wanted not in new["text"]:
                (fails if wanted in old["text"] else notes).append(f"not delivered: {short} | {wanted[:40]}")
        gone = [k for k in old["memories"] if k not in new["memories"]]
        come = [k for k in new["memories"] if k not in old["memories"]]
        if not gone and not come:
            continue
        values = score(row["prompt"], [old["memories"][k][:160] for k in gone] + [new["memories"][k][:160] for k in come])
        if values is None:
            unscored += 1
            notes.append(f"not scored: {short}")
            continue
        strong = [old["memories"][k][:60] for k, v in zip(gone, values) if v >= STRONG and (row["prompt"], k) not in no_loss]
        lost += [f"{short} | {text}" for text in strong]
        gained += [f"{short} | {new['memories'][k][:60]}" for k, v in zip(come, values[len(gone):]) if v >= STRONG]
        if strong and not new["memories"]:
            fails.append(f"lost every memory: {short} | {strong[0]}")
    delivered = [sum(len(r[side]["memories"]) for r in rows) for side in ("old", "new")]
    # Without scores nothing counts as lost: 68 memories down to none once passed with 34 notes.
    if unscored > MAX_UNSCORED * len(rows):
        fails.append(f"not valid: {unscored} of {len(rows)} prompts changed and could not be scored (is the reranker up?)")
    if delivered[0] >= COLLAPSE_FROM and delivered[1] < delivered[0] / 2:
        fails.append(f"the new code delivers less than half: {delivered[0]} -> {delivered[1]}")
    if len(lost) - len(gained) > MAX_NET_LOSS:
        fails.append(f"{len(lost)} clearly related memories lost, {len(gained)} gained")
    # What one run brought: ``settle`` adds up two runs of the new code, which must not count as delivering more.
    over = over_delivery.assess([(r["prompt"], r["old"].get("blocks") or {}, r["new"].get("blocks") or {}) for r in rows], labels or [])
    if over["worse"]:
        fails.append(f"more memories that do not help: {over['rise']:+.1f} a prompt, useful share {over['share']:+.0%}")
    times = [statistics.median(r[side]["seconds"] for r in rows) for side in ("old", "new")]
    if times[1] > 2 * times[0] + 1:
        fails.append(f"slower: {times[0]:.1f} s -> {times[1]:.1f} s")
    if not any(r["old"]["memories"] for r in rows):
        fails.append("the installed code delivered no memory at all; the services or the output format changed")
    return {"passed": not fails, "fails": fails, "notes": notes, "lost": lost, "gained": gained, "over": over, "seconds": times,
            "delivered": delivered}


def settle(old: dict, new: dict, old_again: dict, new_again: dict) -> tuple[dict, dict]:
    """A recall sometimes runs out of time and brings less. A memory counts as lost only when the old code
    brought it twice and the new code not once."""
    steady = {k: v for k, v in old["memories"].items() if k in old_again["memories"]}
    crash = new["crash"] and new_again["crash"]
    return ({**old, "memories": steady, "text": old["text"] if old_again["text"] else ""},
            {**new, "memories": {**new["memories"], **new_again["memories"]}, "text": (new["text"] + "\n" + new_again["text"]).strip(),
             "crash": crash})


def compare(state_root: Path, actions: list[dict] | None) -> dict:
    """The installation as it is against the installation with ``actions`` (from deploy-runtime) applied."""
    labels = read_lines(state_root / LABELS)
    questions = with_labelled(read_questions(state_root), labels)
    with tempfile.TemporaryDirectory(prefix="ep-hook-replay-") as tmp:
        sides = []
        try:
            for name, change in (("old", None), ("new", actions)):
                sides.append(Side(name, state_root, Path(tmp).resolve() / name, change))
            with ThreadPoolExecutor(WORKERS) as pool:
                list(pool.map(Side.start, sides))
                # The first question loads the reranker and fills caches; its answer does not count.
                list(pool.map(lambda side: side.ask(questions[0]["prompt"]), sides))
                jobs = [(side, q["prompt"]) for q in questions for side in sides]
                answers = list(pool.map(lambda job: job[0].ask(job[1]), jobs))
                doubtful = [i for i, q in enumerate(questions) if answers[2 * i + 1]["crash"] or not answers[2 * i + 1]["text"]
                            or set(answers[2 * i]["memories"]) - set(answers[2 * i + 1]["memories"])
                            or any(w not in answers[2 * i + 1]["text"] for w in q.get("expect") or ())]
                again = list(pool.map(lambda job: job[0].ask(job[1]), [(side, questions[i]["prompt"]) for i in doubtful for side in sides]))
                for n, i in enumerate(doubtful):
                    answers[2 * i], answers[2 * i + 1] = settle(answers[2 * i], answers[2 * i + 1], again[2 * n], again[2 * n + 1])
        finally:
            for side in sides:
                side.stop()
    rows = [{**q, "old": answers[2 * i], "new": answers[2 * i + 1]} for i, q in enumerate(questions)]
    return verdict(rows, reranker(), labels)


def over_line(over: dict) -> str:
    if over["status"] != "assessed":
        return f"extra memories: not checked ({over['reason']})"
    (old, new), (u_old, u_new) = over["delivered"], over["useful"]
    return (f"extra memories: estimated useful {u_old:.0f} of {old} -> {u_new:.0f} of {new}; not useful {over['rise']:+.1f} a prompt, "
            f"worse in {over['steady']:.0%} of resamples; {over['labelled']} memories have a label")


def report(result: dict, count: int) -> str:
    old, new = result["delivered"]
    lines = [f"replayed {count} prompts: memories {old} -> {new}, clearly related lost {len(result['lost'])} gained "
             f"{len(result['gained'])}, typical {result['seconds'][0]:.1f} s -> {result['seconds'][1]:.1f} s", over_line(result["over"])]
    lines += [f"  new, labelled no use: {' '.join(p.split())[:40]} | {' '.join(t.split('claim=')[-1].split())[37:110]}"
              for p, t in result["over"].get("known_useless", ())[:6]]
    for name, sign in (("fails", "  FAIL"), ("notes", "  note"), ("lost", "  -"), ("gained", "  +")):
        lines += [f"{sign} {row}" for row in result[name][:12]]
    return "\n".join(lines + ["passed" if result["passed"] else "FAILED"])


def deploy_actions(state_root: Path, ref: str) -> list[dict]:
    spec = importlib.util.spec_from_file_location("deploy_runtime", ROOT / "scripts/deploy-runtime.py")
    deploy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy)
    state = deploy.read_state(state_root)
    actions, problems = deploy.plan(state["commit"], deploy.commit_id(ref), state_root, deploy.new_modules(state))
    if problems:
        raise SystemExit("\n".join(problems))
    return actions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", choices=("run", "collect", "expect", "labels"), default="run")
    parser.add_argument("words", nargs="*")
    parser.add_argument("--self", action="store_true", help="compare the installed code with itself")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--limit", type=int, default=28)
    parser.add_argument("--state-root", type=Path,
                        default=Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile"))
    args = parser.parse_args(argv)
    state_root = args.state_root.expanduser().resolve()
    if args.command == "collect":
        print(f"added {add_questions(state_root, collect(args.limit))}, now {len(read_questions(state_root))}")
        return 0
    if args.command == "expect":
        if len(args.words) < 2:
            parser.error("expect needs a prompt and at least one text")
        print(f"added {add_questions(state_root, [{'prompt': args.words[0], 'expect': args.words[1:]}])}")
        return 0
    if args.command == "labels":
        if len(args.words) != 1:
            parser.error("labels needs one file")
        print(f"added {add_labels(state_root, read_lines(Path(args.words[0])))} labels, now {len(read_lines(state_root / LABELS))} prompts")
        return 0
    questions = read_questions(state_root)
    if not questions:
        print("no questions yet; run: hook-replay.py collect")
        return 2
    actions = None if getattr(args, "self") else deploy_actions(state_root, args.ref)
    if actions is not None and not relevant([a["path"] for a in actions]):
        print("nothing to compare: no change that reaches the automatic recall")
        return 0
    result = compare(state_root, actions)
    print(report(result, len(with_labelled(questions, read_lines(state_root / LABELS)))))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
