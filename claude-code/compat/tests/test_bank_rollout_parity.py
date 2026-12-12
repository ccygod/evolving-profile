"""The Bank capture and the scenario rollout must agree on what the person said."""
import importlib.util, json, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import desktop_rollout as dr


def load_bridge():
    spec = importlib.util.spec_from_file_location('hook_bridge_desktop_under_test', ROOT / 'hook_bridge_desktop.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


class BankRolloutParityTest(unittest.TestCase):
    ROWS = [
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>linked sessions</system-reminder>"}, {"type": "text", "text": "继续"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "好的"}]}},
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "全部换成 haiku 继续跑吧"}},
        {"type": "api-request-blob", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t", "content": "x"}, {"type": "text", "text": "Tool loaded."}]}},
        {"type": "user", "message": {"role": "user", "content":
            "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>"}},
    ]

    def test_both_consumers_see_the_same_human_turns(self):
        bridge = load_bridge()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / 's.jsonl'
            src.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in self.ROWS) + '\n', encoding='utf-8')
            bridge.TRANSCRIPTS = Path(d) / 'out'
            target, count, state = bridge.normalize_transcript(str(src), 'sid')
            bank = [json.loads(l) for l in Path(target).read_text(encoding='utf-8').splitlines()]
            rollout_users = [t for r, t, _ in dr.read_messages(str(src)) if r == 'user']
        self.assertEqual(state, 'ok')
        self.assertEqual([r['content'] for r in bank if r['role'] == 'user'], rollout_users)
        self.assertEqual(rollout_users, ['继续', '全部换成 haiku 继续跑吧'])
        self.assertFalse(any('task-notification' in r['content'] or r['content'] == 'Tool loaded.' for r in bank))


if __name__ == '__main__':
    unittest.main()
