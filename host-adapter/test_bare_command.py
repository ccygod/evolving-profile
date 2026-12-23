"""A go-ahead without an object keeps to the work in hand. All fixtures are invented."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import bare_command as bc  # noqa: E402

CWD = "/Users/someone/Projects/展厅方案"


@pytest.mark.parametrize("text", ["按顺序修并上线", "改成 12 月 31 日", "先不改", "我要干净版", "加进合同", "全都按你建议的赶紧开工", "两件都做", "停下来吧"])
def test_bare(text):
    assert bc.is_bare(text)


@pytest.mark.parametrize("text", [
    "停掉 Colima", "李华，副院长，只分析", "ppt用wps里的", "改成固定细栏", "接着查存储增长",  # names something
    "可以发布了吗", "我怎么改？", "你说的我看不懂",  # asks
    "删除这 4 项", "备份后删除", "开始清理",  # past warnings matter
    "按顺序把前三条修好，然后把结果整理成表格发给我看一下行不行", ""])
def test_not_bare(text):
    assert not bc.is_bare(text)


def row(id, text, **metadata):
    return {"id": id, "type": metadata.pop("type", "world"), "text": text, "metadata": metadata}


def test_only_the_work_in_hand_goes_along():
    rows = [
        row("other", "用户要求先修电脑控制功能，测试通过后按顺序再做下一步"),
        row("session", "先把第二页改好", source_record={"session_id": "s1"}),
        row("folder", "报价表按新口径改", project=CWD + "/报价"),
        row("topic", "Colima 占了 3GB 内存"),
        row("rule", "建议按推荐度排序", type="authority_snapshot"),
    ]
    kept, held = bc.narrow("按顺序修并上线", rows, session_id="s1", cwd=CWD, about="要我把 Colima 停掉再上线吗？")
    assert [r["id"] for r in kept] == ["session", "folder", "topic", "rule"] and [r["id"] for r in held] == ["other"]


def test_everything_stays_for_other_messages_and_when_off(monkeypatch):
    rows = [row("other", "别处的事")]
    assert bc.narrow("展厅方案的灯光改成暖色", rows) == (rows, [])
    monkeypatch.setenv(bc.ENV_KEY, "off")
    assert bc.narrow("按顺序修并上线", rows) == (rows, [])


def test_years_common_words_and_shallow_folders_do_not_connect():
    rows = [row("year", "2027 年预算 80 万元"), row("common", "用户确认系统功能测试完成"), row("home", "别的项目", project="/Users/someone")]
    kept, _ = bc.narrow("改成 12 月 31 日", rows, cwd=CWD, about="截止日要不要改成 2027 年 12 月 31 日？")
    assert kept == []
