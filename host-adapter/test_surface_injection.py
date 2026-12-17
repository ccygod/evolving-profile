"""T6/T8 读路径侧：暴露方式为 both/facade 时，注入的使用说明换成四入口契约、路由建议里的工具名换新入口；legacy 不变。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import instruction_entry as ie
from lib.tool_facade_surface import SURFACE_ENV, SURFACE_CONFIG_ENV, contract_text


class SurfaceInjectionTests(unittest.TestCase):
    def test_legacy_is_byte_identical(self):
        with patch.dict(os.environ, {SURFACE_ENV: 'legacy'}):
            self.assertEqual(ie.instruction_block('h'), ie._guidance_instruction_block('h'))
            self.assertEqual(ie.route_tool_names('必须实际调用 user_recall', 'legacy'), '必须实际调用 user_recall')

    def test_facade_and_both_use_contract(self):
        for mode in ('facade', 'both'):
            with patch.dict(os.environ, {SURFACE_ENV: mode}):
                block = ie.instruction_block('h')
                self.assertIn(contract_text(), block)
                self.assertIn('version="ep-four-entry-contract.v1"', block)
                self.assertLess(len(block), len(ie._guidance_instruction_block('h')))

    def test_route_names(self):
        text = '单点历史问题必须实际调用 user_recall；若为空升级一次 user_research。agent_recall 与 read_source。'
        facade = ie.route_tool_names(text, 'facade')
        for old in ('user_recall', 'user_research', 'agent_recall', 'read_source'):
            self.assertNotIn(old, facade)
        self.assertIn('ep_find（kinds=["fact"]）', facade)
        both = ie.route_tool_names(text, 'both')
        self.assertIn('ep_find（kinds=["fact"]）（旧名 user_recall）', both)

    def test_route_context_follows_surface(self):
        import recall
        with patch.dict(os.environ, {SURFACE_ENV: 'facade'}):
            out = recall.format_memory_route_context({'check_id': 'c' * 32, 'recommended_route': 'recall'})
        self.assertNotIn('user_recall', out.split('\n', 2)[2])
        self.assertIn('"tool_surface": "facade"', out)
        with patch.dict(os.environ, {SURFACE_ENV: 'legacy'}):
            out = recall.format_memory_route_context({'check_id': 'c' * 32, 'recommended_route': 'recall'})
        self.assertIn('user_recall', out)
        self.assertNotIn('tool_surface', out)

    def test_per_host_config(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'tool-surface.json'
            path.write_text(json.dumps({'default': 'legacy', 'hosts': {'claude-desktop': 'facade'}}))
            env = {SURFACE_CONFIG_ENV: str(path), 'EVOLVING_PROFILE_HOST_ID': 'claude-desktop'}
            self.assertEqual(ie.surface_mode(env), 'facade')
            env['EVOLVING_PROFILE_HOST_ID'] = 'codex'
            self.assertEqual(ie.surface_mode(env), 'legacy')


if __name__ == '__main__':
    unittest.main()
