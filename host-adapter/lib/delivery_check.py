#!/usr/bin/env python3
"""送达校验：钩子写出的注入，宿主最后真的放进对话了吗。

钩子的回执只能证明"标准输出写完了"。宿主可能把超长的内容截断，也可能整段丢掉，这里回到宿主自己
落盘的会话记录里核对，每条注入给出四种结论之一：
  完整    记录里有这条，且带着本轮 check_id 的结束标记（旧版注入没有结束标记，改看标签是否都闭合）
  被截    记录里有这条，但宿主标了截断，或结束标记没了
  未到    会话记录在，没有这条
  不可证  宿主不落盘、找不到会话记录，或刚写出不久

只读；流式读取会话记录；结果里只有编号和计数，没有对话正文。

命令行：python3 lib/delivery_check.py --hours 24
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import ep_paths
from lib.session_paths import is_compressed, zstd_decoder

SCHEMA = "evolving-profile.delivery-check.v1"
COMPLETE, CUT, MISSING, UNPROVABLE = "完整", "被截", "未到", "不可证"
STATES = (COMPLETE, CUT, MISSING, UNPROVABLE)
# 宿主落盘比钩子写出晚一点，刚写出的先不下结论
GRACE_SECONDS = 180
MAX_RECEIPT_BYTES = 32 * 1024 * 1024
BINDING = re.compile(r'<ep_prompt_binding check_id="([^"]+)"')
# 有界路径的旧版注入没有绑定行，编号只在路由块的 JSON 里
ROUTE_ID = re.compile(r'"check_id": "([0-9a-f]{32})"')
# 短版绑定行与结束标记同时上线：有它就一定该有结束标记
SHORT_BINDING = "本轮调用 EP 工具和后续回读都带这个 check_id"
CODEX_CUT = "Warning: truncated output"
CLAUDE_CUT = "<persisted-output>"
_TAG = re.compile(r"<(/?)((?:evolving_profile|ep)_[a-z_]+)\b[^<>]*?(/?)>")
_UUID_TAIL = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl(?:\.zst)?$")


def _tags_closed(text: str) -> bool:
    depth: Counter = Counter()
    for closing, name, self_closing in _TAG.findall(text):
        if not self_closing:
            depth[name] += -1 if closing else 1
    return not any(value > 0 for value in depth.values())


def judge(text: str, check_id: str) -> tuple[str, str]:
    """一段宿主落盘的注入文本 -> (结论, 依据)。"""
    if CODEX_CUT in text[:400] or CLAUDE_CUT in text[:400]:
        return CUT, "host_cut_notice"
    if f'<ep_end check_id="{check_id}"' in text:
        return COMPLETE, "end_marker"
    if SHORT_BINDING in text:
        return CUT, "end_marker_missing"
    return (COMPLETE, "tags_closed") if _tags_closed(text) else (CUT, "tag_left_open")


def _codex_text(row: dict) -> str:
    payload = row.get("payload") or {}
    if row.get("type") != "response_item" or payload.get("type") != "message" or payload.get("role") != "developer":
        return ""
    return "\n".join(str(part.get("text") or "") for part in payload.get("content") or [] if isinstance(part, dict))


def _claude_text(row: dict) -> str:
    attachment = row.get("attachment") or {}
    if row.get("type") != "attachment" or attachment.get("type") != "hook_additional_context":
        return ""
    content = attachment.get("content")
    return "\n".join(str(part) for part in content) if isinstance(content, list) else str(content or "")


def _antigravity_text(row: dict) -> str:
    return str(row.get("content") or "") if row.get("type") == "SYSTEM_MESSAGE" else ""


READERS = {"codex": _codex_text, "claude": _claude_text, "antigravity": _antigravity_text}


def _lines(path: Path):
    if not is_compressed(path):
        with path.open("rb") as handle:
            yield from handle
        return
    decoder = zstd_decoder()
    if not decoder:
        raise OSError("zstd_decoder_unavailable")
    process = subprocess.Popen([decoder, "-dcq", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    finished = False
    try:
        yield from process.stdout
        finished = True
    finally:
        process.stdout.close()
        if not finished:
            process.kill()
        code = process.wait()
        if finished and code:
            raise OSError("zstd_decode_failed")


def scan(path: Path, family: str) -> dict[str, tuple[str, str]]:
    """会话记录里出现过的注入：check_id -> (结论, 依据)。引用在正文或工具输出里的编号不算。"""
    found: dict[str, tuple[str, str]] = {}
    for line in _lines(path):
        if b"check_id" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        text = READERS[family](row) if isinstance(row, dict) else ""
        for check_id in dict.fromkeys(BINDING.findall(text) or ROUTE_ID.findall(text)):
            verdict = judge(text, check_id)
            if check_id not in found or verdict[0] == COMPLETE:
                found[check_id] = verdict
    return found


def host_family(host: str) -> str | None:
    host = str(host or "").lower()
    if host.startswith("codex"):
        return "codex"
    if host.startswith("claude"):
        return "claude"
    return "antigravity" if host.startswith("antigravity") else None


class Transcripts:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else Path.home()
        self._codex: dict[str, list[Path]] | None = None

    def _codex_files(self) -> dict[str, list[Path]]:
        if self._codex is None:
            self._codex = {}
            for root in (self.home / ".codex/sessions", self.home / ".codex/archived_sessions"):
                for folder, _dirs, names in os.walk(root):
                    for name in names:
                        match = _UUID_TAIL.search(name)
                        if match:
                            self._codex.setdefault(match.group(1), []).append(Path(folder) / name)
        return self._codex

    def find(self, family: str, session_id: str) -> list[Path]:
        if not re.fullmatch(r"[0-9A-Za-z_-]+", session_id or ""):
            return []
        if family == "codex":
            return self._codex_files().get(session_id, [])
        if family == "claude":
            return sorted((self.home / ".claude/projects").glob(f"*/{session_id}.jsonl"))
        path = self.home / ".gemini/antigravity/brain" / session_id / ".system_generated/logs/transcript_full.jsonl"
        return [path] if path.is_file() else []


def _when(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def expected(receipt_root: Path, since: datetime, until: datetime) -> list[dict]:
    """窗口内钩子声称已写出的注入，每个 check_id 一条。"""
    rows: dict[str, dict] = {}
    for path in Path(receipt_root).glob("*.json"):
        try:
            stat = path.stat()
            if stat.st_mtime < since.timestamp() or stat.st_size > MAX_RECEIPT_BYTES:
                continue
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        at, check_id = _when(value.get("at")), str(value.get("hook_invocation_id") or "")
        if not at or not since <= at <= until or not check_id:
            continue
        if (value.get("packet_delivery") or {}).get("state") == "superseded_by_deadline_fallback":
            continue
        rows[check_id] = {"check_id": check_id, "session_id": str(value.get("session_id") or ""), "at": at,
                          "host": str((value.get("retrieval_state") or {}).get("host_id") or "unknown")}
    return sorted(rows.values(), key=lambda row: row["at"])


def check(rows: list[dict], transcripts: Transcripts, now: datetime) -> list[dict]:
    cache: dict[tuple[str, str], dict | None] = {}
    out = []
    for row in rows:
        family = host_family(row["host"])
        if family is None and row["host"].startswith(("unidentified", "unknown")) and transcripts.find("codex", row["session_id"]):
            family = "codex"  # 旧版钩子认不出 Codex
        if family is None:
            state, basis = UNPROVABLE, "host_keeps_no_readable_transcript"
        else:
            key = (family, row["session_id"])
            if key not in cache:
                paths = transcripts.find(*key)
                found: dict | None = {} if paths else None
                for path in paths:
                    try:
                        for check_id, verdict in scan(path, family).items():
                            if found.get(check_id, ("",))[0] != COMPLETE:
                                found[check_id] = verdict
                    except OSError:
                        found = None
                        break
                cache[key] = found
            found = cache[key]
            if found is None:
                state, basis = UNPROVABLE, "transcript_not_found_or_unreadable"
            elif row["check_id"] in found:
                state, basis = found[row["check_id"]]
            elif (now - row["at"]).total_seconds() < GRACE_SECONDS:
                state, basis = UNPROVABLE, "too_recent"
            else:
                state, basis = MISSING, "not_in_transcript"
        out.append({**row, "at": row["at"].isoformat(), "family": family or row["host"], "state": state, "basis": basis})
    return out


def report(hours: float = 24, *, receipt_root: Path | None = None, home: Path | None = None,
           now: datetime | None = None, examples: int = 20) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    root = Path(receipt_root) if receipt_root else ep_paths.audit_root() / "hook-output-receipts/production"
    rows = check(expected(root, since, now), Transcripts(home), now)
    hosts: dict[str, Counter] = {}
    for row in rows:
        hosts.setdefault(row["family"], Counter())[row["state"]] += 1
    total = Counter(row["state"] for row in rows)
    provable = len(rows) - total[UNPROVABLE]
    return {
        "schema": SCHEMA, "generated_at": now.isoformat(), "since": since.isoformat(), "expected": len(rows),
        "states": {state: total[state] for state in STATES},
        "complete_rate": round(total[COMPLETE] / provable, 4) if provable else None,
        "by_host": {host: {state: counts[state] for state in STATES} for host, counts in sorted(hosts.items())},
        "basis": dict(Counter(f"{row['state']}:{row['basis']}" for row in rows)),
        "problems": [{key: row[key] for key in ("check_id", "session_id", "host", "at", "state", "basis")}
                     for row in reversed(rows) if row["state"] in (CUT, MISSING)][:examples],
        "note": "完整只说明宿主把全文放进了对话，不说明模型用了它。",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="核对钩子写出的注入有没有完整到达宿主对话")
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--receipts", type=Path, help="回执目录，默认取生产回执")
    parser.add_argument("--home", type=Path, help="会话记录所在的家目录，默认当前用户")
    parser.add_argument("--examples", type=int, default=20)
    args = parser.parse_args(argv)
    print(json.dumps(report(args.hours, receipt_root=args.receipts, home=args.home, examples=args.examples),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
