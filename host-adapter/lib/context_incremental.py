"""Bounded, recoverable background Scenario discovery and summary processing.

No model call runs in an MCP/Prompt hook. SQLite leases coordinate workers;
source watermarks and the index lock protect concurrent session updates.
"""
from __future__ import annotations

from .scenario_turn_cards import TurnCardSlicePaused
from . import http_identity  # noqa: F401  (default User-Agent for urllib)
import hashlib
import json
import os
import sqlite3
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timezone
from pathlib import Path

from .context_associations import project_key
from .context_pipeline import write_progress
from .context_summary import read_context_index, update_context_index, context_index_lock, context_session_revisions
from .scenario_source import read_session_source, normalize_scenario_user
from .content import is_synthetic_codex_user_message
from .context_retry import summary_failure_class, SOURCE_WAIT_ERRORS, SOURCE_NOT_APPLICABLE_CODES
from .session_paths import session_roots
from .context_reassessment_journal import (pending_reassessment, prepare_reassessment,
    recover_reassessment, sync_reassessment_index, validate_reassessment_paths)
from .quiet_failures import note as _note_quiet

MAX_HEADER_BYTES = 1024 * 1024
MAX_NAVIGATION_BYTES = 1024 * 1024


def _read_session_header(path, *, max_bytes=MAX_HEADER_BYTES):
    """Read a whole native metadata line within a fixed byte budget.

    Only navigation metadata leaves this reader; embedded instructions are
    never persisted in the index or diagnostic receipt.
    """
    try:
        from .session_paths import read_first_line
        raw = read_first_line(path, max_bytes + 1)
    except OSError:
        return {'status':'unreadable_headers'}
    if len(raw) > max_bytes:
        return {'status':'oversized_headers','bytes_read':len(raw)}
    if not raw.endswith(b'\n'):
        return {'status':'incomplete_headers','bytes_read':len(raw)}
    try: header = json.loads(raw)
    except (ValueError,UnicodeError):
        return {'status':'unparseable_headers','bytes_read':len(raw)}
    if not isinstance(header,dict) or not isinstance(header.get('payload'),dict):
        return {'status':'unparseable_headers','bytes_read':len(raw)}
    payload = header['payload']
    return {'status':'ok','bytes_read':len(raw),'header':{'type':header.get('type'),
        'timestamp':header.get('timestamp'),'payload':{key:payload.get(key) for key in ('id','cwd','timestamp')}}}


def _revision(paths):
    rows = []
    for path in sorted(paths):
        stat = path.stat()
        rows.append([str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns])
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        if pending_reassessment(self.root):
            validate_reassessment_paths(self.root)
        with context_index_lock(self.db_path):
            self._recover_reassessment()
            return method(self, *args, **kwargs)
    return call


def _utc(timestamp):
    return datetime.fromtimestamp(float(timestamp), timezone.utc).isoformat()


def _source_policy(source):
    from .retention_policy import retention_turns
    messages=[{'role':m['role'],'content':m['text'],'source_record':{
        'turn_id':m.get('turn_id'),'session_id':source['thread_id'],'byte_offset':m.get('byte_offset'),
        'source_path':m.get('source_path'),'raw_line_sha256':m.get('raw_line_sha256')}} for m in source['messages']]
    return [turn['write_policy'] for turn in retention_turns(messages)]


INPUT_REVISION_SCHEME='semantic-source-budget.v1'


def _input_revision(source,project,bank_id):
    # Model budgets follow the ordered semantic input and effective permission,
    # while publication still requires the independent exact raw-source hash.
    # Host page context, byte offsets and raw-line wrappers cannot buy retries.
    budget_source={**source,'messages':source.get('_budget_messages',source.get('messages') or [])}
    authorization=[]
    for policy in _source_policy(budget_source):
        authorization.append({key:policy.get(key) for key in ('version','knowledge_allowed','scope','reason')})
    payload={'scheme':INPUT_REVISION_SCHEME,'status':source.get('status'),'thread_id':source.get('thread_id'),
        'messages':[{key:m.get(key) for key in ('role','text','turn_id')} for m in budget_source['messages']],
        'authorization':authorization,'project':project,'bank_id':bank_id}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


# Recall-quality evals answer in ep-recall-eval-* and grade the answers in ep-recall-grade-*.
DIAGNOSTIC_CWD_PREFIXES = ('ep-recall-eval-', 'ep-recall-grade-')
# Codex marks scripted runs in session_meta: `codex exec` is source=exec / originator=codex_exec.
NON_INTERACTIVE_CODEX = {'source': {'exec'}, 'originator': {'codex_exec'}}
CLAUDE_SCAN_LIMIT_BYTES = 64 * 1024 * 1024


