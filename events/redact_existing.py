"""WP-218 (retired 2026-11-23): bodies are now kept verbatim, so this masks nothing. Kept for its report format."""
import argparse
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import envelope  # noqa: E402

PRE = r"sk-|ghp_|AKIA|Bearer|postgres(ql)?://"
SELECT = ("SELECT event_id, body FROM ep_events.events WHERE event_type IN "
          "('user_message','assistant_message','assistant_final') AND body ~ %s ORDER BY event_id")
# 报告写在状态目录下（跟随 EVOLVING_PROFILE_STATE_ROOT），不指向仓库外的私有项目目录
REPORT = os.path.join(
    os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or os.path.expanduser("~/.evolving-profile"), "state", "redact-existing-report.md")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    conn = envelope.connect()
    with conn.cursor() as cur:
        cur.execute(SELECT, (PRE,))
        rows = cur.fetchall()
        changes, by_rule = [], {}
        for eid, body in rows:
            new, hits = envelope.redact_body(body)
            if new != body:
                changes.append((eid, new))
                for k, n in hits.items():
                    by_rule[k] = by_rule.get(k, 0) + 1  # rows per rule
        if not a.apply:
            print(json.dumps({"candidates": len(rows), "would_change": len(changes), "by_rule": by_rule}))
            conn.rollback()
            return
        for eid, new in changes:
            cur.execute("UPDATE ep_events.events SET body=%s, body_sha256=%s, body_chars=%s WHERE event_id=%s",
                        (new, hashlib.sha256(new.encode("utf-8")).hexdigest(), len(new), eid))
        conn.commit()
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "a") as fh:
        fh.write("\n## --apply 被改行的 event_id（只有 ID）\n" + "\n".join(eid for eid, _ in changes) + "\n")
    print(json.dumps({"changed": len(changes), "by_rule": by_rule}))


if __name__ == "__main__":
    main()
