import unittest
from lib import utility_select as S

CFG = {'data': {'prompt_origins': ['user_direct']}}


def turn(**kw):
    return {'prompt_origin': 'user_direct', 'injected_ids': ['m'], 'prompt_preview': '帮我看看', 'injected': [{'id': 'm', 'text': '正文'}], **kw}


class T(unittest.TestCase):
    def test_valid(self):
        self.assertIsNone(S.eligibility(turn(), CFG))

    def test_no_text(self):
        self.assertEqual(S.eligibility(turn(injected=[{'id': 'm', 'text': None}]), CFG), 'no_memory_text')

    def test_partial_text_is_kept(self):
        self.assertIsNone(S.eligibility(turn(injected=[{'id': 'm', 'text': None}, {'id': 'n', 'text': 'a'}]), CFG))

    def test_machine(self):
        self.assertEqual(S.eligibility(turn(prompt_preview='<task-notification>x'), CFG), 'machine_prompt')
        self.assertIsNone(S.eligibility(turn(prompt_preview='task-notification 是什么'), CFG))
