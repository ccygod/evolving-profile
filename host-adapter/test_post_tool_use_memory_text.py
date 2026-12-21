import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import post_tool_use as p


def test_artifact_hits_are_skipped_and_items_capped():
    response = {"results": [
        {"text": "[交付产物 · PY] a.py", "metadata": {"retrieval_lane": "artifact"}},
        {"text": "zsh 方括号路径需加引号", "metadata": {"source": "x"}},
        {"text": "长" * 1000, "metadata": {}},
    ]}
    out = p._memory_text(response)
    assert "交付产物" not in out
    assert out.splitlines()[0] == "- zsh 方括号路径需加引号"
    assert len(out.splitlines()[1]) <= 300


def test_at_most_five_items():
    out = p._memory_text({"results": [{"text": f"m{i}"} for i in range(9)]})
    assert out.splitlines() == [f"- m{i}" for i in range(5)]
