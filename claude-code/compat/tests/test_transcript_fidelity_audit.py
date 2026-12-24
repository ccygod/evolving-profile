"""The daily fidelity audit must surface new loss paths and repair stale rollouts safely."""
import json, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import desktop_rollout as dr
import transcript_fidelity_audit as audit

SID = '11111111-2222-4333-8444-555555555555'


def entry(kind, content, **extra):
    role = 'assistant' if kind == 'assistant' else 'user'
    return {'type': kind, 'entrypoint': 'claude-desktop', 'timestamp': '2026-11-20T01:00:00Z', 'cwd': '/w',
            'message': {'role': role, 'content': content}, **extra}


class FidelityAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); d = Path(self.tmp.name)
        self.projects = d / 'projects' / 'p'; self.projects.mkdir(parents=True)
        self.saved = (dr.ROOT, dr.PENDING, getattr(dr, '_write_lineage', None))
        dr.ROOT = d / 'rollouts'; dr.PENDING = d / 'pending'
        if self.saved[2] is not None:          # the live copy also records lineage under $HOME
            dr._write_lineage = lambda *a, **k: {}
        self.backup = d / 'backup'

    def tearDown(self):
        dr.ROOT, dr.PENDING = self.saved[:2]
        if self.saved[2] is not None:
            dr._write_lineage = self.saved[2]
        self.tmp.cleanup()

    def write(self, rows):
        src = self.projects / f'{SID}.jsonl'
        src.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
        return src

    def run_audit(self, apply=True):
        return audit.run(self.projects.parent, '2026-10-08', apply, self.backup, quiet_seconds=0)

    def test_clean_transcript_is_ok_and_creates_the_missing_rollout(self):
        self.write([entry('user', '帮我整理'), entry('assistant', [{'type': 'text', 'text': '好'}])])
        report = self.run_audit()
        self.assertEqual((report['status'], report['created']), ('ok', 1))
        self.assertEqual(self.run_audit()['unchanged'], 1)

    def test_a_parser_that_reads_a_turn_twice_is_reported(self):
        self.write([entry('user', '帮我整理'), entry('assistant', [{'type': 'text', 'text': '好'}]),
                    {'type': 'api-request-blob', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': '好'}]}}])
        self.assertEqual(self.run_audit(apply=False)['status'], 'ok')
        real = dr.read_messages
        dr.read_messages = lambda path: real(path) + [('assistant', '好', '2026-11-20T01:00:00.000Z')]   # a regression
        try:
            report = self.run_audit(apply=False)
        finally:
            dr.read_messages = real
        self.assertEqual(report['status'], 'attention')
        self.assertEqual(report['inflated'][SID], {'parsed': 3, 'entries': 2})

    def test_messages_a_replay_glued_together_are_not_reported_lost(self):
        self.write([entry('user', '我要改图'), entry('user', '停止，别改了'), entry('assistant', [{'type': 'text', 'text': '好'}])])
        self.run_audit()
        stored = next(dr.ROOT.rglob('*.jsonl'))
        rows = [json.loads(l) for l in stored.read_text(encoding='utf-8').splitlines()]
        glued = next(r for r in rows if r['type'] == 'response_item' and r['payload']['role'] == 'user')
        glued['payload']['content'][0]['text'] = '我要改图\n[Request interrupted by user]\n停止，别改了'
        stored.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        report = self.run_audit()
        self.assertEqual((report['blocked'], report['rewritten']), ([], 1))

    def test_compact_summary_flagged_entry_is_not_unclassified(self):
        summary = 'This session is being continued from a previous conversation that ran out of context.\nSummary: 用户要整理图片'
        self.write([entry('user', '帮我整理'), entry('user', summary, isCompactSummary=True),
                    entry('assistant', [{'type': 'text', 'text': '好'}])])
        self.assertEqual(list(audit.candidates(self.projects / f'{SID}.jsonl')), ['帮我整理'])
        self.assertEqual(self.run_audit(apply=False)['unclassified'], {})
        # API 重放里没有标志位的同文副本（字符串形式）也属于宿主摘要
        self.write([entry('user', '帮我整理'), entry('user', summary, isCompactSummary=True),
                    {'type': 'api-request-blob', 'message': {'role': 'user', 'content': summary}},
                    entry('assistant', [{'type': 'text', 'text': '好'}])])
        self.assertEqual(self.run_audit(apply=False)['unclassified'], {})
        # 没有标志位时手动粘贴的同名文字不能被候选过滤掉
        self.write([entry('user', summary), entry('assistant', [{'type': 'text', 'text': '好'}])])
        self.assertEqual(len(list(audit.candidates(self.projects / f'{SID}.jsonl'))), 1)

    def test_tool_loaded_line_beside_other_text_is_host_text(self):
        self.assertEqual(audit.residue_lines('Tool loaded.\n请把这段改短'), ['请把这段改短'])
        self.assertEqual(audit.residue_lines('他说 Tool loaded. 是什么意思'), ['他说 Tool loaded. 是什么意思'])

    def test_stored_compact_summary_row_does_not_block_rewrite(self):
        self.write([entry('user', '帮我整理'), entry('assistant', [{'type': 'text', 'text': '好'}])])
        self.run_audit()
        stored = next(dr.ROOT.rglob('*.jsonl'))
        rows = [json.loads(l) for l in stored.read_text(encoding='utf-8').splitlines()]
        i = next(i for i, r in enumerate(rows) if r['type'] == 'response_item' and r['payload']['role'] == 'user')
        poll = json.loads(json.dumps(rows[i]))
        poll['payload']['content'][0]['text'] = 'This session is being continued from a previous conversation that ran out of context.\n用户之前说过很多别的话'
        rows.insert(i, poll)
        stored.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        report = self.run_audit()
        self.assertEqual((report['blocked'], report['rewritten']), ([], 1))
        self.assertNotIn('This session is being continued', stored.read_text(encoding='utf-8'))

    def test_an_unknown_wrapper_hiding_the_persons_words_is_reported(self):
        # A future host format the parser does not understand yet.
        self.write([entry('user', '<new-host-wrapper>\n要用 haiku 跑\n</new-host-wrapper>'),
                    entry('user', '帮我整理'), entry('assistant', [{'type': 'text', 'text': '好'}])])
        tags = dr._ORIGIN.GENERIC_TAGS
        dr._ORIGIN.GENERIC_TAGS = tags + ('new-host-wrapper',)      # the parser drops it ...
        try:
            report = self.run_audit(apply=False)
        finally:
            dr._ORIGIN.GENERIC_TAGS = tags
        self.assertEqual(report['status'], 'attention')            # ... and the audit says so
        self.assertIn('要用 haiku 跑', ' '.join(report['unclassified'][SID]))

    def test_a_stale_rollout_is_rewritten_with_a_backup(self):
        self.write([entry('user', [{'type': 'text', 'text': '<system-reminder>x</system-reminder>'}, {'type': 'text', 'text': '继续'}]),
                    entry('assistant', [{'type': 'text', 'text': '好'}]), entry('user', '再来'), entry('assistant', [{'type': 'text', 'text': '嗯'}])])
        self.run_audit()
        stored = next(dr.ROOT.rglob('*.jsonl'))
        # Simulate a rollout written by an older converter that dropped the first turn.
        lines = stored.read_text(encoding='utf-8').splitlines()
        stored.write_text('\n'.join(l for l in lines if '继续' not in l) + '\n', encoding='utf-8')
        report = self.run_audit()
        self.assertEqual(report['rewritten'], 1)
        self.assertIn('继续', stored.read_text(encoding='utf-8'))
        self.assertTrue(any(self.backup.rglob('*.jsonl')))

    def test_a_rewrite_that_would_lose_stored_words_is_blocked(self):
        self.write([entry('user', '帮我整理'), entry('assistant', [{'type': 'text', 'text': '好'}])])
        self.run_audit()
        stored = next(dr.ROOT.rglob('*.jsonl'))
        rows = [json.loads(l) for l in stored.read_text(encoding='utf-8').splitlines()]
        rows.append({'timestamp': 't', 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                     'content': [{'type': 'input_text', 'text': '只在旧版里的话'}]}})
        stored.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        report = self.run_audit()
        self.assertEqual((report['status'], report['rewritten']), ('attention', 0))
        self.assertIn('只在旧版里的话', stored.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
