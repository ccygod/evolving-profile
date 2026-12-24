#!/usr/bin/env python3
"""SessionStart hook: health check and daemon pre-start.

Fires once when a Codex session begins. Verifies the Hindsight server is
reachable, and kicks off a background daemon pre-start if not — so it's
ready by the first recall or retain hook.
"""

import json
import os
import sys
import time
from pathlib import Path
_STARTED = time.monotonic()
if __name__ == "__main__":  # EP 自有开关文件：宿主没设的开关从 <状态根>/config/switches.env 补上（lib/ep_switch_file.py）
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.ep_switch_file import apply_once as _ep_switch_apply
        _ep_switch_apply()
    except Exception as quiet_exc:
        from lib.quiet_failures import note
        note("session_start.switch_file", quiet_exc)
from lib.quiet_failures import note as _note_quiet
from lib.ep_paths import state_root as _ep_state_root

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.instruction_entry import instruction_block, record as record_instruction
from lib.host_identity import resolve_host_id

from lib.runtime_paths import ham_source_root

HAM_SOURCE_ROOT = ham_source_root(__file__)
if HAM_SOURCE_ROOT not in sys.path:
    sys.path.insert(0, HAM_SOURCE_ROOT)
try:
    from ham.adapter import emit as ham_emit
except Exception as quiet_exc:
    _note_quiet("session_start.ham_adapter", quiet_exc, expected=(ModuleNotFoundError,))
    def ham_emit(*_args, **_kwargs):
        return {"attempted": False, "reason": "adapter_unavailable"}

from lib.bank import derive_bank_id
from lib.client import HindsightClient
from lib.config import debug_log, load_config
from lib.daemon import get_api_url, prestart_daemon_background
from profile_view import load_view, record_output
from lib.hook_budget import HookBudget, budget_seconds
from lib.midtask import (
    MAX_ADDITIONAL_CONTEXT_TOKENS,
    MAX_CHECKPOINT_CHARS,
    bound_additional_context,
    load_checkpoint,
)


CORE_REPORT = None


def _core_context(config, hook_input):
    global CORE_REPORT
    CORE_REPORT = None
    protocol = ''
    agent_name=resolve_host_id('session_start', hook_input)
    instructions = instruction_block(agent_name+'-session-start', hook_input=hook_input)
    if hook_input.get('session_id') in config.get('nativeDelegationSessions',[]):
        from memory_turn_check import NATIVE_PREFLIGHT_POLICY
        protocol = '<evolving_profile_native_preflight>\n'+NATIVE_PREFLIGHT_POLICY+'\n</evolving_profile_native_preflight>'
    if not config.get('autoRecall', True) or not config.get('sourceProfileEnabled', True):
        return '\n'.join(v for v in (instructions,protocol) if v)
    try:
        CORE_REPORT = load_view(derive_bank_id(hook_input, config))
        return '\n'.join(v for v in (instructions,(CORE_REPORT or {}).get('context', ''),protocol) if v)
    except Exception as error:
        debug_log(config, 'Source-backed default view unavailable: '+type(error).__name__)
        return '\n'.join(v for v in (instructions,protocol) if v)

def _record_instruction(hook_input,stage):
    host=resolve_host_id('session_start', hook_input)
    try:record_instruction(_ep_state_root()/'guidance-v1/instruction-receipts',stage,host,
        {k:hook_input.get(k) for k in ('session_id','turn_id','source')})
    except Exception as quiet_exc:
        _note_quiet("session_start._record_instruction", quiet_exc)


def _fit_session(context, hook_input):
    """SessionStart output is cut by the host exactly like any other Hook output."""
    try:
        from lib.host_fit import fit_injection, limit_host, limit_unit, resolve_limit
        from lib.instruction_entry import brief_block
        host = limit_host(resolve_host_id('session_start', hook_input))
        return fit_injection(context, resolve_limit(host), unit=limit_unit(host), brief=brief_block)[0]
    except Exception as quiet_exc:
        _note_quiet("session_start._fit_session", quiet_exc)
        return context


