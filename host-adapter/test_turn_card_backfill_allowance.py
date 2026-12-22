import json
import time
import uuid

import pytest

from lib import scenario_turn_cards as tc
from test_scenario_turn_cards import Model, PARAMS, TURNS, write_session


def allowance(root, limit, now):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'settings.json').write_text(json.dumps({'all': True, 'backfill_daily_calls': limit}))
    return tc.BackfillAllowance(root, clock=lambda: now)


def at(source, stamp):
    return {**source, 'messages': [{**m, 'at': stamp} for m in source['messages']]}


def test_only_sessions_whose_last_message_is_old_are_limited(tmp_path):
    now = time.time()
    a = allowance(tmp_path / 'cards', 5, now)
    stamp = lambda days: tc.datetime.fromtimestamp(now - days * 86400, tc.timezone.utc).isoformat()
    assert a.applies_to({'messages': [{'at': stamp(30)}, {'at': stamp(4)}]})
    assert not a.applies_to({'messages': [{'at': stamp(30)}, {'at': stamp(1)}]})   # an old Session in use again
    assert not a.applies_to({'messages': [{'at': None}]})
    assert not allowance(tmp_path / 'off', 0, now).applies_to({'messages': [{'at': stamp(30)}]})


def test_old_sessions_stop_at_the_allowance_and_resume_the_next_day_without_repeating_calls(tmp_path):
    sid, now = str(uuid.uuid4()), time.time()
    source = write_session(tmp_path / 'sessions', sid, TURNS)
    root, model = tmp_path / 'cards', Model()
    params = {**PARAMS, 'opener': model}
    days = 0
    while True:
        a = allowance(root, 1, now + days * 86400)
        try:
            tc.build_card_bundle(source, tc.CardStore(root, sid), params, backfill=a)
            break
        except tc.TurnCardBackfillPaused as paused:
            assert now + days * 86400 < paused.due <= now + (days + 1) * 86400 + 3700
            days += 1
            assert days < 20
    assert days >= 2
    reference = Model()
    tc.build_card_bundle(source, tc.CardStore(tmp_path / 'fresh', sid), {**PARAMS, 'opener': reference})
    assert len(model.calls) == len(reference.calls)


def test_a_backfill_pause_waits_for_its_due_time_and_spends_no_attempt(tmp_path):
    from lib.context_incremental import ContextIncremental
    from test_context_incremental import rollout
    root = tmp_path / 'sessions'
    rollout(root, str(uuid.uuid4()))
    p = ContextIncremental(tmp_path / 'state', root, debounce=0)
    p.discover(now=100)
    def held(*_):
        raise tc.TurnCardBackfillPaused(0, 5000)
    assert p.run_once({}, now=200, processor=held)['status'] == 'paused'
    assert p.run_once({}, now=4000, processor=held)['status'] == 'idle'
    assert p.run_once({}, now=5001, processor=held)['status'] == 'paused'
    with p.db() as db:
        assert tuple(db.execute('SELECT status,attempts FROM jobs').fetchone()) == ('pending', 0)
