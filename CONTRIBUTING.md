# Contributing to Evolving Profile

Thank you for your interest in contributing to **Evolving Profile (EP)**!

## Ways to Contribute

- **Host Adapters**: Add or improve transcript capture, Hook bridges, or MCP recipes for new AI coding/chat hosts.
- **Storage & Retrieval**: Improve `v6/` tiering, reranking, pgvector tuning, or benchmark adapters.
- **Console UI**: Enhance the Constellation visualizations, Prompt Journey link map, or localization.
- **Documentation & Benchmarks**: Share reproducible setup guides, Windows/Linux verification reports, or evaluation datasets.

## Before Opening a Pull Request

1. Fork the repository and create a descriptive branch (`feat/...`, `fix/...`, `docs/...`).
2. Keep personal data, paths, credentials, and private memory banks strictly out of commits.
3. Run the release preflight and secret checks from the repository root:

```bash
python3 scripts/release-preflight.py --root . --json
./scripts/verify-package.sh
```

4. Run the relevant unit tests for any module you modify (`host-adapter`, `guidance`, `controller`, `v6`, `console`, or `api`).
5. Preserve `LICENSE` and `NOTICE.md` attribution, including upstream Hindsight credits.

## Conventions added in 7.0

- **Register every mechanism that decides for the model.** If your change makes a judgement on the model's behalf or restricts how it works (a gate that rejects, a forced route, a cap on items, a fixed procedure), add an entry to `config/mechanism-registry.json` that says which model shortcoming it compensates for and gives a switch that turns it off. Then run `python3 host-adapter/mechanism-registry.py check`; it must report no unregistered switch. Prefer "give information, do not draw the conclusion" over a gate that rejects: annotate low-confidence candidates instead of dropping them.
- **Every new behaviour sits behind a switch**, with a test showing that behaviour is unchanged with the switch off. If the data cannot yet show that it helps, it ships off by default.
- **Model calls go through the unified entry**: `call_model` in `guidance/llm_budget_guard.py` (host-adapter code uses `host-adapter/lib/llm_entry.py`). Do not spell out a model endpoint anywhere else; `guidance/test_llm_single_entry.py` will fail.
- **Never write real data into the repository**: no real user name, no absolute home path, no real bank name, no real memory, preference or question content. Use invented data in tests and fixtures (see `host-adapter/fixtures/memory-golden-fixture.jsonl`). Question banks and results stay in your own state directory.
- **Batch writes are reversible**: a tool that changes stored data is dry-run by default, works in batches and can roll back per batch; raw data is only appended to, never physically deleted.

### Pre-release checklist

```bash
python3 scripts/release-parity.py                       # no unexplained difference from the running installation
python3 scripts/scan-release-secrets.py --root .        # no credentials or personal data in release-owned text
python3 host-adapter/mechanism-registry.py check        # no unregistered switch, missing switch or expired entry
python3 scripts/release-preflight.py --root . --json
./scripts/verify-package.sh
```

Then run the memory-side evaluation on your own question bank and compare it with the previous result (`docs/EVALUATION.md`): anchors must pass and the paired verdict must not be `fail`. For a change that touches retrieval, injection or the read-path policy, attach the comparison to the pull request.

## Reporting Issues

Please use the provided GitHub issue templates and include your OS, Python/Node version, AI host, and sanitized logs.
