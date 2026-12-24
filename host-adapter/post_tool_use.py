#!/usr/bin/env python3
"""PostToolUse hook: local journal plus one bounded recall for a new error."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":  # EP 自有开关文件：宿主没设的开关从 <状态根>/config/switches.env 补上（lib/ep_switch_file.py）
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.ep_switch_file import apply_once as _ep_switch_apply
        _ep_switch_apply()
    except Exception as quiet_exc:
        from lib.quiet_failures import note
        note("post_tool_use.switch_file", quiet_exc)
from lib.quiet_failures import note as _note_quiet
from lib.runtime_paths import ham_source_root

HAM_SOURCE_ROOT = ham_source_root(__file__)
if HAM_SOURCE_ROOT not in sys.path:
    sys.path.insert(0, HAM_SOURCE_ROOT)
try:
    from ham.adapter import emit as ham_emit
except Exception as quiet_exc:
    _note_quiet("post_tool_use.ham_adapter", quiet_exc, expected=(ModuleNotFoundError,))
    def ham_emit(*_args, **_kwargs):
        return {"attempted": False, "reason": "adapter_unavailable"}

from lib.bank import derive_bank_id
from lib.host_identity import resolve_host_id
from lib.client import HindsightClient
from lib.config import debug_log, load_config
from lib.daemon import get_api_url
from lib.midtask import bound_additional_context, error_recall_slot, error_text_is_searchable, record_tool_event
from source_driven_hook import enabled as source_driven_enabled


def _memory_text(response):
    """Top memories for a failed tool. File-listing (artifact lane) hits are skipped: they are
    prepended to recall results and used to fill the whole budget with unrelated paths (12-22).
    Each memory is capped so one long item cannot crowd out the rest."""
    values = []
    for result in (response or {}).get("results", []):
        if not isinstance(result, dict):
            continue
        if (result.get("metadata") or {}).get("retrieval_lane") == "artifact":
            continue
        text = str(result.get("content") or result.get("memory") or result.get("text") or "").strip()
        if text:
            values.append("- " + (text if len(text) <= 300 else text[:290] + " …"))
        if len(values) >= 5:
            break
    return "\n".join(values)[:2048]


def main():
    from lib.host_integration.guidance import route_external_hook
    if route_external_hook():return
    from lib.hook_input import read_hook_input
    try:
        hook_input = read_hook_input()
    except (json.JSONDecodeError, EOFError):
        return
    config = load_config()
    preflight = ''
    try:
        from receipts import record_host_tool_response
        observed = record_host_tool_response(
            Path.home() / '.evolving-profile/guidance-v1/receipts',
            {**hook_input, 'host_id': resolve_host_id('post_tool_use', hook_input)},
        )
        if observed.get('state') == 'receipt_mismatch':
            print('[Evolving Profile] guidance host receipt mismatch', file=sys.stderr)
    except Exception as error:
        print('[Evolving Profile] guidance host receipt unavailable: '+type(error).__name__, file=sys.stderr)
    if hook_input.get('session_id') in config.get('nativeDelegationSessions',[]):
        try:
            from native_delegation import observe
            observed=observe(hook_input)
            from memory_turn_check import pending_context
            if hook_input.get('session_id') in config.get('memoryPreanswerReminderSessions', []):
                preflight=pending_context(hook_input.get('session_id'),hook_input.get('turn_id'))
            if observed.get('errors'):print('[Evolving Profile] native delegation observation incomplete: '+str(observed['errors']),file=sys.stderr)
        except Exception as error:
            print('[Evolving Profile] native delegation observation unavailable: '+type(error).__name__,file=sys.stderr)
    ham_emit("PostToolUse", hook_input, "tool_result", "tool", str(hook_input.get("tool_name") or "")[:4096])
    try:
        from memory_turn_check import observe_tool
        observe_tool(hook_input)
    except Exception as error:
        print('[Evolving Profile] tool execution audit unavailable: '+type(error).__name__,file=sys.stderr)
    result = record_tool_event(hook_input)
    try:
        # Field names only (no content), capped: lets the real tool-result shape of each host be
        # checked, since only Claude's is documented (12-22).
        host = resolve_host_id('post_tool_use', hook_input)
        if not str(host).startswith('claude'):
            shape_log = Path.home() / '.evolving-profile/state/posttool-shapes.jsonl'
            if not shape_log.exists() or shape_log.stat().st_size < 200_000:
                response = hook_input.get('tool_response', hook_input.get('tool_result'))
                line = {'host': host, 'tool': hook_input.get('tool_name'), 'keys': sorted(hook_input.keys()),
                        'input_keys': sorted((hook_input.get('tool_input') or {}).keys()) if isinstance(hook_input.get('tool_input'), dict) else type(hook_input.get('tool_input')).__name__,
                        'response': sorted(response.keys()) if isinstance(response, dict) else type(response).__name__}
                with open(shape_log, 'a', encoding='utf-8') as handle:
                    handle.write(json.dumps(line, ensure_ascii=False) + '\n')
    except Exception as quiet_exc:
        _note_quiet("post_tool_use.main", quiet_exc)
    try:
        # Pair a failed shell call with the later call that fixed it (12-22): the ledger
        # is what turns "what went wrong" into "what worked last time".
        from lib import error_fix
        error_fix.observe(hook_input)
    except Exception as error:
        print('[Evolving Profile] error-fix pairing unavailable: '+type(error).__name__,file=sys.stderr)
    # Past fixes are shown even for a repeat of an already-seen error class: repeating a
    # mistake is exactly when the known fix helps. Each pair is shown once per session.
    fixes = ''
    try:
        from lib import error_fix, midtask as _mt
        if _mt._exit_code(_mt._tool_response(hook_input)):
            pairs = error_fix.lookup(error_fix._error_text(hook_input), str(hook_input.get('tool_name') or ''),
                                     error_fix._command(hook_input))
            pairs = error_fix.unseen(str(hook_input.get('session_id') or 'unknown'), pairs)
            from lib.mechanism_fires import fire, set_context
            set_context(host=resolve_host_id('post_tool_use', hook_input), model=hook_input.get('model'))
            fire('error_fix_pairs', bool(pairs))
            if pairs:
                fixes = bound_additional_context(
                    "<evolving_profile_past_fixes>\n以前遇到相似报错时，后来这样修好了：\n"
                    f"{error_fix.render(pairs)}\n</evolving_profile_past_fixes>", 900)
    except Exception as error:
        debug_log(config, f"PostToolUse past-fix lookup skipped: {error}")
    if not result.get("new_error"):
        context = '\n'.join(v for v in (preflight, fixes) if v)
        if context:
            json.dump({'hookSpecificOutput':{'hookEventName':'PostToolUse','additionalContext':context}},sys.stdout,ensure_ascii=False)
        return
    config = load_config()
    # Source-driven tasks leave retrieval decisions to the host; journal only.
    if not config.get("autoRecall", True) or source_driven_enabled(config, hook_input):
        context = '\n'.join(v for v in (preflight, fixes) if v)
        if context:
            json.dump({'hookSpecificOutput':{'hookEventName':'PostToolUse','additionalContext':context}},sys.stdout,ensure_ascii=False)
        return
    context = '\n'.join(v for v in (preflight, fixes) if v)
    # A known fix already answers the question, and an empty error has nothing to search for.
    if not config.get("errorMemoryRecall", False) or fixes or not error_text_is_searchable(hook_input):
        if context:
            json.dump({'hookSpecificOutput':{'hookEventName':'PostToolUse','additionalContext':context}},sys.stdout,ensure_ascii=False)
        return
    try:
        with error_recall_slot() as allowed:
            if not allowed:
                raise RuntimeError("another failure searched moments ago")
            api_url = get_api_url(config, debug_fn=lambda *args: debug_log(config, *args), allow_daemon_start=False)
            client = HindsightClient(api_url, config.get("evolvingProfileApiToken"))
            response = client.recall(
                bank_id=derive_bank_id(hook_input, config), query=result["recall_query"],
                max_tokens=512, budget="low", timeout=6,  # blocks the agent after a failed tool; keep it short
            )
        memories = _memory_text(response)
        if memories:
            # Room for ~5 capped memories; the 512 default cut most past fixes off after one item.
            error_context = bound_additional_context(
                f"<evolving_profile_error_recall>\n{memories}\n</evolving_profile_error_recall>", 1600
            )
            context = '\n'.join(v for v in (context,error_context) if v)
    except Exception as error:
        debug_log(config, f"PostToolUse recall skipped: {error}")
    if context:
        json.dump({'hookSpecificOutput':{'hookEventName':'PostToolUse','additionalContext':context}},sys.stdout,ensure_ascii=False)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
