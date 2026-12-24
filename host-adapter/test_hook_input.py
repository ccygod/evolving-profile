import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lib.hook_input import read_hook_input

HERE = Path(__file__).resolve().parent


def test_half_an_emoji_is_replaced_and_whole_ones_stay():
    raw = '{"prompt":"a\\ud83d b \\ud83d\\ude00","tool":{"x\\udc00":["\\udfff",1,null]}}'
    got = read_hook_input(io.StringIO(raw))
    assert got == {"prompt": "a\ufffd b \U0001f600", "tool": {"x\ufffd": ["\ufffd", 1, None]}}
    json.dumps(got, ensure_ascii=False).encode()


def test_bad_json_still_raises():
    with pytest.raises(json.JSONDecodeError):
        read_hook_input(io.StringIO("{bad"))


@pytest.mark.parametrize("name", ["recall", "retain", "session_start", "pre_compact", "post_tool_use"])
def test_every_hook_reads_through_it(name):
    source = (HERE / f"{name}.py").read_text(encoding="utf-8")
    assert "read_hook_input()" in source and "json.load(sys.stdin)" not in source


def test_recall_survives_half_an_emoji(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "EP_SYNTHETIC_TYPE": "hook_probe"}
    raw = '{"session_id":"s","prompt":"hello \\ud83d","cwd":"/tmp","hook_event_name":"UserPromptSubmit"}'
    done = subprocess.run([sys.executable, str(HERE / "recall.py")], input=raw, capture_output=True, text=True,
                          env=env, cwd=tmp_path, timeout=60)
    assert done.returncode == 0 and "surrogates not allowed" not in done.stderr
