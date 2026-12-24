#!/usr/bin/env python3
"""Keep the recurring kinds of defect from growing back: each count below may go down, never up.

Reviews of this system kept finding the same few kinds of problem in new places. Fixing instances
does not end that; refusing new ones does. This gate counts the constructs behind them and compares
with config/arch-baseline.json. deploy-runtime.py --apply refuses a commit that adds one.

  silent_except      a broad ``except`` that neither uses the error nor calls anything: the failure
                     leaves no trace, so a lane, a hook or a job can be dead for weeks
  unregistered_env   an EP_* / EVOLVING_PROFILE_* name read by code but absent from the mechanism
                     registry: a switch nobody can list, test or retire
  dead_switch        a registered switch no code reads: it looks controllable and is not
  unguarded_model    a file that posts to a model endpoint itself, outside the routed client and the
                     daily budget guard
  state_overwrite    a JSON state file written in place (``write_text(json.dumps``): a crash in the
                     middle leaves half a file, two writers lose one of the updates
  time_phrases       a second reading of Chinese time phrases: a pattern that lists them (昨天|上周|本月) or takes
                     dates apart (\\d月), or a function that turns them into days. What such a phrase means is
                     decided in host-adapter/lib/time_phrases.py; three copies of it gave three answers

    arch-ratchet.py [--ref COMMIT]     compare; exit 1 when a count grew
    arch-ratchet.py --list KIND        show where they are
    arch-ratchet.py --update           record lower counts (never records a higher one)

A new case that is really needed carries ``ratchet: <reason>`` in a comment on its line or the line above.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "config/arch-baseline.json"
REGISTRY = "config/mechanism-registry.json"
AREAS = ("api/evolving_profile_api/", "controller/", "host-adapter/", "guidance/", "v6/", "events/", "status/", "scripts/",
         "claude-code/")
KINDS = ("silent_except", "unregistered_env", "dead_switch", "unguarded_model", "state_overwrite", "time_phrases")
ENV_NAME = re.compile(r"^(?:EP|EVOLVING_PROFILE)_[A-Z0-9_]+$")
MODEL_ENDPOINT = re.compile(r"/chat/completions|/v1/messages\b")
# The routed client: every call through it is already counted and capped.
ROUTED = ("api/evolving_profile_api/engine/", "guidance/llm_budget_guard.py")
# The owner of time phrases and its verbatim copy for the API (host-adapter/test_time_phrases.py compares them).
TIME_OWNERS = ("host-adapter/lib/time_phrases.py", "api/evolving_profile_api/engine/time_phrases.py")
TIME_WORD = re.compile(r"[昨今明][天日晚]|[前后]天|[上下本这]个?[周月]|[去今明前]年|星期|礼拜|季度|[上中下]旬|月[初底]|年[初底]")
TIME_NUMBER = re.compile(r"\\d(?:\{\d,?\d?\}|\+)?\)?(?:\\s\*)?\[?[年月]")
SELF = "scripts/arch-ratchet.py"


def is_source(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (path.startswith(AREAS) and path.endswith(".py") and "/tests/" not in path and path != SELF
            and not name.startswith("test_") and name != "conftest.py")


def read_tree(ref: str | None) -> dict[str, str]:
    """{path: text} of the sources plus the registry and the baseline; ref None reads the working tree."""
    if ref is None:
        listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard", "-z"], check=True, capture_output=True)
        paths = [p for p in listed.stdout.decode().split("\0") if p and (is_source(p) or p in (BASELINE, REGISTRY))]
        return {p: (ROOT / p).read_text(encoding="utf-8", errors="replace") for p in paths if (ROOT / p).is_file()}
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "-r", "-z", "--name-only", ref], check=True, capture_output=True)
    paths = [p for p in listed.stdout.decode().split("\0") if p and (is_source(p) or p in (BASELINE, REGISTRY))]
    request = "".join(f"{ref}:{p}\n" for p in paths).encode()
    out = subprocess.run(["git", "-C", str(ROOT), "cat-file", "--batch"], input=request, check=True, capture_output=True).stdout
    tree, at = {}, 0
    for path in paths:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[-1])
        tree[path] = out[end + 1:end + 1 + size].decode("utf-8", errors="replace")
        at = end + 2 + size
    return tree


def _broad(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(getattr(n, "id", None) in ("Exception", "BaseException") for n in names)


def _silent(handler: ast.ExceptHandler) -> bool:
    nodes = [n for stmt in handler.body for n in ast.walk(stmt)]
    if any(isinstance(n, (ast.Call, ast.Raise)) for n in nodes):
        return False
    return not (handler.name and any(isinstance(n, ast.Name) and n.id == handler.name for n in nodes))


def _state_overwrite(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "write_text" and node.args):
        return False
    target = ast.unparse(node.func.value)
    if re.search(r"tmp|temp", target, re.I):  # written aside, then renamed over the real file
        return False
    return any(isinstance(n, ast.Attribute) and n.attr == "dumps" for n in ast.walk(node.args[0]))


def _lists_time_phrases(value: str) -> bool:
    """A pattern, not prose: alternatives that name three or more time words, or digits followed by 年 / 月."""
    listed = {w for part in value.split("|") for w in TIME_WORD.findall(part)[:1]} if "|" in value else set()
    return len(listed) >= 3 or bool(TIME_NUMBER.search(value))


def _computes_time_phrases(node: ast.AST) -> bool:
    """A function that both knows the words (in any form, a dict of 昨天: -1 too) and moves dates."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    inside = list(ast.walk(node))
    words = {n.value for n in inside if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and len(n.value) <= 6 and TIME_WORD.search(n.value)}
    return len(words) >= 3 and any(isinstance(n, (ast.Name, ast.Attribute)) and getattr(n, "id", getattr(n, "attr", "")) == "timedelta"
                                   for n in inside)


