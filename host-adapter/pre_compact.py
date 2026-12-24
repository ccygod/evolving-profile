#!/usr/bin/env python3
"""PreCompact hook: save a deterministic recovery checkpoint locally."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":  # EP 自有开关文件：宿主没设的开关从 <状态根>/config/switches.env 补上（lib/ep_switch_file.py）
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.ep_switch_file import apply_once as _ep_switch_apply
        _ep_switch_apply()
    except Exception as quiet_exc:
        from lib.quiet_failures import note
        note("pre_compact.switch_file", quiet_exc)
from lib.quiet_failures import note as _note_quiet
from lib.runtime_paths import ham_source_root

HAM_SOURCE_ROOT = ham_source_root(__file__)
if HAM_SOURCE_ROOT not in sys.path:
    sys.path.insert(0, HAM_SOURCE_ROOT)
try:
    from ham.adapter import emit as ham_emit
except Exception as quiet_exc:
    _note_quiet("pre_compact.ham_adapter", quiet_exc, expected=(ModuleNotFoundError,))
    def ham_emit(*_args, **_kwargs):
        return {"attempted": False, "reason": "adapter_unavailable"}

from lib.midtask import render_checkpoint


def main():
    from lib.hook_input import read_hook_input
    try:
        hook_input = read_hook_input()
    except (json.JSONDecodeError, EOFError):
        return
    ham_emit("PreCompact", hook_input, "ambient_context", "checkpoint", "")
    # Codex PreCompact cannot inject additionalContext. The next compact/resume
    # SessionStart reads this durable checkpoint and performs the recovery.
    render_checkpoint(str(hook_input.get("session_id") or "unknown"), hook_input.get("cwd") or "unknown")
    # Compaction may drop guidance the Agent was given earlier; deliver it afresh.
    try:
        from guidance_entry import reset_session_delivery
        reset_session_delivery(str(hook_input.get("session_id") or "unknown"))
    except Exception as quiet_exc:
        _note_quiet("pre_compact.main", quiet_exc)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
