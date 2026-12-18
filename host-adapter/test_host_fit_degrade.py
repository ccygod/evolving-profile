"""宿主超限的有序降级（C 统一接线第 1 项）：随机内容下永不超限、首部绑定与尾部护栏永在。"""
import json
import re
import random
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import host_fit
from lib.host_fit import NOTE_TAG, fit_injection, fit_to_limit, resolve_limit

CHECK = 'b' * 32
BINDING = f'<ep_prompt_binding check_id="{CHECK}">Use this ID for every EP tool call.</ep_prompt_binding>'
ROUTE_OPEN = f'<evolving_profile_memory_route check_id="{CHECK}">'


def _route(rng):
    payload = {'check_id': CHECK, 'recommended_route': 'recall',
               'catalog_hints': [{'topic_id': f't{i}', 'title': '主题' * rng.randint(1, 5), 'abstract': '摘' * rng.randint(0, 200)}
                                 for i in range(rng.randint(0, 6))]}
    return (ROUTE_OPEN + '\n本轮已执行低成本目录探针：' + json.dumps(payload, ensure_ascii=False)
            + '\n' + '单点历史问题必须实际调用 user_recall。' * rng.randint(1, 20) + '\n</evolving_profile_memory_route>')


def _prefs(rng):
    rows = []
    for i in range(rng.randint(0, 12)):
        kind = rng.choice(['候选偏好', '稳定协作骨架', '融合心智模型'])
        rows.append(f'- {kind} p-{i}：' + '偏好正文' * rng.randint(1, 60)
                    + '\n  适用条件：["某条件"]\n  例外：["某例外"]')
    return ('<evolving_profile_guidance_entry version="v" mode="forced_task_guidance_check">\ncoverage=x\n'
            + '\n'.join(rows) + '\n候选需核对条件和例外。\n</evolving_profile_guidance_entry>')


def _memories(rng):
    items = []
    for i in range(rng.randint(0, 40)):
        label = rng.choice(['来源陈述（未独立核验）', '历史规则参考（本轮指令优先）', '直接证据'])
        items.append(f'- [{label}｜claim=c-{i}｜时间=2026-12-01]\n  - ' + '记忆内容' * rng.randint(1, 200))
    quotes = '\n'.join('- 较早的用户消息：' + '\n'.join(['原话一行'] * rng.randint(1, 30)) for _ in range(rng.randint(0, 4)))
    return ('<evolving_profile_memories>\n说明\n<live_task_context_reactivation>\n头\n' + quotes
            + '\n</live_task_context_reactivation>\n<evolving_profile_memory_packet priority="reference_only">\n'
            + '<full_prompt source="x">' + '提问' * rng.randint(0, 800) + '</full_prompt>\n'
            + '\n\n'.join(items) + '\n</evolving_profile_memory_packet>\n</evolving_profile_memories>')


def _state(rng):
    return ('<evolving_profile_task_state>\n' + json.dumps({'current_objective': '目标' * rng.randint(1, 900), 'version': 3},
                                                           ensure_ascii=False) + '\n</evolving_profile_task_state>')


def _nav(rng):
    return ('<evolving_profile_navigation_map mode="local_index_before_agent_choice">\n'
            + '\n'.join(f'domain:{i:012x}｜' + '说明' * 30 for i in range(rng.randint(0, 30))) + '\n</evolving_profile_navigation_map>')


def sample(rng, with_binding=True):
    parts = [BINDING] if with_binding else []
    parts += [_nav(rng), _prefs(rng), _state(rng), _memories(rng), _route(rng)]
    return '\n'.join(parts)


