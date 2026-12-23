"""补背景脚本的取上下文与校验。夹具全部虚构。"""
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("backfill_remark_background", HERE / "backfill-remark-background.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

CHUNK = json.dumps([{"role": "assistant", "content": "要我下载 VoiceKit 模型给展厅宣传片配音吗？"}, {"role": "user", "content": "同意下载"}], ensure_ascii=False)


def test_the_remark_is_marked_in_its_conversation():
    text = bf.excerpt("同意下载", CHUNK)
    assert "助手：要我下载 VoiceKit" in text and "【【同意下载】】" in text
    assert bf.excerpt("没说过的话", CHUNK) is None


def test_only_what_the_conversation_names_is_accepted():
    context = bf.excerpt("同意下载", CHUNK)
    assert bf.accepted("助手建议下载 VoiceKit 模型给展厅宣传片配音", "同意下载", context).startswith("针对：助手建议下载 VoiceKit")
    assert bf.accepted("助手建议下载 SoundMax 模型给展厅宣传片配音", "同意下载", context) is None
    assert bf.accepted("展厅宣传片第 7 版的配音模型下载", "同意下载", context) is None
    assert bf.accepted(None, "同意下载", context) is None
    assert bf.accepted("同意下载", "同意下载", context) is None


def test_a_broken_batch_does_not_lose_the_others(tmp_path, monkeypatch):
    rows = [{"id": str(n), "text": "同意下载", "project": None, "chunk": CHUNK} for n in range(bf.PER_CALL * 2)]
    calls = []

    def ask(env, slot, batch):
        calls.append(len(batch))
        if len(calls) == 1:
            raise ValueError("bad reply")
        return {n: "助手建议下载 VoiceKit 模型给展厅宣传片配音" for n in range(1, len(batch) + 1)}

    monkeypatch.setattr(bf, "ask", ask)
    plan = tmp_path / "plan.jsonl"
    first = bf.generate({}, "", [dict(r) for r in rows], plan, 0, 1)
    assert first["failed_batches"] == 1 and first["accepted"] == bf.PER_CALL
    again = bf.generate({}, "", [dict(r) for r in rows], plan, 0, 1)
    assert again["accepted"] == bf.PER_CALL and len(plan.read_text().splitlines()) == bf.PER_CALL * 2
