import contextlib
import io
import json
import unittest
from unittest.mock import patch

import session_start
from lib.instruction_entry import CORE_TEXT


class InstructionStartTest(unittest.TestCase):
    def run_start(self, source, checkpoint='', offline=False):
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(session_start, 'load_config', return_value={'autoRecall': False, 'autoRetain': False}))
            stack.enter_context(patch.object(session_start, 'ham_emit'))
            stack.enter_context(patch.object(session_start, '_record_instruction'))
            stack.enter_context(patch.object(session_start, 'record_output'))
            stack.enter_context(patch.object(session_start, 'load_checkpoint', return_value=checkpoint))
            stack.enter_context(patch.object(session_start, 'get_api_url', side_effect=RuntimeError('offline') if offline else None, return_value='http://127.0.0.1:12088'))
            stack.enter_context(patch.object(session_start, 'prestart_daemon_background'))
            stack.enter_context(patch.object(session_start.sys, 'stdin', io.StringIO(json.dumps({'session_id': 'fixture', 'source': source}))))
            stack.enter_context(contextlib.redirect_stdout(output))
            session_start.main()
        return json.loads(output.getvalue())['hookSpecificOutput']['additionalContext']

    def test_startup_offline_still_delivers_manual(self):
        self.assertIn(CORE_TEXT, self.run_start('startup', offline=True))

    def test_resume_and_compact_without_checkpoint_still_deliver_manual(self):
        for source in ('resume', 'compact'):
            with self.subTest(source=source):
                self.assertIn(CORE_TEXT, self.run_start(source))

    def test_large_checkpoint_does_not_push_manual_out(self):
        checkpoint = '<evolving_profile_checkpoint>' + '恢复状态' * 3000 + '</evolving_profile_checkpoint>'
        with patch.dict('os.environ', {'EVOLVING_PROFILE_HOST_ID': 'trae'}):  # 没有登记上限的宿主
            value = self.run_start('compact', checkpoint=checkpoint)
        self.assertIn(CORE_TEXT, value)
        self.assertIn(checkpoint, value)

    def test_codex_compact_output_fits_its_byte_limit_and_keeps_card_and_checkpoint(self):
        checkpoint = '<evolving_profile_checkpoint>\n' + '恢复状态\n' * 1500 + '</evolving_profile_checkpoint>'
        card = '<evolving_profile_handoff_card source="scenario" reason="post_compact">\n虚构交接卡\n</evolving_profile_handoff_card>'
        with patch.dict('os.environ', {'EVOLVING_PROFILE_HOST_ID': 'codex'}), \
             patch('lib.handoff_entry.card_block', return_value=(card, {})):
            value = self.run_start('compact', checkpoint=checkpoint)
        self.assertLessEqual(len(value.encode()), 9600)
        self.assertIn(card, value)
        self.assertGreater(value.count('恢复状态'), 100)
        self.assertIn('evolving_profile_memory_use_instruction', value)

    def test_codex_later_prompts_skip_the_manual_only_after_session_start_wrote_it(self):
        import tempfile
        from pathlib import Path
        import guidance_entry
        from lib import injection_layout as il
        from lib.instruction_entry import instruction_block
        manual = instruction_block('user-prompt-submit')
        with tempfile.TemporaryDirectory() as root, patch.object(guidance_entry, 'TASK_STATE_ROOT', Path(root)), \
             patch.dict('os.environ', {'EVOLVING_PROFILE_HOST_ID': 'codex'}):
            def prompt():
                ledger = il.InjectionLedger(Path(root), 'fixture', instruction_dedupe=True)
                return il.arrange(manual, ledger=ledger)[0]
            self.assertIn(CORE_TEXT, prompt())
            self.assertIn(CORE_TEXT, self.run_start('startup'))
            self.assertNotIn(CORE_TEXT, prompt())
            guidance_entry.reset_session_delivery('fixture')  # PreCompact
            self.assertIn(CORE_TEXT, prompt())

if __name__ == '__main__':
    unittest.main()