def _head_lines(path, count=8):
    """The first lines of a host transcript, plain or zstd-packed; [] when unreadable."""
    import subprocess
    from .session_paths import is_compressed, zstd_decoder
    try:
        if is_compressed(path):
            decoder = zstd_decoder()
            if not decoder:
                return []
            proc = subprocess.Popen([decoder, '-dcq', str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                lines = [proc.stdout.readline() for _ in range(count)]
            finally:
                proc.kill(); proc.wait()
        else:
            with open(path, 'rb') as handle:
                lines = [handle.readline() for _ in range(count)]
    except (OSError, ValueError):
        return []
    return [line.decode('utf-8', 'replace') for line in lines if line]


def _source_cwds(source):
    """The working folders the host recorded for this thread (session_meta/turn_context)."""
    cwds = set()
    for path in source.get('source_files') or []:
        for line in _head_lines(path):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get('type') in {'session_meta', 'turn_context'}:
                cwd = (record.get('payload') or {}).get('cwd')
                if cwd:
                    cwds.add(os.path.normpath(str(cwd)))
    return cwds


def _session_meta(source):
    """The host's own session_meta payload for this thread (first one found), or {}."""
    for path in source.get('source_files') or []:
        for line in _head_lines(path, 2):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get('type') == 'session_meta':
                return record.get('payload') or {}
    return {}


def _claude_scripted_one_shot(thread_id, root=None):
    """Whether a Claude Code session was a script's one-shot call rather than anyone's work.

    Claude writes origin.kind == "human" on every prompt a person sends (desktop and
    terminal alike) and no origin on prompts a script passes to `claude -p` / the SDK.
    The desktop app tags human prompts promptSource "sdk" too, so promptSource alone
    proves nothing. Sessions another session starts to carry out a work package have
    no human prompt either but do real work, so only a session with no human prompt,
    at most one prompt and no tool call counts. Returns True / False, or None when the
    original transcript is missing, unreadable, too large or predates these fields.
    """
    import glob
    root = root or os.path.join(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(os.path.expanduser('~'), '.claude'), 'projects')
    try:
        identity = str(uuid.UUID(str(thread_id)))
    except ValueError:
        return None
    paths = glob.glob(os.path.join(glob.escape(root), '*', identity + '.jsonl'))
    if len(paths) != 1:
        return None
    tagged, prompts, tools = False, 0, 0
    try:
        if os.path.getsize(paths[0]) > CLAUDE_SCAN_LIMIT_BYTES:
            return None
        with open(paths[0], 'rb') as handle:
            for raw in handle:
                if b'"user"' not in raw and b'"assistant"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                content = (record.get('message') or {}).get('content') if isinstance(record.get('message'), dict) else None
                if record.get('type') == 'user':
                    origin = record.get('origin')
                    if isinstance(origin, dict) and origin.get('kind') == 'human':
                        return False
                    if 'promptSource' in record or 'origin' in record:
                        tagged = True
                    has_text = isinstance(content, str) or (isinstance(content, list) and any(
                        isinstance(part, dict) and part.get('type') == 'text' for part in content))
                    if has_text and not record.get('isMeta'):
                        prompts += 1
                elif record.get('type') == 'assistant' and isinstance(content, list):
                    tools += sum(1 for part in content if isinstance(part, dict) and part.get('type') == 'tool_use')
                if prompts > 1 or tools:
                    return False
    except OSError:
        return None
    return True if tagged else None


def diagnostic_source_reason(source, config=None):
    """Why this thread is a diagnostic run rather than the user's own work, or None.

    Recall-quality evals answer in throw-away ep-recall-eval-* folders; hook
    probes can be listed in diagnosticSessionIds / diagnosticCwds, the same
    lists the prompt hook already uses to mark them test_probe.
    """
    if config is None:
        try:
            from .config import load_config
            config = load_config()
        except Exception as quiet_exc:
            _note_quiet("context_incremental.diagnostic_source_reason", quiet_exc)
            config = {}
    if str(source.get('thread_id') or '') in {str(v) for v in config.get('diagnosticSessionIds') or []}:
        return 'configured_diagnostic_session'
    thread_id = str(source.get('thread_id') or '')
    if thread_id and thread_id in synthetic_session_ids():
        return 'synthetic_env_marked'
    listed = {os.path.normpath(os.path.expanduser(str(v))) for v in config.get('diagnosticCwds') or [] if v}
    for cwd in _source_cwds(source):
        if os.path.basename(cwd).startswith(DIAGNOSTIC_CWD_PREFIXES):
            return 'recall_eval_workspace'
        if cwd in listed:
            return 'configured_diagnostic_cwd'
    meta = _session_meta(source)
    if (str(meta.get('source') or '') in NON_INTERACTIVE_CODEX['source']
            or str(meta.get('originator') or '') in NON_INTERACTIVE_CODEX['originator']):
        return 'non_interactive_exec'
    if str(meta.get('originator') or '').startswith('claude') and thread_id:
        if _claude_scripted_one_shot(thread_id):
            return 'non_interactive_claude'
    return None


def synthetic_session_ids(path=None):
    """Sessions a launcher marked synthetic (EP_SYNTHETIC_TYPE), as the prompt hook recorded them."""
    from .synthetic_traffic import session_ids
    return session_ids(path)


def qualify_summary_input(source):
    """Eligibility is source-bound; an assistant answer is never a user request."""
    status = source.get('status')
    messages = source.get('messages') or []
    if any(not policy['knowledge_allowed'] for policy in _source_policy(source)):
        target, reason = 'protected', 'scenario_knowledge_write_prohibited'
    elif status == 'source_empty':
        # The whole source was read and holds no conversation at all (a thread opened and never
        # used, a subagent with only injected context). Nothing is missing, so there is nothing
        # to wait for; if the host writes to it later, its new revision is queued again.
        target, reason = 'source_not_applicable', 'scenario_source_no_user_messages'
    elif status != 'complete':
        target, reason = 'waiting_source', 'scenario_' + str(status or 'source_incomplete')
    elif not any(m.get('role') == 'user' for m in messages):
        target, reason = 'source_not_applicable', 'scenario_source_no_user_messages'
    elif diagnostic_source_reason(source):
        # An eval answerer or probe is not the user's own work: summarising it
        # would publish test answers as history (and later evals would recall them).
        target, reason = 'source_not_applicable', 'scenario_source_diagnostic'
    else:
        target, reason = 'eligible', None
    return {'status': target, 'reason': reason, 'source_status': status,
            'input_revision_scheme': INPUT_REVISION_SCHEME,
            'source_revision': source.get('source_revision'),
            'user_count': sum(m.get('role') == 'user' for m in messages),
            'assistant_count': sum(m.get('role') == 'assistant' for m in messages),
            'source_chars': source.get('total_chars'), 'provider_calls': 0}


def _ensure_qualification_schema(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(jobs)')}
    for name, kind in (('input_revision', 'TEXT'), ('prior_status', 'TEXT'),
                       ('source_check_pending', 'INTEGER DEFAULT 0'), ('input_qualification', 'TEXT')):
        if name not in columns:
            db.execute('ALTER TABLE jobs ADD COLUMN ' + name + ' ' + kind)
    db.execute('''CREATE TABLE IF NOT EXISTS job_evidence(
        id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, evidence TEXT NOT NULL)''')


def _record_job_evidence(db, current, kind, qualification=None, failure_detail=None):
    # Retain the prior per-source budget and diagnostic codes before transitions.
    prior = {key: current[key] for key in ('session_id', 'status', 'error_code', 'attempts',
             'revision', 'input_revision', 'completed_revision', 'prior_status', 'source_check_pending')
             if key in current.keys()}
    value = {'kind': kind, 'prior': prior, 'qualification': qualification,
             'recorded_at': _utc(time.time())}
    # Which validator rejected the summary (reason, fields, location). Only set on failures.
    if failure_detail is not None:
        value['failure_detail'] = failure_detail
    db.execute('INSERT INTO job_evidence(session_id,evidence) VALUES(?,?)',
               (current['session_id'], json.dumps(value, sort_keys=True)))


def summary_runtime_permission(state_root):
    """Fresh strict permission proof; no absent/malformed setting grants writes.

    The entire file hash is the observed generation for legacy v1 settings
    without an explicit generation. Provider secrets never leave this helper.
    """
    path = Path(state_root).expanduser() / 'config/runtime-settings.json'
    try:
        raw = path.read_bytes()
        settings = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        return {'allowed':False, 'status':'unknown', 'reason':'runtime_settings_unavailable',
                'generation':None, 'configured_generation':None}
    generation = hashlib.sha256(raw).hexdigest()
    invalid = {'allowed':False, 'status':'unknown', 'reason':'runtime_settings_invalid',
               'generation':generation, 'configured_generation':None}
    if not isinstance(settings, dict):
        return invalid
    routing, modules = settings.get('routing'), settings.get('modules')
    if not isinstance(routing, dict) or not isinstance(modules, dict):
        return invalid
    scenario = modules.get('scenario_summary')
    if (not isinstance(scenario, dict) or type(routing.get('ep_enabled')) is not bool
            or type(scenario.get('record')) is not bool):
        return invalid
    configured = settings.get('generation')
    if configured is not None and type(configured) not in (str, int):
        return invalid
    allowed = routing['ep_enabled'] and scenario['record']
    return {'allowed':allowed, 'status':'allowed' if allowed else 'disabled',
            'reason':None if allowed else 'scenario_recording_disabled',
            'generation':generation, 'configured_generation':configured}


def _require_summary_runtime_permission(state_root, expected=None):
    current = summary_runtime_permission(state_root)
    if not current['allowed']:
        raise ValueError('reassessment_recording_disabled' if current['status']=='disabled'
                         else 'reassessment_runtime_permission_unavailable')
    if expected is not None and current != expected:
        raise ValueError('reassessment_runtime_permission_changed')
    return current


# Written by October 2026 code and never set since; the index projected it as
# raw_available_summary_ai_report, which the console counted as reviewed although
# no summary existed (2026-12-09). Reassessment moves such jobs to a current status.
LEGACY_JOB_STATUSES = frozenset({'ai_report'})


def _reassessment_plan(db, index, session_root, session_ids, runtime_permission, resume_remaining_budget=False,
                       card_root=None):
    observations, changes = [], []
    has_coverage_leases=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='coverage_parent_leases'").fetchone() is not None
    indexed = {r.get('session_id'): r for r in index['sessions']}
    scope = ' WHERE session_id IN (' + ','.join('?' for _ in session_ids) + ')' if session_ids else ''
    for raw in db.execute('SELECT * FROM jobs' + scope + ' ORDER BY session_id', session_ids):
        job = dict(raw)
        row = indexed.get(job['session_id']) or {}
        from .memory_recovery_scenario import MAX_SOURCE_CHARS
        from .scenario_turn_cards import source_read_limit
        limit = source_read_limit(card_root, job['session_id']) if card_root else MAX_SOURCE_CHARS
        source = read_session_source(job['session_id'], session_root, max_chars=limit)
        qualification = qualify_summary_input(source)
        try:
            current_stat = _revision([Path(p) for p in source['source_files']])
        except OSError:
            current_stat = None
        signature = _input_revision(source, job['project'], row.get('bank_id'))
        headers = [_read_session_header(p) for p in source['source_files']]
        identity_ok = all(h.get('status') == 'ok' and h['header']['type'] == 'session_meta'
            and str(h['header']['payload'].get('id')) == job['session_id']
            and str(h['header']['payload'].get('cwd') or '') == job['project'] for h in headers)
        observation = {'session_id': job['session_id'], 'status': job['status'],
            'error_code': job['error_code'], 'attempts': job['attempts'],
            'remaining_attempts': max(0, 3 - job['attempts']),
            'failure_class': summary_failure_class(job['status'], job['error_code']),
            'qualification': qualification, 'input_revision': signature,
            'current_source_stat_revision': current_stat, 'source_identity_verified': identity_ok,
            'source_stat_changed': current_stat != job['revision']}
        observations.append(observation)
        if has_coverage_leases and db.execute('SELECT 1 FROM coverage_parent_leases WHERE session_id=? AND expires_at>?',(job['session_id'],time.time())).fetchone():
            observation['coverage_parent_lease_active']=True
            continue
        target = qualification['status']
        if resume_remaining_budget:
            from .memory_recovery_scenario import MAX_COVERAGE_INPUT_CHARS
            from .scenario_review_catalog import mandatory_source_review_lower_bound
            lower_bound = mandatory_source_review_lower_bound(source) if target == 'eligible' else None
            paths = source.get('source_files') or []
            try:
                job_paths = json.loads(job.get('source_paths') or 'null')
            except (ValueError, TypeError):
                job_paths = None
            scope_verified = (bool(headers) and identity_ok and bool(job['project']) and bool(row.get('bank_id'))
                and isinstance(row.get('bank_id'), str) and bool(row['bank_id'].strip())
                and sum(r.get('session_id') == job['session_id'] for r in index['sessions']) == 1
                and row.get('session_id') == job['session_id']
                and row.get('project_key') == project_key(job['project'])
                and job_paths == paths == row.get('raw_source_files')
                and row.get('source_stat_revision') == current_stat
                and bool(source.get('source_revision')))
            # The mandatory whole-source review bound belongs to the flow that sends the whole
            # Session to one call; a turn-card Session never does, so that bound does not apply.
            per_turn = bool(card_root) and limit != MAX_SOURCE_CHARS
            available = (target == 'eligible' and type(job['attempts']) is int
                and 0 <= job['attempts'] < 3 and lower_bound is not None
                and (per_turn or lower_bound <= MAX_COVERAGE_INPUT_CHARS))
            observation['remaining_budget_resume'] = {'scope_verified':scope_verified,
                'source_char_limit':limit, 'mandatory_review_chars':lower_bound,
                'mandatory_review_char_limit':MAX_COVERAGE_INPUT_CHARS,
                'available':bool(available and scope_verified and runtime_permission['allowed']
                    and job['status'] == 'waiting_source')}
            if observation['remaining_budget_resume']['available']:
                changes.append({'session_id':job['session_id'], 'to_status':'pending',
                    'action':'resume_remaining_budget', 'prior_error_code':job['error_code'],
                    'qualification':{**qualification, 'input_revision':signature},
                    'current_source_stat_revision':current_stat, 'input_revision':signature,
                    'source_revision':source['source_revision'],
                    'remaining_budget':observation['remaining_budget_resume'],
                    'expected_job':job, 'expected_index_row':row})
            # Explicit recovery never mixes in default classification/reuse
            # changes whose evidence does not carry this operation's digest.
            continue
        # Complete, protected and active work are never touched by a classifier.
        # Default classification never requeues paid work, including legacy
        # unknown input baselines; explicit remaining-budget recovery is above.
        # A legacy job whose source can no longer be read (compressed, missing) fails the
        # header identity check by construction; parking it in waiting_source spends and
        # publishes nothing, so that one move does not need the identity proof.
        legacy_park = job['status'] in LEGACY_JOB_STATUSES and target == 'waiting_source'
        if (job['status'] in {'failed', 'waiting_source', 'source_not_applicable'} | LEGACY_JOB_STATUSES
                and target in {'waiting_source', 'source_not_applicable', 'protected'}
                and (identity_ok or legacy_park) and job['status'] != target and row):
            changes.append({'session_id': job['session_id'], 'to_status': target,
                'prior_error_code': job['error_code'], 'qualification': qualification,
                'current_source_stat_revision': current_stat, 'input_revision': signature,
                'expected_job': job, 'expected_index_row': row})
        elif job['status'] in LEGACY_JOB_STATUSES and target == 'eligible' and identity_ok and row:
            # Still no paid requeue: 'failed' keeps attempts and error code, so only
            # an explicit retry grant can spend another attempt.
            changes.append({'session_id': job['session_id'], 'to_status': 'failed',
                'prior_error_code': job['error_code'], 'qualification': qualification,
                'current_source_stat_revision': current_stat, 'input_revision': signature,
                'expected_job': job, 'expected_index_row': row})
        elif (job['status'] == 'failed' and job['error_code'] == 'scenario_accepted_summary_unavailable'
                and qualification['status'] == 'eligible' and identity_ok):
            from .memory_recovery_scenario import complete_same_source_metadata
            cached = row.get('previous_reviewed_summary') or row
            completed = complete_same_source_metadata(cached, source)
            if (completed and completed.get('project_key') == row.get('project_key') == project_key(job['project'])
                    and completed.get('bank_id') == row.get('bank_id')
                    and job.get('input_revision') == signature):
                changes.append({'session_id': job['session_id'], 'to_status': 'complete',
                    'action': 'reuse_reviewed_summary', 'prior_error_code': job['error_code'],
                    'qualification': qualification, 'input_revision': signature,
                    'current_source_stat_revision': current_stat,
                    'metadata_completion': completed['source_metadata_completion'],
                    'restored_summary': completed, 'expected_job': job, 'expected_index_row': row})
    payload = {'session_ids': session_ids, 'runtime_permission':runtime_permission,
               'observations': observations, 'changes': changes}
    if resume_remaining_budget:
        payload['resume_remaining_budget'] = True
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {'schema': 'evolving-profile.source-reassessment.v1', 'dry_run': True,
        'model_calls': 0, 'plan_sha256': digest, **payload}


RETIRED_BY_USER = 'scenario_retired_by_user'
BUDGET_PAUSED_CODE = 'scenario_budget_paused'
BUDGET_PAUSE_RETRY_SECONDS = 1800


def refund_budget_paused_jobs(state_root, *, apply=False):
    """Give back attempts that budget pauses spent, for jobs stuck because of them.

    A job qualifies when it is ``failed`` or ``waiting_source`` and every recorded failure of it was
    a ``BudgetPaused``. It is queued again with zero attempts; the old state is kept as evidence and
    a job is refunded at most once. Dry run by default.
    """
    root = Path(state_root).expanduser() / 'context'
    path, index_path = root / 'context-incremental.sqlite', root / 'context-index.json'
    result = {'schema': 'evolving-profile.summary-budget-refund.v1', 'dry_run': not apply, 'refunded': []}
    if not path.is_file():
        return {**result, 'status': 'state_unavailable'}
    with context_index_lock(path), context_index_lock(index_path):
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            chosen = []
            for row in db.execute("SELECT * FROM jobs WHERE status IN ('failed','waiting_source') AND attempts>0").fetchall():
                kinds = []
                for (text,) in db.execute('SELECT evidence FROM job_evidence WHERE session_id=? ORDER BY rowid', (row['session_id'],)):
                    try:
                        kinds.append(json.loads(text))
                    except ValueError:
                        continue
                if any(item.get('kind') == 'budget_pause_refund' for item in kinds):
                    continue
                failures = [item for item in kinds if str(item.get('kind', '')).startswith('summary_job_')
                            and item.get('kind') not in {'summary_job_budget_deferred', 'summary_job_fallback_deferred'}]
                if failures and all((item.get('failure_detail') or {}).get('exception') == 'BudgetPaused' for item in failures):
                    chosen.append(dict(row))
            for row in chosen:
                result['refunded'].append({'session_id': row['session_id'], 'prior_status': row['status'], 'attempts': row['attempts']})
                if apply:
                    _record_job_evidence(db, row, 'budget_pause_refund')
                    db.execute("""UPDATE jobs SET status='pending',attempts=0,due=0,error_code=NULL,source_check_pending=0,
                        prior_status=NULL,token=NULL,lease_until=0 WHERE session_id=?""", (row['session_id'],))
            if apply and chosen:
                ids = {row['session_id'] for row in chosen}
                def project(index):
                    for entry in index['sessions']:
                        if entry.get('session_id') in ids:
                            entry.update(status='raw_available_summary_pending')
                            entry.pop('error_code', None)
                    return index
                update_context_index(index_path, project, session_ids=ids)
            db.commit() if apply else db.rollback()
            return {**result, 'status': 'ok'}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def retire_summary_jobs(state_root, session_ids, *, apply=False):
    """Take exact sessions out of the summary pipeline by the user's decision.

    A failed job that can never be retried would otherwise stay reported as a fault forever. A
    retired job becomes ``source_not_applicable`` with a ``scenario_retired_by_user`` code; its
    previous state is kept as job evidence, the raw source is not touched, and attempts are not
    reset. Only ``failed`` jobs can be retired, at most 32 per call. Dry run by default.
    """
    ids = sorted({str(uuid.UUID(sid)) for sid in session_ids or []})
    if not ids or len(ids) > 32:
        raise ValueError('retire_explicit_scope_required')
    root = Path(state_root).expanduser() / 'context'
    path, index_path = root / 'context-incremental.sqlite', root / 'context-index.json'
    if not path.is_file():
        return {'schema': 'evolving-profile.summary-retire.v1', 'dry_run': not apply, 'status': 'state_unavailable',
                'retired': [], 'skipped': [{'session_id': sid, 'reason': 'no_job'} for sid in ids]}
    with context_index_lock(path), context_index_lock(index_path):
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            retired, skipped = [], []
            for sid in ids:
                row = db.execute('SELECT * FROM jobs WHERE session_id=?', (sid,)).fetchone()
                if row is None:
                    skipped.append({'session_id': sid, 'reason': 'no_job'})
                elif row['status'] != 'failed':
                    skipped.append({'session_id': sid, 'reason': 'not_failed', 'status': row['status']})
                else:
                    retired.append({'session_id': sid, 'prior_error_code': row['error_code'], 'attempts': row['attempts']})
                    if apply:
                        _record_job_evidence(db, dict(row), 'retired_by_user')
                        db.execute("""UPDATE jobs SET status='source_not_applicable',error_code=?,source_check_pending=0,
                            prior_status=NULL,token=NULL,lease_until=0 WHERE session_id=?""", (RETIRED_BY_USER, sid))
            if apply and retired:
                chosen = {item['session_id'] for item in retired}
                at = _utc(time.time())
                def project(index):
                    for entry in index['sessions']:
                        if entry.get('session_id') in chosen:
                            entry.update(status='raw_available_summary_source_not_applicable', error_code=RETIRED_BY_USER,
                                         retired={'by': 'user', 'at': at, 'prior_status': 'raw_available_summary_failed'})
                    return index
                update_context_index(index_path, project, session_ids=chosen)
            db.commit() if apply else db.rollback()
            return {'schema': 'evolving-profile.summary-retire.v1', 'dry_run': not apply, 'status': 'ok',
                    'retired': retired, 'skipped': skipped}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def reassess_source_jobs(state_root, session_root, *, session_ids=None, apply=False, expected_plan_sha256=None,
                         resume_remaining_budget=False):
    """Read-only by default; scoped reviewed recovery never resets attempts."""
    ids = sorted({str(uuid.UUID(sid)) for sid in session_ids or []})
    if resume_remaining_budget and (not ids or len(ids) > 32):
        raise ValueError('reassessment_explicit_scope_required_for_remaining_budget')
    if apply and (not ids or len(ids) > 32 or not expected_plan_sha256):
        raise ValueError('reassessment_explicit_scope_and_digest_required')
    root = Path(state_root).expanduser() / 'context'
    path, index_path = root / 'context-incremental.sqlite', root / 'context-index.json'
    if not apply and pending_reassessment(root):
        raise ValueError('reassessment_recovery_required')
    if not path.is_file():
        return {'schema': 'evolving-profile.source-reassessment.v1', 'dry_run': not apply,
                'status': 'state_unavailable', 'model_calls': 0, 'changes': [], 'observations': []}
    if resume_remaining_budget or pending_reassessment(root):
        validate_reassessment_paths(root)
    def connect(read_only):
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=' + ('ro' if read_only else 'rw'), uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        return db
    if not apply:
        # Opening even mode=ro on a WAL DB can create/update its shared-memory
        # sidecar. Copy a stable bounded snapshot before opening SQLite so a
        # dry run cannot mutate any production file (including WAL/SHM).
        def fingerprint():
            return [(str(p), p.stat().st_size, p.stat().st_mtime_ns)
                    for p in (path, Path(str(path) + '-wal')) if p.exists()]
        for _ in range(3):
            before = fingerprint()
            with tempfile.TemporaryDirectory(prefix='ep-source-reassessment-') as directory:
                snapshot = Path(directory) / path.name
                for name, _, _ in before:
                    shutil.copyfile(name, Path(directory) / Path(name).name)
                if before != fingerprint():
                    continue
                # This private copy may need to initialize its own WAL/SHM
                # after a clean production checkpoint removed the sidecars.
                # Only the disposable snapshot is writable, never the source.
                db = sqlite3.connect(snapshot.resolve().as_uri() + '?mode=rw', uri=True)
                db.row_factory = sqlite3.Row
                try:
                    plan = _reassessment_plan(db, read_context_index(index_path, session_ids=ids or '*'), session_root, ids,
                                              summary_runtime_permission(state_root), resume_remaining_budget,
                                              root / 'turn-cards')
                    if pending_reassessment(root):
                        raise ValueError('reassessment_recovery_required')
                    return plan
                finally:
                    db.close()
        raise ValueError('reassessment_busy_snapshot')
    _require_summary_runtime_permission(state_root)
    with context_index_lock(path), context_index_lock(index_path):
        permission = _require_summary_runtime_permission(state_root)
        db = connect(False)
        try:
            if resume_remaining_budget:
                db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            recover_reassessment(db, root)
            plan = _reassessment_plan(db, read_context_index(index_path, session_ids=ids), session_root, ids, permission,
                                     resume_remaining_budget, root / 'turn-cards')
            if plan['plan_sha256'] != expected_plan_sha256:
                raise ValueError('reassessment_stale_plan')
            _require_summary_runtime_permission(state_root, plan['runtime_permission'])
            _ensure_qualification_schema(db)
            commit_evidence_ids = {}
            for change in plan['changes']:
                current = db.execute('SELECT * FROM jobs WHERE session_id=?', (change['session_id'],)).fetchone()
                if change.get('action') == 'resume_remaining_budget':
                    evidence = {'kind':'remaining_budget_source_reassessment', 'prior_job':dict(current),
                        'prior_index_row':change['expected_index_row'], 'plan_sha256':plan['plan_sha256'],
                        'qualification':change['qualification'], 'remaining_budget':change['remaining_budget'],
                        'source_revision':change['source_revision'], 'recorded_at':_utc(time.time())}
                    # The complete old row is retained before adopting a comparable
                    # baseline; the attempts column is deliberately never reset.
                    cursor = db.execute('INSERT INTO job_evidence(session_id,evidence) VALUES(?,?)',
                        (change['session_id'], json.dumps(evidence, sort_keys=True)))
                    commit_evidence_ids[change['session_id']] = cursor.lastrowid
                    db.execute('UPDATE jobs SET revision=?,due=0 WHERE session_id=?',
                        (change['current_source_stat_revision'], change['session_id']))
                else:
                    _record_job_evidence(db, current, 'source_qualification_reassessment', change['qualification'])
                db.execute('''UPDATE jobs SET status=?,input_revision=?,input_qualification=?,
                    source_check_pending=0,prior_status=NULL,token=NULL,lease_until=0 WHERE session_id=?''',
                    (change['to_status'], change['input_revision'], json.dumps(change['qualification']), change['session_id']))
                if change.get('action') == 'reuse_reviewed_summary':
                    db.execute('UPDATE jobs SET revision=?,completed_revision=?,error_code=NULL WHERE session_id=?',
                        (change['current_source_stat_revision'], change['current_source_stat_revision'], change['session_id']))
            def project(index):
                _require_summary_runtime_permission(state_root, plan['runtime_permission'])
                by_id = {c['session_id']: c for c in plan['changes']}
                for c in plan['changes']:
                    if (c.get('action') == 'resume_remaining_budget'
                            and sum(r.get('session_id') == c['session_id'] for r in index['sessions']) != 1):
                        raise ValueError('reassessment_index_changed')
                for row in index['sessions']:
                    c = by_id.get(row.get('session_id'))
                    if c:
                        if row != c['expected_index_row']:
                            raise ValueError('reassessment_index_changed')
                        from .scenario_turn_cards import source_read_limit
                        live = read_session_source(c['session_id'], session_root,
                                                   max_chars=source_read_limit(root / 'turn-cards', c['session_id']))
                        headers = [_read_session_header(p) for p in live['source_files']]
                        identity_ok = all(h.get('status') == 'ok' and h['header']['type'] == 'session_meta'
                            and str(h['header']['payload'].get('id')) == c['session_id']
                            and str(h['header']['payload'].get('cwd') or '') == c['expected_job']['project']
                            for h in headers)
                        legacy_park = (c['expected_job']['status'] in LEGACY_JOB_STATUSES
                                       and c['to_status'] == 'waiting_source')
                        if (not (identity_ok or legacy_park)
                                or _revision([Path(p) for p in live['source_files']]) != c['current_source_stat_revision']
                                or _input_revision(live, c['expected_job']['project'], row.get('bank_id')) != c['input_revision']):
                            raise ValueError('reassessment_source_changed')
                        if c.get('action') == 'resume_remaining_budget':
                            from .scenario_review_catalog import mandatory_source_review_lower_bound
                            if (live.get('source_revision') != c['source_revision']
                                    or qualify_summary_input(live)['status'] != 'eligible'
                                    or mandatory_source_review_lower_bound(live) != c['remaining_budget']['mandatory_review_chars']):
                                raise ValueError('reassessment_source_changed')
                        if c.get('action') == 'reuse_reviewed_summary':
                            from .memory_recovery_scenario import complete_same_source_metadata
                            if complete_same_source_metadata(c['restored_summary'], live) is None:
                                raise ValueError('reassessment_source_changed')
                            old_evidence = {'status': c['expected_job']['status'], 'error_code': c['prior_error_code'],
                                            'attempts': c['expected_job']['attempts']}
                            restored = {key: value for key, value in c['restored_summary'].items()
                                        if key not in {'previous_reviewed_summary', 'error_code', 'summary_failure_detail'}}
                            restored.update(source_stat_revision=c['current_source_stat_revision'],
                                input_qualification=c['qualification'],
                                summary_kind='canonical_model_summary', summary_reuse={
                                    'basis': 'same_verified_source_scope_authorization', 'provider_calls': 0,
                                    'metadata_completion': c['metadata_completion'], 'prior_job': old_evidence})
                            row.clear()
                            row.update(restored)
                        else:
                            row.update(status='raw_available_summary_' + c['to_status'],
                                       input_qualification=c['qualification'])
                _require_summary_runtime_permission(state_root, plan['runtime_permission'])
                if resume_remaining_budget and plan['changes']:
                    prepare_reassessment(root, plan,
                        {row['session_id']:row for row in index['sessions'] if row.get('session_id') in by_id},
                        commit_evidence_ids)
                return index
            if plan['changes']:
                update_context_index(index_path, project, session_ids=[c['session_id'] for c in plan['changes']])
                if resume_remaining_budget:
                    sync_reassessment_index(root)
            db.commit()
            if resume_remaining_budget:
                recover_reassessment(db, root)
        except Exception:
            db.rollback()
            if resume_remaining_budget:
                # An exception after the index write can leave the index ahead of the job table.
                # Recover under the same locks; conflicts retain the journal.
                db.execute('BEGIN IMMEDIATE')
                recover_reassessment(db, root)
            raise
        finally:
            db.close()
    return {**plan, 'dry_run': False, 'applied': len(plan['changes'])}


def _navigation_title(paths):
    for path in paths:
        try:
            from .session_paths import open_source_file
            with open_source_file(path) as stream:
                for raw in stream.read(MAX_NAVIGATION_BYTES).splitlines():
                    try: row = json.loads(raw)
                    except (ValueError, UnicodeError): continue
                    if not isinstance(row,dict) or not isinstance(row.get('payload'),dict): continue
                    payload = row['payload']
                    if row.get('type') == 'event_msg' and payload.get('type') == 'user_message':
                        text = str(payload.get('message') or '')
                    elif row.get('type') == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user':
                        text = '\n'.join(str(c.get('text') or '') for c in payload.get('content') or [] if isinstance(c,dict))
                    else: continue
                    if is_synthetic_codex_user_message(text): continue
                    request,_ = normalize_scenario_user(text)
                    if request: return ' '.join(request.split())[:120]
        except OSError: continue
    return ''


def _failure_code(error):
    code = getattr(error, 'code', None)
    if isinstance(code, int):
        return f'http_{code}'
    return type(error).__name__


def _probe_provider_models(config):
    """Health probe that exercises the same path as real jobs: one tiny chat request.

    /models answered while chat completions were blocked, so it gave false "healthy" results.
    Costs a handful of tokens per probe, at most once per PROBE_INTERVAL.
    """
    import urllib.request
    from .llm_entry import call_model, chat_completions_url
    try:
        body = json.dumps({'model': config['EVOLVING_PROFILE_API_LLM_MODEL'], 'max_tokens': 1,
                           'messages': [{'role': 'user', 'content': 'ping'}]}).encode()
        request = urllib.request.Request(
            chat_completions_url(config['EVOLVING_PROFILE_API_LLM_BASE_URL']), data=body,
            headers={'content-type': 'application/json',
                     'authorization': 'Bearer ' + config['EVOLVING_PROFILE_API_LLM_API_KEY']})
    except Exception:
        return False
    # A single slow or dropped probe must not keep the primary out of service for a
    # whole PROBE_INTERVAL (every job in that window would run on fallback models),
    # so allow one retry before declaring the primary unhealthy.
    for _ in range(2):
        try:
            # max_attempts=1: this loop is its own retry, and the breaker needs a fast verdict.
            with call_model(request, timeout=30, caller='context_incremental.provider_probe',
                            priority='background', max_attempts=1) as response:
                if 200 <= response.status < 300:
                    return True
        except Exception:
            continue
    return False


def episode_review_allows_repair(review, bundle, source, ref, bundle_sha):
    """May a source-bound redraft of ref's episode proceed despite this episode review?

    A clean review always may. A rejected one may too when every rejected episode is
    the one the redraft regenerates: the new draft gets fresh reviews at both gates,
    so nothing is published on the old verdict. Before 2026-12-08 any episode-review
    issue skipped the redraft silently (25994ebd failed on a veto it never got to fix).
    Returns (allowed, notes): notes carry that episode's review issues to the redraft.
    """
    if (review.get('bundle_sha256') != bundle_sha
            or review.get('parent_source_revision') != source['source_revision']):
        return False, []
    if review.get('status') == 'model_review_passed' and review.get('issues') == []:
        return True, []
    by_ref = {f'm{i}': m for i, m in enumerate(source['messages'], 1)}
    message = by_ref.get(ref)
    target = next((e.get('episode_id') for e in bundle['episodes']
                   if message and message['evidence_id'] in (e.get('message_ids') or [])), None)
    rows = review.get('episode_reviews') if isinstance(review.get('episode_reviews'), list) else []
    bad = [r for r in rows if isinstance(r, dict) and (r.get('status') != 'model_review_passed' or r.get('issues'))]
    if target is None or not bad or any(r.get('episode_id') != target for r in bad):
        return False, []
    notes = []
    for issue in bad[0].get('issues') or []:
        if isinstance(issue, dict) and isinstance(issue.get('detail'), str) and issue['detail'].strip():
            notes.append({'message_ref': ref, 'problem': f"片段审查意见（{issue.get('code')}）：{issue['detail']}"})
    return True, notes[:4]


def process_summary(source, row, session_root, config):
    # Turn cards (2026-12-08): per-turn records instead of whole-Session drafts, behind a
    # switch file so the old flow stays available and can be restored at any time.
    if config.get('_turn_card_root') is not None:
        from .scenario_turn_cards import turn_cards_enabled, process_turn_card_summary
        if turn_cards_enabled(config['_turn_card_root'], source.get('thread_id')):
            return process_turn_card_summary(source, row, session_root, config)
    from .scenario_model import request_episode_bundle, request_episode_bundle_review, fingerprint_episode_bundle
    from .memory_recovery_scenario import (request_source_coverage_review, publish_automated_session,
        CoverageError,RESELECTABLE_MAPPING_ERRORS,MandatorySourceBudgetError,MAX_COVERAGE_INPUT_CHARS,MAX_SOURCE_CHARS)
    from .scenario_review_catalog import mandatory_source_review_lower_bound
    lower_bound=mandatory_source_review_lower_bound(source)
    if lower_bound is not None and lower_bound>MAX_COVERAGE_INPUT_CHARS:
        raise MandatorySourceBudgetError(lower_bound,MAX_COVERAGE_INPUT_CHARS,source.get('source_files'))
    params = {'base_url': config['EVOLVING_PROFILE_API_LLM_BASE_URL'],
              'api_key': config['EVOLVING_PROFILE_API_LLM_API_KEY'],
              'model': config['EVOLVING_PROFILE_API_LLM_MODEL']}
    checkpoint = None
    checkpoint_root = config.get('_scenario_checkpoint_root')
    if checkpoint_root is not None:
        from .scenario_checkpoint import load_or_generate
        bundle, checkpoint = load_or_generate(source, params, checkpoint_root, request_episode_bundle)
    else:
        bundle = request_episode_bundle(source, **params)
    # Validator-guided reselection: on a reselectable review error the model gets the
    # exact validation feedback and corrects that one choice. Validation itself is
    # unchanged; one round was often too few, so use the designed maximum.
    configured_reselections = config.get('_scenario_review_reselections', 3)
    review_reselections = configured_reselections if configured_reselections in {0, 1, 2, 3} else 3
    configured_passes = config.get('_scenario_draft_repair_passes', 1)
    repair_passes = min(1, max(0, configured_passes)) if type(configured_passes) is int else 0
    active_params = params
    repair_guard = None
    review = None
    repairs_done = []
    asked_message_ids = set()
    fill_receipts = []
    try:
        for repair_index in range(repair_passes + 1):
            # A reusable draft is not acceptance: both independent review stages
            # and the exact publication/source gates run again on every attempt.
            if repair_guard is not None: repair_guard()
            # Off by default since 2026-12-08: the pilot did not reach its bar (2 of 7 at most)
            # and turn cards make coverage structural. Kept for an explicit opt-in only.
            if config.get('_scenario_coverage_fill') is True:
                # Count in code what no field cites, and fill each gap from that one message,
                # before any review sees the draft (2026-12-08 pilot). A filled bundle has a
                # new fingerprint, so both reviews run on it as on any new draft.
                from .scenario_coverage_ledger import fill_coverage_gaps
                bundle, fill_receipt = fill_coverage_gaps(source, bundle, **active_params,
                                                          skip_message_ids=asked_message_ids)
                asked_message_ids.update(g['message_id'] for g in fill_receipt['gaps'])
                fill_receipts.append({k: v for k, v in fill_receipt.items() if k != 'source_revision'})
            source_snapshot = json.dumps(source, sort_keys=True, ensure_ascii=False)
            bundle_sha = fingerprint_episode_bundle(bundle)
            review = request_episode_bundle_review(source, bundle, **active_params)
            try:
                audit = request_source_coverage_review(source, bundle, **active_params,
                                                       max_validation_reselections=review_reselections)
            except CoverageError as error:
                detail = error.safe_detail()
                ref = (detail.get('location') or {}).get('message_ref')
                user_refs = {f'm{i}' for i, message in enumerate(source['messages'], 1) if message['role'] == 'user'}
                # A located explicit omission gets the same single, source-bound redraft as a
                # mapping error; the new draft still needs fresh independent review to publish.
                from .scenario_draft_repair import DRAFT_ONLY_REPAIR_ERRORS
                gate_ok, gate_notes = episode_review_allows_repair(review, bundle, source, ref, bundle_sha)
                skipped = ('repair_passes_used' if repair_index >= repair_passes
                           else 'reason_not_repairable' if detail['reason'] not in (RESELECTABLE_MAPPING_ERRORS | DRAFT_ONLY_REPAIR_ERRORS)
                           else 'location_not_a_user_message' if ref not in user_refs
                           else 'episode_review_rejected_elsewhere' if not gate_ok
                           else 'draft_or_source_changed' if (fingerprint_episode_bundle(bundle) != bundle_sha
                                or json.dumps(source, sort_keys=True, ensure_ascii=False) != source_snapshot)
                           else None)
                if skipped:
                    # Say why no redraft ran; the final error used to hide it (2026-12-08).
                    error.repair_skipped = skipped
                    raise
                # A new paid sweep needs current original source and permission,
                # not only a stale in-memory draft. Keep the original failure
                # when its location/binding cannot safely authorize that sweep.
                state_root = config.get('_scenario_state_root')
                try:
                    from .scenario_episodes import validate_episode_bundle
                    validate_episode_bundle(source, bundle)
                    live = read_session_source(source['thread_id'], session_root, max_chars=MAX_SOURCE_CHARS)
                    if (live.get('source_revision') != source['source_revision']
                            or live.get('source_files') != source.get('source_files')
                            or qualify_summary_input(live)['status'] != 'eligible'):
                        raise ValueError('scenario_source_changed')
                    permission = _require_summary_runtime_permission(state_root) if state_root is not None else None
                    paths = [Path(path) for path in source['source_files']]
                    raw_revision = _revision(paths)
                except (OSError, ValueError, KeyError):
                    error.repair_skipped = 'live_source_or_permission_check_failed'
                    raise error
                def check_repair_source():
                    try:
                        unchanged = (_revision(paths) == raw_revision and
                            json.dumps(source, sort_keys=True, ensure_ascii=False) == source_snapshot)
                    except OSError:
                        unchanged = False
                    if not unchanged: raise ValueError('scenario_source_changed')
                    if state_root is not None: _require_summary_runtime_permission(state_root, permission)
                def guarded_opener(request, timeout):
                    import urllib.request
                    check_repair_source()
                    return urllib.request.urlopen(request, timeout=timeout)
                # Invalidate the rejected draft before regeneration. No old
                # checkpoint or accepted review is reused for the new fingerprint.
                if checkpoint is not None:
                    try: checkpoint.invalidate(str(error))
                    except (OSError, ValueError): raise error
                    checkpoint = None
                from .scenario_draft_repair import request_episode_bundle_draft_repair
                diagnostic = {**detail, 'source_revision':source['source_revision'], 'bundle_sha256':bundle_sha}
                repair_guard = check_repair_source
                active_params = {**params, 'opener':guarded_opener}
                repair_guard()
                try:
                    bundle = request_episode_bundle_draft_repair(source, bundle, diagnostic, **active_params,
                                                                 reviewer_findings=(error.review_issues or []) + gate_notes)
                except ValueError as repair_error:
                    if str(repair_error)=='scenario_draft_repair_no_content_change':
                        error.repair_skipped = 'redraft_returned_unchanged_content'
                        raise error
                    raise
                repairs_done.append(detail['reason'])
                continue
            if repair_guard is not None: repair_guard()
            return publish_automated_session(row, source, bundle, review, audit, session_root)
    except ValueError as error:
        # Local diagnostics only (run_once writes them to a 0600 file): what the episode
        # review said, and whether a redraft already ran in this attempt.
        if review is not None and (review.get('status') != 'model_review_passed' or review.get('issues')):
            try: error.episode_review_issues = list(review.get('issues') or [])
            except (AttributeError, TypeError): pass
        try:
            error.repairs_done = list(repairs_done)
            error.coverage_fill = list(fill_receipts)
        except (AttributeError, TypeError): pass
        if checkpoint is not None:
            try: checkpoint.invalidate(str(error))
            except (OSError, ValueError): pass  # Preserve the original rejection.
        raise


class ContextIncremental:
    def __init__(self, state_root, session_root, *, debounce=30, capacity=1024, lease_seconds=900, bank_id=None, session_ids=None, new_after=None):
        self.root = Path(state_root).expanduser() / 'context'
        self.root.mkdir(parents=True, exist_ok=True)
        self.session_root = tuple(Path(r).expanduser() for r in session_root) if isinstance(session_root, (list, tuple)) else Path(session_root).expanduser()
        self.index = self.root / 'context-index.json'
        self.db_path = self.root / 'context-incremental.sqlite'
        self.progress_path = self.root / 'context-pipeline-progress.json'
        self.debounce, self.capacity, self.lease_seconds = debounce, capacity, lease_seconds
        self.bank_id = bank_id
        self.session_ids = sorted({str(uuid.UUID(sid)) for sid in session_ids or []})
        self.new_after = datetime.fromisoformat(new_after.replace('Z','+00:00')).timestamp() if new_after else None
        if pending_reassessment(self.root):
            validate_reassessment_paths(self.root)
        with context_index_lock(self.db_path), self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS jobs(session_id TEXT PRIMARY KEY, revision TEXT,
                    source_paths TEXT, project TEXT, status TEXT, due REAL, attempts INTEGER,
                    lease_until REAL, token TEXT, error_code TEXT, completed_revision TEXT);
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE IF NOT EXISTS coverage_parent_leases(session_id TEXT PRIMARY KEY,token TEXT NOT NULL,
                    expires_at REAL NOT NULL,revision TEXT NOT NULL,attempts INTEGER NOT NULL,original_status TEXT NOT NULL);
            ''')
            db.execute('BEGIN IMMEDIATE')
            columns={r[1] for r in db.execute('PRAGMA table_info(jobs)')}
            for name,kind in (('input_revision','TEXT'),('prior_status','TEXT'),('source_check_pending','INTEGER DEFAULT 0')):
                if name not in columns: db.execute('ALTER TABLE jobs ADD COLUMN '+name+' '+kind)
            _ensure_qualification_schema(db)
        with context_index_lock(self.db_path):
            self._recover_reassessment()

    def _recover_reassessment(self):
        if pending_reassessment(self.root):
            validate_reassessment_paths(self.root)
            with context_index_lock(self.index), self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                recover_reassessment(db, self.root)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        try:
            with db: yield db
        finally:
            db.close()

    @_serialized
    def discover(self, *, now=None, limit=128):
        now = time.time() if now is None else now
        if not 1 <= limit <= 4096: raise ValueError('invalid_discovery_limit')
        sources, packed = {}, {}
        # Codex compresses its rollouts (rollout-*.jsonl.zst); scanning only *.jsonl kept every
        # compressed Session bound to a stale path forever (2026-12-09). A plain copy wins, as in
        # session_paths; a compressed-only Session is discovered through its .zst file.
        for root in session_roots(self.session_root):
            for pattern, target in (('rollout-*.jsonl', sources), ('rollout-*.jsonl.zst', packed)):
                for path in root.rglob(pattern):
                    name = path.name[:-len('.zst')] if path.name.endswith('.zst') else path.name
                    try: sid = str(uuid.UUID(name[:-len('.jsonl')][-36:]))
                    except ValueError: continue
                    target.setdefault(sid, []).append(path)
        for sid, paths in packed.items():
            sources.setdefault(sid, paths)
        changed, overflow = [], 0
        errors = {name:0 for name in ('oversized_headers','unparseable_headers','incomplete_headers',
                                     'unreadable_headers','identity_mismatch_headers','invalid_header_type')}
        valid_headers = 0
        indexed = context_session_revisions(self.index)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            cursor = db.execute("SELECT value FROM metadata WHERE key='cursor'").fetchone()
            after = cursor[0] if cursor else ''
            ids = sorted(sid for sid in sources if not self.session_ids or sid in self.session_ids)
            selected = ([sid for sid in ids if sid > after] + [sid for sid in ids if sid <= after])[:limit]
            pending = db.execute("SELECT count(*) FROM jobs WHERE status IN ('pending','retrying','running')").fetchone()[0]
            for sid in selected:
                paths = sources[sid]
                try:
                    revision = _revision(paths)
                except (OSError, ValueError, TypeError):
                    errors['unreadable_headers'] += 1
                    continue
                old = db.execute('SELECT * FROM jobs WHERE session_id=?', (sid,)).fetchone()
                if old and old['revision'] == revision and indexed.get(sid) == revision:
                    valid_headers += 1   # same inode, size and mtime as when its header was accepted
                    continue
                read = _read_session_header(paths[0])
                if read['status'] != 'ok':
                    errors[read['status']] += 1
                    continue
                header = read['header']; meta = header['payload']
                if header['type'] != 'session_meta':
                    errors['invalid_header_type'] += 1
                    continue
                if str(meta.get('id')) != sid:
                    errors['identity_mismatch_headers'] += 1
                    continue
                valid_headers += 1
                if self.new_after is not None and not old and sid not in self.session_ids:
                    try:created = datetime.fromisoformat(str(meta.get('timestamp') or header.get('timestamp')).replace('Z','+00:00')).timestamp()
                    except (ValueError,TypeError):continue
                    if created < self.new_after: continue
                if old and old['revision'] == revision:
                    if indexed.get(sid) != revision:
                        changed.append({'session_id':sid, 'revision':revision, 'project':str(meta.get('cwd') or ''), 'paths':[str(p) for p in paths]})
                    continue
                if (not old or old['status'] not in {'pending','retrying','running'}) and pending >= self.capacity:
                    overflow += 1; continue
                project = str(meta.get('cwd') or '')
                if old:
                    _record_job_evidence(db, old, 'transport_source_revision_changed')
                db.execute('''INSERT INTO jobs(session_id,revision,source_paths,project,status,due,attempts,lease_until,token,error_code,completed_revision)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(session_id) DO UPDATE SET revision=excluded.revision,
                    source_paths=excluded.source_paths,project=excluded.project,status='pending',
                    due=max(jobs.due,excluded.due),lease_until=0,token=NULL,
                    prior_status=CASE WHEN jobs.source_check_pending=1 THEN jobs.prior_status ELSE jobs.status END,
                    source_check_pending=1''',
                    (sid, revision, json.dumps([str(p) for p in paths]), project, 'pending',
                     now + self.debounce, 0, 0, None, None, None))
                if not old or old['status'] not in {'pending','retrying','running'}: pending += 1
                changed.append({'session_id': sid, 'revision': revision, 'project': project, 'paths': [str(p) for p in paths]})
            if selected: db.execute("INSERT OR REPLACE INTO metadata VALUES('cursor',?)", (selected[-1],))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('discovered_at',?)", (str(now),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('source_sessions',?)", (str(len(sources)),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('capacity_deferred',?)", (str(overflow),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('discovery_errors',?)", (json.dumps(errors),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('valid_headers',?)", (str(valid_headers),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('last_scan_count',?)", (str(len(selected)),))
        if changed:
            def upsert(index):
                rows = {row['session_id']: row for row in index['sessions'] if row.get('session_id')}
                projects = {row['project_key']: row for row in index['projects'] if row.get('project_key')}
                for item in changed:
                    sid, pkey = item['session_id'], project_key(item['project'])
                    old = rows.get(sid, {})
                    title = (old.get('title') if old.get('title_authority') != 'session_id_locator_only' else None) or _navigation_title(item['paths'])
                    rows[sid] = {**old, 'context_id': 'session:' + sid, 'context_type': 'session', 'session_id': sid,
                        'title': title or sid,
                        'title_authority': 'original_user_request_excerpt_navigation_only' if title else 'session_id_locator_only',
                        'project_key': pkey, 'raw_source_files': item['paths'], 'source_ids': item['paths'],
                        'source_stat_revision': item['revision'], 'summary': {}, 'episodes': [],
                        'status': 'raw_available_summary_pending', 'summary_kind': 'not_yet_generated',
                        'evidence_role': 'context_navigation_only', 'discovered_at': _utc(now),
                        'updated_at': _utc(max(Path(p).stat().st_mtime for p in item['paths'])),
                        **({'previous_reviewed_summary': {k: v for k, v in old.items() if k != 'previous_reviewed_summary'}} if old.get('status') in {'model_reviewed','episode_directory_ready'} else {})}
                    if self.bank_id and not old.get('bank_id'): rows[sid]['bank_id'] = self.bank_id
                    if pkey:
                        project = projects.get(pkey, {'context_id': 'project:' + pkey, 'context_type': 'project',
                            'project_key': pkey, 'identity_status': 'unverified_workspace_bucket', 'summary': {},
                            'status': 'navigation_only_summary_pending', 'evidence_role': 'context_navigation_only'})
                        field = 'pending_session_ids' if project.get('identity_status') == 'verified_project' else 'session_ids'
                        project[field] = sorted(set(project.get(field) or []) | {sid})
                        projects[pkey] = project
                return {**index, 'status': 'ready', 'sessions': list(rows.values()), 'projects': list(projects.values()),
                        'incremental_coverage': {'status': 'partial_pending', 'source_sessions': len(sources), 'last_discovery_at': now}}
            update_context_index(self.index, upsert, session_ids=[item['session_id'] for item in changed],
                                 project_keys=[project_key(item['project']) for item in changed])
        self.progress()
        return {'discovered': len(changed), 'scanned': len(selected), 'source_sessions': len(sources),
                'capacity_deferred': overflow,'valid_headers':valid_headers,'header_max_bytes':MAX_HEADER_BYTES,**errors}

    @_serialized
    def claim(self, *, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE jobs SET status='failed',error_code='worker_lease_expired' WHERE status='running' AND lease_until<=? AND attempts>=3", (now,))
            scope = ' AND session_id IN ('+','.join('?' for _ in self.session_ids)+')' if self.session_ids else ''
            row = db.execute("SELECT * FROM jobs WHERE (attempts<3 OR source_check_pending=1) AND ((status IN ('pending','retrying') AND due<=?) OR (status='running' AND lease_until<=?)) AND NOT EXISTS(SELECT 1 FROM coverage_parent_leases c WHERE c.session_id=jobs.session_id AND c.expires_at>?)"+scope+" ORDER BY due,session_id LIMIT 1", (now, now, now, *self.session_ids)).fetchone()
            if not row: return None
            token = uuid.uuid4().hex
            attempts=row['attempts']+(0 if row['source_check_pending'] else 1)
            db.execute("UPDATE jobs SET status='running', attempts=?,lease_until=?,token=? WHERE session_id=?", (attempts,now+self.lease_seconds, token, row['session_id']))
            return {**dict(row), 'token': token, 'attempts': attempts}

    @_serialized
    def prepare_input(self,job,source,row,reuse=False):
        """A transport append buys a source check, never a fresh model budget."""
        signature=_input_revision(source,job['project'],self.bank_id or row.get('bank_id'))
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT * FROM jobs WHERE session_id=?',(job['session_id'],)).fetchone()
            if not current or current['token']!=job['token'] or current['revision']!=job['revision']:
                return {'status':'superseded'}
            old=current['input_revision']; prior=current['prior_status']
            try: previous_qualification=json.loads(current['input_qualification'] or '{}')
            except (ValueError,TypeError): previous_qualification={}
            previous_source_status=previous_qualification.get('source_status') if isinstance(previous_qualification,dict) else None
            comparable_baseline=(isinstance(previous_qualification,dict)
                and previous_qualification.get('input_revision_scheme')==INPUT_REVISION_SCHEME
                and isinstance(previous_source_status,str) and bool(previous_source_status))
            legacy_signature_unknown=(old is not None and old!=signature and
                not comparable_baseline)
            # Eligibility can change after normalization while the retained
            # pre-classification messages, authorization and scope stay exact.
            # Prove that case against the stored hash; never grant a fresh
            # budget merely because a classifier now calls the source complete.
            eligibility_only_change=(old is not None and old!=signature and comparable_baseline
                and _input_revision({**source,'status':previous_source_status},job['project'],
                                    self.bank_id or row.get('bank_id'))==old)
            unchanged_budget=old==signature or eligibility_only_change
            if not reuse and current['source_check_pending'] and prior=='complete' and (old is None or old==signature):
                code='scenario_accepted_summary_unavailable'
                db.execute("UPDATE jobs SET status='failed',error_code=?,source_check_pending=0,prior_status=NULL,token=NULL,lease_until=0 WHERE session_id=?",(code,job['session_id']))
                return {'status':'failed','error_code':code,'unchanged_source':old==signature,'provider_calls':0,'restore_terminal':True}
            if not reuse and current['source_check_pending'] and prior in {'failed','protected','waiting_source','source_not_applicable'} and (old is None or unchanged_budget or legacy_signature_unknown):
                status=prior; code=current['error_code']
                if old is None or legacy_signature_unknown or eligibility_only_change:
                    db.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)',('legacy-observed:'+job['session_id'],json.dumps({
                        'previous_input_revision':old or 'unknown','current_observed_input_revision':signature,
                        'basis':'eligibility_only_signature_change' if eligibility_only_change else 'legacy_incomparable_baseline',
                        'observed_at':_utc(time.time()),'prior_status':prior,'prior_error_code':code,'prior_attempts':current['attempts']})))
                    baseline={**qualify_summary_input(source),'input_revision':signature}
                    db.execute('UPDATE jobs SET input_revision=?,input_qualification=? WHERE session_id=?',
                        (signature,json.dumps(baseline),job['session_id']))
                db.execute('UPDATE jobs SET status=?,source_check_pending=0,prior_status=NULL,token=NULL,lease_until=0 WHERE session_id=?',(status,job['session_id']))
                return {'status':status,'error_code':code,'unchanged_source':unchanged_budget,
                    'legacy_source_revision_unknown':old is None or legacy_signature_unknown,'provider_calls':0,'restore_terminal':True,
                    'next_action':'source-backed recovery or independent accepted summary required; current observation is only a future comparison baseline' if old is None or legacy_signature_unknown else None}
            if reuse:
                attempts=current['attempts'] if current['source_check_pending'] else max(0,current['attempts']-1)
            elif old is not None and not unchanged_budget and not legacy_signature_unknown:
                _record_job_evidence(db, current, 'semantic_source_budget_transition', qualify_summary_input(source))
                attempts=1
            elif current['source_check_pending']: attempts=current['attempts']+1
            else: attempts=current['attempts']
            if not reuse and attempts>3:
                code=current['error_code']
                if code in SOURCE_WAIT_ERRORS:code='scenario_model_attempt_budget_exhausted'
                db.execute("UPDATE jobs SET status='failed',error_code=?,source_check_pending=0,prior_status=NULL,token=NULL,lease_until=0 WHERE session_id=?",(code,job['session_id']))
                return {'status':'failed','error_code':code,'unchanged_source':True,'provider_calls':0,'restore_terminal':True}
            qualification = {**qualify_summary_input(source), 'input_revision': signature}
            db.execute('UPDATE jobs SET input_revision=?,input_qualification=?,attempts=?,source_check_pending=0,prior_status=NULL WHERE session_id=?',
                (signature,json.dumps(qualification),attempts,job['session_id']))
            job.update(input_revision=signature,input_qualification=qualification,attempts=attempts)
        return None

    @_serialized
    def finish(self, job, published, *, now=None, revalidate_reuse=False):
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM jobs WHERE session_id=?', (job['session_id'],)).fetchone()
            if not current or current['revision'] != job['revision'] or current['token'] != job['token']: return False
            if _revision([Path(p) for p in json.loads(job['source_paths'])]) != job['revision']:
                db.execute("UPDATE jobs SET revision='',status='pending',token=NULL,due=? WHERE session_id=?", (now+self.debounce,job['session_id']))
                return False
            def upsert(index):
                if revalidate_reuse:
                    from .memory_recovery_scenario import accepted_session_source
                    from .scenario_turn_cards import source_read_limit
                    live=read_session_source(job['session_id'],self.session_root,
                                             max_chars=source_read_limit(self.root/'turn-cards',job['session_id']))
                    header=_read_session_header(json.loads(job['source_paths'])[0])
                    current_row=next((r for r in index['sessions'] if r.get('session_id')==job['session_id']),{})
                    if (header.get('status')!='ok' or str(header['header']['payload'].get('cwd') or '')!=job['project']
                            or not accepted_session_source(published,live)
                            or any(not p['knowledge_allowed'] for p in _source_policy(live))
                            or published.get('project_key')!=current_row.get('project_key')
                            or published.get('bank_id')!=current_row.get('bank_id')
                            or _input_revision(live,job['project'],self.bank_id or published.get('bank_id'))!=job.get('input_revision')
                            or _revision([Path(p) for p in json.loads(job['source_paths'])])!=job['revision']):
                        raise ValueError('scenario_source_changed')
                rows = []
                for row in index['sessions']:
                    if row.get('session_id') == job['session_id']:
                        if row.get('source_stat_revision') != job['revision']: raise ValueError('scenario_source_changed')
                        row = {**published, 'source_stat_revision': job['revision'], 'summary_kind': 'canonical_model_summary'}
                        if job.get('input_qualification') is not None:
                            row['input_qualification'] = job['input_qualification']
                    rows.append(row)
                return {**index, 'sessions': rows}
            update_context_index(self.index, upsert, session_ids=[job['session_id']])
            _record_job_evidence(db, current, 'accepted_summary_published_or_reused')
            db.execute("UPDATE jobs SET status='complete',completed_revision=revision,lease_until=0,token=NULL,error_code=NULL WHERE session_id=?", (job['session_id'],))
        self.progress()
        return True

    @_serialized
    def _keep_review_issues(self, job, detail, issues, now=None, *, stage='source_coverage', extra=None):
        """Keep what the reviewer said when it vetoed a summary, for the operator only.

        failure_detail stays a closed set of codes (it reaches the index and the console);
        the reviewer's words can quote the source, so they go to a local 0600 file instead.
        Without them a rejection only says where it failed, not why (2026-12-08).
        """
        try:
            path = self.root / 'review-diagnostics' / f"{''.join(c for c in str(job['session_id']) if c.isalnum() or c in '-_')[:80]}.jsonl"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            kept = [(i if isinstance(i, str) else json.dumps(i, ensure_ascii=False))[:4000] for i in issues[:20]]
            row = {'recorded_at': datetime.fromtimestamp(now or time.time(), timezone.utc).isoformat(),
                   'session_id': job['session_id'], 'attempt': job.get('attempts'), 'revision': job.get('revision'),
                   'failure_detail': detail, 'stage': stage, 'issues': kept,
                   **({key: value for key, value in extra.items() if key in {'repair_skipped', 'repairs_done', 'coverage_fill'}}
                      if isinstance(extra, dict) else {})}
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + '\n')
        except Exception as quiet_exc:
            _note_quiet("context_incremental._keep_review_issues", quiet_exc)  # diagnostics must never change the job's outcome

    def pause(self, job, made, *, now=None, due=None):
        """Give the lane back after a slice of stored progress, refunding this claim's attempt."""
        now = time.time() if now is None else now
        with self.db() as db:
            current = db.execute('SELECT * FROM jobs WHERE session_id=? AND revision=? AND token=?',
                (job['session_id'], job['revision'], job['token'])).fetchone()
            if not current:
                return 'superseded'
            _record_job_evidence(db, current, 'turn_card_slice_paused', failure_detail={'reviews_stored': made})
            refund = 0 if current['source_check_pending'] else 1
            db.execute("UPDATE jobs SET status='pending',due=?,lease_until=0,token=NULL,attempts=max(0,attempts-?) "
                       "WHERE session_id=? AND revision=? AND token=?",
                       (now if due is None else due, refund, job['session_id'], job['revision'], job['token']))
        self.progress()
        return 'paused'

    def fail(self, job, code, *, now=None, terminal=False, protected=False, failure_detail=None, qualification=None,
             fallback_refund=False, budget_paused=False):
        now = time.time() if now is None else now
        status = 'protected' if protected else 'failed' if terminal or job['attempts'] >= 3 else 'retrying'
        if not protected and code in SOURCE_NOT_APPLICABLE_CODES: status = 'source_not_applicable'
        elif not protected and code in SOURCE_WAIT_ERRORS: status = 'waiting_source'
        with self.db() as db:
            current = db.execute('SELECT * FROM jobs WHERE session_id=? AND revision=? AND token=?',
                (job['session_id'], job['revision'], job['token'])).fetchone()
            due = now + min(300, 30 * 2 ** job['attempts'])
            attempts = job['attempts']
            if current and fallback_refund and status in {'failed', 'retrying'} and not protected:
                # A fallback model rejected this while the primary was down. Once per source
                # revision, give the attempt back and retry after the primary's next probe,
                # instead of spending the job's budget on the weaker model.
                used = db.execute("SELECT count(*) FROM job_evidence WHERE session_id=? AND evidence LIKE ? AND evidence LIKE ?",
                    (job['session_id'], '%"kind": "summary_job_fallback_deferred"%',
                     '%"revision": ' + json.dumps(job['revision']) + '%')).fetchone()[0]
                if not used:
                    from .provider_breaker import PROBE_INTERVAL_SECONDS
                    status, attempts, due = 'retrying', max(0, job['attempts'] - 1), now + PROBE_INTERVAL_SECONDS
                    _record_job_evidence(db, current, 'summary_job_fallback_deferred', qualification, failure_detail=failure_detail)
            if budget_paused and not protected:
                status, attempts, due = 'retrying', max(0, job['attempts'] - 1), now + BUDGET_PAUSE_RETRY_SECONDS
                if current:
                    _record_job_evidence(db, current, 'summary_job_budget_deferred', qualification, failure_detail=failure_detail)
            elif current:
                _record_job_evidence(db, current, 'summary_job_' + status, qualification, failure_detail=failure_detail)
            changed = db.execute('UPDATE jobs SET status=?,due=?,lease_until=0,token=NULL,error_code=?,attempts=? WHERE session_id=? AND revision=? AND token=?',
                (status, due, code, attempts, job['session_id'], job['revision'], job['token'])).rowcount
            if changed and qualification is not None and qualification.get('status')=='waiting_source':
                # An unavailable/ambiguous source is not a new semantic input.
                # Preserve the last comparable baseline and its spent budget.
                db.execute('UPDATE jobs SET source_check_pending=0,prior_status=NULL WHERE session_id=?',(job['session_id'],))
            elif changed and qualification is not None:
                db.execute('UPDATE jobs SET input_revision=?,input_qualification=?,source_check_pending=0,prior_status=NULL WHERE session_id=?',
                    (qualification['input_revision'], json.dumps(qualification), job['session_id']))
        if changed and status in {'failed','protected','waiting_source','source_not_applicable'}:
            def mark(index):
                for row in index['sessions']:
                    if row.get('session_id') == job['session_id'] and row.get('source_stat_revision') == job['revision']:
                        row.update(status='raw_available_summary_'+status, error_code=code, updated_at=_utc(now))
                        if qualification is not None: row['input_qualification'] = qualification
                        row.pop('summary_failure_detail', None)
                        if failure_detail is not None: row['summary_failure_detail']=failure_detail
                return index
            update_context_index(self.index, mark, session_ids=[job['session_id']])
        self.progress()
        return status

    @_serialized
    def acquire_coverage_parent_lease(self,session_id,revision,*,now=None):
        now=time.time() if now is None else now
        if not summary_runtime_permission(self.root.parent)['allowed']:raise ValueError('source_or_permission_changed')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM jobs WHERE session_id=?',(session_id,)).fetchone()
            if row is None or row['revision']!=revision:raise ValueError('parent_job_changed')
            if db.execute('SELECT 1 FROM coverage_parent_leases WHERE session_id=? AND expires_at>?',(session_id,now)).fetchone():raise ValueError('parent_job_busy')
            if row['attempts']>=3:raise ValueError('parent_attempts_exhausted')
            if row['status'] not in {'complete','waiting_source','failed'}:raise ValueError('parent_job_busy')
            token=uuid.uuid4().hex;attempts=row['attempts']+1
            _record_job_evidence(db,row,'coverage_model_trial_shared_parent_attempt')
            db.execute('UPDATE jobs SET attempts=? WHERE session_id=?',(attempts,session_id))
            db.execute('INSERT OR REPLACE INTO coverage_parent_leases VALUES(?,?,?,?,?,?)',
                (session_id,token,now+self.lease_seconds,revision,attempts,row['status']))
        return {'session_id':session_id,'token':token,'revision':revision,'attempts':attempts,
            'expires_at':now+self.lease_seconds,'original_status':row['status']}

    def coverage_parent_lease_valid(self,lease,*,now=None):
        now=time.time() if now is None else now
        with self.db() as db:
            row=db.execute('SELECT * FROM coverage_parent_leases WHERE session_id=? AND token=? AND expires_at>?',
                (lease['session_id'],lease['token'],now)).fetchone()
            parent=db.execute('SELECT * FROM jobs WHERE session_id=?',(lease['session_id'],)).fetchone()
        return bool(row and parent and parent['revision']==lease['revision'] and parent['attempts']==lease['attempts']
            and parent['status']==lease['original_status'])

    @_serialized
    def release_coverage_parent_lease(self,lease):
        with self.db() as db:db.execute('DELETE FROM coverage_parent_leases WHERE session_id=? AND token=?',(lease['session_id'],lease['token']))

    def process_coverage(self,session_id,settings,*,provider=None,max_leases=64):
        """Exact source work: shadow is free; a paid pilot shares one parent attempt."""
        from .scenario_coverage_incremental import process_coverage_job
        sid=str(uuid.UUID(str(session_id)))
        with self.db() as db:
            current=db.execute('SELECT * FROM jobs WHERE session_id=?',(sid,)).fetchone()
        row=next((r for r in read_context_index(self.index,session_ids=[sid])['sessions'] if r.get('session_id')==sid),None)
        permission=summary_runtime_permission(self.root.parent)
        def current_permission():
            from .scenario_coverage_contract import coverage_permission
            return coverage_permission(self.root.parent)
        if current is None or row is None or not permission['allowed'] or (self.bank_id and row.get('bank_id')!=self.bank_id):
            return {'session_id':sid,'status':'unavailable','reason':'scope_or_permission_unverified','model_calls':0,'published':False}
        job={**dict(current),'bank_id':row.get('bank_id'),'project_key':row.get('project_key'),'permission':current_permission()}
        def current_scope():
            latest=next((r for r in read_context_index(self.index,session_ids=[sid])['sessions'] if r.get('session_id')==sid),{})
            return {'session_id':sid,'bank_id':latest.get('bank_id'),'project_key':latest.get('project_key'),
                'identity_kind':'session_scoped_workspace_navigation_only'}
        lease=None
        def authorize():
            nonlocal lease
            if lease is None:lease=self.acquire_coverage_parent_lease(sid,current['revision'])
            elif not self.coverage_parent_lease_valid(lease):raise ValueError('parent_lease_expired')
        def lease_valid():return lease is None or self.coverage_parent_lease_valid(lease)
        try:
            result=process_coverage_job(job,self.session_root,settings,store_root=self.root/'coverage',provider=provider,
                max_leases=max_leases,permission_getter=current_permission,scope_getter=current_scope,
                authorize_request=authorize,parent_lease_valid=lease_valid)
            if lease is not None:
                result.update(attempts=lease['attempts'],parent_attempt_consumed=True)
                from .scenario_coverage_budget import CoverageBudget
                budget_path=self.root/'coverage/requests.sqlite3'
                if budget_path.is_file():
                    with sqlite3.connect(budget_path) as db:db.execute('UPDATE parents SET attempts=MAX(attempts,?) WHERE job=?',(lease['attempts'],sid))
                    if 'budget' in result:result['budget']['attempts']=lease['attempts']
                from .scenario_coverage_incremental import _write
                _write(self.root/'coverage/status'/f'{sid}.json',result)
            return result
        finally:
            if lease is not None:self.release_coverage_parent_lease(lease)

    def _process_with_fallbacks(self, processor, source, row, config):
        """Run one summary through the provider chain with a circuit breaker.

        Primary is used while the breaker is closed. After repeated transport failures
        the breaker opens and jobs go to the fallbacks directly; the primary is probed
        with a cheap GET /models every PROBE_INTERVAL and returns to service when healthy.
        Only transport failures (timeouts, connection errors, HTTP 401/403/429/5xx) move
        to the next provider. Validation errors are never retried on another model.
        """
        import urllib.error
        from . import provider_breaker as pb
        now = time.time()
        state = pb.load_state(self.root)
        primary = config
        fallbacks = []
        for fb in config.get('_coverage_fallbacks') or []:
            if isinstance(fb, dict) and all(isinstance(fb.get(k), str) and fb[k].strip() for k in ('model', 'base_url', 'api_key')):
                fallbacks.append({**config,
                    'EVOLVING_PROFILE_API_LLM_MODEL': fb['model'],
                    'EVOLVING_PROFILE_API_LLM_BASE_URL': fb['base_url'],
                    'EVOLVING_PROFILE_API_LLM_API_KEY': fb['api_key']})
        route = pb.route(state, now)
        if route == 'probe_then_route':
            ok = _probe_provider_models(primary)
            state = pb.record_probe(state, now, ok)
            route = 'primary' if ok else 'fallback'
            pb.save_state(self.root, state)
        order = [primary, *fallbacks] if route == 'primary' else [*fallbacks, primary]
        last = None
        for candidate in order:
            is_primary = candidate is primary
            try:
                result = processor(source, row, self.session_root, candidate)
            except (ValueError, KeyError, StopIteration) as error:
                # Validation failures stay on this model (never retried elsewhere), but record
                # which model produced them: a fallback's rejection is not the primary's verdict.
                try:
                    error.served_model = str(candidate.get('EVOLVING_PROFILE_API_LLM_MODEL') or '')[:80]
                    error.served_by_fallback = not is_primary
                except (AttributeError, TypeError):
                    pass
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                last = error
                if is_primary:
                    state = pb.record_failure(state, now, _failure_code(error))
                    pb.save_state(self.root, state)
                continue
            if is_primary:
                state = pb.record_success(state, now)
                pb.save_state(self.root, state)
            return result
        raise last

    def run_once(self, config, *, now=None, processor=process_summary):
        job = self.claim(now=now)
        if not job: return {'status': 'idle'}
        self.progress()
        try:
            from .scenario_turn_cards import source_read_limit
            source_limit = source_read_limit(self.root / 'turn-cards', job['session_id'])
            source = read_session_source(job['session_id'], self.session_root, max_chars=source_limit)
            row = next(row for row in read_context_index(self.index, session_ids=[job['session_id']])['sessions'] if row.get('session_id') == job['session_id'])
            from .memory_recovery_scenario import accepted_session_source, complete_same_source_metadata
            cached=row.get('previous_reviewed_summary') or row
            qualification = qualify_summary_input(source)
            qualification['input_revision'] = _input_revision(source, job['project'], self.bank_id or row.get('bank_id'))
            if qualification['status'] != 'eligible':
                code = qualification['reason']
                status = self.fail(job, code, now=now, terminal=True,
                    protected=qualification['status']=='protected', qualification=qualification)
                return {'status': status, 'error_code': code, 'session_id': job['session_id'],
                    'source_status': source.get('status'), 'source_chars': source.get('total_chars'),
                    'source_char_limit': source_limit, 'source_message_count': len(source.get('messages') or []),
                    'raw_fallback_available': bool(source.get('source_files')), 'provider_calls': 0,
                    'unchanged_source': job.get('input_revision') == qualification['input_revision'],
                    'input_qualification': qualification}
            allowed=not any(not p['knowledge_allowed'] for p in _source_policy(source))
            completed = complete_same_source_metadata(cached, source) if allowed else None
            reuse=(source['status']=='complete' and allowed and completed is not None
                and cached.get('project_key')==row.get('project_key')==project_key(job['project'])
                and cached.get('bank_id')==row.get('bank_id') and (self.bank_id is None or row.get('bank_id')==self.bank_id)
                )
            held=self.prepare_input(job,source,row,reuse=reuse)
            if held:
                if held.pop('restore_terminal',False):
                    def mark(index):
                        for current in index['sessions']:
                            if current.get('session_id')==job['session_id'] and current.get('source_stat_revision')==job['revision']:
                                current.update(status='raw_available_summary_'+held['status'],error_code=held.get('error_code'))
                        return index
                    update_context_index(self.index,mark,session_ids=[job['session_id']])
                self.progress();return {**held,'session_id':job['session_id']}
            if reuse:
                restored={key:value for key,value in completed.items() if key!='previous_reviewed_summary'}
                restored['summary_reuse']={'basis':'same_verified_source_scope_authorization','provider_calls':0,'checked_at':_utc(now if now is not None else time.time()),
                    'prior_job_status':job.get('prior_status'),'prior_error_code':job.get('error_code'),'prior_attempts':job.get('attempts'),
                    'metadata_completion':completed['source_metadata_completion']}
                complete=self.finish(job,restored,now=now,revalidate_reuse=True)
                return {'status':'complete' if complete else 'superseded','session_id':job['session_id'],'summary_reused':complete,'provider_calls':0}
            if source['status'] != 'complete':
                code='scenario_'+source['status']
                return {'status':self.fail(job,code,now=now,terminal=True),'error_code':code,
                    'session_id':job['session_id'],'source_status':source['status'],
                    'source_chars':source.get('total_chars'),'source_char_limit':source_limit,
                    'raw_fallback_available':bool(source.get('source_files'))}
            if not any(message.get('role')=='user' for message in source['messages']):
                code='scenario_source_no_user_messages'
                return {'status':self.fail(job,code,now=now,terminal=True),'error_code':code,
                    'session_id':job['session_id'],'raw_fallback_available':bool(source['messages']),
                    'source_status':source['status'],'source_message_count':len(source['messages'])}
            if row.get('title') and normalize_scenario_user(row['title'])[1]:
                title=next((' '.join(m['text'].split())[:120] for m in source['messages'] if m['role']=='user'),job['session_id'])
                def relabel(index):
                    for current in index['sessions']:
                        if current.get('session_id')==job['session_id'] and current.get('source_stat_revision')==job['revision']:
                            current.update(title=title,title_authority='original_user_request_excerpt_navigation_only',
                                context_metadata_exclusions=source.get('context_metadata_exclusions') or [],
                                source_record_coverage=source.get('source_record_coverage') or {})
                    return index
                update_context_index(self.index,relabel,session_ids=[job['session_id']])
                row={**row,'title':title,'title_authority':'original_user_request_excerpt_navigation_only'}
            from .retention_policy import retention_turns
            messages = [{ 'role': item['role'], 'content': item['text'], 'source_record': {
                'turn_id':item.get('turn_id'), 'session_id':source['thread_id'], 'byte_offset':item.get('byte_offset'),
                'source_path':item.get('source_path'), 'raw_line_sha256':item.get('raw_line_sha256')}} for item in source['messages']]
            if any(not turn['write_policy']['knowledge_allowed'] for turn in retention_turns(messages)):
                return {'status': self.fail(job, 'scenario_knowledge_write_prohibited', now=now, terminal=True, protected=True)}
            processor_config = config
            if processor is process_summary:
                processor_config = {**config, '_scenario_checkpoint_root': self.root / 'summary-checkpoints',
                                    '_scenario_state_root': self.root.parent, '_turn_card_root': self.root / 'turn-cards'}
            published = self._process_with_fallbacks(processor, source, row, processor_config)
            if published.get('status') not in {'model_reviewed', 'episode_directory_ready'}:
                raise ValueError('scenario_model_review_not_accepted')
            published={**published,'context_metadata_exclusions':source.get('context_metadata_exclusions') or [],
                'source_record_coverage':source.get('source_record_coverage') or {}}
            if source.get('context_metadata_exclusions'):
                published['review_scope']='semantic_source_coverage_with_explicit_host_context_exclusions; '+str(published.get('review_scope') or 'not_external_fact_verification')
            return {'status': 'complete' if self.finish(job, published, now=now) else 'superseded', 'session_id': job['session_id']}
        except TurnCardSlicePaused as paused:
            return {'status': self.pause(job, paused.made, now=now, due=getattr(paused, 'due', None)), 'session_id': job['session_id'],
                    'cards_made': paused.made}
        except (ValueError, KeyError, StopIteration) as error:
            from .scenario_model import safe_validation_error_code
            code=safe_validation_error_code(error)
            if code == 'unclassified_model_error':
                code = str(error) if isinstance(error,ValueError) and str(error) in {
                    'scenario_model_review_not_accepted','automated_source_coverage_incomplete',
                    'automated_source_revision_changed','automated_source_coverage_budget_exceeded','scenario_source_changed'} else 'scenario_review_or_source_invalid'
            retryable = code in {'scenario_model_response_incomplete','scenario_state_invalid','scenario_state_quote_invalid',
                'scenario_state_phase_invalid','scenario_summary_budget_or_empty','scenario_episode_model_response_invalid',
                'scenario_review_invalid','scenario_episode_review_invalid','scenario_model_review_not_accepted',
                'automated_source_coverage_incomplete'}
            from .memory_recovery_scenario import CoverageError,MandatorySourceBudgetError
            from .scenario_state_v3 import StateValidationError
            from .scenario_model import StateRoleError
            detail=error.safe_detail() if isinstance(error,(CoverageError,StateValidationError,StateRoleError)) else None
            repair_info={k:v for k,v in (('repair_skipped',getattr(error,'repair_skipped',None)),
                                         ('repairs_done',getattr(error,'repairs_done',None)),
                                         ('coverage_fill',getattr(error,'coverage_fill',None))) if v not in (None,[])}
            if isinstance(error,CoverageError) and error.review_issues:
                self._keep_review_issues(job,detail,error.review_issues,now,stage='source_coverage',extra=repair_info)
            if getattr(error,'episode_review_issues',None):
                self._keep_review_issues(job,detail,error.episode_review_issues,now,stage='episode_review',extra=repair_info)
            elif repair_info and not (isinstance(error,CoverageError) and error.review_issues):
                self._keep_review_issues(job,detail,[],now,stage='repair_decision',extra=repair_info)
            served=getattr(error,'served_model',None)
            fallback=getattr(error,'served_by_fallback',None) is True
            if served or getattr(error,'repeated_answer',False):
                # Which model answered, and whether it only repeated an earlier answer. Model
                # names are configuration, not secrets; the provider route is a plain flag.
                detail={**(detail or {}),**({'model':served,'provider_route':'fallback' if fallback else 'primary'} if served else {}),
                        **({'repeated_model_answer':True} if getattr(error,'repeated_answer',False) else {})}
            return {'status':self.fail(job,code,now=now,terminal=not retryable,failure_detail=detail,
                                       fallback_refund=fallback and code not in SOURCE_WAIT_ERRORS),
                    'error_code':code,'session_id':job['session_id'],**({'failure_detail':detail} if detail is not None else {}),
                    **({'provider_calls':0,'raw_fallback_available':error.raw_available} if isinstance(error,MandatorySourceBudgetError) else {})}
        except Exception as error:
            # Same code as before (routing depends on it); the real exception type and HTTP status
            # are kept in the failure detail so the next diagnosis does not start from zero.
            detail = {'exception': type(error).__name__, 'http_status': getattr(error, 'code', None)}
            if type(error).__name__ == 'BudgetPaused':
                # The daily token guard paused background model work. That says nothing about this
                # session, so it must not spend one of the job's three attempts: three pauses in a
                # row used to turn a healthy session into a permanent failure.
                return {'status': self.fail(job, BUDGET_PAUSED_CODE, now=now, failure_detail=detail, budget_paused=True)}
            import traceback as _tb
            try:
                from .scenario_review_catalog import dump_binding_diagnostic
                dump_binding_diagnostic('unexpected', {'exception': type(error).__name__,
                    'message': str(error)[:300], 'traceback': _tb.format_exc()[-3000:]}, {'job': job['session_id']})
            except Exception as quiet_exc:
                _note_quiet("context_incremental.run_once", quiet_exc)
            return {'status': self.fail(job, 'scenario_provider_unavailable', now=now, failure_detail=detail)}

    @_serialized
    def progress(self):
        with self.db() as db:
            counts = dict(db.execute('SELECT status,count(*) FROM jobs GROUP BY status').fetchall())
            meta = dict(db.execute('SELECT key,value FROM metadata').fetchall())
            failure_classes = {}
            for state, code, count in db.execute('SELECT status,error_code,count(*) FROM jobs GROUP BY status,error_code'):
                label = summary_failure_class(state, code)
                failure_classes[label] = failure_classes.get(label, 0) + count
        partial = any(counts.get(s,0) for s in ('pending','running','retrying')) or int(meta.get('source_sessions',0)) > sum(counts.values())
        errors = json.loads(meta.get('discovery_errors','{}'))
        status = 'not_discovered' if not meta.get('discovered_at') else 'partial_pending' if partial else 'partial_failed' if counts.get('failed') else 'partial_waiting_source' if counts.get('waiting_source') else 'partial_protected' if counts.get('protected') else 'partial_not_applicable' if counts.get('source_not_applicable') else 'complete'
        if any(errors.values()): status = 'partial_source_unavailable'
        snapshot = {'schema': 'evolving-profile.context-progress.v1', 'status': status,
            'phase': 'incremental_background_summary', 'model_policy': 'ep_configured_provider',
            'summary_coverage': 'source_bounded_automated_review; raw_fallback_unreviewed',
            'total': sum(counts.values()), 'pending': counts.get('pending', 0), 'queued': counts.get('pending',0),
            'running': counts.get('running',0), 'retrying': counts.get('retrying',0), 'succeeded': counts.get('complete',0),
            'failed': counts.get('failed',0), 'source_sessions': int(meta.get('source_sessions',0)),
            'protected': counts.get('protected',0),
            'not_applicable': counts.get('source_not_applicable',0),
            'waiting_source': counts.get('waiting_source',0),
            'failure_classes': failure_classes,
            'discovery_errors':errors,'valid_headers':int(meta.get('valid_headers',0)),
            'last_scan_count':int(meta.get('last_scan_count',0)),'header_max_bytes':MAX_HEADER_BYTES,
            'last_discovery_at': _utc(meta['discovered_at']) if meta.get('discovered_at') else None, 'capacity_deferred': int(meta.get('capacity_deferred',0)),
            'updated_at': _utc(time.time())}
        write_progress(self.progress_path, snapshot)
        return snapshot