def read_in_code(key: str, code: str) -> bool:
    """Whether some code names the switch; `enabled` says nothing by itself, the section above it does."""
    parts = key.split(".")
    leaf = parts[-2] if parts[-1] in ("enabled", "apply_enabled") and len(parts) > 1 else parts[-1]
    return bool(re.search(rf"\b{re.escape(leaf)}\b", code))


def scan(tree: dict[str, str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {kind: [] for kind in KINDS}
    registry = json.loads(tree.get(REGISTRY) or '{"mechanisms": []}')
    registry_text = tree.get(REGISTRY) or ""
    read_names: set[str] = set()
    every_string: set[str] = set()
    for path, text in sorted(tree.items()):
        if not path.endswith(".py"):
            continue
        try:
            module = ast.parse(text)
        except SyntaxError:
            continue
        lines = text.splitlines()
        excused = lambda n: any("ratchet:" in lines[i] for i in (n - 1, n - 2) if 0 <= i < len(lines))  # noqa: E731
        posts_to_model = None
        for node in ast.walk(module):
            line = getattr(node, "lineno", 0)
            if isinstance(node, ast.ExceptHandler) and _broad(node) and _silent(node) and not excused(line):
                found["silent_except"].append(f"{path}:{line}")
            elif _computes_time_phrases(node) and path not in TIME_OWNERS and not excused(line):
                found["time_phrases"].append(f"{path}:{line}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                every_string.add(node.value)
                if path not in TIME_OWNERS and _lists_time_phrases(node.value) and not excused(line):
                    found["time_phrases"].append(f"{path}:{line}")
                if ENV_NAME.match(node.value) and node.value not in read_names:
                    read_names.add(node.value)
                    if node.value not in registry_text and not excused(line):
                        found["unregistered_env"].append(node.value)
                if posts_to_model is None and len(node.value) < 200 and MODEL_ENDPOINT.search(node.value) and not excused(line):
                    posts_to_model = line
            elif _state_overwrite(node) and not excused(line):
                found["state_overwrite"].append(f"{path}:{line}")
        if posts_to_model and not path.startswith(ROUTED) and "guarded_urlopen" not in text:
            found["unguarded_model"].append(f"{path}:{posts_to_model}")
    strings = "\n".join(every_string)
    code = "\n".join(text for path, text in tree.items() if path.endswith(".py"))
    for item in registry["mechanisms"]:
        key = str((item.get("switch") or {}).get("key") or "")
        if (item.get("switch") or {}).get("type") == "env" and ENV_NAME.match(key) and key not in strings \
                and key.removeprefix("EVOLVING_PROFILE_API_").lower() not in strings.lower():
            found["dead_switch"].append(f"{item['id']} ({key})")
        elif (item.get("switch") or {}).get("type") == "config" and not read_in_code(key, code):
            found["dead_switch"].append(f"{item['id']} ({key})")
    return found


def per_file(kind: str, places: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for place in places:
        key = place.rsplit(":", 1)[0] if kind not in ("unregistered_env", "dead_switch") else place
        counts[key] = counts.get(key, 0) + 1
    return counts


def compare(found: dict[str, list[str]], baseline: dict[str, dict[str, int]]) -> list[str]:
    """What grew. Counted per file, so removing one case somewhere does not pay for a new one elsewhere."""
    grew = []
    for kind in KINDS:
        allowed = baseline.get(kind) or {}
        for key, count in sorted(per_file(kind, found[kind]).items()):
            if count > allowed.get(key, 0):
                where = [p for p in found[kind] if p.rsplit(":", 1)[0] == key] or [key]
                grew.append(f"{kind}: {key} has {count}, allowed {allowed.get(key, 0)} ({', '.join(p.rsplit(':', 1)[-1] for p in where[-8:])})")
    return grew


def check(ref: str | None) -> tuple[list[str], dict[str, list[str]]]:
    tree = read_tree(ref)
    if BASELINE not in tree:
        return [], {}
    found = scan(tree)
    return compare(found, json.loads(tree[BASELINE])["counts"]), found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", help="commit to check (default: the working tree)")
    ap.add_argument("--list", choices=KINDS)
    ap.add_argument("--update", action="store_true")
    args = ap.parse_args(argv)
    tree = read_tree(args.ref)
    found = scan(tree)
    if args.list:
        print("\n".join(found[args.list]))
        return 0
    known = json.loads(tree[BASELINE])["counts"] if BASELINE in tree else None
    grew = compare(found, known) if known is not None else []
    print(" ".join(f"{kind}={len(found[kind])}" + (f"/{sum((known.get(kind) or {}).values())}" if known is not None else "")
                   for kind in KINDS))
    for row in grew:
        print("  GREW " + row)
    if grew:
        print("handle the failure, register the switch, use the routed client, write atomically or ask time_phrases; "
              "a case that is really needed says why in a `ratchet:` comment")
        return 1
    if args.update or known is None:
        counts = {kind: per_file(kind, found[kind]) for kind in KINDS}
        (ROOT / BASELINE).write_text(json.dumps({"schema": "evolving-profile.arch-baseline.v1", "counts": counts},  # ratchet: tracked in git
                                                ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"recorded {BASELINE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
