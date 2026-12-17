import pytest


def test_hidden_tool_direct_call_is_denied():
    from lib.host_integration.policy import allowed_tool_names,authorize_tool_call
    assert 'promote_agent_process_memory' not in allowed_tool_names({}, {})
    with pytest.raises(PermissionError):authorize_tool_call('promote_agent_process_memory',{}, {})
    authorize_tool_call('user_recall',{'query':'q'}, {})


def test_operator_allowlist_cannot_be_widened_by_arguments():
    from lib.host_integration.policy import authorize_tool_call
    with pytest.raises(PermissionError):authorize_tool_call('user_research',{'allow_all':True},{'allowed_tools':['user_recall']})


def test_unknown_tool_and_alias_denied():
    from lib.host_integration.policy import authorize_tool_call
    for tool in ('retain','get_task_guidance','new_future_tool'):
        with pytest.raises(PermissionError):authorize_tool_call(tool,{}, {})


def test_governed_mode_keeps_the_undeclared_entry_and_is_explicit_about_it(monkeypatch):
    from lib.host_integration.policy import governed_mode,host_declared
    monkeypatch.delenv('EVOLVING_PROFILE_ACCESS_MODE',raising=False)
    monkeypatch.delenv('EVOLVING_PROFILE_HOST_ID',raising=False)
    # 豆包桥接清掉全部宿主变量后走这条路；行为不变，但"未声明"现在有名字，不是被当成字符串 codex
    assert host_declared()=='' and governed_mode() is False
    monkeypatch.setenv('EVOLVING_PROFILE_HOST_ID','  ')
    assert governed_mode() is False
    monkeypatch.setenv('EVOLVING_PROFILE_HOST_ID','claude-desktop')
    assert governed_mode() is True
    monkeypatch.setenv('EVOLVING_PROFILE_HOST_ID','codex')
    assert governed_mode() is False
    monkeypatch.setenv('EVOLVING_PROFILE_ACCESS_MODE','read-only')
    assert governed_mode() is True


def test_agent_name_variable_does_not_change_governance(monkeypatch):
    """归因变量（EVOLVING_PROFILE_AGENT_NAME）只影响记录，不影响权限。"""
    from lib.host_integration.policy import governed_mode
    monkeypatch.delenv('EVOLVING_PROFILE_ACCESS_MODE',raising=False)
    monkeypatch.delenv('EVOLVING_PROFILE_HOST_ID',raising=False)
    monkeypatch.setenv('EVOLVING_PROFILE_AGENT_NAME','doubao')
    assert governed_mode() is False
