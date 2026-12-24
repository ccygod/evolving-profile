"""One lost batch must not stop the queue; a session is one conversation in every directory; facts carry message time."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import retention_worker
from lib.retention_queue import RetentionQueue

BANK = 'test-bank'
OLD = '2020-01-01T00:00:00Z'


def turns(n, start=0):
    return [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': f'第{i}条消息'} for i in range(start, n)]


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.q = RetentionQueue(self.root / 'queue.json', threshold_tokens=12000)
        self.config = {'autoRetain': True, 'retainQueuePath': str(self.q.path), 'retainTokenThreshold': 12000,
                       'retainTailMinAgeSeconds': 1800, 'evolvingProfileApiUrl': 'http://127.0.0.1:1'}
        self.posts, self.status = [], 'not_found'

    def run_worker(self):
        def request(_client, method, path, body=None, timeout=None):
            if method == 'POST':
                self.posts.append(body)
                return {'success': True, 'operation_id': body['operation_id']}
            return {}
        with patch.object(retention_worker.HindsightClient, 'operation_status', return_value={'status': self.status}), \
                patch.object(retention_worker.HindsightClient, '_request', autospec=True, side_effect=request):
            return retention_worker.run_once(self.config, self.root)


class LostOperation(Base):
    def submitted(self):
        self.q.capture('s1', 1, BANK, '/p', '第一条', {}, OLD)
        batch = self.q._select_batches(self.q._read(), force_tail=True)[0]
        return batch

    def write_state(self, batch):
        path = self.root / 'retention/worker-state.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'intent': {'batch_id': batch['batch_id'], 'bank_id': BANK, 'operation_id': 'lost',
                                               'item_ids': batch['item_ids']}}))

    def test_submit_that_never_arrived_is_resent_not_marked_submitted(self):
        self.write_state(self.submitted())
        self.assertEqual(self.run_worker()['status'], 'submitted')
        self.assertEqual([p['operation_id'] for p in self.posts], ['lost'])

    def test_acknowledged_operation_that_vanished_releases_its_rows(self):
        batch = self.submitted()
        self.q.mark_submitted(batch['batch_id'], 'lost', item_ids=batch['item_ids'])
        self.q.capture('s2', 1, BANK, '/other', '别的会话', {}, OLD)
        self.assertEqual(self.run_worker()['status'], 'submitted')
        self.assertEqual(len(self.posts), 1)

    def test_operation_still_running_keeps_its_rows(self):
        batch = self.submitted()
        self.q.mark_submitted(batch['batch_id'], 'op', item_ids=batch['item_ids'])
        self.status = 'processing'
        self.assertEqual(self.run_worker()['status'], 'processing')
        self.assertEqual(self.posts, [])


class MessageTime(Base):
    def test_batch_is_dated_by_its_first_message(self):
        rows = [{'role': 'user', 'content': '明天去办', 'source_record': {'recorded_at': '2026-12-01T10:00:00+00:00'}}]
        self.q.capture('s1', 1, BANK, '/p', json.dumps(rows, ensure_ascii=False), {}, '2026-12-05T10:00:00Z', messages=rows)
        self.run_worker()
        said = retention_worker.datetime.fromisoformat(self.posts[0]['items'][0]['timestamp'])
        self.assertEqual(said, retention_worker.datetime.fromisoformat('2026-12-01T10:00:00+00:00'))

    def test_capture_time_when_the_host_gave_none(self):
        self.q.capture('s1', 1, BANK, '/p', '没有时间', {}, OLD)
        self.run_worker()
        self.assertIn(self.posts[0]['items'][0]['timestamp'][:4], ('2019', '2020'))


class SessionCursor(Base):
    def test_changing_directory_does_not_start_again(self):
        self.q.capture('s1', 4, BANK, '/p', '内容', {})
        self.assertEqual(self.q.session_cursor('s1', BANK, '/p/sub'), 4)
        self.assertFalse(self.q.capture('s1', 4, BANK, '/p/sub', '内容二', {}))
        self.assertTrue(self.q.capture('s1', 6, BANK, '/p/sub', '新内容', {}))
        self.assertEqual(self.q.session_cursor('s1', BANK, '/p'), 6)

    def test_other_sessions_and_banks_are_separate(self):
        self.q.capture('s1', 4, BANK, '/p', '内容', {})
        self.assertEqual(self.q.session_cursor('xs1', BANK, '/p'), 0)
        self.assertEqual(self.q.session_cursor('s1', 'bank2', '/p'), 0)

    def test_shorter_transcript_is_found_again_by_content(self):
        full = turns(10)
        self.q.capture('s1', 10, BANK, '/p', '前十条', {})
        self.q.remember_position('s1', BANK, full)
        shorter = full[3:] + turns(12, 10)          # three host messages are now filtered, one new turn
        self.assertEqual(self.q.resolve_cursor('s1', BANK, shorter), 7)
        self.assertTrue(self.q.capture('s1', 9, BANK, '/p', '新的一轮', {}))

    def test_shorter_transcript_without_marks_keeps_the_latest_turn(self):
        self.q.capture('s1', 10, BANK, '/p', '前十条', {})
        self.assertEqual(self.q.resolve_cursor('s1', BANK, turns(8), latest_turn_start=6), 6)
        self.assertTrue(self.q.capture('s1', 8, BANK, '/p', '新的一轮', {}))

    def test_old_count_inside_the_latest_turn_goes_back_to_its_start(self):
        """A session captured before marks existed, resumed after its transcript was renumbered shorter: the
        old count (10) lands past the new request (index 7) and the request was never captured."""
        self.q.capture('s1', 10, BANK, '/p', '前十条', {})
        messages = turns(7) + turns(12, 7)
        self.assertEqual(self.q.resolve_cursor('s1', BANK, messages, latest_turn_start=7), 7)
        self.assertTrue(self.q.capture('s1', 12, BANK, '/p', '新的一轮', {}))
        self.q.remember_position('s1', BANK, messages)
        self.assertEqual(self.q.resolve_cursor('s1', BANK, messages, latest_turn_start=7), 12)  # once, not every Stop

    def test_marks_that_no_longer_match_do_not_skip_the_latest_request(self):
        self.q.capture('s1', 10, BANK, '/p', '前十条', {})
        self.q.remember_position('s1', BANK, turns(110, 100))
        self.assertEqual(self.q.resolve_cursor('s1', BANK, turns(12), latest_turn_start=8), 8)

    def test_old_count_before_the_latest_turn_is_kept(self):
        self.q.capture('s1', 6, BANK, '/p', '前六条', {})
        self.assertEqual(self.q.resolve_cursor('s1', BANK, turns(10), latest_turn_start=8), 6)

    def test_unchanged_transcript_does_not_move(self):
        self.q.capture('s1', 10, BANK, '/p', '前十条', {})
        self.q.remember_position('s1', BANK, turns(10))
        self.assertEqual(self.q.resolve_cursor('s1', BANK, turns(12)), 10)



class SaidAtTest(unittest.TestCase):
    def test_the_day_is_the_persons_whatever_zone_the_machine_is_in(self):
        import os
        import sys
        import time
        sys.path.append(str(Path(__file__).resolve().parents[1]))
        rows = [{"source_messages": [{"source_record": {"recorded_at": "2030-05-02T01:00:00Z"}}]}]
        with patch.dict(os.environ, {"TZ": "America/Los_Angeles", "EVOLVING_PROFILE_TZ": ""}):
            time.tzset()
            self.assertEqual(retention_worker.batch_said_at(rows), "2030-05-02T09:00:00+08:00")
            from v6 import ledger_bank_bridge as bridge
            from datetime import datetime, timezone
            self.assertEqual(bridge.said_at(datetime(2030, 5, 2, 1, tzinfo=timezone.utc)), "2030-05-02T09:00:00+08:00")
        time.tzset()


if __name__ == '__main__':
    unittest.main()
