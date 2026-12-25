#!/usr/bin/env python3
"""Discover Session changes and process bounded background Scenario jobs."""
import argparse
import json
import os
import time
from pathlib import Path

from lib.context_incremental import ContextIncremental, reassess_source_jobs, refund_budget_paused_jobs, retire_summary_jobs, summary_runtime_permission


def load_provider(path, settings_path=None):
    from lib.scenario_coverage_provider import load_provider_config
    return load_provider_config(path,settings_path)


def recording_enabled(state_root):
    return summary_runtime_permission(state_root)['allowed']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', default=str(Path.home()/'.evolving-profile'))
    parser.add_argument('--session-root', action='append', dest='session_roots',
                        help='Session rollout root directory (repeatable; defaults to ~/.codex/sessions)')
    parser.add_argument('--provider-env', help='Existing EP provider profile; no Codex model substitution')
    parser.add_argument('--bank-id', default=os.environ.get('EVOLVING_PROFILE_BANK_ID'), help='Explicit owning Bank; no inferred assignment')
    parser.add_argument('--session-id', action='append', help='Limit discovery and processing to exact Session IDs for scoped catch-up')
    parser.add_argument('--new-after', help='Only discover previously untracked Sessions created after this ISO time; existing jobs still update')
    parser.add_argument('--discover-only', action='store_true')
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--reassess-source', action='store_true', help='Read-only source qualification plan; no discovery or model calls')
    parser.add_argument('--apply-reassessment', action='store_true', help='Apply only a reviewed exact-session reassessment plan')
    parser.add_argument('--expected-plan-sha256', help='Required dry-run digest for reassessment apply')
    parser.add_argument('--resume-remaining-budget', action='store_true', help='Explicit scoped recovery of eligible waiting jobs using only their remaining attempts')
    parser.add_argument('--retire-summary', action='store_true', help='Take the exact failed --session-id jobs out of the summary pipeline (user decision); dry run unless --apply-retire')
    parser.add_argument('--apply-retire', action='store_true')
    parser.add_argument('--refund-budget-paused', action='store_true', help='Requeue jobs whose every failure was a budget pause; dry run unless --apply-refund')
    parser.add_argument('--apply-refund', action='store_true')
    parser.add_argument('--process', action='store_true', help='Explicitly allow configured-provider background summaries')
    parser.add_argument('--coverage-source', action='store_true', help='Exact selected source coverage; shadow by default, no historical batch migration')
    parser.add_argument('--coverage-max-leases',type=int,default=64,help='At most 64 bounded decoder leases in one worker')
    parser.add_argument('--watch', action='store_true')
    parser.add_argument('--scan-limit', type=int, default=128)
    parser.add_argument('--max-jobs', type=int, default=4)
    parser.add_argument('--parallel', type=int, default=1,
                        help='Sessions processed at once in this one worker process (1-8). State changes stay '
                             'serialized by the job lock and claim tokens; only model calls overlap.')
    parser.add_argument('--time-budget', type=int, default=240,
                        help='Seconds after which no further job is claimed in one run (0 = no limit). '
                             'Keeps a multi-job run inside the scheduler timeout so a kill never strands a leased job.')
    parser.add_argument('--interval', type=int, default=30)
    parser.add_argument('--debounce', type=int, default=30)
    args = parser.parse_args()
    roots = list(args.session_roots or [str(Path.home()/'.codex/sessions')])
    # Every host's mirrored sessions share one job table. A processing worker that
    # cannot see a host's mirror marks those jobs source_missing and burns their
    # budget, so the installation's Claude mirror is always part of its roots.
    mirror = Path(args.state_root).expanduser()/'claude-code'/'rollouts'
    if args.process and mirror.is_dir() and all(Path(r).expanduser().resolve() != mirror.resolve() for r in roots):
        roots.append(str(mirror))
    args.session_root = roots[0] if len(roots) == 1 else tuple(roots)
    if args.coverage_source and (not args.session_id or len(args.session_id)>32 or args.process or args.watch or args.reassess_source or args.status or args.discover_only):
        parser.error('coverage-source requires 1-32 exact sessions and cannot combine with other actions')
    if not 0 <= args.time_budget <= 86400: parser.error('invalid time budget')
    if not 1 <= args.parallel <= 8: parser.error('invalid parallel lanes')
    if not 1 <= args.max_jobs <= 32 or not 1 <= args.interval <= 3600 or not 0 <= args.debounce <= 3600:
        parser.error('invalid worker bounds')
    if args.process and args.discover_only: parser.error('choose process or discover-only')
    if args.apply_reassessment and not args.reassess_source: parser.error('apply requires reassess-source')
    if args.resume_remaining_budget and not args.reassess_source: parser.error('remaining budget recovery requires reassess-source')
    if args.apply_refund and not args.refund_budget_paused: parser.error('apply-refund requires refund-budget-paused')
    if args.refund_budget_paused:
        if args.process or args.watch or args.status or args.discover_only or args.reassess_source or args.coverage_source or args.retire_summary:
            parser.error('refund-budget-paused cannot be combined with other actions')
        print(json.dumps(refund_budget_paused_jobs(args.state_root, apply=args.apply_refund), ensure_ascii=False, sort_keys=True))
        return 0
    if args.apply_retire and not args.retire_summary: parser.error('apply-retire requires retire-summary')
    if args.retire_summary:
        if args.process or args.watch or args.status or args.discover_only or args.reassess_source or args.coverage_source:
            parser.error('retire-summary cannot be combined with other actions')
        try:
            receipt = retire_summary_jobs(args.state_root, args.session_id, apply=args.apply_retire)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
        return 0
    if args.reassess_source:
        if args.process or args.watch or args.status or args.discover_only:
            parser.error('reassessment cannot be combined with worker execution')
        try:
            receipt = reassess_source_jobs(args.state_root, args.session_root, session_ids=args.session_id,
                apply=args.apply_reassessment, expected_plan_sha256=args.expected_plan_sha256,
                resume_remaining_budget=args.resume_remaining_budget)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(receipt, ensure_ascii=False), flush=True)
        return 0
    worker = ContextIncremental(args.state_root, args.session_root, debounce=args.debounce, bank_id=args.bank_id, session_ids=args.session_id, new_after=args.new_after)
    if args.coverage_source:
        settings_path=Path(args.state_root)/'config/runtime-settings.json'
        settings=json.loads(settings_path.read_text()) if settings_path.is_file() else {}
        coverage=settings.get('scenario_coverage',{})
        from lib.scenario_coverage_contract import validate_settings
        effective=validate_settings(coverage)
        provider=None
        if effective['limits']['model_requests']:
            from lib.scenario_coverage_provider import ConfiguredCoverageProvider
            provider=ConfiguredCoverageProvider(load_provider(args.provider_env or str(Path(args.state_root)/'profiles/evolving-profile-api.env'),settings_path))
        results=[worker.process_coverage(sid,coverage,provider=provider,max_leases=args.coverage_max_leases) for sid in args.session_id]
        print(json.dumps({'coverage_jobs':results,'model_calls':sum(r['model_calls'] for r in results)},ensure_ascii=False),flush=True)
        return 0
    provider_path = args.provider_env or str(Path(args.state_root)/'profiles/evolving-profile-api.env')
    if args.process and not args.status:
        # One processing worker per job table: concurrent workers with different
        # roots or code versions race for the same jobs and corrupt their budgets.
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            lock_path = Path(args.state_root).expanduser()/'context'/'context-worker.process.lock'
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            process_lock = open(lock_path, 'a')
            try:
                fcntl.flock(process_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({'status': 'busy_other_worker', 'model_calls': 0}), flush=True)
                return 0
    while True:
        if not args.status and not recording_enabled(args.state_root):
            print(json.dumps({'status':'disabled','model_calls':0}), flush=True)
            if not args.watch: return 0
            time.sleep(args.interval)
            continue
        discovery = {} if args.status else worker.discover(limit=args.scan_limit)
        results = []
        if args.process and not args.status:
            try: config = load_provider(provider_path,Path(args.state_root)/'config/runtime-settings.json')
            except (OSError, ValueError):
                print(json.dumps({'status':'waiting_provider_configuration', 'progress':worker.progress(), 'model_calls':0}))
                if not args.watch: return 0  # no model yet is a choice, not a failure
            else:
                started = time.monotonic()
                # Long Sessions yield at the budget and resume from stored reviews next run.
                if args.time_budget: config = {**config, '_turn_card_deadline': started + args.time_budget}
                if args.session_id: config = {**config, '_turn_card_explicit_sessions': True}
                def lane(lane_config):
                    out = []
                    for index in range(args.max_jobs):
                        if index and args.time_budget and time.monotonic() - started >= args.time_budget:
                            out.append({'status': 'time_budget_reached', 'elapsed_seconds': round(time.monotonic() - started)})
                            break
                        result = worker.run_once(lane_config)
                        out.append(result)
                        if result['status'] == 'idle': break
                    return out
                if args.parallel == 1:
                    results = lane(config)
                else:
                    # Serial model calls left a one-time backlog of ~11k calls needing a day
                    # (2026-12-09). Threads in one process keep one code version and root.
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(args.parallel) as pool:
                        lanes = [pool.submit(lane, config) for _ in range(args.parallel)]
                        results = [r for f in lanes for r in f.result()]
        print(json.dumps({'discovery':discovery, 'jobs':results, 'progress':worker.progress(),
                          'model_calls':0 if not args.process else 'background_processor_calls_not_counted'}, ensure_ascii=False), flush=True)
        if not args.watch: return 0
        time.sleep(args.interval)


if __name__ == '__main__':
    raise SystemExit(main())
