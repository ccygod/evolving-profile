"""限长降级时偏好的送达：套话先删、留一行摘要、没送到正文的撤掉送达记录。"""
import json
import tempfile
import unittest
from pathlib import Path

import guidance_entry as G
from lib import host_fit as H

SCOPE = '{"user_id": "u", "agent_roles": [], "project_ids": [], "domains": %s}'


def pref(kind, i, domains='[]', effect='在适用范围内作为多维度偏好参考，不扩张执行授权。', body=200):
    return (f'- {kind} unit:{i}：第{i}条正文' + '正' * body + f'\n  作用范围：{SCOPE % domains}\n  适用条件：["条件{i}"]\n  行动影响："{effect}"\n')


def entry(items):
    return ('<evolving_profile_guidance_entry version="t" mode="forced_task_guidance_check">\n' + ''.join(items)
            + '</evolving_profile_guidance_entry>\n<evolving_profile_memory_route x="1">\n护栏\n</evolving_profile_memory_route>')


class PrefDeliveryTest(unittest.TestCase):
    def test_boilerplate_goes_before_any_body(self):
        text = entry([pref('稳定协作骨架', i) for i in range(5)])
        out, report = H.fit_injection(text, len(text) - 300)
        self.assertEqual(report['collapsed_preferences'], 0)
        self.assertNotIn('作用范围', out)
        self.assertNotIn('不扩张执行授权', out)
        for i in range(5):
            self.assertIn(f'第{i}条正文' + '正' * 200, out)
            self.assertIn(f'条件{i}', out)

    def test_meaningful_scope_and_effect_stay(self):
        text = entry([pref('稳定协作骨架', 0, domains='["coding"]', effect='先跑测试')] + [pref('稳定协作骨架', i) for i in range(1, 5)])
        out, _ = H.fit_injection(text, len(text) - 300)
        self.assertIn('"coding"', out)
        self.assertIn('先跑测试', out)

    def test_collapsed_keeps_one_line_and_fits(self):
        text = entry([pref('稳定协作骨架', i, body=400) for i in range(6)])
        out, report = H.fit_injection(text, 2200)
        self.assertLessEqual(len(out), 2200)
        self.assertTrue(report['collapsed_ids'])
        for identity in report['collapsed_ids']:
            self.assertIn(identity + '（第', out)

    def test_previews_give_way_when_still_over(self):
        text = entry([pref('稳定协作骨架', i, body=400) for i in range(20)])
        for limit in (700, 1000, 1500):
            out, _ = H.fit_injection(text, limit)
            self.assertLessEqual(len(out), limit)

    def test_withdrawn_body_is_sent_again(self):
        with tempfile.TemporaryDirectory() as d:
            row = {'id': 'unit:1', 'revision': 'r1', 'text': 'x'}
            other = {'id': 'unit:2', 'revision': 'r1', 'text': 'y'}
            ledger = G.SessionDeliveryLedger(Path(d), 's')
            ledger.mark([row, other])
            ledger.save()
            self.assertEqual(G.withdraw_delivery('s', [G.row_identity(row)], Path(d)), 1)
            again = G.SessionDeliveryLedger(Path(d), 's')
            self.assertFalse(again.still_delivered(row))
            self.assertTrue(again.still_delivered(other))
            self.assertEqual(again.prompt_count, 2)
            self.assertEqual(G.withdraw_delivery('', ['x'], Path(d)), 0)


if __name__ == '__main__':
    unittest.main()
