"""注入精简：重复内容去掉，约束与进展留下；开关关掉回到旧行为。"""
import json
import os
from unittest.mock import patch

import guidance_entry as ge
import recall
from lib import injection_layout as il
from lib.instruction_entry import brief_block, instruction_block

OFF = {il.ENV_SLIM: '0'}
CID = 'c' * 32


def state(message, **extra):
    value = {'version': 1, 'session_id': 's', 'current_objective': message, 'current_message': message, 'continuation': False,
             'authority': 'navigation_only', 'continuation_context': message, 'working_state': {'goal': message, 'status': 'active'}}
    value.update(extra)
    return value


def test_new_task_state_is_not_repeated_back_but_switch_restores_it():
    text = '写一份虚构方案'
    assert ge._task_state_context(state(text), 's', 4000) == ''
    with patch.dict(os.environ, OFF):
        assert text in ge._task_state_context(state(text), 's', 4000)


def test_continuation_keeps_goal_and_progress_once():
    out = ge._task_state_context(state('继续', continuation=True, current_objective='写一份虚构方案',
                                       constraints=['不许改虚构目录'], unresolved=['第三章没写']), 's', 4000)
    assert out.count('写一份虚构方案') == 1 and '不许改虚构目录' in out and '第三章没写' in out
    assert '"继续"' not in out


def test_constraints_are_sent_even_for_a_new_task():
    assert '不许改虚构目录' in ge._task_state_context(state('新任务', constraints=['不许改虚构目录']), 's', 4000)


def test_long_goal_is_cut_and_points_to_the_full_state():
    out = ge._task_state_context(state('继续', continuation=True, current_objective='长' * 3000), 's', 4000)
    assert len(out) < 1200 and 'full_state_file' in out


def test_heuristic_route_suggests_and_coverage_contract_still_requires():
    receipt = {'check_id': CID, 'recommended_route': 'recall', 'reason': '很长的理由' * 20,
               'catalog_hints': [{'topic_id': 't1', 'title': '虚构主题', 'overview': '概览' * 50}]}
    out = recall.format_memory_route_context(receipt)
    assert '必须' not in out and '建议' in out and '不等于没有记录' in out
    assert 't1' in out and '虚构主题' in out and '概览概览' not in out
    with patch.dict(os.environ, OFF):
        assert len(recall.format_memory_route_context(receipt)) > len(out) * 1.5
    out = recall.format_memory_route_context({'check_id': CID, 'recommended_route': 'recall', 'raw_prompt': '梳理上周做了哪些工作'})
    assert '必须先调用 ep_exhaustive_search' in out


def test_mental_models_have_distinct_ledger_keys():
    rows = [{'section_id': 'mechanism', 'model_id': f'mental-model:{n}', 'model_revision': 'r1'} for n in 'ab']
    assert ge.row_identity(rows[0]) != ge.row_identity(rows[1])
    assert ge.row_identity({'id': 'pref-1', 'section_id': 'x'}) == 'pref-1'


def test_brief_manual_only_replaces_the_full_manual():
    full = instruction_block('user-prompt-submit')
    short = brief_block(full)
    assert len(short) < len(full) / 2 and 'read_memory_instructions' in short
    assert brief_block(short) == short
    marker = '<evolving_profile_memory_use_instruction version="x" deduped="y"/>'
    assert brief_block(marker) == marker


def test_end_marker_is_stripped_when_the_host_text_is_replayed():
    from lib.host_block_strip import strip_host_blocks
    assert 'ep_end' not in strip_host_blocks(il.end_marker(CID) + '\n正文')
