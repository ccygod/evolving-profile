import sys
from pathlib import Path
import unittest
import json
import tempfile
from unittest.mock import patch
import guidance_worker

sys.path.insert(0, str(Path(__file__).parent))

from guidance_worker import changed_observation_ids


class GuidanceWorkerTests(unittest.TestCase):
    def test_idle_status_recovers_last_successful_publication_from_disk(self):
        with tempfile.TemporaryDirectory() as root:
            run=Path(root)/'run';out=run/'observation-publication';out.mkdir(parents=True)
            (out/'publication-report.json').write_text(json.dumps({'active_published':2,'failed':0,'completed_at':'2026-10-07T00:00:00Z'}))
            (run/'observation-ids.json').write_text(json.dumps(['a','b','c']))
            with patch.object(guidance_worker,'RUNS',Path(root)):
                result=guidance_worker.last_completed_summary({})
            self.assertIsNotNone(result)
            self.assertEqual(result['processed'],3)
            self.assertEqual(result['publication']['active_published'],2)
    def test_legacy_id_only_watermark_processes_only_new_observations_once(self):
        current = {"old": "sha256:old", "new": "sha256:new"}
        state = {"seen_observation_ids": ["old"]}

        self.assertEqual(changed_observation_ids(current, state), ["new"])

    def test_fingerprint_watermark_reprocesses_a_changed_observation(self):
        current = {"unchanged": "sha256:a", "changed": "sha256:new"}
        state = {"seen_observation_fingerprints": {"unchanged": "sha256:a", "changed": "sha256:old"}}

        self.assertEqual(changed_observation_ids(current, state), ["changed"])


class AlreadyRunningKeepsStateTests(unittest.TestCase):
    def test_a_second_instance_does_not_erase_what_earlier_runs_recorded(self):
        import fcntl
        with tempfile.TemporaryDirectory() as root:
            base=Path(root)
            state=base/'worker-state.json'
            state.write_text(json.dumps({'status':'completed','seen_observation_fingerprints':{'a':'sha256:1'},'last_successful_run':'t'}))
            lock=base/'worker.lock'
            with lock.open('a+') as held:
                fcntl.flock(held.fileno(), fcntl.LOCK_EX)
                with patch.object(guidance_worker,'ROOT',base),patch.object(guidance_worker,'LOCK',lock),patch.object(guidance_worker,'STATE',state):
                    guidance_worker.main()
            after=json.loads(state.read_text())
        self.assertEqual(after['status'],'already_running')
        self.assertEqual(after['seen_observation_fingerprints'],{'a':'sha256:1'})
        self.assertEqual(after['last_successful_run'],'t')
