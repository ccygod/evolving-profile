"""Small control registry. Hindsight remains the source of knowledge and source text."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

_IDENTIFIER = re.compile(r"(?:/Users/|/tmp/|\.(?:docx|pptx|xlsx?|pdf)\b|[A-Za-z0-9_]+@[A-Za-z0-9_-]+|\boc_[a-z0-9]+)", re.I)


def publication_audit(payload: dict, review: dict, *, live_evidence: bool = True) -> dict:
    """Initial audit of a published unit, derived from the review it already passed.

    approved: reviewed and supported; restricted: tied to a concrete file/account,
    or no evidence is live any more; needs_review: published without a review.
    """
    review = review if isinstance(review, dict) else {}
    level = str(payload.get("scope_level") or "")
    if payload.get("nature") == "task_local" or level in {"task_local", "task"}:
        scope_level = "task"
    else:
        scope_level = "project" if level == "project_scoped" else "domain"
    if not (review.get("support") == "supported" and review.get("scope_ok") is True
            and review.get("source_role_ok") is True and not review.get("hypothetical_only") and not review.get("conflicts")):
        state, reason = "needs_review", "发布时没有通过的独立评审记录"
    elif not live_evidence:
        state, reason = "restricted", "评审通过，但所依据的记忆均已失效"
    elif _IDENTIFIER.search(str(payload.get("text") or "")):
        state, reason = "restricted", "评审通过；正文含具体路径、文件或账号标识，限原范围使用"
    else:
        state, reason = "approved", "发布前独立语义评审通过"
    return {"state": state, "scope_level": scope_level, "validity_kind": "context_sensitive", "reason": reason,
            "review_kind": "publication_review", "reviewer_model": review.get("reviewer_model"),
            "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}


class GuidanceRepository:
    def __init__(self, path: str | Path, bank_id: str):
        self.path, self.bank_id = Path(path), bank_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._create_schema()
        if self._meta("bank_id") is None:
            self._set_meta("bank_id", bank_id)
            self._set_meta("active_revision", "")
            self._set_meta("owner_token", "owner-a")
        elif self._meta("bank_id") != bank_id:
            raise ValueError("repository_bank_mismatch")

    def _conn(self):
        connection = sqlite3.connect(self.path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def _create_schema(self):
        with self._conn() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS publications (
              id TEXT PRIMARY KEY, state TEXT NOT NULL, proposal_json TEXT NOT NULL, review_json TEXT NOT NULL,
              proposal_sha256 TEXT NOT NULL, expected_active_revision TEXT NOT NULL, source_tokens_json TEXT NOT NULL,
              owner_token TEXT NOT NULL, unit_id TEXT, created_at REAL NOT NULL, activated_at REAL, failure_code TEXT);
            CREATE TABLE IF NOT EXISTS unit_revisions (
              unit_id TEXT NOT NULL, revision TEXT NOT NULL, publication_id TEXT NOT NULL, payload_json TEXT NOT NULL,
              active INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, PRIMARY KEY(unit_id, revision));
            CREATE TABLE IF NOT EXISTS source_tokens (memory_id TEXT PRIMARY KEY, revision TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS model_revisions (model_id TEXT NOT NULL, revision TEXT NOT NULL, payload_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, PRIMARY KEY(model_id,revision));
            CREATE TABLE IF NOT EXISTS unit_audits (
              unit_id TEXT NOT NULL, revision TEXT NOT NULL, state TEXT NOT NULL, scope_level TEXT NOT NULL,
              validity_kind TEXT NOT NULL, reason TEXT NOT NULL, checked_at REAL NOT NULL,
              superseded_by TEXT, audit_json TEXT NOT NULL, PRIMARY KEY(unit_id,revision));
            CREATE TABLE IF NOT EXISTS idempotency (key TEXT NOT NULL, operation TEXT NOT NULL, result_json TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(key,operation));
            """)
            # Storage-level data contract (2026-11-24). Every writer — publisher,
            # corrections, migrations, ad-hoc scripts — goes through these, so a
            # unit can no longer lose its dict scope or be rewritten in place.
            #  * scope must be a JSON object (scope_level carries global/project/task);
            #  * an active revision's payload is immutable: changes need a new
            #    revision (deactivating with a withdrawal note is still allowed).
            db.executescript("""
            CREATE TRIGGER IF NOT EXISTS unit_revisions_scope_object_insert
              BEFORE INSERT ON unit_revisions
              WHEN json_type(NEW.payload_json, '$.scope') IS NOT 'object'
              BEGIN SELECT RAISE(ABORT, 'invalid_guidance_scope: scope must be a JSON object; put global/project_scoped/task_local in scope_level'); END;
            CREATE TRIGGER IF NOT EXISTS unit_revisions_scope_object_update
              BEFORE UPDATE OF payload_json ON unit_revisions
              WHEN json_type(NEW.payload_json, '$.scope') IS NOT 'object'
              BEGIN SELECT RAISE(ABORT, 'invalid_guidance_scope: scope must be a JSON object; put global/project_scoped/task_local in scope_level'); END;
            CREATE TRIGGER IF NOT EXISTS unit_revisions_active_payload_immutable
              BEFORE UPDATE OF payload_json ON unit_revisions
              WHEN OLD.active = 1 AND NEW.active = 1 AND NEW.payload_json IS NOT OLD.payload_json
              BEGIN SELECT RAISE(ABORT, 'unit_revision_immutable: write a new revision instead of editing an active one'); END;
            """)

    def _meta(self, key: str) -> str | None:
        with self._conn() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str, db=None):
        target = db or self._conn()
        target.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        if db is None:
            target.close()

    @contextmanager
    def transaction(self):
        with self._conn() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except Exception:
                db.execute("ROLLBACK")
                raise
            else:
                db.execute("COMMIT")

    def active_revision(self) -> str | None:
        return self._meta("active_revision") or None

    def owner_token(self) -> str:
        return self._meta("owner_token") or ""

    def set_owner(self, token: str):
        if not token:
            raise ValueError("empty_owner_token")
        self._set_meta("owner_token", token)

    def set_source_token(self, memory_id: str, revision: str):
        with self._conn() as db:
            db.execute("INSERT INTO source_tokens(memory_id,revision) VALUES(?,?) ON CONFLICT(memory_id) DO UPDATE SET revision=excluded.revision", (memory_id, revision))

    def prepare(self, proposal: dict, review: dict, proposal_sha256: str, owner_token: str) -> dict:
        publication_id = str(uuid.uuid4())
        unit_id = proposal.get("target_id") or "guidance:" + sha256(proposal_sha256.encode()).hexdigest()[:24]
        source_tokens = {str(ref.get("memory_id")): str(ref["source_revision"]) for ref in proposal["evidence_refs"] if ref.get("memory_id")}
        with self.transaction() as db:
            for memory_id, revision in source_tokens.items():
                db.execute("INSERT OR IGNORE INTO source_tokens(memory_id,revision) VALUES(?,?)", (memory_id, revision))
            db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                       (publication_id, "verified", json.dumps(proposal, ensure_ascii=False), json.dumps(review, ensure_ascii=False),
                        proposal_sha256, self.active_revision() or "", json.dumps(source_tokens, sort_keys=True), owner_token, unit_id, time.time()))
        return {"publication_id": publication_id, "unit_id": unit_id, "source_tokens": source_tokens,
                "expected_active_revision": self.active_revision()}

    def publication(self, publication_id: str) -> dict:
        with self._conn() as db:
            row = db.execute("SELECT * FROM publications WHERE id=?", (publication_id,)).fetchone()
        if not row:
            raise KeyError("publication_not_found")
        value = dict(row)
        for key in ("proposal_json", "review_json", "source_tokens_json"):
            value[key[:-5]] = json.loads(value.pop(key))
        return value

    def current_source_tokens(self, tokens: dict) -> dict:
        if not tokens:
            return {}
        with self._conn() as db:
            rows = db.execute("SELECT memory_id,revision FROM source_tokens WHERE memory_id IN (%s)" % ",".join("?" * len(tokens)), tuple(tokens)).fetchall()
        return {row["memory_id"]: row["revision"] for row in rows}

    def activate(self, publication_id: str, expected_active_revision: str | None, source_tokens: dict, owner_token: str) -> dict:
        with self.transaction() as db:
            row = db.execute("SELECT * FROM publications WHERE id=?", (publication_id,)).fetchone()
            if not row:
                raise KeyError("publication_not_found")
            if row["state"] == "active":
                return {"state": "active", "publication_id": publication_id, "revision": self.active_revision()}
            if row["state"] != "verified":
                raise ValueError("publication_not_ready")
            if self._meta("owner_token") != owner_token or row["owner_token"] != owner_token:
                raise PermissionError("owner_conflict")
            current = self._meta("active_revision") or ""
            if current != (expected_active_revision or "") or row["expected_active_revision"] != (expected_active_revision or ""):
                raise RuntimeError("revision_conflict")
            if json.loads(row["source_tokens_json"]) != source_tokens or self.current_source_tokens(source_tokens) != source_tokens:
                raise RuntimeError("revision_conflict")
            payload = json.loads(row["proposal_json"])
            revision = "sha256:" + sha256((row["proposal_sha256"] + publication_id).encode()).hexdigest()
            db.execute("UPDATE unit_revisions SET active=0 WHERE unit_id=?", (row["unit_id"],))
            db.execute("INSERT INTO unit_revisions(unit_id,revision,publication_id,payload_json,active,created_at) VALUES(?,?,?,?,1,?)",
                       (row["unit_id"], revision, publication_id, json.dumps(payload, ensure_ascii=False), time.time()))
            db.execute("UPDATE publications SET state='active', activated_at=? WHERE id=?", (time.time(), publication_id))
            # A unit without an audit row is never selected, so the review that let
            # it be published is recorded in the same transaction.
            audit = publication_audit(payload, json.loads(row["review_json"]))
            db.execute("INSERT OR REPLACE INTO unit_audits VALUES(?,?,?,?,?,?,?,?,?)",
                       (row["unit_id"], revision, audit["state"], audit["scope_level"], audit["validity_kind"],
                        audit["reason"], time.time(), None, json.dumps(audit, ensure_ascii=False)))
            self._set_meta("active_revision", revision, db)
        return {"state": "active", "publication_id": publication_id, "revision": revision, "unit_id": row["unit_id"]}

    def active_units(self) -> list[dict]:
        with self._conn() as db:
            rows = db.execute("SELECT unit_id,revision,publication_id,payload_json,created_at FROM unit_revisions WHERE active=1 ORDER BY created_at").fetchall()
        result = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload.update(id=row["unit_id"], revision=row["revision"], publication_id=row["publication_id"], status="active", activated_at=row["created_at"])
            result.append(payload)
        if not result:
            return result
        with self._conn() as db:
            audit_rows = db.execute("SELECT * FROM unit_audits WHERE (unit_id,revision) IN (%s)" % ",".join("(?,?)" for _ in result),
                                    tuple(value for unit in result for value in (unit["id"], unit["revision"]))).fetchall()
        audits = {(row["unit_id"], row["revision"]): {**dict(row), "audit": json.loads(row["audit_json"])} for row in audit_rows}
        for unit in result:
            unit["preference_audit"] = audits.get((unit["id"], unit["revision"]), {"state": "not_reviewed", "scope_level": "unknown", "validity_kind": "unknown", "reason": "audit_required"})
        return result

    def set_unit_audit(self, unit_id: str, revision: str, audit: dict):
        allowed = {"approved", "restricted", "needs_review", "superseded", "stale"}
        if audit.get("state") not in allowed:
            raise ValueError("invalid_unit_audit_state")
        with self._conn() as db:
            db.execute("INSERT INTO unit_audits VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(unit_id,revision) DO UPDATE SET state=excluded.state,scope_level=excluded.scope_level,validity_kind=excluded.validity_kind,reason=excluded.reason,checked_at=excluded.checked_at,superseded_by=excluded.superseded_by,audit_json=excluded.audit_json",
                       (unit_id, revision, audit["state"], audit.get("scope_level", "domain"), audit.get("validity_kind", "context_sensitive"), audit.get("reason", ""), time.time(), audit.get("superseded_by"), json.dumps(audit, ensure_ascii=False)))

    def mark_unit_superseded(self, unit_id: str, revision: str, *, superseded_by: str, reason: str,
                             authority: str = "current_user_prompt_or_current_authoritative_state") -> dict:
        """Retire a preference from selection without deleting its history/source."""
        if not superseded_by or not reason:
            raise ValueError("supersession_reason_required")
        audit = {
            "state": "superseded", "scope_level": "domain", "validity_kind": "superseded",
            "reason": reason, "superseded_by": superseded_by, "authority": authority,
            "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        self.set_unit_audit(unit_id, revision, audit)
        return {"state": "superseded", "unit_id": unit_id, "revision": revision,
                "superseded_by": superseded_by, "reason": reason, "authority": authority}

    def unit_audits(self) -> list[dict]:
        with self._conn() as db:
            rows = db.execute("SELECT * FROM unit_audits ORDER BY checked_at DESC").fetchall()
        return [{**dict(row), "audit": json.loads(row["audit_json"])} for row in rows]

    def store_active_unit_for_migration(self, payload: dict):
        """Import an already-versioned active unit into an isolated/new registry."""
        with self._conn() as db:
            db.execute("INSERT INTO unit_revisions(unit_id,revision,publication_id,payload_json,active,created_at) VALUES(?,?,?,?,1,?)",
                       (payload["id"], payload["revision"], "migration-fixture", json.dumps(payload, ensure_ascii=False), time.time()))

    def store_model(self, model: dict):
        with self.transaction() as db:
            db.execute("UPDATE model_revisions SET active=0 WHERE model_id=?", (model["id"],))
            db.execute("INSERT INTO model_revisions(model_id,revision,payload_json,active,created_at) VALUES(?,?,?,1,?) ON CONFLICT(model_id,revision) DO UPDATE SET payload_json=excluded.payload_json,active=1,created_at=excluded.created_at",
                       (model["id"], model["revision"], json.dumps(model, ensure_ascii=False), time.time()))

    def store_candidate_model(self, model: dict):
        if model.get("model_kind") != "atomic_cross_dimensional_candidate" or model.get("status") != "needs_review":
            raise ValueError("invalid_model_candidate")
        with self._conn() as db:
            db.execute("INSERT INTO model_revisions(model_id,revision,payload_json,active,created_at) VALUES(?,?,?,0,?) ON CONFLICT(model_id,revision) DO UPDATE SET payload_json=excluded.payload_json,active=0,created_at=excluded.created_at",
                       (model["id"], model["revision"], json.dumps(model, ensure_ascii=False), time.time()))

    def archive_models(self, model_ids: list[str], *, reason: str):
        if not model_ids or not reason:
            raise ValueError("archive_reason_required")
        with self.transaction() as db:
            placeholders = ",".join("?" for _ in model_ids)
            db.execute(f"UPDATE model_revisions SET active=0 WHERE active=1 AND model_id IN ({placeholders})", tuple(model_ids))
            self._set_meta("legacy_model_archive", json.dumps({"model_ids": sorted(model_ids), "reason": reason, "archived_at": time.time()}, ensure_ascii=False), db)

    def model_inventory(self) -> dict:
        with self._conn() as db:
            rows = db.execute("""
              SELECT model_id,revision,payload_json,active,created_at FROM (
                SELECT model_id,revision,payload_json,active,created_at,
                       ROW_NUMBER() OVER (PARTITION BY model_id ORDER BY created_at DESC) AS position
                FROM model_revisions
              ) WHERE position=1 ORDER BY created_at
            """).fetchall()
        active, candidates, archived_legacy = [], [], []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload.setdefault("id", row["model_id"])
            payload.setdefault("revision", row["revision"])
            if row["active"] and payload.get("model_kind") == "atomic_cross_dimensional":
                active.append(payload)
            elif payload.get("model_kind") == "atomic_cross_dimensional_candidate":
                candidates.append(payload)
            elif not row["active"] and not payload.get("model_kind"):
                archived_legacy.append(payload)
        return {
            "counts": {"active": len(active), "candidates": len(candidates), "archived_legacy": len(archived_legacy)},
            "active": active, "candidates": candidates, "archived_legacy": archived_legacy,
        }

    def active_models(self) -> list[dict]:
        with self._conn() as db:
            # The candidate publisher can write a newer, inactive review
            # revision for the same model id. Selecting every historical row
            # with active=1 leaked the superseded published body into the
            # selector even though model_inventory correctly showed the newer
            # candidate as non-active. The selector must use the exact same
            # latest-revision semantics as the visible inventory.
            rows = db.execute("""
              SELECT payload_json FROM (
                SELECT payload_json,active,created_at,
                       ROW_NUMBER() OVER (PARTITION BY model_id ORDER BY created_at DESC) AS position
                FROM model_revisions
              ) WHERE position=1 AND active=1
              ORDER BY created_at
            """).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def write_derived_revision(self, unit_id: str, expected_revision: str, payload: dict, *, reason: str) -> dict:
        """给生效条目写一条派生修订（例如补结构化作用域）：旧修订保留并停用，新修订继承旧修订的审计。

        只用于不改变偏好主张的元数据补充；回退用 ``restore_revision``。"""
        if not reason:
            raise ValueError("derived_revision_reason_required")
        with self.transaction() as db:
            row = db.execute("SELECT revision,publication_id FROM unit_revisions WHERE unit_id=? AND active=1", (unit_id,)).fetchone()
            if not row:
                raise KeyError("active_unit_not_found")
            if row["revision"] != expected_revision:
                raise RuntimeError("revision_conflict")
            body = {key: value for key, value in payload.items()
                    if key not in {"id", "revision", "publication_id", "status", "activated_at", "preference_audit"}}
            body["derived_from_revision"] = expected_revision
            body["derived_reason"] = reason
            revision = "sha256:" + sha256((expected_revision + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()
            previous_active = self._meta("active_revision") or ""
            db.execute("UPDATE unit_revisions SET active=0 WHERE unit_id=?", (unit_id,))
            db.execute("INSERT INTO unit_revisions(unit_id,revision,publication_id,payload_json,active,created_at) VALUES(?,?,?,?,1,?)",
                       (unit_id, revision, row["publication_id"], json.dumps(body, ensure_ascii=False), time.time()))
            audit = db.execute("SELECT * FROM unit_audits WHERE unit_id=? AND revision=?", (unit_id, expected_revision)).fetchone()
            if audit:
                db.execute("INSERT OR REPLACE INTO unit_audits VALUES(?,?,?,?,?,?,?,?,?)",
                           (unit_id, revision, audit["state"], audit["scope_level"], audit["validity_kind"], audit["reason"],
                            audit["checked_at"], audit["superseded_by"], audit["audit_json"]))
            self._set_meta("active_revision", revision, db)
        return {"unit_id": unit_id, "previous_revision": expected_revision, "revision": revision,
                "previous_active_revision": previous_active}

    def restore_revision(self, unit_id: str, *, from_revision: str, to_revision: str, active_revision: str | None = None) -> dict:
        """回退一次派生修订：停用 ``from_revision``，重新启用 ``to_revision``（两条都保留）。

        只切换该条目的生效修订；全局 ``active_revision`` 生成一个**新值**，不写回旧值——旧值可能早于之后的发布，
        写回会让此前按它准备的发布提交通过期望值校验（A-B-A），也会让旧分页游标重新生效。
        ``active_revision`` 参数只为兼容旧调用，已忽略。"""
        with self.transaction() as db:
            row = db.execute("SELECT revision FROM unit_revisions WHERE unit_id=? AND active=1", (unit_id,)).fetchone()
            if not row or row["revision"] != from_revision:
                raise RuntimeError("revision_conflict")
            if not db.execute("SELECT 1 FROM unit_revisions WHERE unit_id=? AND revision=?", (unit_id, to_revision)).fetchone():
                raise KeyError("revision_not_found")
            db.execute("UPDATE unit_revisions SET active=0 WHERE unit_id=?", (unit_id,))
            db.execute("UPDATE unit_revisions SET active=1 WHERE unit_id=? AND revision=?", (unit_id, to_revision))
            current = self._meta("active_revision") or ""
            fresh = "sha256:" + sha256(json.dumps(["restore", current, unit_id, from_revision, to_revision, time.time_ns()]).encode()).hexdigest()
            self._set_meta("active_revision", fresh, db)
        return {"unit_id": unit_id, "revision": to_revision, "rolled_back_from": from_revision, "active_revision": fresh}

    def unit_history(self, unit_id: str) -> list[dict]:
        with self._conn() as db:
            rows = db.execute("SELECT revision,publication_id,payload_json,active,created_at FROM unit_revisions WHERE unit_id=? ORDER BY created_at DESC", (unit_id,)).fetchall()
        return [{**json.loads(row["payload_json"]), "revision": row["revision"], "publication_id": row["publication_id"], "active": bool(row["active"]), "created_at": row["created_at"]} for row in rows]

    def withdraw_unit(self, unit_id: str, expected_revision: str, reason: str) -> dict:
        with self.transaction() as db:
            row = db.execute("SELECT revision,payload_json FROM unit_revisions WHERE unit_id=? AND active=1", (unit_id,)).fetchone()
            if not row: raise KeyError("active_unit_not_found")
            if row["revision"] != expected_revision: raise RuntimeError("revision_conflict")
            payload = json.loads(row["payload_json"]); payload.update(status="withdrawn", withdrawal_reason=reason, withdrawn_at=time.time())
            db.execute("UPDATE unit_revisions SET active=0,payload_json=? WHERE unit_id=? AND revision=?", (json.dumps(payload, ensure_ascii=False), unit_id, expected_revision))
            self._advance_active_revision(db, ["withdraw", unit_id, expected_revision])
        return {"state": "withdrawn", "unit_id": unit_id, "revision": expected_revision, "reason": reason}

    def _advance_active_revision(self, db, basis: list) -> str:
        """生效集合变了，全局 ``active_revision`` 就给一个新值：旧分页游标和按旧集合准备的发布随之失效。"""
        fresh = "sha256:" + sha256(json.dumps([*basis, self._meta("active_revision") or "", time.time_ns()]).encode()).hexdigest()
        self._set_meta("active_revision", fresh, db)
        return fresh

    def restore_withdrawn(self, unit_id: str, revision: str) -> dict:
        """撤销一次 ``withdraw_unit``：去掉撤下标记，重新启用原修订。已有生效修订时拒绝，不覆盖后来的内容。"""
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM unit_revisions WHERE unit_id=? AND active=1", (unit_id,)).fetchone():
                raise RuntimeError("revision_conflict")
            row = db.execute("SELECT payload_json FROM unit_revisions WHERE unit_id=? AND revision=?", (unit_id, revision)).fetchone()
            if not row:
                raise KeyError("revision_not_found")
            payload = json.loads(row["payload_json"])
            if payload.get("status") != "withdrawn":
                raise ValueError("unit_not_withdrawn")
            for key in ("status", "withdrawal_reason", "withdrawn_at"):
                payload.pop(key, None)
            db.execute("UPDATE unit_revisions SET active=1,payload_json=? WHERE unit_id=? AND revision=?",
                       (json.dumps(payload, ensure_ascii=False), unit_id, revision))
            fresh = self._advance_active_revision(db, ["restore_withdrawn", unit_id, revision])
        return {"state": "active", "unit_id": unit_id, "revision": revision, "active_revision": fresh}

    def withdrawn_units(self) -> list[dict]:
        """撤下且目前没有生效修订的条目（发布时据此挡住同一内容重新进来）。"""
        with self._conn() as db:
            rows = db.execute("""
              SELECT unit_id,revision,payload_json FROM unit_revisions
              WHERE json_extract(payload_json,'$.status')='withdrawn'
                AND unit_id NOT IN (SELECT unit_id FROM unit_revisions WHERE active=1)
              ORDER BY created_at DESC""").fetchall()
        return [{**json.loads(row["payload_json"]), "id": row["unit_id"], "revision": row["revision"]} for row in rows]

    def idempotent(self, key: str, operation: str, action):
        if not key: raise ValueError("idempotency_key_required")
        with self.transaction() as db:
            row = db.execute("SELECT result_json FROM idempotency WHERE key=? AND operation=?", (key, operation)).fetchone()
            if row: return json.loads(row["result_json"])
            result = action()
            db.execute("INSERT INTO idempotency(key,operation,result_json,created_at) VALUES(?,?,?,?)", (key, operation, json.dumps(result, ensure_ascii=False), time.time()))
            return result

    def record_job(self, kind: str, state: str, payload: dict, job_id: str | None = None) -> str:
        job_id = job_id or str(uuid.uuid4())
        now = time.time()
        with self._conn() as db:
            db.execute("INSERT INTO jobs(id,kind,state,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,payload_json=excluded.payload_json,updated_at=excluded.updated_at", (job_id, kind, state, json.dumps(payload, ensure_ascii=False), now, now))
        return job_id

    def jobs(self) -> list[dict]:
        with self._conn() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY updated_at DESC").fetchall()
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]