def _mark_instruction_delivered(context, hook_input):
    """Only after stdout is written: later prompts then carry a one-line marker instead of the whole manual.

    Claude keeps its own record in the bridge; PreCompact and the reset above clear this one."""
    try:
        from guidance_entry import task_state_root
        from lib import injection_layout as layout
        host = resolve_host_id('session_start', hook_input)
        if str(host).startswith('claude') or not layout.instruction_dedupe_enabled(host):
            return
        for name, body in layout.split_blocks(context):
            head = body.split('>', 1)[0]
            if name == layout.INSTRUCTION and 'deduped=' not in head and body.endswith('</' + layout.INSTRUCTION + '>'):
                ledger = layout.InjectionLedger(task_state_root(), str(hook_input.get('session_id') or ''))
                ledger.mark(name, layout.block_digest(name, instruction_block('session')), variant='trimmed' if '+brief' in head else '')
                ledger.save()
                return
    except Exception as quiet_exc:
        _note_quiet("session_start._mark_instruction_delivered", quiet_exc)


def _session_budget(hook_input):
    return HookBudget(budget_seconds(resolve_host_id('session_start', hook_input), 'session'), started=_STARTED)


def _count_mechanism(mechanism_id, changed, hook_input):
    """机制触发计数：只记账，进程退出时写一行。"""
    try:
        from lib.mechanism_fires import fire, set_context
        set_context(host=resolve_host_id('session_start', hook_input), model=hook_input.get('model'))
        fire(mechanism_id, changed)
    except Exception as quiet_exc:
        _note_quiet("session_start._count_mechanism", quiet_exc)


def _memory_text(response):
    values = []
    for result in (response or {}).get("results", [])[:5]:
        if isinstance(result, dict):
            values.append(str(result.get("content") or result.get("memory") or result.get("text") or ""))
    return "\n".join(value for value in values if value).strip()[:2048]


