#!/usr/bin/env python3
"""Semantic enrichment pipeline for Evolving Profile (EP):
1. Classify entities into ep_events.entity_classifications (client_org, person, project, product_tech, location, other)
2. Normalize noisy project_keys into ep_events.project_aliases
3. Deterministic regex backfill for missing occurred_start on public.memory_units
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

EVENTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVENTS_DIR))

import envelope
import summarize

BANK = os.environ.get("EVOLVING_PROFILE_BANK_ID", "default")
CATEGORIES = {"client_org", "person", "project", "product_tech", "location", "other"}

DDL = """
CREATE TABLE IF NOT EXISTS ep_events.entity_classifications (
    entity_id uuid PRIMARY KEY,
    bank_id text NOT NULL,
    canonical_name text NOT NULL,
    category text NOT NULL,
    confidence real DEFAULT 0.9,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ep_ent_cls_cat ON ep_events.entity_classifications (bank_id, category);

CREATE TABLE IF NOT EXISTS ep_events.project_aliases (
    raw_project_key text PRIMARY KEY,
    canonical_project text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
"""


def _load_fast_cfg() -> dict:
    try:
        rs = json.loads((Path.home() / ".evolving-profile/config/runtime-settings.json").read_text(encoding="utf-8"))
        fb = (rs.get("providers") or {}).get("fallbacks") or []
        if fb and fb[0].get("base_url") and fb[0].get("api_key") and fb[0].get("model"):
            return {
                "provider": "openai",
                "base_url": fb[0]["base_url"].rstrip("/"),
                "token": fb[0]["api_key"],
                "model": fb[0]["model"],
            }
    except Exception:
        pass
    return summarize.load_llm_config()


def _call_model(cfg: dict, sys_prompt: str, user_prompt: str) -> str:
    import urllib.request
    url = summarize.chat_completions_url(cfg["base_url"])
    body = json.dumps({
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        "enable_thinking": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["token"],
            "User-Agent": "evolving-profile/1.0",  # CDN-fronted gateways reject urllib's default UA (403/1010)
        },
        method="POST",
    )
    with summarize.call_model(req, timeout=90, caller="events.enrich_ep", priority="background") as resp:
        return json.loads(resp.read())["choices"][0]["message"]["content"]


def _parse_json_reply(raw: str) -> dict | list | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                return None
    return None


def classify_entities(cfg: dict, min_mentions: int = 10, batch_size: int = 60, workers: int = 6) -> int:
    conn = envelope.connect()
    cur = conn.cursor()
    cur.execute(DDL)
    conn.commit()
    cur.execute(
        """
        SELECT e.id::text, e.canonical_name, e.mention_count
        FROM public.entities e
        LEFT JOIN ep_events.entity_classifications ec ON ec.entity_id = e.id
        WHERE e.bank_id = %s AND e.mention_count >= %s AND ec.entity_id IS NULL
        ORDER BY e.mention_count DESC
        """,
        (BANK, min_mentions),
    )
    rows = cur.fetchall()
    conn.close()
    if not rows:
        print("entities: 0 unclassified above threshold", min_mentions)
        return 0

    batches = [rows[i : i + batch_size] for i in range(0, len(rows), batch_size)]
    print(f"entities to classify: {len(rows)} in {len(batches)} batches")

    sys_prompt = (
        "你是实体分类器。请将给定的实体名分类为以下6类之一：\n"
        "- client_org: 客户、高校、医院、政府、公司、合作机构（如“某农业大学”“某职业师范大学”“中国移动”）\n"
        "- person: 真实人名、角色称呼（如“张三”“张老师”）\n"
        "- project: 具体项目、系统、产品代号（如“Evolving Profile”“导学复习训练师”“小黛”）\n"
        "- product_tech: 通用软硬件、AI模型、工具、协议（如“Codex”“Python”“WPS”“RTX 5090”）\n"
        "- location: 城市、地区、场所（如“上海”“北京”）\n"
        "- other: 无法归入以上类别的泛词或概念\n"
        "严格输出JSON对象：{\"items\": [{\"id\": \"...\", \"category\": \"...\"}]}，不要输出其他文字。"
    )

    def _work(batch):
        items_in = [{"id": r[0], "name": r[1], "mentions": r[2]} for r in batch]
        user_prompt = json.dumps(items_in, ensure_ascii=False)
        try:
            reply = _call_model(cfg, sys_prompt, user_prompt)
            parsed = _parse_json_reply(reply)
            out = parsed.get("items", []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
            valid = []
            by_id = {r[0]: r[1] for r in batch}
            for item in out:
                if not isinstance(item, dict):
                    continue
                eid = str(item.get("id") or "")
                cat = str(item.get("category") or "other")
                if eid in by_id:
                    valid.append((eid, BANK, by_id[eid], cat if cat in CATEGORIES else "other"))
            return valid
        except Exception as e:
            print("batch error:", type(e).__name__, e, file=sys.stderr)
            return []

    inserted = 0
    all_valid = []
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_work, batches):
            all_valid.extend(res)

    if all_valid:
        conn = envelope.connect()
        cur = conn.cursor()
        from psycopg2.extras import execute_values
        execute_values(
            cur,
            """
            INSERT INTO ep_events.entity_classifications (entity_id, bank_id, canonical_name, category)
            VALUES %s
            ON CONFLICT (entity_id) DO UPDATE SET category = EXCLUDED.category, updated_at = now()
            """,
            all_valid,
        )
        conn.commit()
        inserted = len(all_valid)
        conn.close()
    print("entities classified:", inserted)
    return inserted


def normalize_noisy_projects(cfg: dict) -> int:
    conn = envelope.connect()
    cur = conn.cursor()
    cur.execute(DDL)
    conn.commit()
    cur.execute(
        """
        SELECT DISTINCT w.project_key
        FROM ep_events.work_ledger w
        LEFT JOIN ep_events.project_aliases pa ON pa.raw_project_key = w.project_key
        WHERE pa.raw_project_key IS NULL
          AND (w.project_key ~ '^(new-chat|ai-codex-threads|codex-threads)' OR length(w.project_key) <= 4)
        """
    )
    keys = [r[0] for r in cur.fetchall() if r[0]]
    if not keys:
        conn.close()
        print("projects: 0 noisy keys left")
        return 0

    samples = []
    for k in keys:
        cur.execute(
            "SELECT LEFT(COALESCE(user_request,''), 160) FROM ep_events.work_ledger WHERE project_key=%s AND COALESCE(user_request,'')<>'' LIMIT 3",
            (k,),
        )
        reqs = [r[0] for r in cur.fetchall()]
        if reqs:
            samples.append({"raw_key": k, "sample_requests": reqs})
    conn.close()
    if not samples:
        return 0

    sys_prompt = (
        "根据每个临时项目目录名(raw_key)和里面的用户请求示例，为它归纳一个简洁清晰的中文标准项目名(canonical_project，4-18字)。"
        "如果只是测试或无明确主题的日常闲聊，设为“(日常杂项)”。"
        "严格输出JSON：{\"items\": [{\"raw_key\": \"...\", \"canonical_project\": \"...\"}]}"
    )
    all_pairs = []
    for i in range(0, len(samples), 25):
        chunk = samples[i : i + 25]
        try:
            reply = _call_model(cfg, sys_prompt, json.dumps(chunk, ensure_ascii=False))
            parsed = _parse_json_reply(reply)
            out = parsed.get("items", []) if isinstance(parsed, dict) else []
            for item in out:
                if isinstance(item, dict) and item.get("raw_key") and item.get("canonical_project"):
                    all_pairs.append((str(item["raw_key"]), str(item["canonical_project"])[:64]))
        except Exception as e:
            print("project alias error:", type(e).__name__, e, file=sys.stderr)

    if all_pairs:
        conn = envelope.connect()
        cur = conn.cursor()
        from psycopg2.extras import execute_values
        execute_values(
            cur,
            """
            INSERT INTO ep_events.project_aliases (raw_project_key, canonical_project)
            VALUES %s
            ON CONFLICT (raw_project_key) DO UPDATE SET canonical_project = EXCLUDED.canonical_project, updated_at = now()
            """,
            all_pairs,
        )
        conn.commit()
        conn.close()
    print("noisy projects normalized:", len(all_pairs))
    return len(all_pairs)


def backfill_occurred_dates_regex() -> int:
    conn = envelope.connect()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id::text, text, mentioned_at
        FROM public.memory_units
        WHERE bank_id = %s AND occurred_start IS NULL
        """,
        (BANK,),
    )
    rows = cur.fetchall()
    pat_ymd = re.compile(r"(202[4-7])[-/年](\d{1,2})(?:[-/月](\d{1,2})[日号]?)?")
    updates = []
    tz = dt.timezone(dt.timedelta(hours=8))
    for uid, text, mentioned_at in rows:
        m = pat_ymd.search(text or "")
        if not m:
            continue
        y, mo = int(m.group(1)), int(m.group(2))
        da = int(m.group(3)) if m.group(3) else 1
        if not (1 <= mo <= 12 and 1 <= da <= 31):
            continue
        try:
            d = dt.datetime(y, mo, da, 0, 0, 0, tzinfo=tz)
        except ValueError:
            continue
        # Only accept plausible historical dates <= mentioned_at + 1 day
        if mentioned_at and d > mentioned_at + dt.timedelta(days=2):
            continue
        updates.append((d, uid))

    if updates:
        from psycopg2.extras import execute_batch
        execute_batch(
            cur,
            "UPDATE public.memory_units SET occurred_start = %s WHERE id = %s::uuid AND occurred_start IS NULL",
            updates,
            page_size=1000,
        )
        conn.commit()
    conn.close()
    print("occurred_start regex backfilled:", len(updates), "of", len(rows))
    return len(updates)


if __name__ == "__main__":
    cfg = _load_fast_cfg()
    backfill_occurred_dates_regex()
    classify_entities(cfg, min_mentions=10, batch_size=30, workers=4)
    normalize_noisy_projects(cfg)
