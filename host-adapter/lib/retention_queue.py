"""Persistent token-aware retention queue for Codex hooks."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import time
from bisect import bisect_left
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import platform_lock as fcntl
from .quiet_failures import note as _note_quiet


DEFAULT_STATE_PATH = Path.home() / ".evolving-profile/codex/state/retention-queue.json"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value) -> datetime:
    if value is None:
        return _utcnow()
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc)


_QUOTE_PATTERN = r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"|`[^`]*`|(?m:^\s*>.*$)'


def non_testimony_ranges(role, text: str, entered_by=None) -> list[list[int]]:
    """Spans of a message that are quoted or supplied, not the speaker's own claim.

    Explicit quotations count for every role. For a user-role message, material
    the user supplied alongside their words (pasted documents, tables, output,
    another agent's report) counts as well, so it is stored and retrievable but
    never becomes independent user testimony. The whole text counts when someone
    else wrote it (``entered_by``, e.g. the assignment of a session another one started).
    """
    if entered_by and text:
        return [[0, len(text)]]
    ranges = [[m.start(), m.end()] for m in re.finditer(_QUOTE_PATTERN, text)]
    if role == 'user':
        try:
            from .supplied_material import supplied_material_ranges
            ranges += supplied_material_ranges(text)
        except Exception as quiet_exc:
            _note_quiet("retention_queue.non_testimony_ranges", quiet_exc)  # provenance refinement must never block capture
    merged: list[list[int]] = []
    for start, end in sorted(r for r in ranges if r[1] > r[0]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def estimate_tokens(text: str) -> int:
    """Conservative local estimate for mixed Chinese/English transcripts."""
    value = str(text or "")
    cjk = len(re.findall(r"[\u3400-\u9fff]", value))
    ascii_chars = len(re.findall(r"[A-Za-z0-9]", value))
    other = max(0, len(re.sub(r"\s", "", value)) - cjk - ascii_chars)
    return max(1, cjk + math.ceil(ascii_chars / 4) + math.ceil(other / 2))


def split_content(text: str, max_tokens: int) -> list[str]:
    """Split text in order so every persisted queue item stays under the hard cap."""
    remaining = str(text or "").strip()
    limit = max(1, int(max_tokens))
    parts = []
    while remaining and estimate_tokens(remaining) > limit:
        low, high = 1, len(remaining)
        while low < high:
            middle = (low + high + 1) // 2
            if estimate_tokens(remaining[:middle]) <= limit:
                low = middle
            else:
                high = middle - 1
        cut = max(1, low)
        boundary_floor = max(1, int(cut * 0.75))
        newline = remaining.rfind("\n", boundary_floor, cut)
        space = remaining.rfind(" ", boundary_floor, cut)
        boundary = max(newline, space)
        if boundary >= boundary_floor:
            cut = boundary + 1
        part = remaining[:cut].strip()
        if not part:
            part = remaining[:cut]
        parts.append(part)
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return parts


class RetentionQueue:
    def __init__(self, path=DEFAULT_STATE_PATH, threshold_tokens: int = 12_000):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.threshold_tokens = max(1, int(threshold_tokens))

    def _empty(self):
        return {"version": 1, "sessions": {}, "items": []}

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(self.lock_path, "a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = self._empty()
        except ValueError:
            data = self._read_previous()
        if not isinstance(data, dict):
            raise ValueError('retention_queue_object_required')
        data.setdefault("version", 1)
        data.setdefault("sessions", {})
        data.setdefault("items", [])
        data.setdefault("recent_content_hashes", {})
        if not isinstance(data['items'],list) or not isinstance(data['sessions'],dict):
            raise ValueError('retention_queue_shape_invalid')
        if not isinstance(data['recent_content_hashes'], dict):
            data['recent_content_hashes'] = {}
        return data

    @property
    def _previous_path(self):
        return self.path.with_suffix(self.path.suffix + ".prev")

    def _set_aside(self):
        return self.path.with_name(f"{self.path.name}.corrupt-{self.path.stat().st_mtime_ns}")

    def _read_previous(self):
        """The queue file is damaged: go on from the version before it, and keep the damaged one.

        Every host's capture and the dispatcher read this one file, so without a fallback a single
        torn write stops all of them. No usable previous version: raise, never start empty."""
        data = json.loads(self._previous_path.read_text(encoding="utf-8")) if self._previous_path.exists() else None
        if not isinstance(data, dict):
            raise ValueError("retention_queue_unreadable")
        aside = self._set_aside()
        if not aside.exists():
            shutil.copy2(self.path, aside)
        return data

    def _write(self, data):
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        if self.path.exists() and not self._set_aside().exists():
            # A second name for the current version; the main name is never missing in between.
            link = self._previous_path.with_suffix(".prev-tmp")
            link.unlink(missing_ok=True)
            os.link(self.path, link)
            os.replace(link, self._previous_path)
        os.replace(temporary, self.path)

    @staticmethod
    def _project_id(bank_id: str, project: str) -> str:
        return f"{bank_id}::{project}"

    def session_cursor(self, session_id: str, bank_id: str, project: str) -> int:
        with self._locked():
            return self._session_count(self._read(), bank_id, session_id)

    @staticmethod
    def _session_keys(state, bank_id: str, session_id: str) -> list[str]:
        return [key for key in state["sessions"]
                if key.startswith(f"{bank_id}::") and key.endswith(f"::{session_id}")]

    def _session_count(self, state, bank_id: str, session_id: str) -> int:
        """Messages of this session already captured, whatever directory it was in at the time.

        The transcript belongs to the session, not to its working directory. A cursor per directory
        started again from zero whenever the session changed directory and submitted the whole
        conversation a second time, dated as of that day."""
        return max((int(state["sessions"][key]) for key in self._session_keys(state, bank_id, session_id)), default=0)

    @staticmethod
    def _message_mark(message) -> str:
        return hashlib.sha256(json.dumps([message.get("role"), message.get("content")], ensure_ascii=False,
                                         sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]

    def resolve_cursor(self, session_id: str, bank_id: str, messages: list, latest_turn_start: int = 0) -> int:
        """The cursor as a position in ``messages``, re-found by content when the transcript was renumbered.

        A transcript converter that starts filtering one more kind of host text shortens the message
        list. The stored count then points past the end, and ``capture`` refused every new turn until the
        list had grown past the old count. A count that still fits is no proof either: it can land inside the
        new turn. The marks of the last captured messages locate the true place."""
        with self._locked():
            state = self._read()
            count = self._session_count(state, bank_id, session_id)
            marks = (state.get("anchors") or {}).get(f"{bank_id}::{session_id}") or []
            if not count or (marks and count <= len(messages) and self._message_mark(messages[count - 1]) == marks[-1]):
                return count
            found = 0
            if marks:
                place = {self._message_mark(m): i + 1 for i, m in enumerate(messages)}
                found = next((place[mark] for mark in reversed(marks) if mark in place), 0)
            if not found:
                # Nothing proves where the old count points now. Every capture ran to the end of a turn, so a
                # count inside the latest turn is a leftover of the longer, older numbering: going on from it
                # would skip the person's request that opens the turn. One turn sent twice beats one lost.
                latest = min(len(messages), max(0, int(latest_turn_start)))
                if count <= len(messages) and (not latest or count <= latest):
                    return count
                found = latest
            for key in self._session_keys(state, bank_id, session_id):
                state["sessions"][key] = found
            self._write(state)
            return found

    def remember_position(self, session_id: str, bank_id: str, messages: list) -> None:
        """Keep the marks of the last captured messages for ``resolve_cursor``."""
        with self._locked():
            state = self._read()
            count = min(self._session_count(state, bank_id, session_id), len(messages))
            marks = [self._message_mark(m) for m in messages[max(0, count - 8):count]]
            anchors = state.setdefault("anchors", {})
            key = f"{bank_id}::{session_id}"
            if marks and anchors.get(key) != marks:
                anchors.pop(key, None)
                anchors[key] = marks
                while len(anchors) > 1000:
                    anchors.pop(next(iter(anchors)))
                self._write(state)

    def captured_marks(self, session_id: str, bank_id: str, messages: list) -> set[str]:
        """Marks of those ``messages`` of ``session_id`` that this queue has demonstrably captured.

        The place is where the marks of the last captured messages are found. Without marks (a session not
        captured since they exist) the stored count is taken, unless it points past the end: then the list was
        renumbered and the count proves nothing."""
        with self._locked():
            state = self._read()
        count = self._session_count(state, bank_id, session_id)
        marks = [self._message_mark(m) for m in messages]
        anchors = (state.get("anchors") or {}).get(f"{bank_id}::{session_id}") or []
        if anchors:
            place = {mark: i + 1 for i, mark in enumerate(marks)}
            count = min(count, next((place[mark] for mark in reversed(anchors) if mark in place), 0))
        elif count > len(messages):
            count = 0
        return set(marks[:count])

    def pass_inherited(self, session_id: str, bank_id: str, project: str, message_count: int, record: dict) -> None:
        """Move the cursor over messages another session already sent, and keep a line saying so (last 200 sessions)."""
        with self._locked():
            state = self._read()
            if int(message_count) > self._session_count(state, bank_id, session_id):
                state["sessions"][f"{self._project_id(bank_id, str(project or 'unknown'))}::{session_id}"] = int(message_count)
            log = state.setdefault("inherited_skipped", {})
            log.pop(session_id, None)
            log[session_id] = {**record, "at": _utcnow().isoformat().replace("+00:00", "Z")}
            while len(log) > 200:
                log.pop(next(iter(log)))
            self._write(state)

    def discard_project(self, project: str) -> int:
        """Remove queued probe content for one exact project path.

        This is intentionally exact-match only.  It is used by an isolated
        E2E canary to exercise the real read/injection path without later
        retaining its synthetic prompts into a user's production Bank.
        """
        project = str(project or "")
        if not project:
            return 0
        with self._locked():
            state = self._read()
            before = len(state["items"])
            state["items"] = [item for item in state["items"] if str(item.get("project") or "") != project]
            for key in list(state["sessions"]):
                if key.split("::", 2)[1:2] == [project]:
                    state["sessions"].pop(key, None)
            removed = before - len(state["items"])
            if removed:
                self._write(state)
            return removed

    def capture(
        self,
        session_id: str,
        message_count: int,
        bank_id: str,
        project: str,
        content: str,
        metadata: dict,
        captured_at=None,
        write_policy=None,
        messages=None,
    ) -> bool:
        project = str(project or "unknown")
        project_id = self._project_id(bank_id, project)
        session_key = f"{project_id}::{session_id}"
        captured = _as_utc(captured_at)
        content = str(content or "").strip()
        with self._locked():
            state = self._read()
            previous_count = self._session_count(state, bank_id, session_id)
            if int(message_count) <= previous_count:
                return False
            state["sessions"][session_key] = int(message_count)
            enqueued_any = False
            if content:
                parts = split_content(content, self.threshold_tokens)
                # Keep the original part as audit while carrying a bounded,
                # role-preserving message view to the API chunker.
                from .retention_policy import transcript_messages, message_text
                original_messages = messages if messages is not None else (transcript_messages(content) if write_policy else [])
                try:
                    structured_source=isinstance(json.loads(content),list)
                except (ValueError,TypeError):
                    structured_source=False
                message_spans=[]
                source_search_start=0
                for message in original_messages:
                    text=message_text(message)
                    encoded=json.dumps(text,ensure_ascii=False)[1:-1] if structured_source else text
                    start=content.find(encoded,source_search_start)
                    if start<0 or not text:
                        continue
                    source_search_start=start+len(encoded)
                    offsets=[0]
                    for char in text:
                        offsets.append(offsets[-1]+(len(json.dumps(char,ensure_ascii=False)[1:-1]) if structured_source else 1))
                    message_spans.append((message,text,start,offsets))
                search_start = 0
                origin_agent = str((metadata or {}).get("origin_agent") or "unknown")
                now_epoch = time.time()
                recent_hashes = state.setdefault("recent_content_hashes", {})
                recent_cutoff = now_epoch - 86400
                recent_hashes = {k: ts for k, ts in recent_hashes.items() if isinstance(ts, (int, float)) and ts >= recent_cutoff}
                if len(recent_hashes) > 1000:
                    recent_hashes = dict(sorted(recent_hashes.items(), key=lambda kv: kv[1])[-1000:])
                state["recent_content_hashes"] = recent_hashes
                for part_index, part in enumerate(parts, start=1):
                    item_id = hashlib.sha256(
                        f"{session_key}\0{message_count}\0{part_index}\0{part}".encode("utf-8")
                    ).hexdigest()
                    content_sha256 = hashlib.sha256(" ".join(part.split()).encode("utf-8")).hexdigest()
                    if any(
                        item.get("id") == item_id
                        or (
                            not item.get("operation_id")
                            and item.get("project_id") == project_id
                            and str((item.get("metadata") or {}).get("origin_agent") or "unknown") == origin_agent
                            and item.get("content_sha256") == content_sha256
                        )
                        for item in state["items"]
                    ):
                        continue
                    item_metadata = {str(k): str(v) for k, v in (metadata or {}).items()}
                    if len(parts) > 1:
                        item_metadata["queue_part"] = f"{part_index}/{len(parts)}"
                    if write_policy and write_policy.get('knowledge_allowed') is False:
                        item_metadata['retention_plane']='raw_audit'
                    source_messages=[]
                    part_start=content.find(part, search_start)
                    part_end=part_start+len(part)
                    coverage_start=search_start
                    search_start=max(search_start,part_end)
                    for message,text,start,offsets in message_spans:
                        lower=max(0,coverage_start-start)
                        upper=min(offsets[-1],part_end-start)
                        char_start=bisect_left(offsets,lower)
                        char_end=bisect_left(offsets,upper)
                        if 0<=lower<upper and char_start<char_end:
                            source_messages.append({**message,'content':text[char_start:char_end],
                                                    'source_record':{**(message.get('source_record') or {}),
                                                                     'original_message_start':char_start,
                                                                     'original_message_end':char_end,
                                                                     'original_message_length':len(text),
                                                                     'original_message_content_sha256':hashlib.sha256(text.encode()).hexdigest(),
                                                                     'original_message_quoted_ranges':non_testimony_ranges(message.get('role'),text,(message.get('source_record') or {}).get('entered_by'))}})
                    if source_messages:
                        pure_payload = [
                            (m.get("role"), " ".join(str(m.get("content") or "").split()))
                            for m in source_messages
                        ]
                        pure_sha256 = hashlib.sha256(
                            json.dumps(pure_payload, ensure_ascii=False).encode("utf-8")
                        ).hexdigest()
                    else:
                        pure_sha256 = content_sha256
                    recent_key = f"{bank_id}:{pure_sha256}"
                    if recent_key in state["recent_content_hashes"]:
                        continue
                    state["recent_content_hashes"][recent_key] = now_epoch
                    if original_messages and not source_messages:
                        item_metadata['retention_plane']='raw_audit'
                    enqueued_any = True
                    state["items"].append(
                        {
                            "id": item_id,
                            "session_id": session_id,
                            "message_count": int(message_count),
                            "bank_id": bank_id,
                            "project": project,
                            "project_id": project_id,
                            "content": part,
                            "estimated_tokens": estimate_tokens(part),
                            "metadata": item_metadata,
                            **({'source_messages':source_messages} if source_messages else {}),
                            **({'write_policy': {**write_policy, 'item_content_sha256': hashlib.sha256(part.encode()).hexdigest(),
                                                 'source_messages_sha256':hashlib.sha256(json.dumps(source_messages,ensure_ascii=False,sort_keys=True).encode()).hexdigest()}}
                               if write_policy is not None else {}),
                            **({'retention_origin_hold':write_policy.get('reason','knowledge_write_prohibited')}
                               if write_policy and write_policy.get('knowledge_allowed') is False else {}),
                            **({'retention_origin_hold':'source_fragment_without_message_text'}
                               if original_messages and not source_messages and (not write_policy or write_policy.get('knowledge_allowed') is not False) else {}),
                            **({'source_text_available':bool(source_messages)} if original_messages else {}),
                            "content_sha256": content_sha256,
                            "captured_at": captured.isoformat().replace("+00:00", "Z"),
                        }
                    )
            self._write(state)
            return enqueued_any

    def _select_batches(self, state, force_tail=False, min_age_seconds=0):
        now = _utcnow()
        groups = {}
        for item in state["items"]:
            if item.get("operation_id") or item.get('retention_origin_hold') or item.get('retention_quarantine'):
                continue
            origin_agent = str((item.get("metadata") or {}).get("origin_agent") or "unknown")
            groups.setdefault((item["project_id"], origin_agent), []).append(item)

        batches = []
        for (project_id, _origin_agent), items in sorted(groups.items()):
            def item_order(row):
                part = str((row.get("metadata") or {}).get("queue_part", "1/1"))
                try:
                    part_index = int(part.split("/", 1)[0])
                except (TypeError, ValueError):
                    part_index = 1
                return (
                    row.get("captured_at", ""),
                    row.get("session_id", ""),
                    int(row.get("message_count", 0)),
                    part_index,
                    row["id"],
                )

            items.sort(key=item_order)
            total = sum(int(item.get("estimated_tokens", 0)) for item in items)
            oldest = min(_as_utc(item.get("captured_at")) for item in items)
            old_enough = (now - oldest).total_seconds() >= max(0, int(min_age_seconds))
            if total < self.threshold_tokens and not (force_tail and old_enough):
                continue

            remaining = list(items)
            while remaining:
                remaining_tokens = sum(int(item.get("estimated_tokens", 0)) for item in remaining)
                if not force_tail and remaining_tokens < self.threshold_tokens:
                    break
                selected = []
                selected_tokens = 0
                for item in remaining:
                    item_tokens = int(item.get("estimated_tokens", 0))
                    if selected and selected_tokens + item_tokens > self.threshold_tokens:
                        break
                    selected.append(item)
                    selected_tokens += item_tokens
                    if selected_tokens >= self.threshold_tokens:
                        break
                if not selected:
                    break
                digest = hashlib.sha256(
                    "\n".join(item["id"] for item in selected).encode("ascii")
                ).hexdigest()[:24]
                bank_id = selected[0]["bank_id"]
                project = selected[0]["project"]
                session_ids = sorted({item["session_id"] for item in selected})
                from .retention_policy import batch_content
                content = batch_content(selected)
                batches.append(
                    {
                        "batch_id": digest,
                        "item_ids": [item["id"] for item in selected],
                        "items": selected,
                        "bank_id": bank_id,
                        "project": project,
                        "project_id": project_id,
                        "session_ids": session_ids,
                        "estimated_tokens": selected_tokens,
                        "content": content,
                        "oldest_at": oldest.isoformat().replace("+00:00", "Z"),
                        "priority_tail": any(
                            str((item.get("metadata") or {}).get("priority_tail", "")).lower()
                            == "true"
                            for item in selected
                        ),
                    }
                )
                remaining = remaining[len(selected):]
        return batches

    def _isolate_malformed(self, state) -> bool:
        """Repair or hold rows the batcher cannot read, so one bad row never stops the others."""
        changed = False
        for item in state["items"]:
            if item.get("retention_quarantine") or item.get("operation_id"):
                continue
            missing = [k for k in ("id", "bank_id", "project", "session_id", "content") if not isinstance(item.get(k), str)]
            if missing:
                item["retention_quarantine"] = {"reason": "malformed_item:" + ",".join(missing), "at": _utcnow().isoformat()}
                item["retention_origin_hold"] = "malformed_item"
                changed = True
                continue
            if not item.get("project_id"):
                item["project_id"] = self._project_id(item["bank_id"], item["project"])
                changed = True
            try:
                _as_utc(item.get("captured_at"))
            except ValueError:
                item["captured_at"] = _utcnow().isoformat().replace("+00:00", "Z")
                changed = True
        return changed

    def ready_batches(self, force_tail=False, min_age_seconds=0, config=None):
        if config is None:
            from .config import load_config
            config=load_config()
        from .retention_policy import retention_exclusion, transcript_messages, retention_turns, item_write_exclusion
        with self._locked():
            state=self._read()
            # Legacy items can span several turns. Keep their original bytes as
            # held audit, and derive only eligible turn items with stable lineage.
            derived = []
            changed = self._isolate_malformed(state)
            for item in state['items']:
                if item.get('operation_id') or item.get('write_policy') or item.get('retention_quarantine'):
                    continue
                messages = transcript_messages(item.get('content', ''))
                turns = retention_turns(messages)
                if len(turns) > 1:
                    item['write_policy'] = {'version': 1, 'knowledge_allowed': False,
                                            'reason': 'legacy_raw_audit_parent', 'scope': 'item'}
                    for index, turn in enumerate(turns):
                        from .content import prepare_retention_transcript
                        content, _ = prepare_retention_transcript(turn['messages'], retain_full_window=True)
                        if not content:
                            continue
                        child = {**item, 'id': hashlib.sha256(f"{item['id']}:turn:{index}".encode()).hexdigest(),
                                 'content': content, 'estimated_tokens': estimate_tokens(content),
                                 'metadata': {**item.get('metadata', {}), 'audit_parent_item_id': item['id']},
                                 'write_policy': {**turn['write_policy'], 'item_content_sha256': hashlib.sha256(content.encode()).hexdigest()}}
                        derived.append(child)
                    changed = True
                elif turns:
                    item['write_policy'] = {**turns[0]['write_policy'],
                                            'item_content_sha256': hashlib.sha256(item['content'].encode()).hexdigest()}
                    changed = True
            state['items'].extend(derived)
            for item in state['items']:
                if item.get('operation_id') or item.get('retention_quarantine'):continue
                if item.get('session_id') in config.get('diagnosticSessionIds',[]):
                    if (item.get('metadata') or {}).get('prompt_origin')!='test_probe':
                        item.setdefault('metadata',{})['prompt_origin']='test_probe';changed=True
                reason=('recorded_diagnostic_origin' if (item.get('metadata') or {}).get('prompt_origin')=='test_probe' else
                        retention_exclusion(item.get('project'),[item.get('session_id')],config) or item_write_exclusion(item))
                if item.get('retention_origin_hold','')!=reason:
                    item['retention_origin_hold']=reason;changed=True
            if changed:self._write(state)
            # Exclude individual items before grouping. Dropping a mixed batch
            # afterwards would also strand genuine user input in that project.
            return self._select_batches(state, force_tail, min_age_seconds)

    def mark_submitted(self, batch_id: str, operation_id: str, item_ids=None) -> bool:
        with self._locked():
            state = self._read()
            if item_ids is None:
                candidates = self._select_batches(state, force_tail=True, min_age_seconds=0)
                batch = next((row for row in candidates if row["batch_id"] == batch_id), None)
                if batch is None:
                    return False
                item_ids = batch["item_ids"]
            item_ids = set(item_ids)
            rows=[row for row in state['items'] if row['id'] in item_ids]
            if len(rows)!=len(item_ids) or any(row.get('operation_id') not in (None,operation_id) for row in rows):
                return False
            submitted_at = _utcnow().isoformat().replace("+00:00", "Z")
            for item in state["items"]:
                if item["id"] in item_ids:
                    item["batch_id"] = batch_id
                    item["operation_id"] = operation_id
                    item["submitted_at"] = submitted_at
            self._write(state)
            return True

    def pending_operations(self):
        with self._locked():
            state = self._read()
            return sorted({item["operation_id"] for item in state["items"] if item.get("operation_id")})

    def reconcile(self, statuses: dict):
        completed = {op for op, status in statuses.items() if status == "completed"}
        retryable = {op for op, status in statuses.items() if status in {"failed", "cancelled", "not_found"}}
        with self._locked():
            state = self._read()
            kept = []
            for item in state["items"]:
                operation_id = item.get("operation_id")
                if operation_id in completed:
                    continue
                if operation_id in retryable:
                    item.pop("operation_id", None)
                    item.pop("batch_id", None)
                    item.pop("submitted_at", None)
                kept.append(item)
            state["items"] = kept
            self._write(state)

    def quarantine_operation(self, operation_id: str, reason: str) -> int:
        """Hold a permanently failing operation without blocking later batches.

        Raw queue items remain recoverable and auditable. Clearing only the
        transient operation binding lets the dispatcher continue with newer
        user turns while ``retention_origin_hold`` prevents an automatic
        re-submit loop.
        """
        if not operation_id:
            return 0
        with self._locked():
            state = self._read()
            changed = 0
            for item in state["items"]:
                if item.get("operation_id") != operation_id:
                    continue
                item["retention_quarantine"] = {
                    "operation_id": operation_id,
                    "batch_id": item.get("batch_id"),
                    "submitted_at": item.get("submitted_at"),
                    "reason": reason,
                    "at": _utcnow().isoformat(),
                    **({"outage_requeues": int((item.get("retention_outage_requeue") or {}).get("count") or 0)}
                       if item.get("retention_outage_requeue") else {}),
                }
                item.pop("operation_id", None)
                item.pop("batch_id", None)
                item.pop("submitted_at", None)
                item["retention_origin_hold"] = reason
                if reason.startswith("retention_retry_exhausted:"):
                    item["retention_retry_exhausted"] = True
                changed += 1
            if changed:
                self._write(state)
            return changed

    def quarantined_operations(self):
        """``{operation_id: {bank_id, reason, at, item_ids, outage_requeues}}`` for held groups."""
        with self._locked():
            state = self._read()
        groups = {}
        for item in state["items"]:
            q = item.get("retention_quarantine")
            if not isinstance(q, dict) or not q.get("operation_id"):
                continue
            g = groups.setdefault(q["operation_id"], {
                "bank_id": item.get("bank_id"), "reason": q.get("reason"), "at": q.get("at"),
                "item_ids": [], "outage_requeues": int(q.get("outage_requeues") or 0)})
            g["item_ids"].append(item["id"])
        return groups

    def requeue_quarantined_operation(self, operation_id: str, reason: str) -> int:
        """Bind a held group back to its own remote operation (no content is resent).

        Used only for groups held after a provider outage (quota, auth, 5xx, timeout):
        the remote operation keeps the original payload, so retrying it is the same
        work, not a new submission. Normal reconcile then removes the rows on
        ``completed``; a renewed failure re-enters the retry ladder. The number of such
        requeues is kept on the rows so a group can never loop indefinitely.
        """
        if not operation_id:
            return 0
        with self._locked():
            state = self._read()
            changed = 0
            for item in state["items"]:
                q = item.get("retention_quarantine")
                if not isinstance(q, dict) or q.get("operation_id") != operation_id:
                    continue
                item["operation_id"] = operation_id
                if q.get("batch_id"):
                    item["batch_id"] = q["batch_id"]
                item["submitted_at"] = q.get("submitted_at") or _utcnow().isoformat().replace("+00:00", "Z")
                item["retention_outage_requeue"] = {
                    "operation_id": operation_id,
                    "count": int(q.get("outage_requeues") or 0) + 1,
                    "previous_reason": q.get("reason"),
                    "reason": reason,
                    "at": _utcnow().isoformat(),
                }
                item.pop("retention_quarantine", None)
                item.pop("retention_retry_exhausted", None)
                if str(item.get("retention_origin_hold", "")).startswith("retention_retry_exhausted:"):
                    item.pop("retention_origin_hold", None)
                changed += 1
            if changed:
                self._write(state)
            return changed

    def reconcile_quarantined_completion(self, bank_id, operation_id, remote_receipt, expected_fingerprints):
        """CAS recovery after a caller confirms the original remote operation.

        The caller must obtain a fresh scoped API receipt and retain its recovery
        audit. Never release a quarantine merely because a retry was accepted.
        """
        if (not bank_id or not operation_id or not isinstance(remote_receipt, dict)
                or remote_receipt.get('status') != 'completed'
                or remote_receipt.get('operation_id') != operation_id
                or not isinstance(expected_fingerprints, dict) or not expected_fingerprints):
            raise ValueError('quarantine_completion_receipt_required')
        with self._locked():
            state = self._read()
            rows = [r for r in state['items'] if r.get('bank_id') == bank_id
                    and isinstance(r.get('retention_quarantine'), dict)
                    and r['retention_quarantine'].get('operation_id') == operation_id]
            if not rows and not any(r.get('id') in expected_fingerprints for r in state['items']):
                return 0  # Replaying an already reconciled completion is harmless.
            if ({r['id'] for r in rows} != set(expected_fingerprints)
                    or len(rows) != len(expected_fingerprints)
                    or any(hashlib.sha256(json.dumps(r,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                           != expected_fingerprints[r['id']] for r in rows)):
                raise ValueError('quarantine_source_or_scope_changed')
            state['items'] = [r for r in state['items'] if not (
                r.get('bank_id') == bank_id and r.get('id') in expected_fingerprints
                and isinstance(r.get('retention_quarantine'), dict)
                and r['retention_quarantine'].get('operation_id') == operation_id)]
            self._write(state)
            return len(rows)

    def reconcile_quarantined_recovery(
        self, bank_id, quarantine_operation_id, recovery_receipt, expected_fingerprints
    ):
        """Remove a quarantine only after a fresh source-recovery write completes.

        A recovered batch necessarily receives a new idempotency key, so the
        original completion helper cannot be reused: it would accept only the
        failed operation's ID.  This variant keeps the same CAS/fingerprint
        guard while explicitly recording that the terminal receipt belongs to
        a replacement operation.
        """
        if (
            not bank_id
            or not quarantine_operation_id
            or not isinstance(recovery_receipt, dict)
            or recovery_receipt.get("status") != "completed"
            or not recovery_receipt.get("operation_id")
            or not isinstance(expected_fingerprints, dict)
            or not expected_fingerprints
        ):
            raise ValueError("quarantine_recovery_receipt_required")
        with self._locked():
            state = self._read()
            rows = [
                r
                for r in state["items"]
                if r.get("bank_id") == bank_id
                and isinstance(r.get("retention_quarantine"), dict)
                and r["retention_quarantine"].get("operation_id") == quarantine_operation_id
            ]
            if not rows and not any(r.get("id") in expected_fingerprints for r in state["items"]):
                return 0
            if (
                {r["id"] for r in rows} != set(expected_fingerprints)
                or len(rows) != len(expected_fingerprints)
                or any(
                    hashlib.sha256(json.dumps(r, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                    != expected_fingerprints[r["id"]]
                    for r in rows
                )
            ):
                raise ValueError("quarantine_source_or_scope_changed")
            state["items"] = [
                r
                for r in state["items"]
                if not (
                    r.get("bank_id") == bank_id
                    and r.get("id") in expected_fingerprints
                    and isinstance(r.get("retention_quarantine"), dict)
                    and r["retention_quarantine"].get("operation_id") == quarantine_operation_id
                )
            ]
            self._write(state)
            return len(rows)

    def migrate_bank(self, old_bank_id: str, new_bank_id: str, requeue_submitted: bool = False):
        """Atomically move queued work and cursors to another bank."""
        if not old_bank_id or not new_bank_id or old_bank_id == new_bank_id:
            return {"migrated_items": 0, "migrated_cursors": 0, "split_items": 0, "requeued": 0}
        report = {"migrated_items": 0, "migrated_cursors": 0, "split_items": 0, "requeued": 0}
        with self._locked():
            state = self._read()
            old_prefix = f"{old_bank_id}::"
            for key, cursor in list(state["sessions"].items()):
                if not key.startswith(old_prefix):
                    continue
                new_key = f"{new_bank_id}::{key[len(old_prefix):]}"
                state["sessions"][new_key] = max(int(cursor), int(state["sessions"].get(new_key, 0)))
                del state["sessions"][key]
                report["migrated_cursors"] += 1

            migrated = []
            for item in state["items"]:
                if item.get("bank_id") != old_bank_id:
                    migrated.append(item)
                    continue
                report["migrated_items"] += 1
                parts = split_content(item.get("content", ""), self.threshold_tokens)
                report["split_items"] += max(0, len(parts) - 1)
                for part_index, part in enumerate(parts, start=1):
                    replacement = dict(item)
                    replacement["id"] = hashlib.sha256(
                        f"{item['id']}\0{new_bank_id}\0{part_index}\0{part}".encode("utf-8")
                    ).hexdigest()
                    replacement["bank_id"] = new_bank_id
                    replacement["project_id"] = self._project_id(new_bank_id, item["project"])
                    replacement["content"] = part
                    replacement["estimated_tokens"] = estimate_tokens(part)
                    metadata = dict(item.get("metadata") or {})
                    if len(parts) > 1:
                        metadata["queue_part"] = f"{part_index}/{len(parts)}"
                    replacement["metadata"] = metadata
                    if requeue_submitted and replacement.get("operation_id"):
                        replacement.pop("operation_id", None)
                        replacement.pop("batch_id", None)
                        replacement.pop("submitted_at", None)
                        report["requeued"] += 1
                    migrated.append(replacement)
            state["items"] = migrated
            self._write(state)
        return report

    def snapshot(self):
        with self._locked():
            state = self._read()
        projects = {}
        for item in state["items"]:
            project = projects.setdefault(
                item["project_id"],
                {"bank_id": item["bank_id"], "project": item["project"], "items": 0, "estimated_tokens": 0},
            )
            project["items"] += 1
            project["estimated_tokens"] += int(item.get("estimated_tokens", 0))
        return {**state, "projects": projects}
