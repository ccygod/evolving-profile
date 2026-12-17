"""A6：API 客户端与 MCP 控制器的宿主归因请求头；合成流量带 X-EP-Synthetic；MCP 宿主兜底不再是字面量 unknown。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.client import HindsightClient, HEADER_SYNTHETIC, attribution_request_headers
from lib.host_identity import HEADER_HOST, HEADER_HOST_MODEL


class AttributionTests(unittest.TestCase):
    def test_client_headers(self):
        with patch.dict(os.environ, {'EVOLVING_PROFILE_HOST_ID': 'codex', 'EVOLVING_PROFILE_MODEL_ID': 'gpt-6.3-astra', 'EP_SYNTHETIC_TYPE': ''}):
            h = HindsightClient('http://127.0.0.1:1')._headers()
        self.assertEqual(h[HEADER_HOST], 'codex')
        self.assertTrue(h[HEADER_HOST_MODEL])
        self.assertNotIn(HEADER_SYNTHETIC, h)

    def test_synthetic_header(self):
        with patch.dict(os.environ, {'EP_SYNTHETIC_TYPE': 'eval'}):
            self.assertEqual(attribution_request_headers()[HEADER_SYNTHETIC], 'eval')

    def test_explicit_headers_win(self):
        with patch.dict(os.environ, {'EVOLVING_PROFILE_HOST_ID': 'codex'}):
            h = HindsightClient('http://127.0.0.1:1', request_headers={HEADER_HOST: 'doubao'})._headers()
        self.assertEqual(h[HEADER_HOST], 'doubao')

    def test_mcp_host_fallback_and_client_info(self):
        import evolving_profile_controller_mcp as mcp
        env = {k: v for k, v in os.environ.items() if k not in ('EVOLVING_PROFILE_HOST_ID', 'HOST_ID', 'EP_HOST_ID')}
        with patch.dict(os.environ, env, clear=True), patch.object(mcp, 'CLIENT_INFO', {'name': 'claude-ai'}):
            self.assertEqual(mcp._resolve_host_id(), 'unidentified:mcp_controller')
            os.environ['EVOLVING_PROFILE_MCP_CLIENTINFO_HOST'] = 'on'
            self.assertNotEqual(mcp._resolve_host_id(), 'unknown')
            self.assertEqual(mcp._attribution_headers()[HEADER_HOST], mcp._resolve_host_id())


if __name__ == '__main__':
    unittest.main()
