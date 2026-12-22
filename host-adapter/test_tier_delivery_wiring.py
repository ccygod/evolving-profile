"""J15 分档投递接线：开关关时逐字节不变；开时按档取 annotate 与 injection 四个参数；未识别模型走中档。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import recall_delivery as rd
from lib import instruction_entry as ie
from lib import turn_trace

OFF = {rd.ENV_TIER_DELIVERY: 'off', rd.ENV_TIER_FORCE: ''}


class TierWiringTests(unittest.TestCase):
    def test_off_changes_nothing(self):
        with patch.dict(os.environ, OFF):
            self.assertIsNone(rd.tier_delivery('claude-opus-5-5'))
            self.assertEqual(rd.annotate_settings(), rd.delivery_config()['annotate'])
            self.assertEqual(ie.instruction_block('x'), ie._guidance_instruction_block('x'))
            self.assertEqual(turn_trace.delivery_tier_state('claude-opus-5-5')['delivery_tier'], 'baseline')

    def test_unidentified_model_gets_medium_which_equals_live(self):
        with patch.dict(os.environ, {rd.ENV_TIER_DELIVERY: 'on', rd.ENV_TIER_FORCE: ''}):
            tier = rd.tier_delivery('unidentified:recall_hook')
            self.assertEqual(tier['tier'], 'medium')
            self.assertEqual(rd.annotate_settings(model_id='unidentified:recall_hook'), rd.delivery_config()['annotate'])
            self.assertEqual(ie.instruction_block('x'), ie._guidance_instruction_block('x'))

    def test_strong_gives_more_material_and_advisory_route(self):
        with patch.dict(os.environ, {rd.ENV_TIER_FORCE: 'strong'}):
            s = rd.annotate_settings()
            self.assertEqual(s['max_results'], 80)
            self.assertGreater(s['low_confidence_preview_chars'], 120)
            self.assertIn('+brief', ie.instruction_block('x'))
            import recall
            out = recall.format_memory_route_context({'check_id': 'c' * 32, 'recommended_route': 'recall'})
            self.assertNotIn('必须', out)
            self.assertIn('建议先调 user_recall', out)
            self.assertIn('"route_enforcement": "advisory"', out)
            self.assertEqual(turn_trace.delivery_tier_state(None)['delivery_tier'], 'strong')

    def test_weak_collapses_low_confidence_and_uses_steps(self):
        with patch.dict(os.environ, {rd.ENV_TIER_FORCE: 'weak'}):
            s = rd.annotate_settings()
            self.assertEqual(s['max_results'], 60)
            self.assertEqual(s['low_confidence_preview_chars'], 120)
        with patch.dict(os.environ, {rd.ENV_TIER_FORCE: 'weak'}), \
                patch.object(rd, 'tier_delivery', lambda *a, **k: {'tier': 'weak', 'annotate': {'low_confidence_preview_chars': 120}, 'injection': {'expand_low_confidence': False}}):
            self.assertEqual(rd.annotate_settings()['low_confidence_preview_chars'], rd.LOW_CONF_COLLAPSED)
        with patch.dict(os.environ, {rd.ENV_TIER_FORCE: 'weak'}):
            self.assertIn('分步做法', ie.instruction_block('x'))

    def test_required_route_unchanged_when_off(self):
        import recall
        with patch.dict(os.environ, {**OFF, 'EVOLVING_PROFILE_INJECTION_SLIM': '0'}):
            out = recall.format_memory_route_context({'check_id': 'c' * 32, 'recommended_route': 'recall'})
        self.assertIn('单点历史问题必须实际调用 user_recall', out)
        self.assertNotIn('route_enforcement', out)

    def test_preference_expand_limit_turns_extra_into_ids(self):
        import guidance_entry as ge
        rows = [{'id': f'p{i}', 'text': '回复用中文写作并先给状态', 'applies_when': ['中文写作']} for i in range(6)]
        result = {'included': rows}
        with patch.object(ge, '_preference_relevance', return_value='strong'):
            text, meta = ge.render_entry(result, '中文写作', include_instruction=False, relevance=True,
                                         expand_limit=2, pick='all_relevant_with_scores')
        self.assertEqual(len(meta['included']), 2)
        self.assertIn('（相关度=strong）', text)
        self.assertIn('p5', text)  # 其余只列编号，仍可读
        with patch.object(ge, '_preference_relevance', return_value='strong'):
            text2, meta2 = ge.render_entry(result, '中文写作', include_instruction=False, relevance=True)
        self.assertEqual(len(meta2['included']), 6)
        self.assertNotIn('相关度=', text2)

    def test_policy_path_env_override(self):
        from lib import recall_relevance as rr
        with patch.dict(os.environ, {rr.POLICY_PATH_ENV: str(rr.POLICY_MANIFEST_PATH)}):
            self.assertEqual(rr.policy_manifest_path(), rr.POLICY_MANIFEST_PATH)
        with patch.dict(os.environ, {rr.POLICY_PATH_ENV: '/nonexistent/x.json'}):
            self.assertEqual(str(rr.policy_manifest_path()), '/nonexistent/x.json')


if __name__ == '__main__':
    unittest.main()
