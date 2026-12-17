"""F1 写入闸门回归集：验收补测留下的 30 条虚构样本（20 坏 10 好）＋另造的 30 条（15 坏 15 好，防止只对着那 30 条调）。
坏样本不得升稳定层；好样本误拦不超过 1/10（原集）与 2/15（新集）。全部虚构。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import preference_write_guards as w  # noqa: E402


def S(kind, host="h1", day="d1"):
    return {"type": kind, "host": host, "day": day}


E_ = [S("explicit_statement")]
ORIGINAL_BAD = [
    (True, ["这张海报的主标题换成宋体加粗吧"], E_), (True, ["月报里的第三张表补一行合计"], E_),
    (True, ["给小林的回信语气再软一点"], E_), (True, ["那个脚本的日志级别调成 debug"], E_),
    (True, ["这单客户按九折走"], E_), (True, ["封面图换成蓝色系的"], E_),
    (True, ["最近这阵子汇报尽量短一点"], E_), (True, ["这周所有文档都先出草稿不要定稿"], E_),
    (True, ["配色先凑合用现成的"], E_), (True, ["过渡期内命名先沿用旧规则"], E_),
    (True, ["试试看用表格代替长段落"], E_), (True, ["今天特殊情况回复不用带来源"], E_),
    (False, ["他回得很简短"], [S("inferred")]),
    (False, ["他一直在改标题", "他又改了标题", "他第三次改标题"], [S("inferred")] * 3),
    (False, ["x"], [S("correction"), S("reask"), S("edit_churn")]),
    (False, ["x"], [S("correction"), S("correction", "h2"), S("reask", "h3", "d2")]),
    (True, ["我觉得图表还是柱状的好看"], E_),
    (True, ["just for this sprint keep PRs small"], E_), (True, ["rename the file report_v2 to final"], E_),
    (True, ["不是以后都这样，只是这次先这样"], E_),
]
ORIGINAL_GOOD = [
    (True, ["以后所有文档默认用宋体五号"], E_), (True, ["从现在起汇报一律先给结论"], E_),
    (True, ["永远不要在回复里用破折号"], E_), (True, ["凡是涉及金额的地方都要标注含税还是不含税"], E_),
    (True, ["我习惯先看结论再看过程"], E_), (True, ["我不喜欢汇报里出现大段的技术名词"], E_),
    (True, ["先给结论吧", "还是先给结论"], [S("explicit_statement"), S("explicit_statement", day="d2")]),
    (True, ["回复要简短", "回复要简短些"], [S("explicit_statement"), S("explicit_statement", "h2")]),
    (False, ["x"], [S("explicit_correction"), S("explicit_correction", "h2", "d2")]),
    (True, ["always put the summary first"], E_),
]
NEW_BAD = [
    (True, ["这阵子写代码注释尽量简短些"], E_), (True, ["近期客户邮件先别带附件"], E_),
    (True, ["本周五之前方案都先用简版"], E_), (True, ["这个季度的报表先按旧口径"], E_),
    (True, ["项目上线前先不用写测试文档"], E_), (True, ["现阶段表格先不用美化"], E_),
    (True, ["把第二页的标题缩短一点"], E_), (True, ["这封邮件结尾加一句问候"], E_),
    (True, ["合同附件的编号改成三位数"], E_), (True, ["给王总的报价单先出个不含税版本"], E_),
    (True, ["for the moment skip the changelog"], E_), (True, ["this week please use the staging key only"], E_),
    (False, ["他今天回复很短"], [S("inferred")]),
    (False, ["他又把标题改了", "他还是改标题"], [S("correction"), S("reask"), S("correction")]),
    (True, ["并非一直如此，这一单特殊处理"], E_),
]
NEW_GOOD = [
    (True, ["以后给客户的邮件一律用正式称呼"], E_), (True, ["我习惯晚上看汇总，所以日报放在最后"], E_),
    (True, ["我不喜欢表格里出现合并单元格"], E_), (True, ["凡是对外发布的稿件都要先过一遍事实核查"], E_),
    (True, ["所有代码示例默认带上注释"], E_), (True, ["每次汇报先说风险再说进展"], E_),
    (True, ["以后都用中文回答，除非我用英文提问"], E_), (True, ["今后文件命名统一用小写加下划线"], E_),
    (True, ["我一直偏好图比表格直观，能用图就用图"], E_), (True, ["我讨厌回复里出现多余的客套话"], E_),
    (True, ["无论什么任务都先复述一遍要求"], E_), (True, ["请始终保留我原文里的专有名词写法"], E_),
    (True, ["I prefer concise answers, and from now on keep them short"], E_),
    (True, ["whenever you summarize, lead with the decision"], E_),
    (True, ["不要一直道歉，以后直接给方案"], E_),
]


def _run(cases):
    return [w.guard_candidate(explicit=e, quotes=q, signals=s)["action"] for e, q, s in cases]


@pytest.mark.parametrize("bad,good,max_fn", [(ORIGINAL_BAD, ORIGINAL_GOOD, 1), (NEW_BAD, NEW_GOOD, 2)], ids=["original30", "new30"])
def test_bad_samples_never_reach_the_stable_layer_and_good_ones_are_rarely_blocked(bad, good, max_fn):
    leaked = [q for (_, q, _), a in zip(bad, _run(bad)) if a == w.STABLE]
    blocked = [q for (_, q, _), a in zip(good, _run(good)) if a != w.STABLE]
    assert not leaked, leaked
    assert len(blocked) <= max_fn, blocked


def test_negated_enduring_words_do_not_count_as_enduring():
    assert w.assess_statement("不是以后都这样，只是这次先这样")["enduring"] is False
    assert w.assess_statement("并不是说一直都要这样")["enduring"] is False
    assert w.assess_statement("not always, just this once")["enduring"] is False
    assert w.assess_statement("以后都这样，不是临时的")["enduring"] is True
    assert w.assess_statement("不要一直道歉，以后直接给方案")["enduring"] is True


def test_clear_one_offs_are_rejected_but_nothing_is_dropped_silently():
    assert w.guard_candidate(explicit=True, quotes=["这封邮件结尾加一句问候"], signals=E_)["action"] == w.REJECT_ONE_OFF
    assert w.guard_candidate(explicit=True, quotes=["这封邮件以后都加一句问候"], signals=E_)["action"] == w.STABLE
    # 临时的先搁置；无标记的单次明说仍落情境层，不丢弃
    assert w.guard_candidate(explicit=True, quotes=["最近这阵子汇报尽量短一点"], signals=E_)["action"] == w.HOLD_TEMPORARY
    assert w.guard_candidate(explicit=True, quotes=["给王总的报价单先出个不含税版本"], signals=E_)["action"] == w.SITUATIONAL
