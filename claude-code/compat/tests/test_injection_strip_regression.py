"""回归：用户消息里夹带各种 EP 注入标签时，用户原话一个字不丢、注入块全部剥离；整条丢弃有告警。
2026-12-17 事故：旧转换器不认自闭合去重标记，整条用户消息被当注入丢弃。数据全是虚构的。"""
import json, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import desktop_rollout as dr

WORDS = "请把第三章的示例改成虚构数据，别动其他章节。"
PAIRED = '<evolving_profile_memory_use_instruction version="v1" sha256="abc">\n说明正文\n多行\n</evolving_profile_memory_use_instruction>'
SELF = '<evolving_profile_memory_use_instruction version="v1" sha256="abc" deduped="full text delivered at SessionStart of this session"/>'
BIND = '<ep_prompt_binding check_id="x1">绑定说明</ep_prompt_binding>'
REM = '<system-reminder>\n宿主提醒\n</system-reminder>'
NESTED = '<system-reminder>\n外层\n<ep_inner a="1">内层</ep_inner>\n尾\n</system-reminder>'
SELF_REM = '<ep_note kind="x" deduped="same"/>'
INJECT_MARKERS = ('evolving_profile', '<ep_', 'system-reminder', 'deduped')

CASES = {
    'paired_lead': f'{PAIRED}\n{WORDS}',
    'self_lead': f'{SELF}\n{WORDS}',
    'self_lead_no_newline': f'{SELF}{WORDS}',
    'self_then_paired': f'{SELF}\n{BIND}\n{WORDS}',
    'paired_then_self': f'{BIND}\n{SELF}\n{WORDS}',
    'attrs_and_nested': f'{NESTED}\n{WORDS}',
    'self_ep_tag': f'{SELF_REM}\n{WORDS}',
    'middle': f'{WORDS}\n{SELF}\n{WORDS}',
    'middle_paired': f'{WORDS}\n{PAIRED}\n{WORDS}',
    'trailing_self': f'{WORDS}\n{SELF}',
    'trailing_paired': f'{WORDS}\n{BIND}',
    'all_positions': f'{SELF}\n{WORDS}\n{REM}\n{WORDS}\n{PAIRED}',
}


def real_warns(warns):
    """去掉每次剥离都会写的统计事件（它不是告警），剩下的才是不变式告警。"""
    return [w for w in warns if w.get('event') != dr.STRIP_STATS_EVENT]


def run(entries):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / 't.jsonl'
        p.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in entries), encoding='utf-8')
        out = dr.read_messages(p)
        return out, list(getattr(dr.read_messages, 'warnings', []))


def user_entry(text, kind='str'):
    content = text if kind == 'str' else [{'type': 'text', 'text': text}]
    return {'type': 'user', 'uuid': 'u1abcdef', 'timestamp': '2026-12-17T10:20:00.000Z', 'message': {'role': 'user', 'content': content}}


def delivery_entry():
    """本会话此前真实送达过这些块（注入在用户轮次最前面）：它们成为"送达记录"。"""
    return user_entry(f'{PAIRED}\n{SELF}\n{BIND}\n{REM}\n前一轮的话')


