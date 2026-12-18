"""C5：压缩后首轮注入交接卡、清去重状态；压缩前后“不许做”规则不丢；找不到纪要时回退不报错。"""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import handoff_entry as he
from lib import injection_layout
from lib.host_fit import fit_injection

RULE = '不许直接改运行副本'


def fake_module(found=True):
    m = types.SimpleNamespace()
    card = {'found': found, 'source': 'episode_v1', 'degraded': False, 'prohibitions': [RULE], 'goal': ['完成接线']}
    m.handoff_card = lambda sid: card
    m.render_card = lambda c: '【交接卡】\n不许做：' + '；'.join(c['prohibitions']) + '\n目标：' + '；'.join(c['goal'])
    return m


class HandoffTests(unittest.TestCase):
    def test_signal_sources(self):
        self.assertTrue(he.post_compact_signal({'ep_post_compact': {'post_compact': True, 'phase': 'first_prompt'}}, env={}))
        self.assertTrue(he.post_compact_signal({}, env={he.ENV_SIGNAL: '1'}))
        self.assertTrue(he.post_compact_signal({'source': 'compact'}, env={}))   # Codex SessionStart
        self.assertFalse(he.post_compact_signal({'source': 'resume'}, env={}))
        self.assertFalse(he.post_compact_signal({}, env={}))

    def test_card_keeps_prohibitions_and_resets_dedupe(self):
        calls = []
        block, receipt = he.on_post_compact('s1', env={}, reset=calls.append, loader=lambda env: fake_module())
        self.assertEqual(calls, ['s1'])
        self.assertIn(RULE, block)
        self.assertTrue(block.startswith('<evolving_profile_handoff_card'))
        self.assertTrue(receipt['found'])
        self.assertEqual(receipt['prohibitions'], 1)

    def test_raw_events_card_header_does_not_claim_the_rules_still_hold(self):
        m = fake_module()
        card = {'found': True, 'source': 'raw_events', 'degraded': True, 'prohibitions': [RULE], 'goal': ['完成接线']}
        m.handoff_card = lambda sid: card
        block, _ = he.card_block('s1', env={}, loader=lambda env: m)
        self.assertIn('以下可能是用户提过的约束，请以用户原话为准', block)
        self.assertNotIn('仍然有效', block)
        episode, _ = he.card_block('s1', env={}, loader=lambda env: fake_module())
        self.assertIn('不许做的事仍然有效', episode)

    def test_not_found_or_broken_falls_back_silently(self):
        self.assertEqual(he.card_block('s1', env={}, loader=lambda env: fake_module(found=False))[0], '')
        self.assertEqual(he.card_block('s1', env={}, loader=lambda env: None)[0], '')

        def boom(env):
            raise ImportError('x')
        block, receipt = he.card_block('s1', env={}, loader=boom)
        self.assertEqual(block, '')
        self.assertEqual(receipt['error'], 'ImportError')

    def test_switch_off(self):
        self.assertEqual(he.card_block('s1', env={he.ENV_SWITCH: 'off'}, loader=lambda env: fake_module())[0], '')

    def test_repo_events_module_loads(self):
        he._MODULE = None
        module = he.load_handoff({})
        self.assertIsNotNone(module)
        self.assertTrue(hasattr(module, 'handoff_card'))
        with tempfile.TemporaryDirectory() as root:
            os.environ['EP_SUMMARY_ROOT'] = root
            try:
                self.assertFalse(module.handoff_card('no-such-session', root=root)['found'])
            finally:
                os.environ.pop('EP_SUMMARY_ROOT', None)

    def test_card_sits_after_prefix_and_survives_host_limit(self):
        block = he.card_block('s1', env={}, loader=lambda env: fake_module())[0]
        nav = '<evolving_profile_navigation_map mode="m">\n地图\n</evolving_profile_navigation_map>'
        mem = '<evolving_profile_memories>\n' + '\n\n'.join(f'- [来源陈述（未独立核验）｜claim=c{i}]\n  - ' + '内容' * 300 for i in range(20)) + '\n</evolving_profile_memories>'
        route = '<evolving_profile_memory_route check_id="' + 'a' * 32 + '">\nx\n</evolving_profile_memory_route>'
        head, tail, _ = injection_layout.arrange('\n'.join([nav, mem, block, route]))
        body = head + '\n' + tail
        self.assertLess(body.index('evolving_profile_navigation_map'), body.index('evolving_profile_handoff_card'))
        self.assertLess(body.index('evolving_profile_handoff_card'), body.index('evolving_profile_memories'))
        out, _ = fit_injection(body, 2500)
        self.assertLessEqual(len(out), 2500)
        self.assertIn(RULE, out)


