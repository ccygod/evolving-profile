"""F7 读路径：偏好治理字段参与相关度、硬谓词每轮给、补偿类只给目标宿主、紧凑写法；字段缺失时行为不变。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import guidance_entry as ge
from lib import recall_relevance as rr


def gov(**kw):
    base = {'schema': 'ep.preference-governance-view.v1', 'kind': 'user_preference', 'statement': '交付文档不缩小字号',
            'applies_when': ['对外交付文档排版'], 'exceptions': ['用户要求压缩篇幅时'],
            'scope': {'domains': ['documents_layout'], 'media': ['docx'], 'project_ids': [], 'project_labels': []},
            'tier': 'situational'}
    base.update(kw)
    return base


class GovernanceRelevanceTests(unittest.TestCase):
    def test_domain_match_is_relevant(self):
        v = rr.governance_relevance(gov(), '帮我把这份 Word 文档排版统一，字体字号都对齐')
        self.assertIn(v['level'], ('medium', 'strong'))

    def test_project_match_is_strong(self):
        import preference_governance as pg
        key = pg.project_key('/tmp/demo-project')
        v = rr.governance_relevance(gov(scope={'project_ids': [key], 'domains': []}), '继续', task={'cwd': '/tmp/demo-project'})
        self.assertEqual(v['level'], 'strong')

    def test_unrelated_stays_unknown_then_literal_fallback(self):
        v = rr.governance_relevance(gov(), '今天天气怎么样')
        self.assertEqual(v['level'], 'unknown')

    def test_compensation_only_for_target_host(self):
        g = gov(kind='assistant_compensation', assistant_compensation={'target_assistants': ['codex']})
        self.assertFalse(rr.governance_relevance(g, 'x', host='claude-desktop')['visible'])
        self.assertTrue(rr.governance_relevance(g, 'x', host='codex')['visible'])

    def test_compact_line(self):
        line = rr.governance_line('p-1', gov())
        self.assertEqual(line, '- 候选偏好 p-1：交付文档不缩小字号｜适用：对外交付文档排版｜例外：用户要求压缩篇幅时')


class RenderTests(unittest.TestCase):
    def test_hard_predicates_always_given_and_compensation_hidden(self):
        result = {'included': [
            {'id': 'p-1', 'text': '原文', 'governance': gov()},
            {'id': 'p-2', 'text': '原文2', 'governance': gov(kind='assistant_compensation',
                                                           assistant_compensation={'target_assistants': ['codex']})}],
            'hard_predicates': [{'id': 'h-1', 'governance': gov(kind='hard_predicate', statement='不要再提某旧项目',
                                                                 applies_when=[], exceptions=[])}]}
        text, meta = ge.render_entry(result, '今天天气怎么样', include_instruction=False, relevance=True, host='claude-desktop')
        self.assertIn('- 硬约束 h-1：不要再提某旧项目', text)
        self.assertNotIn('p-2', text)
        self.assertEqual(meta['hidden_other_host'], ['p-2'])
        self.assertEqual(meta['hard_predicates'], ['h-1'])

    def test_prohibition_tiers_header_and_action_label(self):
        result = {'included': [], 'hard_predicates': [
            {'id': 'red-1', 'governance': gov(kind='hard_predicate', statement='没验证不许说完成', applies_when=[], exceptions=[]),
             'prohibition_tier': {'tier': 'global'}},
            {'id': 'lay-1', 'governance': gov(kind='hard_predicate', statement='表格标题不要加粗', applies_when=[], exceptions=[]),
             'prohibition_tier': {'tier': 'action_bound', 'matched_actions': ['document_layout']}}],
            'prohibition_tiers': {'turn_actions': ['document_layout'], 'turn_action_labels': ['文档排版与格式'],
                                  'global': ['red-1'], 'global_truncated': [], 'action_bound_carried': ['lay-1']}}
        text, meta = ge.render_entry(result, '帮我把这份报告排版一下', include_instruction=False, relevance=True, host='claude-desktop')
        self.assertIn('用户明确的硬约束（全局红线每轮都给；按本轮动作“文档排版与格式”带出相关禁令）：', text)
        self.assertIn('- 硬约束 red-1：没验证不许说完成', text)
        self.assertIn('- 硬约束（动作边界） lay-1：表格标题不要加粗', text)
        self.assertEqual(meta['prohibition_tiers']['action_bound_carried'], ['lay-1'])
        self.assertNotIn('不经相关度筛选', text)

    def test_relevant_governed_preference_uses_compact_form(self):
        result = {'included': [{'id': 'p-1', 'text': '原文很长', 'scope': {'domains': []}, 'governance': gov()}]}
        text, meta = ge.render_entry(result, '把 Word 文档的排版和字号统一一下', include_instruction=False, relevance=True,
                                     host='claude-desktop')
        self.assertIn('- 候选偏好 p-1：交付文档不缩小字号｜适用：对外交付文档排版｜例外：用户要求压缩篇幅时', text)
        self.assertNotIn('作用范围：', text)

    def test_without_governance_fields_nothing_changes(self):
        row = {'id': 'p-1', 'text': '回复用中文', 'applies_when': ['中文回复'], 'scope': {'domains': []}}
        with patch.object(ge, '_preference_relevance', wraps=ge._preference_relevance):
            a = ge.render_entry({'included': [row]}, '请用中文回复', include_instruction=False, relevance=True)
            b = ge.render_entry({'included': [row]}, '请用中文回复', include_instruction=False, relevance=True, host='codex')
        self.assertEqual(a[0], b[0])
        self.assertNotIn('硬约束', a[0])


if __name__ == '__main__':
    unittest.main()