class InjectionStrip(unittest.TestCase):
    def test_user_words_kept_and_blocks_removed(self):
        for name, text in CASES.items():
            for kind in ('str', 'list'):
                with self.subTest(case=name, kind=kind):
                    # 前面有一条带同样注入块的送达记录：中段、结尾的块能对上，才会被剥
                    out, warns = run([delivery_entry(), user_entry(text, kind)])
                    users = [t for r, t, _ in out if r == 'user'][1:]
                    self.assertEqual(len(users), 1, '整条用户消息不能丢')
                    self.assertIn(WORDS, users[0])
                    self.assertEqual(users[0].count(WORDS), text.count(WORDS), '用户原话一个字不丢、不重复')
                    for m in INJECT_MARKERS:
                        self.assertNotIn(m, users[0], f'注入块残留：{m}')
                    self.assertEqual(real_warns(warns), [])

    def test_only_injection_is_dropped_silently_without_warning(self):
        for text in (SELF, PAIRED, f'{SELF}\n{BIND}', REM):
            with self.subTest(text=text[:30]):
                out, warns = run([user_entry(text)])
                self.assertEqual(out, [])
                self.assertEqual(real_warns(warns), [])

    def test_invariant_warns_when_nonempty_residue_dropped(self):
        # 残留文字以宿主标记开头 -> 整条被丢，但去掉 EP 块后仍有内容：必须告警
        text = f'{SELF}\n<command-name>x</command-name>\n{WORDS}'
        out, warns = run([user_entry(text)])
        self.assertEqual([r for r, _, _ in out if r == 'user'], [])
        warns = real_warns(warns)
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]['event'], dr.DROP_WARNING_EVENT)
        self.assertGreater(warns[0]['residue_chars'], 0)
        self.assertNotIn(WORDS, json.dumps(warns, ensure_ascii=False))   # 告警不含消息原文

    def test_inline_mention_of_tag_text_is_kept(self):
        text = '我想问 <ep_prompt_binding> 这个标签是干什么的？'
        out, _ = run([user_entry(text)])
        self.assertEqual([t for r, t, _ in out if r == 'user'], [text])

    def test_queued_command_attachment(self):
        e = {'type': 'attachment', 'timestamp': '2026-12-17T10:21:00.000Z', 'attachment': {'type': 'queued_command', 'prompt': f'{SELF}\n{WORDS}'}}
        out, _ = run([e])
        self.assertEqual([t for r, t, _ in out], [WORDS])

    def test_user_pasted_sample_in_the_middle_or_tail_is_kept(self):
        """A5：用户自己粘贴的注入样例对不上本会话送达记录，原话一个字不丢，并计数。"""
        pasted = '<evolving_profile_memories>\n别人的虚构候选\n</evolving_profile_memories>'
        foreign = '<ep_prompt_binding check_id="ffffffffffffffffffffffffffffffff">别的会话</ep_prompt_binding>'
        for name, text in {'middle': f'看这段注入为什么不对：\n{pasted}\n请解释',
                           'tail': f'帮我看看：\n{foreign}',
                           'both': f'{WORDS}\n{pasted}\n{foreign}\n{WORDS}'}.items():
            with self.subTest(case=name):
                out, warns = run([delivery_entry(), user_entry(text)])
                users = [t for r, t, _ in out if r == 'user'][1:]
                self.assertEqual(users, [text])
                stats = [w for w in warns if w.get('event') == dr.STRIP_STATS_EVENT][0]
                self.assertGreaterEqual(stats['kept_blocks'], 1)
                self.assertNotIn('别人的虚构候选', json.dumps(warns, ensure_ascii=False))

    def test_without_any_delivery_record_mid_blocks_are_kept(self):
        text = f'{WORDS}\n{PAIRED}'
        out, _ = run([user_entry(text)])
        self.assertEqual([t for r, t, _ in out], [text])

    def test_leading_blocks_are_stripped_and_counted_in_the_bridge_log_event(self):
        out, warns = run([user_entry(f'{PAIRED}\n{BIND}\n{WORDS}')])
        self.assertEqual([t for r, t, _ in out], [WORDS])
        stats = [w for w in warns if w.get('event') == dr.STRIP_STATS_EVENT][0]
        self.assertEqual((stats['leading_blocks'], stats['messages']), (2, 1))
        self.assertGreater(stats['leading_chars'], 0)
        self.assertNotIn('说明正文', json.dumps(warns, ensure_ascii=False))

    def test_unclosed_leading_block_keeps_the_user_text_and_warns(self):
        text = f'<evolving_profile_navigation_map>\n没有闭合\n\n{WORDS}'
        out, warns = run([user_entry(text)])
        users = [t for r, t, _ in out if r == 'user']
        self.assertEqual(len(users), 1)
        self.assertIn(WORDS, users[0])
        self.assertEqual([w['event'] for w in real_warns(warns)], [dr.UNCLOSED_KEPT_EVENT])

    def test_shared_module_missing_does_not_strip_and_warns_once(self):
        saved = dr._SHARED_STRIP
        dr._SHARED_STRIP = None
        try:
            out, warns = run([user_entry(f'{BIND}\n{WORDS}'), user_entry(f'{WORDS}\n{PAIRED}')])
        finally:
            dr._SHARED_STRIP = saved
        self.assertEqual([w['event'] for w in warns].count(dr.STRIP_UNAVAILABLE_EVENT), 1)
        texts = [t for _, t, _ in out]
        self.assertNotIn(f'{BIND}\n{WORDS}', texts)   # 以宿主块起头的条目按旧规则整条跳过，不冒充"已剥离"
        self.assertEqual(texts[-1], f'{WORDS}\n{PAIRED}')


if __name__ == '__main__':
    unittest.main()
