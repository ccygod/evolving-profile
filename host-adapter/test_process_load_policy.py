import pytest

from lib import process_load_policy as lp


def r(**kw):
    return {"kind": "episode", "text": "x", "outcome": "ambiguous", **kw}


def test_classification():
    assert lp.classify_experience(r(kind="trace", text="tool=read_source; outcome=ambiguous")) == "noise"
    assert lp.classify_experience(r(kind="trace", text="Native tool invocation: exec")) == "noise"
    assert lp.classify_experience(r(failure_signature=["a"])) == "troubleshooting"
    assert lp.classify_experience(r(kind="trace", text=lp.CAPTURE_PREFIX + "：...")) == "troubleshooting"
    assert lp.classify_experience(r(kind="pattern", maturity="replicated")) == "success"
    assert lp.classify_experience(r(kind="skill", outcome="correct", task_verified=True)) == "success"
    assert lp.classify_experience(r(kind="trace", text="随便的片段")) == "unclassified"


def test_fault_matching_exact_weak_none():
    rec = r(failure_signature=["ECONNRESET"], text="连接 ECONNRESET 之后重试了代理配置 proxy.conf")
    assert lp.match_fault(rec, "Error: read ECONNRESET")["match"] == "exact"
    assert lp.match_fault(rec, "failed to load proxy.conf at startup")["match"] == "weak"
    assert lp.match_fault(rec, "completely different problem")["match"] == "none"
    assert lp.match_fault(rec, "error failed exception")["match"] == "none"   # 通用词不构成特征


def test_task_start_gives_only_success_and_fault_gives_only_matching_troubleshooting():
    ok = r(kind="pattern", maturity="replicated", text="按顺序先写测试再改代码")
    fix = r(failure_signature=["EACCES"], text="npm 全局安装 EACCES 权限问题，改用本用户目录")
    other = r(failure_signature=["ETIMEDOUT"], text="网络超时")
    pool = [ok, fix, other]
    start = lp.select_for_load(pool, moment="task_start", enabled=True)
    assert [x["text"] for x in start] == [ok["text"]]
    fault = lp.select_for_load(pool, moment="fault", error_text="npm ERR! EACCES: permission denied", enabled=True)
    assert [x["text"] for x in fault] == [fix["text"]] and fault[0]["fault_match"]["match"] == "exact"
    assert lp.select_for_load(pool, moment="fault", error_text="", enabled=True) == []   # 无故障时排障经验不常驻


def test_switch_off_is_identity_and_bad_moment_rejected():
    pool = [r(), r(failure_signature=["x"])]
    assert lp.select_for_load(pool, moment="task_start", enabled=False) is not None
    assert lp.select_for_load(pool, moment="task_start", enabled=False) == pool
    assert lp.load_policy_enabled({}) is False
    with pytest.raises(ValueError):
        lp.select_for_load(pool, moment="later", enabled=True)


def test_repair_pattern_and_recovery_dimension_are_troubleshooting():
    assert lp.classify_experience(r(kind="pattern", text="历史候选修复模式（待验证）：x", maturity="replicated")) == "troubleshooting"
    assert lp.classify_experience(r(kind="pattern", process_dimensions=["recovery"], maturity="replicated")) == "troubleshooting"
    assert lp.classify_experience(r(kind="pattern", process_dimensions=["efficiency"], maturity="replicated")) == "success"
