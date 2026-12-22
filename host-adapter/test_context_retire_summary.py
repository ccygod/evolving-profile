"""A failed summary job can be retired by the user's decision; nothing else can, and raw data stays."""
import json
import sqlite3
import uuid

import pytest

from lib.context_summary import read_context_index
from lib.context_incremental import RETIRED_BY_USER, ContextIncremental, retire_summary_jobs


def _state(tmp_path, jobs):
    worker = ContextIncremental(tmp_path / 'state', tmp_path / 'sessions')
    db = sqlite3.connect(worker.db_path)
    rows = []
    for sid, status, code in jobs:
        db.execute("""INSERT INTO jobs(session_id,revision,source_paths,project,status,due,attempts,lease_until,token,error_code,completed_revision)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (sid, 'r1', '[]', '/work/example', status, 0, 3, 0, None, code, None))
        rows.append({'session_id': sid, 'context_id': 'session:' + sid, 'status': 'raw_available_summary_' + status, 'error_code': code})
    db.commit(); db.close()
    worker.index.write_text(json.dumps({'status': 'ready', 'sessions': rows, 'projects': []}))
    return worker


def _job(worker, sid):
    db = sqlite3.connect(worker.db_path); db.row_factory = sqlite3.Row
    try:
        return dict(db.execute('SELECT * FROM jobs WHERE session_id=?', (sid,)).fetchone())
    finally:
        db.close()


def test_dry_run_changes_nothing_and_apply_retires_only_failed_jobs(tmp_path):
    failed, done, missing = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    worker = _state(tmp_path, [(failed, 'failed', 'scenario_accepted_summary_unavailable'), (done, 'complete', None)])
    before = worker.index.read_text()
    plan = retire_summary_jobs(tmp_path / 'state', [failed, done, missing])
    assert plan['dry_run'] and [r['session_id'] for r in plan['retired']] == [failed]
    assert {(s['session_id'], s['reason']) for s in plan['skipped']} == {(done, 'not_failed'), (missing, 'no_job')}
    assert worker.index.read_text() == before and _job(worker, failed)['status'] == 'failed'

    receipt = retire_summary_jobs(tmp_path / 'state', [failed, done, missing], apply=True)
    assert not receipt['dry_run'] and len(receipt['retired']) == 1
    job = _job(worker, failed)
    assert job['status'] == 'source_not_applicable' and job['error_code'] == RETIRED_BY_USER and job['attempts'] == 3
    assert _job(worker, done)['status'] == 'complete'
    rows = {r['session_id']: r for r in read_context_index(worker.index)['sessions']}
    assert rows[failed]['status'] == 'raw_available_summary_source_not_applicable'
    assert rows[failed]['retired']['prior_status'] == 'raw_available_summary_failed'
    assert rows[done]['status'] == 'raw_available_summary_complete'
    db = sqlite3.connect(worker.db_path)
    assert db.execute('SELECT count(*) FROM job_evidence WHERE session_id=?', (failed,)).fetchone()[0] == 1
    db.close()
    again = retire_summary_jobs(tmp_path / 'state', [failed], apply=True)
    assert again['retired'] == [] and again['skipped'][0]['reason'] == 'not_failed'


def test_scope_must_be_explicit_and_bounded(tmp_path):
    _state(tmp_path, [])
    with pytest.raises(ValueError):
        retire_summary_jobs(tmp_path / 'state', [])
    with pytest.raises(ValueError):
        retire_summary_jobs(tmp_path / 'state', [str(uuid.uuid4()) for _ in range(33)])
    with pytest.raises(ValueError):
        retire_summary_jobs(tmp_path / 'state', ['not-a-uuid'])


def _evidence(worker, sid, kind, exception=None):
    db = sqlite3.connect(worker.db_path)
    value = {'kind': kind, 'prior': {}}
    if exception:
        value['failure_detail'] = {'exception': exception, 'http_status': None}
    db.execute('INSERT INTO job_evidence(session_id,evidence) VALUES(?,?)', (sid, json.dumps(value)))
    db.commit(); db.close()


def test_attempts_spent_only_on_budget_pauses_are_given_back_once(tmp_path):
    from lib.context_incremental import refund_budget_paused_jobs
    paused, mixed, clean = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    worker = _state(tmp_path, [(paused, 'waiting_source', 'scenario_provider_unavailable'),
                               (mixed, 'failed', 'scenario_provider_unavailable'), (clean, 'failed', 'x')])
    for kind in ('summary_job_retrying', 'summary_job_retrying', 'summary_job_failed'):
        _evidence(worker, paused, kind, 'BudgetPaused')
    _evidence(worker, paused, 'source_qualification_reassessment')
    _evidence(worker, mixed, 'summary_job_retrying', 'BudgetPaused')
    _evidence(worker, mixed, 'summary_job_failed', 'ValueError')
    plan = refund_budget_paused_jobs(tmp_path / 'state')
    assert plan['dry_run'] and [r['session_id'] for r in plan['refunded']] == [paused]
    assert _job(worker, paused)['attempts'] == 3
    refund_budget_paused_jobs(tmp_path / 'state', apply=True)
    job = _job(worker, paused)
    assert (job['status'], job['attempts'], job['error_code']) == ('pending', 0, None)
    assert _job(worker, mixed)['status'] == 'failed' and _job(worker, clean)['status'] == 'failed'
    rows = {r['session_id']: r for r in read_context_index(worker.index)['sessions']}
    assert rows[paused]['status'] == 'raw_available_summary_pending' and 'error_code' not in rows[paused]
    db = sqlite3.connect(worker.db_path)
    db.execute("UPDATE jobs SET status='failed',attempts=3 WHERE session_id=?", (paused,)); db.commit(); db.close()
    assert refund_budget_paused_jobs(tmp_path / 'state', apply=True)['refunded'] == []


def test_a_budget_pause_does_not_spend_an_attempt(tmp_path):
    from lib.context_incremental import BUDGET_PAUSED_CODE
    sid = str(uuid.uuid4())
    worker = _state(tmp_path, [(sid, 'running', None)])
    db = sqlite3.connect(worker.db_path)
    db.execute("UPDATE jobs SET attempts=2,token='t' WHERE session_id=?", (sid,)); db.commit(); db.close()
    job = _job(worker, sid)
    status = worker.fail(job, BUDGET_PAUSED_CODE, now=1000.0, failure_detail={'exception': 'BudgetPaused'}, budget_paused=True)
    after = _job(worker, sid)
    assert status == 'retrying' and (after['status'], after['attempts'], after['error_code']) == ('retrying', 1, BUDGET_PAUSED_CODE)
    assert after['due'] >= 1000.0 + 1800
