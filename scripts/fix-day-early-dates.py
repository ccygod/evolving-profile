#!/usr/bin/env python3
"""Move memories that were dated one day early to the day they were said.

The senders wrote the message time in the zone of the machine (US Pacific), and the day in it became the date of the
memory: everything said before 16:00 in Shanghai was dated the day before.

    fix-day-early-dates.py --expect-db evolving_profile                 preview, writes nothing
    fix-day-early-dates.py --expect-db evolving_profile --apply         keeps the old values in corrections/ first
    fix-day-early-dates.py --expect-db evolving_profile --rollback FILE

Changed: occurred_start / occurred_end / event_date when they are a date alone and that day is the one before; the same
day after "When:" or "证据时间" in a text written by the extractor; the same day in ``model_gist``. Never changed: words
quoted from the conversation. Left alone: a memory whose source names that day itself or speaks of yesterday.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
WEEK = "一二三四五六日"
YESTERDAY = re.compile(r"昨|前一天|yesterday|last night", re.I)
STAMP = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d\S*")  # written by a program, in the zone of the machine or UTC
TIMES = ("occurred_start", "occurred_end", "event_date")
SQL = """
SELECT m.id::text, m.text, m.metadata->>'model_gist', coalesce(m.metadata->>'source_quote','') <> '',
       m.occurred_start, m.occurred_end, m.event_date, (m.mentioned_at AT TIME ZONE 'Asia/Shanghai')::date, c.chunk_text
FROM public.memory_units m
JOIN public.documents d ON d.id = m.document_id AND d.bank_id = m.bank_id
LEFT JOIN public.chunks c ON c.chunk_id = m.chunk_id
WHERE d.retain_params->>'event_date' ~ '-0[78]:00$' AND m.fact_type <> 'observation'
  AND (m.mentioned_at AT TIME ZONE 'Asia/Shanghai')::date
      > (m.mentioned_at AT TIME ZONE 'America/Los_Angeles')::date"""


def spellings(day: dt.date) -> list[str]:
    return [f"{day.year}年{day.month}月{day.day}日", f"{day.year}年{day.month:02d}月{day.day:02d}日", day.isoformat(),
            f"{day.year}/{day.month:02d}/{day.day:02d}", f"{day.year}/{day.month}/{day.day}"]


def move(text: str, wrong: dt.date, right: dt.date) -> str:
    """The wrong day replaced by the right one, with the weekday that stands behind it."""
    for old, new in zip(spellings(wrong), spellings(right)):
        text = re.sub(re.escape(old) + r"(?!\d)(?:(\s*[（(]?(?:周|星期))[一二三四五六日天])?",
                      lambda m, new=new: new + (m.group(1) + WEEK[right.weekday()] if m.group(1) else ""), text)
    return text


def names_day(text: str, day: dt.date) -> bool:
    return any(s in text for s in spellings(day) + [f"{day.month}月{day.day}日", f"{day.month}月{day.day}号", f"{day.month}/{day.day}", f"{day:%m-%d}"])


def correct(row: tuple) -> dict | None:
    """{column: new value} for one memory; None when it is left alone."""
    _id, text, gist, quoted, start, end, event, said_on, source = row
    wrong = said_on - dt.timedelta(days=1)
    if YESTERDAY.search(f"{text} {gist or ''}") or names_day(STAMP.sub("", source or ""), wrong):
        return None
    out: dict = {}
    for name, value in zip(TIMES, (start, end, event)):
        at = value.astimezone(dt.timezone.utc) if value else None
        if at and (at.hour, at.minute, at.second) == (0, 0, 0) and at.date() == wrong:
            out[name] = value + dt.timedelta(days=1)
    if not quoted:
        moved = re.sub(r"(When:|证据时间)[^|；;\n]*", lambda m: move(m.group(0), wrong, said_on), text)
        if moved != text:
            out["text"] = moved
    if gist and move(gist, wrong, said_on) != gist:
        out["model_gist"] = move(gist, wrong, said_on)
    return out or None


def write(cur, unit_id: str, values: dict) -> None:
    for name, value in values.items():
        if name == "model_gist":
            cur.execute("UPDATE public.memory_units SET metadata = jsonb_set(metadata, '{model_gist}', to_jsonb(%s::text)) WHERE id=%s::uuid", (value, unit_id))
        elif name in TIMES or name == "text":
            cur.execute(f"UPDATE public.memory_units SET {name}=%s WHERE id=%s::uuid", (value, unit_id))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--expect-db", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--rollback", type=Path)
    parser.add_argument("--show", type=int, default=12)
    args = parser.parse_args(argv)
    import psycopg2

    conn = psycopg2.connect(os.environ["EVOLVING_PROFILE_API_DATABASE_URL"].replace("postgresql+asyncpg", "postgresql"))
    conn.set_session(readonly=not (args.apply or args.rollback))
    with conn, conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        if cur.fetchone()[0] != args.expect_db:
            sys.exit("another database than expected")
        if args.rollback:
            kept = json.loads(args.rollback.read_text(encoding="utf-8"))["units"]
            for unit_id, change in kept.items():
                write(cur, unit_id, change["old"])
            print(json.dumps({"rolled_back": len(kept)}))
            return 0
        cur.execute(SQL)
        rows = cur.fetchall()
        changes = {}
        for row in rows:
            new = correct(row)
            if new:
                before = dict(zip(("text", "model_gist"), row[1:3]), **dict(zip(TIMES, row[4:7])))
                changes[row[0]] = {"old": {k: before[k] for k in new}, "new": new}
        counts = {name: sum(name in c["new"] for c in changes.values()) for name in (*TIMES, "text", "model_gist")}
        for change in list(changes.values())[:: max(1, len(changes) // max(1, args.show))][: args.show]:
            print({k: (str(change["old"][k])[-90:], str(v)[-90:]) for k, v in change["new"].items() if k != "event_date"})
        print(json.dumps({"mode": "apply" if args.apply else "preview", "looked_at": len(rows), "changed": len(changes), "fields": counts}))
        if args.apply and changes:
            folder = ROOT / "corrections"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"day-early-dates-{time.strftime('%Y%m%dT%H%M%S')}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"units": changes}, ensure_ascii=False, default=str), encoding="utf-8")
            os.replace(tmp, path)
            for unit_id, change in changes.items():
                write(cur, unit_id, change["new"])
            print("undo with --rollback", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