if __name__ == '__main__':
    unittest.main()


class ReceiptTests(unittest.TestCase):
    """回执落盘：默认只存元数据；失败不影响交接卡；测试里不写真实审计目录。"""

    def _env(self, root, **extra):
        return {'EVOLVING_PROFILE_STATE_ROOT': str(root), 'EVOLVING_PROFILE_HOST_ID': 'unit-host', **extra}

    def _rows(self, root):
        path = Path(root) / 'audit' / he.RECEIPT_FILE
        return [__import__('json').loads(x) for x in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []

    def test_metadata_only_by_default(self):
        with tempfile.TemporaryDirectory() as root:
            block, receipt = he.card_block('s-secret', env=self._env(root), loader=lambda env: fake_module())
            self.assertTrue(receipt['found'])
            row, = self._rows(root)
            self.assertEqual(row['source'], 'episode_v1')
            self.assertEqual(row['host'], 'unit-host')
            self.assertEqual(len(row['session_hash']), 16)
            self.assertNotIn('s-secret', str(row))
            self.assertEqual(row['columns']['prohibitions'], {'count': 1, 'chars': len(RULE)})
            self.assertEqual(row['columns']['goal']['count'], 1)
            self.assertEqual(row['columns']['decisions'], {'count': 0, 'chars': 0})
            self.assertEqual(row['chars'], receipt['chars'])
            import hashlib
            self.assertEqual(row['body_sha256'], hashlib.sha256(fake_module().render_card(fake_module().handoff_card('x')).encode()).hexdigest())
            self.assertNotIn('body', row)
            self.assertNotIn(RULE, str(row))

    def test_body_switch_stores_text(self):
        with tempfile.TemporaryDirectory() as root:
            he.card_block('s1', env=self._env(root, EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY='1'), loader=lambda env: fake_module())
            self.assertIn(RULE, self._rows(root)[0]['body'])

    def test_receipt_switch_off_writes_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            block, _ = he.card_block('s1', env=self._env(root, EVOLVING_PROFILE_HANDOFF_RECEIPT='0'), loader=lambda env: fake_module())
            self.assertIn(RULE, block)
            self.assertEqual(self._rows(root), [])

    def test_not_found_and_error_also_leave_a_row(self):
        with tempfile.TemporaryDirectory() as root:
            he.card_block('s1', env=self._env(root), loader=lambda env: fake_module(found=False))
            he.card_block('s2', env=self._env(root), loader=lambda env: None)
            rows = self._rows(root)
            self.assertEqual([r['found'] for r in rows], [False, False])
            self.assertEqual(rows[1]['error'], 'events_handoff_unavailable')
            self.assertEqual(rows[0]['columns'], {})

    def test_handoff_switch_off_leaves_no_row(self):
        with tempfile.TemporaryDirectory() as root:
            he.card_block('s1', env=self._env(root, **{he.ENV_SWITCH: 'off'}), loader=lambda env: fake_module())
            self.assertEqual(self._rows(root), [])

    def test_write_failure_does_not_break_the_card(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'audit').write_text('a file where the directory should be')
            block, receipt = he.card_block('s1', env=self._env(root), loader=lambda env: fake_module())
            self.assertIn(RULE, block)
            self.assertTrue(receipt['found'])

    def test_plain_dict_env_without_state_root_never_writes(self):
        self.assertFalse(he.write_receipt('s1', {'enabled': True, 'found': True}, {}, 'x', env={}))
