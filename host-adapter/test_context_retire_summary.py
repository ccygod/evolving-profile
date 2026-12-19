"""A failed summary job can be retired by the user's decision; nothing else can, and raw data stays."""
import json
import sqlite3
import uuid

import pytest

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
    rows = {r['session_id']: r for r in json.loads(worker.index.read_text())['sessions']}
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