def main():
    config = load_config()

    # Consume stdin
    from lib.hook_input import read_hook_input
    try:
        hook_input = read_hook_input()
    except (json.JSONDecodeError, EOFError):
        hook_input = {}

    ham_emit("SessionStart", hook_input, "ambient_context", "checkpoint", "")
    session_id = str(hook_input.get("session_id") or "unknown")
    source = str(hook_input.get("source") or "").lower()
    debug_log(config, f"SessionStart hook, session: {session_id}, source: {source or 'startup'}")
    # A started, resumed, cleared or compacted conversation no longer reliably
    # holds earlier guidance, so the next prompt delivers it afresh.
    try:
        from guidance_entry import reset_session_delivery
        reset_session_delivery(session_id)
    except Exception as quiet_exc:
        _note_quiet("session_start.main", quiet_exc)

    def _dbg(*a):
        debug_log(config, *a)

    # Recovery is local-first: a durable checkpoint must remain available even
    # when URL discovery, server health, client construction, or Recall fails.
    if source in {"compact", "resume"}:
        checkpoint = load_checkpoint(session_id) or ''
        memories = ""
        # A durable mid-task checkpoint is already the exact local recovery
        # context. Sending its shell transcript back through semantic recall
        # creates a large, non-user query that can time out and pollute the
        # recent-recall view. The next real user prompt still recalls normally.
        internal_checkpoint = (
            "<evolving_profile_checkpoint>" in checkpoint
            or "<evolving_profile_midtask_journal>" in checkpoint
        )
        if config.get("autoRecall", True) and not internal_checkpoint:
            try:
                # The host kills the whole hook, checkpoint included, when this optional recall runs long.
                recall_timeout = _session_budget(hook_input).cap(12)
                if not recall_timeout:
                    raise TimeoutError("session hook budget exhausted")
                api_url = get_api_url(config, debug_fn=_dbg, allow_daemon_start=False)
                client = HindsightClient(api_url, config.get("evolvingProfileApiToken"))
                response = client.recall(
                    bank_id=derive_bank_id(hook_input, config),
                    query=checkpoint[:2000],
                    max_tokens=512,
                    budget="low",
                    timeout=recall_timeout,
                )
                memories = _memory_text(response)
            except Exception as error:
                debug_log(config, f"Compact/resume recall skipped: {error}")
                try:
                    prestart_daemon_background(config, debug_fn=_dbg)
                except Exception as prestart_error:
                    debug_log(config, f"Compact/resume pre-start skipped: {prestart_error}")
        elif internal_checkpoint:
            debug_log(config, "Compact/resume uses local checkpoint only; skipped semantic recall")
        core = _core_context(config, hook_input)
        context = checkpoint
        if source == "compact":
            # C5：压缩后重新注入交接卡（events/handoff.py）；找不到时只用现有检查点
            try:
                from lib.handoff_entry import card_block
                card, _card_receipt = card_block(session_id)
                _count_mechanism("post_compact_handoff", bool(card), hook_input)
                if card:
                    context = card + ("\n" + context if context else "")
            except Exception as quiet_exc:
                _note_quiet("session_start._dbg", quiet_exc)
        if memories:
            recall_prefix = "<evolving_profile_resume_recall>\n"
            recall_suffix = "\n</evolving_profile_resume_recall>"
            recall_budget = 512 - len(recall_prefix) - len(recall_suffix)
            recall_block = (
                recall_prefix
                + bound_additional_context(memories, recall_budget)
                + recall_suffix
            )
            context += "\n" + recall_block
        # Compact/resume already carries a durable checkpoint. Preserve the
        # existing hard context bound; include the stable core only when it
        # fits completely, never as a misleading truncated fragment.
        resume_cap = MAX_CHECKPOINT_CHARS + MAX_ADDITIONAL_CONTEXT_TOKENS + len(core) + 1
        profile_included = bool(core and len(core) + 1 + len(context) <= resume_cap)
        if profile_included:
            context = f"{core}\n{context}"
        else:
            instructions=instruction_block(resolve_host_id('session_start', hook_input)+'-'+('compact' if source=='compact' else 'resume'), hook_input=hook_input)
            context=f"{instructions}\n{context}"
        if profile_included:
            fitted = _fit_session(context, hook_input)
            if fitted != context:
                # The profile view is the most replaceable part; drop it whole before touching the checkpoint.
                profile_included = False
                instructions=instruction_block(resolve_host_id('session_start', hook_input)+'-'+('compact' if source=='compact' else 'resume'), hook_input=hook_input)
                context=f"{instructions}\n{context[len(core)+1:]}"
        context = _fit_session(context, hook_input)
        json.dump(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            },
            sys.stdout,
        )
        sys.stdout.flush()
        _mark_instruction_delivered(context, hook_input)
        _record_instruction(hook_input,'codex_session_start_stdout_written')
        if profile_included:
            record_output(CORE_REPORT, hook_input)
        return

    # Ordinary startup retains the existing health/pre-start behavior and does
    # not inject recovery context.
    try:
        api_url = get_api_url(config, debug_fn=_dbg, allow_daemon_start=False)
        HindsightClient(api_url, config.get("evolvingProfileApiToken"))
        debug_log(config, f"Evolving Profile server reachable at {api_url}")
    except (RuntimeError, ValueError) as e:
        debug_log(config, f"Evolving Profile not running, initiating background pre-start: {e}")
        try:
            prestart_daemon_background(config, debug_fn=_dbg)
        except Exception as error:
            debug_log(config, f"Pre-start unavailable: {type(error).__name__}")
    core = _fit_session(_core_context(config, hook_input), hook_input)
    if core:
        json.dump(
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": core}},
            sys.stdout,
        )
        sys.stdout.flush()
        _mark_instruction_delivered(core, hook_input)
        _record_instruction(hook_input,'codex_session_start_stdout_written')
        record_output(CORE_REPORT, hook_input)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[Evolving Profile] SessionStart error: {e}", file=sys.stderr)
        sys.exit(0)
