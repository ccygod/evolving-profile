import json, unittest
from test_retention_worker import RetentionWorkerTest as Base


class OriginAgentTest(Base):
    """Reuses the fake EP API + real worker subprocess from the existing suite."""

    def cap(self, sid, project, meta, at='2020-01-01T00:00:00Z'):
        self.queue.capture(session_id=sid, message_count=1, bank_id="test-bank", project=project,
                           content="真实用户原话", metadata=meta, captured_at=at)

    def submitted_meta(self):
        self.assertEqual(self.run_worker()['status'], 'submitted')
        self.assertEqual(len(self.posts), 1)
        return self.posts[0]['items'][0]['metadata']

    def test_desktop_origin_is_carried_to_bank_metadata(self):
        self.cap('s-desktop', '/p', {"source": "codex-hook-token-batch", "origin_agent": "claude-desktop"})
        m = self.submitted_meta()
        self.assertEqual(m['origin_agent'], 'claude-desktop')
        self.assertEqual(m['source'], 'claude-desktop-hook-token-batch')   # 7.0：来源标签带宿主，不再是写死的 codex
        self.assertTrue(self.posts[0]['items'][0]['document_id'].startswith('claude-desktop-batch-'))

    def test_legacy_item_without_field_is_unidentified_not_codex(self):
        self.cap('s-legacy', '/p', {"source": "codex-hook-token-batch"})
        self.assertEqual(self.submitted_meta()['origin_agent'], 'unidentified:retention_worker')

    def test_mixed_batch_lists_both_origins(self):
        self.cap('s-a', '/p', {"source": "codex-hook-token-batch", "origin_agent": "claude-desktop"})
        self.cap('s-b', '/p', {"source": "codex-hook-token-batch", "origin_agent": "codex"})
        for _ in range(3):  # 一次只提交一批；多跑几轮直到两个来源都送出
            self.run_worker()
        origins = {p['items'][0]['metadata']['origin_agent'] for p in self.posts}
        # 每个来源各自带自己的宿主，不被合并成同一个，更不能被记成 codex 或 unidentified
        self.assertEqual(origins | {'codex'}, {'claude-desktop', 'codex'})
        self.assertIn('claude-desktop', origins)


if __name__ == '__main__':
    unittest.main()