class PropertyTests(unittest.TestCase):
    def test_never_over_limit_and_head_and_tail_always_present(self):
        rng = random.Random(7)
        for _ in range(400):
            text = sample(rng)
            limit = rng.randint(600, 14000)
            out, report = fit_injection(text, limit)
            self.assertLessEqual(len(out), limit)
            self.assertIn(BINDING, out)
            self.assertIn(ROUTE_OPEN, out)
            self.assertIn('</evolving_profile_memory_route>', out)
            self.assertTrue(out.startswith(BINDING))
            self.assertTrue(report['fits'])

    def test_unchanged_when_inside_limit(self):
        rng = random.Random(3)
        text = sample(rng)
        self.assertEqual(fit_injection(text, len(text))[0], text)
        self.assertEqual(fit_injection(text, None)[0], text)

    def test_note_tells_how_many_candidates_were_not_expanded(self):
        rng = random.Random(11)
        seen = 0
        for _ in range(200):
            text = sample(rng)
            out, report = fit_injection(text, 3000)
            n = report.get('collapsed_preferences', 0) + report.get('dropped_candidates', 0)
            if n and NOTE_TAG in out:
                seen += 1
                self.assertIn(f'本轮有 {n} 条候选', out)
                # 说明紧挨在护栏前
                self.assertLess(out.index(NOTE_TAG), out.index(ROUTE_OPEN))
        self.assertGreater(seen, 10)

    def test_order_cheap_steps_first(self):
        rng = random.Random(5)
        for _ in range(100):
            text = sample(rng)
            _, report = fit_injection(text, 4000)
            order = [s for s in report['steps'] if s in ('task_state_values', 'low_confidence_previews',
                                                          'preferences_to_ids', 'candidates_dropped', 'hard_cap')]
            ranks = [['task_state_values', 'low_confidence_previews', 'preferences_to_ids', 'candidates_dropped', 'hard_cap'].index(s) for s in order]
            self.assertEqual(ranks, sorted(ranks))

    def test_low_confidence_candidates_dropped_before_others(self):
        text = (BINDING + '\n<evolving_profile_memories>\n'
                + '- [直接证据｜claim=keep]\n  - ' + '要' * 100 + '\n\n'
                + '- [来源陈述（未独立核验）｜claim=drop]\n  - ' + '弃' * 110 + '\n\n'
                + '- [来源陈述（未独立核验）｜claim=drop2]\n  - ' + '弃' * 110 + '\n'
                + '</evolving_profile_memories>\n' + ROUTE_OPEN + '\nx\n</evolving_profile_memory_route>')
        out, report = fit_injection(text, len(text) - 60)
        self.assertNotIn('claim=drop', out)
        self.assertIn('claim=keep', out)
        self.assertLessEqual(len(out), len(text) - 60)

    def test_delivered_stable_block_becomes_marker_first(self):
        nav = '<evolving_profile_navigation_map mode="m">\n' + '地图' * 500 + '\n</evolving_profile_navigation_map>'
        text = BINDING + '\n' + nav + '\n' + ROUTE_OPEN + '\nx\n</evolving_profile_memory_route>'
        marker = '<evolving_profile_navigation_map deduped="same"/>'
        out, report = fit_injection(text, 800, delivered={'evolving_profile_navigation_map'},
                                    markers={'evolving_profile_navigation_map': marker})
        self.assertIn(marker, out)
        self.assertEqual(report['markered'], ['evolving_profile_navigation_map'])


class LimitTests(unittest.TestCase):
    def test_known_unknown_and_switch(self):
        caps = {'claude-desktop': 9000}
        self.assertEqual(resolve_limit('claude-desktop', env={}, caps=caps), 9000)
        self.assertIsNone(resolve_limit('codex', env={}, caps=caps))  # 未知宿主默认不限（评审 B3）
        self.assertEqual(resolve_limit('codex', env={host_fit.ENV_UNKNOWN_LIMIT: '9000'}, caps=caps), 9000)
        self.assertEqual(resolve_limit('codex', env={host_fit.ENV_UNKNOWN_LIMIT: '0'}, caps=caps), None)
        self.assertIsNone(resolve_limit('codex', env={host_fit.ENV_DEGRADE: 'off'}, caps=caps))
        self.assertEqual(resolve_limit('codex', {'codex': 20000}, env={}, caps=caps), 20000)

    def test_capability_matrix_budget_is_read(self):
        limits = host_fit.capability_limits()
        self.assertEqual(limits.get('claude-desktop'), 9000)


