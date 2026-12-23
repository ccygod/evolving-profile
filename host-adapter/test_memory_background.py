"""Short remarks are delivered with what they were about. All fixtures are invented."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import memory_background as mb  # noqa: E402
from lib.host_projection import _memory  # noqa: E402
from lib.memory_packet import build_memory_packet  # noqa: E402


def remark(text="同意下载", gist="用户同意助手下载 VoiceKit 模型，用于给展厅宣传片配音。（N/A）", **extra):
    return {"id": extra.pop("id", "m1"), "type": "world", "text": text, "mentioned_at": "2026-05-01T00:00:00Z",
            "metadata": {"source_role": "user", "model_gist": gist, **extra}}


def packet(items, **kw):
    return build_memory_packet(full_prompt="配音模型用哪个", items=items, **kw)["rendered_context"]


def test_the_background_follows_the_words_and_is_labelled(monkeypatch):
    text = packet([remark()])
    assert text.index("  - 同意下载") < text.index(mb.LABEL)
    assert "VoiceKit" in text and "N/A" not in text
    monkeypatch.setenv(mb.ENV_KEY, "off")
    assert mb.LABEL not in packet([remark()])


def test_tool_results_carry_it_too():
    row = _memory(remark())
    assert row["text"] == "同意下载" and "VoiceKit" in row["background"]


def test_no_background_when_it_adds_nothing_or_is_not_the_users():
    assert mb.background(remark("完事儿了吗，还有问题吗", "用户询问：完事儿了吗，还有问题吗（N/A）")) == ""
    assert mb.background(remark(source_role="assistant")) == ""
    assert mb.background(remark("很长的一段话，" * 20)) == ""
    assert mb.background({"text": "同意下载", "metadata": {"source_role": "user"}}) == ""


def test_classification_chatter_is_dropped():
    gist = "【一次性指令；用户直接证据】用户要求在副本上测试索引半精度方案，不应将此指令泛化为长期规则。（记忆项目副本）"
    said = mb.background(remark("在副本上试", gist))
    assert said.startswith("用户要求在副本上测试索引半精度方案") and said.endswith("（记忆项目副本）") and "一次性" not in said


def test_background_never_costs_another_memory_its_place():
    items = [remark(f"第{n}版的配色我觉得可以，字号再和前面几页统一一下，图也换成同一种风格的", f"用户认可展厅方案第{n}版配色，要求统一全部页面的字号与插图风格，并在交付前重新核对。", id=f"m{n}") for n in range(6)]
    plain = [dict(i, metadata={"source_role": "user"}) for i in items]
    room = len(packet(plain)) + 40
    kept = lambda rows: build_memory_packet(full_prompt="配音模型用哪个", items=rows, max_rendered_chars=room)["rendered_bundle_count"]
    assert kept(items) == kept(plain) == 6
    assert mb.LABEL not in packet(items, max_rendered_chars=room)
    assert packet(items).count(mb.LABEL) == 6


def test_a_bare_fragment_keeps_its_background_in_a_full_packet():
    room = len(packet([remark(gist="")])) + 5
    text = build_memory_packet(full_prompt="配音模型用哪个", items=[remark()], max_rendered_chars=room + 80)["rendered_context"]
    assert mb.LABEL in text
