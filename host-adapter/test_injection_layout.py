"""M2 C1/C2/C8：每轮注入的排布、跨轮去重与候选偏好按相关度选。夹具全部虚构。"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import recall  # noqa: E402
import guidance_entry  # noqa: E402
from lib import injection_layout as il  # noqa: E402


def entry_context(seconds=70):
    return (
        '<evolving_profile_memory_use_instruction version="v" sha256="s" deduped="full text delivered at SessionStart of this session"/>\n'
        '<evolving_profile_navigation_map mode="local_index_before_agent_choice">\n轻量地图：虚构目录。\n'
        f'Bank：5 个实体；已核对源版本；距核对 {seconds} 秒。\n</evolving_profile_navigation_map>\n'
        '<evolving_profile_guidance_entry version="v" mode="navigation_plus_get_preference_candidate_packet">入口说明（固定）。</evolving_profile_guidance_entry>\n'
        '<evolving_profile_guidance_entry version="v" mode="forced_task_guidance_check">\n- 候选偏好 p1：虚构偏好</evolving_profile_guidance_entry>\n'
        '<evolving_profile_task_state>\n{"current_objective":"虚构任务"}\n</evolving_profile_task_state>'
    )


def route(check):
    return (f'<evolving_profile_memory_route check_id="{check}">\n本轮已执行低成本目录探针：{{}}\n单点历史问题必须实际调用 user_recall。\n'
            '</evolving_profile_memory_route>\n'
            f'<ep_knowledge_plane check_id="{check}">\n知识库可查：虚构库。\n</ep_knowledge_plane>')


MEMORIES = '<evolving_profile_memories>\n以下是候选：\n<evolving_profile_memory_packet priority="reference_only">\n- 虚构记忆\n</evolving_profile_memory_packet>\n</evolving_profile_memories>'


def emit(check, seconds, session, root, mode):
    recall._ARRANGED.clear()
    with patch.object(recall, 'ENTRY_GUIDANCE_CONTEXT', entry_context(seconds) + '\n' + route(check)), \
         patch.object(recall, 'CURRENT_HOOK_INPUT', {'session_id': session}), \
         patch.object(guidance_entry, 'TASK_STATE_ROOT', Path(root)), \
         patch.dict(os.environ, {il.ENV_MODE: mode, 'EVOLVING_PROFILE_HOST_ID': 'codex'}):
        return recall._with_entry_guidance(MEMORIES, record=True)


A, B = 'a' * 32, 'b' * 32


def test_legacy_layout_is_unchanged():
    with tempfile.TemporaryDirectory() as root:
        out = emit(A, 70, 's1', root, 'legacy')
    combined = entry_context(70) + '\n' + route(A) + '\n' + MEMORIES
    binding = (f'<ep_prompt_binding check_id="{A}">Use this ID for every EP tool call and follow-up read in this Prompt, '
               'not a later Prompt. Candidate return, original-source readback and verified outcome are separate.</ep_prompt_binding>\n')
    assert out == binding + combined


def test_annotate_puts_stable_prefix_first_candidates_middle_guardrails_last():
    with tempfile.TemporaryDirectory() as root:
        out = emit(A, 70, 's1', root, 'annotate')
    names = [n for n, _ in il.split_blocks(out)]
    assert names[:5] == ['ep_prompt_binding', 'evolving_profile_memory_use_instruction', 'evolving_profile_guidance_entry:navigation',
                         'evolving_profile_navigation_map', 'ep_knowledge_plane']
    assert names[-2:] == ['evolving_profile_memory_route', 'ep_end'] and out.endswith(f'<ep_end check_id="{A}"/>')
    assert A in out[:300]  # 绑定在开头，尾部截断不丢
    assert names.index('evolving_profile_memories') < names.index('evolving_profile_memory_route')
    assert '距核对' not in out and f'<ep_knowledge_plane check_id' not in out
    assert out.count(A) == 3  # 绑定行、路由块、结束标记各一次


def test_annotate_prefix_is_byte_stable_and_deduped_across_turns():
    with tempfile.TemporaryDirectory() as root:
        first = emit(A, 70, 's1', root, 'annotate')
        second = emit(B, 95, 's1', root, 'annotate')
        third = emit('c' * 32, 130, 's1', root, 'annotate')
        other_session = emit(B, 95, 's2', root, 'annotate')
    # 第二轮起固定块换成常量标记；第二、三轮的固定前缀逐字节相同
    assert 'deduped="与本会话此前送达的版本相同' in second and '轻量地图' not in second
    # 除第一行的 check_id 绑定外，固定前缀逐字节相同
    prefix = lambda text: text.split('\n', 1)[1].split('<evolving_profile_guidance_entry version="v" mode="forced_task_guidance_check">')[0]  # noqa: E731
    assert prefix(second) == prefix(third)
    assert '轻量地图' in first and '轻量地图' in other_session
    # 会话重置（压缩/新会话）后重新送全文
    with tempfile.TemporaryDirectory() as root:
        emit(A, 70, 's1', root, 'annotate')
        guidance_entry.reset_session_delivery('s1', Path(root))
        assert '轻量地图' in emit(B, 80, 's1', root, 'annotate')


def test_annotate_fits_host_limit_with_binding_last():
    big = MEMORIES.replace('- 虚构记忆', '- 虚构记忆' * 3000)
    recall._ARRANGED.clear()
    with tempfile.TemporaryDirectory() as root, \
         patch.object(recall, 'ENTRY_GUIDANCE_CONTEXT', entry_context() + '\n' + route(A)), \
         patch.object(recall, 'CURRENT_HOOK_INPUT', {'session_id': 's'}), \
         patch.object(guidance_entry, 'TASK_STATE_ROOT', Path(root)), \
         patch.object(recall, '_host_inline_limit', lambda: 9000), \
         patch.object(recall.Path, 'home', return_value=Path(root)), \
         patch.dict(os.environ, {il.ENV_MODE: 'annotate'}):
        out = recall._with_entry_guidance(big, record=True)
    assert out.startswith(f'<ep_prompt_binding check_id="{A}">')  # 压缩步骤不截候选正文（与 legacy 相同），只保证锚点在首


def test_missing_config_means_legacy():
    assert il.injection_mode(env={}, manifest={}) == 'legacy'
    assert il.injection_mode(env={il.ENV_MODE: 'annotate'}, manifest={}) == 'annotate'
    assert il.injection_mode(env={}, manifest={'delivery': {'injection': {'mode': 'annotate'}}}) == 'annotate'


def test_preferences_are_selected_by_relevance_not_fixed_count():
    rows = [{'id': 'pref-ppt', 'text': '制作演示文稿时字号不小于 18 磅', 'applies_when': ['制作演示文稿或幻灯片']},
            {'id': 'pref-word', 'text': 'Word 文档修订用蓝色括号标注', 'applies_when': ['Word 文档修订']}]
    result = {'included': rows, 'stable_profile': [], 'model_sections': [], 'coverage': 'complete_active_set'}
    text, rendered = guidance_entry.render_entry(result, '帮我把这份演示文稿的幻灯片字号调大', include_instruction=False, relevance=True)
    assert [r['id'] for r in rendered['included']] == ['pref-ppt']
    assert rendered['withheld_low_relevance'] == ['pref-word']
    assert '- 候选偏好 pref-ppt' in text and 'pref-word（Word 文档修订）' in text and 'read_preference_unit' in text
    # legacy：不筛
    text, rendered = guidance_entry.render_entry(result, '帮我把这份演示文稿的幻灯片字号调大', include_instruction=False)
    assert [r['id'] for r in rendered['included']] == ['pref-ppt', 'pref-word'] and 'withheld_low_relevance' not in rendered


def test_preference_scope_signal_matches_conditions_and_task_goal():
    from lib.recall_relevance import preference_scope_signal
    row = {'id': 'pref-video', 'text': '系列视频后续模块只强调差异', 'applies_when': ['制作多模块渐进式的系列宣传视频时'],
           'scope': {'domains': [], 'media': [], 'project_ids': []}}
    assert preference_scope_signal(row, '把第三段宣传视频的模块顺序调一下')['matched']
    assert not preference_scope_signal(row, '帮我算一下报销金额')['matched']
    # 短续句本身对不上，任务目标对得上
    assert preference_scope_signal(row, '开工', context='做一组系列宣传视频')['matched']
    # 结构化作用范围有交集即命中
    scoped = dict(row, applies_when=[], scope={'domains': ['software'], 'media': [], 'project_ids': []})
    assert preference_scope_signal(scoped, '随便', task={'domains': ['software']})['by'] == 'scope.domains'
    # 模板词与虚字不算命中
    generic = dict(row, applies_when=['适用于用户需要的所有场景'])
    assert not preference_scope_signal(generic, '用户需要这个场景')['matched']


def test_render_entry_expands_preferences_matched_by_scope():
    rows = [{'id': 'pref-video', 'text': '系列视频后续模块只强调差异', 'applies_when': ['制作多模块渐进式的系列宣传视频时']}]
    result = {'included': rows, 'stable_profile': [], 'model_sections': [], 'coverage': 'complete_active_set'}
    _, rendered = guidance_entry.render_entry(result, '开工', include_instruction=False, relevance=True)
    assert rendered['withheld_low_relevance'] == ['pref-video']
    _, rendered = guidance_entry.render_entry(result, '开工', include_instruction=False, relevance=True,
                                              context='做一组系列宣传视频')
    assert [r['id'] for r in rendered['included']] == ['pref-video'] and rendered['withheld_low_relevance'] == []


def test_turn_lines_of_knowledge_plane_leave_the_fixed_prefix():
    from lib import injection_layout as il
    base = '<ep_knowledge_plane check_id="%s">\n知识库可查：虚构库。\n%s</ep_knowledge_plane>'
    one = base % ("a" * 32, "- 本轮涉及「虚构库」（触发词：示例）。\n")
    two = base % ("b" * 32, "")
    h1, _, _ = il.arrange(one + "\n<evolving_profile_memory_route check_id=\"" + "a" * 32 + "\">r</evolving_profile_memory_route>")
    h2, _, _ = il.arrange(two)
    prefix1 = [b for n, b in il.split_blocks(h1) if n == "ep_knowledge_plane"]
    prefix2 = [b for n, b in il.split_blocks(h2) if n == "ep_knowledge_plane"]
    assert prefix1 == prefix2
    assert "<ep_knowledge_plane_turn>\n- 本轮涉及「虚构库」" in h1
    assert h1.index("</ep_knowledge_plane>") < h1.index("<ep_knowledge_plane_turn>")


def test_changing_map_counts_leave_the_fixed_prefix():
    from lib import injection_layout as il
    def mp(n):
        return ('<evolving_profile_navigation_map mode="local_index_before_agent_choice">\n轻量地图：导航线索。\n'
                f'全库导航：{n}/{n + 5}条记录已归组，5条待整理。\nBank：{n} 个实体在轻量预览；3 个主题。已核对源版本。\n'
                f'domain:abc123｜虚构主题：示例描述…；{n}条/2个L2\n</evolving_profile_navigation_map>')
    slim, _, _ = il.arrange(mp(10))
    assert "navigation_counts" not in slim and "domain:abc123｜虚构主题" in slim  # 默认精简：没有标题的计数不发
    with patch.dict(os.environ, {il.ENV_SLIM: "0"}):
        h1, _, _ = il.arrange(mp(10))
        h2, _, _ = il.arrange(mp(11))
    p1 = [b for n, b in il.split_blocks(h1) if n == "evolving_profile_navigation_map"]
    p2 = [b for n, b in il.split_blocks(h2) if n == "evolving_profile_navigation_map"]
    assert p1 == p2 and "domain:abc123｜虚构主题：示例描述…" in p1[0]
    assert "<evolving_profile_navigation_counts>" in h1 and "domain:abc123：10条/2个L2" in h1 and "全库导航：10/15" in h1


# ---- 使用说明整段重发回归：压缩清掉桥接层登记后，适配器自己记账，第二轮起只出一行标记 ----
FULL_INSTRUCTION = ('<evolving_profile_memory_use_instruction version="v9" sha256="abc123" host="user-prompt-submit">\n'
                    + '虚构的使用说明正文。' * 200 + '\n</evolving_profile_memory_use_instruction>\n')


def emit_full_instruction(check, session, root, host='claude-desktop'):
    recall._ARRANGED.clear()
    context = FULL_INSTRUCTION + entry_context(70).split('\n', 1)[1] + '\n' + route(check)
    with patch.object(recall, 'ENTRY_GUIDANCE_CONTEXT', context), \
         patch.object(recall, 'CURRENT_HOOK_INPUT', {'session_id': session}), \
         patch.object(guidance_entry, 'TASK_STATE_ROOT', Path(root)), \
         patch.dict(os.environ, {il.ENV_MODE: 'annotate', 'EVOLVING_PROFILE_HOST_ID': host}):
        return recall._with_entry_guidance(MEMORIES, record=True)


def test_instruction_sent_once_per_session_then_one_line_marker():
    with tempfile.TemporaryDirectory() as root:
        first = emit_full_instruction(A, 's1', root)
        second = emit_full_instruction(B, 's1', root)
        third = emit_full_instruction('c' * 32, 's1', root)
        # 压缩：登记清空，下一轮重发一次，再下一轮又只剩标记
        guidance_entry.reset_session_delivery('s1', Path(root))
        after = emit_full_instruction(A, 's1', root)
        after_next = emit_full_instruction(B, 's1', root)
    assert '虚构的使用说明正文' in first
    for later in (second, third, after_next):
        assert '虚构的使用说明正文' not in later
        assert '<evolving_profile_memory_use_instruction version="v9" sha256="abc123" deduped=' in later
    assert '虚构的使用说明正文' in after
    assert len(first) - len(second) > 1800  # 每轮省下整段说明书


def test_changed_instruction_is_redelivered():
    with tempfile.TemporaryDirectory() as root:
        emit_full_instruction(A, 's1', root)
        global FULL_INSTRUCTION
        old = FULL_INSTRUCTION
        FULL_INSTRUCTION = old.replace('version="v9"', 'version="v10"').replace('正文', '正文（改）')
        try:
            assert '正文（改）' in emit_full_instruction(B, 's1', root)
        finally:
            FULL_INSTRUCTION = old


def test_instruction_dedupe_covers_claude_and_codex_and_is_switchable():
    with tempfile.TemporaryDirectory() as root:
        emit_full_instruction(A, 's1', root, host='trae')
        assert '虚构的使用说明正文' in emit_full_instruction(B, 's1', root, host='trae')  # 没有会话开头送达路径：每轮到场
    with tempfile.TemporaryDirectory() as root:
        emit_full_instruction(A, 's1', root, host='codex')
        assert '虚构的使用说明正文' not in emit_full_instruction(B, 's1', root, host='codex')
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {il.ENV_SLIM: '0'}):
        emit_full_instruction(A, 's1', root, host='codex')
        assert '虚构的使用说明正文' in emit_full_instruction(B, 's1', root, host='codex')  # 精简关：回到每轮到场
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {il.ENV_INSTRUCTION_DEDUPE: '0'}):
        emit_full_instruction(A, 's1', root)
        assert '虚构的使用说明正文' in emit_full_instruction(B, 's1', root)  # 开关关：回到每轮到场


# ---- 评审 B1：限长降级压过的固定块不能记成"已送达" ----
def emit_limited(check, session, root, limit):
    recall._ARRANGED.clear()
    context = FULL_INSTRUCTION + entry_context(70).split('\n', 1)[1] + '\n' + route(check)
    big_map = context.replace('Bank：5 个实体；', 'Bank：5 个实体；\n' + '\n'.join(f'domain:d{i}｜主题域说明' + '字' * 80 + '；3条/1个L2' for i in range(30)) + '\n')
    with patch.object(recall, 'ENTRY_GUIDANCE_CONTEXT', big_map), \
         patch.object(recall, 'CURRENT_HOOK_INPUT', {'session_id': session}), \
         patch.object(guidance_entry, 'TASK_STATE_ROOT', Path(root)), \
         patch.object(recall, '_host_inline_limit', lambda: limit), \
         patch.dict(os.environ, {il.ENV_MODE: 'annotate', 'EVOLVING_PROFILE_HOST_ID': 'claude-desktop'}):
        return recall._with_entry_guidance(MEMORIES, record=True)


def test_block_shortened_by_host_fit_is_not_recorded_as_delivered():
    with tempfile.TemporaryDirectory() as root:
        first = emit_limited(A, 's1', root, 4500)  # 地图被压缩
        assert '主题域说明' not in first or first.count('主题域说明') < 30
        again = emit_limited(B, "s1", root, 2500)  # 还是放不下：只给"已送达精简版"的一行，不再整段发一遍又被裁
        assert '<evolving_profile_navigation_map deduped="本会话此前已送达精简版' in again and 'catalog_list' in again
        second = emit_limited(B, 's1', root, 100000)  # 第二轮不限长：地图必须完整送出，不能是"已送达"标记
        assert second.count('主题域说明') == 30 and '<evolving_profile_navigation_map deduped=' not in second
        third = emit_limited(A, 's1', root, 100000)  # 完整送达后才进入标记
        assert '<evolving_profile_navigation_map deduped=' in third


def test_block_delivered_in_full_then_unchanged_is_still_marked_when_fit_does_not_touch_it():
    with tempfile.TemporaryDirectory() as root:
        emit_limited(A, 's1', root, 100000)
        again = emit_limited(B, 's1', root, 100000)
        assert '<evolving_profile_navigation_map deduped=' in again