class RecallWiringTests(unittest.TestCase):
    def test_switch_off_is_old_four_steps(self):
        import recall
        text = sample(random.Random(2), with_binding=False)
        with patch.dict('os.environ', {host_fit.ENV_DEGRADE: 'off'}):
            self.assertEqual(recall._fit(text, 3000), fit_to_limit(text, 3000))


if __name__ == '__main__':
    unittest.main()


class HardCapStructureTests(unittest.TestCase):
    """评审 B2：兜底截断不留未闭合的内层标签，任务状态块仍是合法 JSON。"""

    def build(self):
        state = json.dumps({'current_objective': '目标' * 400, 'full_state_file': '/x/y.json', 'working_state': {'goal': '甲' * 600}}, ensure_ascii=False)
        memories = ('<evolving_profile_memories>\n<live_task_context_reactivation>\n' + '\n'.join('行%d%s' % (i, '文' * 60) for i in range(60))
                    + '\n</live_task_context_reactivation>\n</evolving_profile_memories>')
        route = '<evolving_profile_memory_route check_id="c">\n路由\n</evolving_profile_memory_route>'
        return '\n'.join(['<evolving_profile_task_state>\n' + state + '\n</evolving_profile_task_state>', memories, route])

    def test_cut_keeps_inner_tags_closed_and_task_state_valid_json(self):
        from lib.host_fit import fit_injection
        text = self.build()
        for limit in (3000, 1800, 1000):
            fitted, report = fit_injection(text, limit)
            self.assertLessEqual(len(fitted), limit)
            self.assertEqual(fitted.count('<live_task_context_reactivation>'), fitted.count('</live_task_context_reactivation>'))
            m = re.search(r'<evolving_profile_task_state>\s*([\s\S]*?)\s*</evolving_profile_task_state>', fitted)
            if m:
                self.assertIsInstance(json.loads(m.group(1)), dict)
            self.assertIn('</evolving_profile_memory_route>', fitted)

    def test_close_open_tags_helper(self):
        from lib.host_fit import _close_open_tags
        self.assertEqual(_close_open_tags('<a><b>x</b><c attr="1">y'), '</c></a>')
        self.assertEqual(_close_open_tags('<a/>x'), '')


def test_hard_cap_does_not_drop_a_long_last_line_to_align_on_newline():
    """兜底截断只该截掉超出的部分：最后一行很长时不能为了对齐换行把整行丢掉（体检 2026-12-18）。"""
    from lib.host_fit import fit_injection
    route = '<evolving_profile_memory_route>\nroute\n</evolving_profile_memory_route>'
    big = '<evolving_profile_memory>\n' + 'a' * 3000 + '\n' + 'b' * 6000 + '\n</evolving_profile_memory>'
    other = '<evolving_profile_guidance_entry>\n' + 'c' * 500 + '\n</evolving_profile_guidance_entry>'
    text = other + '\n' + big + '\n' + route
    out, report = fit_injection(text, 8749)
    assert len(out) <= 8749
    assert report['after'] >= 8749 - 600  # 只少了超限部分加说明余量，不是一整行
    assert out.count('b') > 4000
    assert out.endswith('</evolving_profile_memory_route>') or '</evolving_profile_memory_route>' in out
    assert '</evolving_profile_memory>' in out


def test_hard_cap_still_aligns_on_newline_when_the_tail_line_is_short():
    from lib.host_fit import fit_injection
    route = '<evolving_profile_memory_route>\nroute\n</evolving_profile_memory_route>'
    lines = '\n'.join('第%03d行：' % i + 'x' * 60 for i in range(200))
    big = '<evolving_profile_memory>\n' + lines + '\n</evolving_profile_memory>'
    out, report = fit_injection(big + '\n' + route, 8000)
    assert len(out) <= 8000
    body = out.split('<evolving_profile_memory>\n', 1)[1].split('</evolving_profile_memory>', 1)[0]
    kept = [line.rstrip('…') for line in body.split('\n') if line.startswith('第')]
    assert kept and all(len(line) == len(kept[0]) for line in kept)  # 没有半行
