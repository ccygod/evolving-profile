# Repository Guidance

**Asked to install, update, check, repair, connect or remove EP on this computer?** Read
[docs/AGENT-SETUP-中文.md](docs/AGENT-SETUP-中文.md) ([English](docs/AGENT-SETUP.md)) from start to end and follow it:
one installer, `ep doctor` to check, a table of messages with what to do about each. Nothing below applies to that.
On a computer where EP is already installed the same guide is at `~/.evolving-profile/AGENT-GUIDE.md`.

The rest is for people who change or release EP itself.

When asked to update, package, contribute, or release Evolving Profile:

1. Read `docs/RELEASING.md`, `docs/RELEASE-LEDGER.md`, `NOTICE.md`, and the current `CHANGELOG-*.md` before acting. Treat `VERSION` as the product version; component package versions may differ.
2. Inspect the current Git branch, remotes, worktree changes, upstream PR state, and the actual development source. This checkout is a sanitized distribution, not the private runtime or a guarantee that the newest development changes have been copied here.
3. Preserve author and upstream acknowledgments accurately. Git commit authors, the EP distribution author, repository owners, and Hindsight acknowledgments are different categories; do not infer identity or contribution from an email alone.
4. Update README, NOTICE, CHANGELOG, VERSION, UI product labels, release notes, and the release ledger consistently. Use `docs/RELEASE-NOTES-TEMPLATE.md`; record actual tests, known limits, migration, rollback, and separate PR/Tag/Release statuses.
5. Run `python3 scripts/release-parity.py` (every unexplained difference from the running installation blocks the release), then `python3 scripts/release-preflight.py --json` and `./scripts/verify-package.sh`, plus tests/builds and visual or host-chain checks relevant to the changed components. Scan the final package for secrets and personal memory data.
6. Do not push, create a PR, tag, publish a GitHub Release, or overwrite the public branch merely because local preparation is complete. Those external actions require the user's instruction for that release.

## Conventions added in 7.0

7. **A mechanism that decides for the model must be registered and switchable.** Anything that makes a judgement on the model's behalf or restricts how it works (a gate that rejects, a forced route, an item cap, a fixed procedure, a fixed usage note) needs an entry in `config/mechanism-registry.json` stating which model shortcoming it compensates for, its class, how to turn it off, the tiers it is on for, and a review date. It must also have a switch (environment variable, config key or code constant) that turns it off, and a test that proves behaviour is unchanged with the switch off. Mechanisms that give the model something it cannot know by itself (preferences, history, evidence) are not constraints, but are registered when they carry a switch.
8. **Model calls go through the unified entry.** Outside the API process call `call_model(request, timeout, *, caller, priority)` in `guidance/llm_budget_guard.py` (from host-adapter use `host-adapter/lib/llm_entry.py`); inside the API process use its own budget-governed wrapper. Never spell out a model endpoint in another file; `guidance/test_llm_single_entry.py` fails when you do. A new consumer of model budget must register its caller name.
9. **Anything that changes read-path, retrieval or injection behaviour must pass the memory-side evaluation** before it is merged (see `docs/EVALUATION.md`): no anchor question may newly fail (an anchor that was already failing may be listed in `known_failing_anchors` of `config/eval-gate.json`, with a date and a reason) and the verdict against the previous result must not be `fail`. New behaviour ships behind a switch whose default leaves current behaviour unchanged unless the evidence supports otherwise.
10. **Release checklist additions** (run in addition to step 5 above, and report the actual output):
    - `python3 scripts/release-parity.py` has no unexplained difference;
    - `python3 scripts/scan-release-secrets.py --root .` passes and no real user name, absolute home path, real bank name or real memory content appears in docs, tests or fixtures;
    - `python3 host-adapter/mechanism-registry.py check` reports no unregistered switch, no missing switch and no expired entry;
    - the memory-side evaluation has been run on the release candidate and its result compared with the previous release (`memory-eval.py compare`);
    - every `[[待发版补` / `[[TBD-AT-RELEASE` placeholder in the docs has been resolved, and the document text agrees with `VERSION`.

## Conventions added after 7.1

11. **A fix closes a kind of defect, not one case.** Before changing code, name which kind it is: a failure recorded as success, two implementations or copies of one thing, data that only grows or is rewritten whole, a threshold set by feel, a race, test traffic in real data. Then leave behind something that would have caught it: a check in `scripts/ep-health-watch.py` when it only shows in live data, otherwise a regression test. A step that can be skipped reports that it was skipped.
12. **`scripts/arch-ratchet.py` must pass; `deploy-runtime.py --apply` refuses a commit that fails it.** It counts the constructs behind the recurring defects per file and only lets the counts fall. Do not raise `config/arch-baseline.json` by hand: handle the failure, register the switch, use the routed model client or write atomically. A case that is really needed says why in a `ratchet:` comment. After removing some, run it with `--update`.
13. **A change that reaches the automatic recall is tried on real prompts before it is installed.** `deploy-runtime.py --apply` runs `scripts/hook-replay.py` (about a minute and a half): installed code and new code answer the same past prompts side by side, away from the live services; it writes nothing when a prompt loses its memories. When a real prompt went wrong, add it: `hook-replay.py expect "PROMPT" "TEXT THAT MUST BE DELIVERED"`. `--skip-replay REASON` is for repairs that cannot wait.
