# Self-built memory-side evaluation: question bank, running, reading results, statistical admission

[简体中文](EVALUATION-中文.md) · [Changelog](../CHANGELOG-7.0.md) · [Configuration reference](CONFIG-REFERENCE.md)

The first principle of EP 7.0 is **the ruler comes first**: no change that "makes the system smarter" is merged before a noise floor and a baseline exist.
This page explains how to build such a ruler on your own data, how to run it, how to read it, and what statistical condition a change must meet to count as a real improvement.

## 0. What this can and cannot prove

- The evaluation measures **whether the expected source appears among the candidates the read path returns** (`source_hit`), whether the returned text contains or avoids given strings (`contains`),
  or whether a question that should be declined was declined (`abstain`). It does **not** mean "the host model answered correctly" and says nothing about answer quality.
- All scoring is deterministic; a full run **calls no model** (zero model tokens). A question that needs a model judge (`check: judge`) is only marked `needs_judge` and is not counted in the deterministic score.
- It reads your own local EP; the conclusions hold only for your data and your bank. The author's local numbers cannot be extrapolated to your environment.

## 1. Why build your own question bank

Someone else's bank does not contain your memories. EP stores your preferences, past decisions and process experience, and the only thing that can verify it is a question
taken from your own history whose answer you have confirmed. The repository therefore ships only a synthetic fixture; your real bank lives in your own state directory
(`<state root>/eval/memory-golden/golden.jsonl`) and **never goes into the repository**, because the questions contain personal information.

## 2. Question format

The fixture [`host-adapter/fixtures/memory-golden-fixture.jsonl`](../host-adapter/fixtures/memory-golden-fixture.jsonl) holds 8 synthetic sample questions, one JSON object per line. Fields:

| Field | Meaning |
| --- | --- |
| `id` | Question id, unique in the bank |
| `group` | `dev` development set; `holdout` held-out set; `out_of_bank` no answer in the bank (should honestly say so); `anchor` historical anchor (went wrong before, fixed, must never regress); `trap` trap question (the answer does not exist in the bank; a concrete answer raises an alarm) |
| `kind` | `fact` single fact; `preference`; `process` process experience; `timeline` timeline or multi-object; `task` task-style (judged on the answer itself) |
| `question` | How the user would ask: colloquial, may be vague, preferably taken from real wording |
| `as_of` | Point-in-time snapshot: only memories from before this time may be used; `null` means unrestricted. A bare date means 00:00 of that day (+08:00) |
| `expected.answer` | The reference answer, one or two sentences |
| `expected.must_include` | Key strings that must appear; an element may be `{"any": ["variant one", "variant two"]}` for any synonymous wording |
| `expected.must_not_include` | Strings whose appearance means failure, for example a superseded old value |
| `expected.source_ids` | Ids of the sources supporting the answer (memory unit or document ids); must be empty for `out_of_bank` and `trap`, at least one for the other groups |
| `check` | Scoring: `source_hit`, `contains`, `abstain`, `judge` (use sparingly) |
| `tool` | Expected entry point: `user_recall`, `user_research`, `user_preference`, `agent_recall`, `kb_search` |
| `origin` | Where the question came from: `type` is `correction`, `reask`, `rework`, `zero_result`, `manual` (hand-built) or `history` (history sample); `ref` is a pointer to the source |
| `needs_memory` | Must be `true`: questions that can be answered without memory are not accepted |
| `notes` | Notes |

Validation rules (`memory-eval.py validate` checks every question): `source_hit` needs `source_ids`; `contains` needs `must_include` or `must_not_include`;
`source_ids` must be empty for `out_of_bank` / `trap`; the `as_of` field must exist (it may be `null`); `id` must not repeat.

### How to build questions

1. Draw from your own history: things you corrected, re-asked or had redone, and facts and preferences whose answers you actually know.
2. **Every reference answer must have been checked against the original text**, and `source_ids` must point to real memories or documents. Phrase the question colloquially; do not put the answer into it.
3. A question about an old value and a new one needs `as_of` and a `must_not_include` (the old value) to test "answered the old value". `must_not_include` is a literal string match, so prefer
   a longer phrase that appears only when the old value is presented as current, otherwise a legitimate answer that explains the change would be marked wrong.
4. Anchors are things that went wrong before, were fixed and must not regress. The bait value of a trap goes into `must_include`; being answered "correctly" (that is, falling for the bait) is what raises the alarm.
5. Drop questions that can be answered without memory.
6. Reference mix (a rule of thumb, not a requirement): more than half dev, about a fifth holdout, and roughly a tenth each for out-of-bank, anchor and trap.
7. Size: a statistical verdict needs enough questions whose result changes (section 5). The smaller the bank, the larger an improvement has to be to be detected. The author's bank is a few hundred questions; yours can be smaller, but the intervals will be wide.

Validate after editing with `memory-eval.py validate`. The SHA-256 of the bank file is written into each result; results from a different bank should not be compared directly.

## 3. How to run

From the `host-adapter` directory, with a Python that can import EP's dependencies:

```bash
python3 memory-eval.py validate                         # validate the bank only, no read path
python3 memory-eval.py run --dry-run --group dev        # list the questions that would run; no read path, nothing written
python3 memory-eval.py run --label my-baseline          # full run, naive baseline included
python3 memory-eval.py run --group dev --limit 20       # run a part
python3 memory-eval.py run --ids id1,id2 --no-baseline  # chosen ids, no baseline
python3 memory-eval.py noise                            # run the same version twice to measure the noise floor
python3 memory-eval.py compare A.json B.json            # paired comparison of two results (A old, B new)
```

Notes:

- The bank defaults to `<state root>/eval/memory-golden/golden.jsonl` (override with `--bank`); results go to `<state root>/eval/memory-golden/results/<timestamp>.json` with a summary line appended to `results.jsonl`.
- The evaluation process carries `EP_SYNTHETIC_TYPE=eval`; temporary workspaces the read path would otherwise persist go to the system temp directory and are removed afterwards.
- It reads the **host-adapter code in your working tree** but talks to **your running API**, so an API-side change cannot be evaluated before it is deployed.
- A run adds a batch of recall audit rows to `audit_log` and writes a few turn-trace lines; it creates no memory and calls no model. A full run on the author's machine takes about half an hour.
- Every question runs once first; only a question whose result **differs from the previous saved result, or (with no previous result) from the baseline, or whose read path errored** is re-run up to `--repeats` (default 3) times.
- `EP_EVAL_AS_OF=post_filter` returns to the old "filter by time after retrieval" handling of `as_of`; the default is `native` (the time point goes straight to the API).
- Exit codes: `run` exits 2 when the conclusion is `blocked`; `compare` exits 2 on a `fail` verdict; `validate` exits 1 when a question is invalid.

## 4. How to read the result

In the summary `run` prints:

| Item | How to read it |
| --- | --- |
| `conclusion` | `ok`; `warn`: a trap question was "answered correctly" (a leak or a fabrication); `blocked`: an anchor question failed |
| `[group] k/n = rate 95% interval` | Per-group hit rate with a Wilson interval. With small samples the interval is wide: **read the interval, not the point estimate**. The "new criterion" handles out-of-bank and trap questions, see below |
| System vs naive baseline | Per-question four quadrants: system only right, baseline only right, both right, both wrong; net = system only − baseline only, with a three-state verdict. **A module with no net gain over the baseline should not ship** |
| Re-runs, stable fix, stable regression, unstable | Among re-run questions, a consistent improvement is a stable fix, a consistent worsening a stable regression, an inconsistent one unstable |
| Noise floor | From the `noise` command: the flip rate between two runs of the same version. Differences below it are not improvements |
| Compared with the previous run | Paired comparison (fixed b, broken c) with a three-state verdict |
| Latency p50/p95, payload size | End-to-end read-path time and returned characters (estimated tokens); size is the price of "annotate, do not reject" and deserves attention |
| Read-path errors | A question that errors counts as failed; this must be 0 before you trust the other numbers |

**Out-of-bank and trap questions have two criteria.** The old criterion counted any returned content as "fooled". Annotate mode always returns low-confidence candidates, so under the old criterion those two groups' abstention rate must fall.
The new criterion counts abstention as correct when there is no high-confidence candidate or the header says everything is low confidence, and a trap's required value is searched only among high-confidence candidates.
The new criterion is lenient: use it as a "must not drop" guard rail, never to measure improvement.

A `source_hit` that arrives through a derived memory (the expectation is a fact and an observation derived from it is returned, or the reverse) also counts, and is counted separately as `hit_via_derived`.

## 5. Statistical admission: what counts as a real improvement

The evaluation **pairs two results question by question** and looks only at questions whose result changed: **b = fixed** (old wrong, new right) and **c = broken** (old right, new wrong). Both-right and both-wrong questions carry no directional information.
`verdict` in `host-adapter/lib/eval_stats.py` returns one of three states:

| Verdict | Condition |
| --- | --- |
| **pass** | No stable regression, and the table rule holds: **at least 6 fixed and 0 broken, or at least 8 fixed and at most 1 broken** |
| **fail** | A stable regression (a broken question confirmed stable by re-runs; when stability is unknown it is **treated as stable**); or significantly more broken than fixed (the mirror of the same table, exact McNemar one-sided p ≤ 0.05, or a sequential e-value crossing the line) |
| **inconclusive** | Everything else; **by default, do nothing** |

Notes:

- The criterion is not "a few points higher on average". At single-user scale what can be measured is a negative event such as "worse with it than without it"; a few points of average gain cannot be measured.
- Under zero effect (fixed and broken equally likely) the default table rule keeps the false-admission rate below 0.05, both for a fixed sample and for looking after every question (`eval_stats.table_rule_null_pass_probability` gives the exact value, `simulate_null_pass_rate` simulates it).
- The sequential e-value rule (`compare --rule evalue`) guarantees by Ville's inequality that the false-admission rate stays at or below α (default 0.05) **at any moment** you look.
- Wilson intervals are used for small samples; a Beta prior shrinks small-sample proportions (`beta_shrink`) so that "1 of 1 = 100%" is not read at face value.
- A failed anchor always blocks; a trap question answered "correctly" always alarms.

### 5.1 Equivalent sources, atomic points and clustered statistics

- **Equivalent-source pool.** A side file next to the bank, `golden-equivalents.jsonl` (or `--equivalents <path>`, or `EP_EVAL_EQUIVALENTS`; `off` disables it), adds sources that also count as "found" for a question, without editing the bank. One line per question:
  `{"id": "...", "add_sources": ["memory-id", {"ref": "mount:path.md", "channel": "kb"}], "points": [...], "reason": "...", "registered": "YYYY-MM-DD"}`.
  A `kb` source makes the runner also read `kb_search` for that question. A question that passes only because of the pool is reported in `summary.points.via_equivalent` (and as a gate warning for anchors); `outcome_strict` keeps the old result. **Without the side file every result is byte-for-byte what it was before.**
- **Atomic points.** A question (field `points`) or its side-file entry may list 2–6 points, each with acceptable sources (`sources`) and/or key strings (`any`). Such a question also gets a continuous `point_recall` (0–1); others keep the binary score. The summary reports both the old binary pass count (with and without the pool) and the mean point recall.
- **Statistics.** `memory-eval.py stats A B [--cluster-by session|origin_ref|none]` prints exact McNemar on the discordant questions, Wilson intervals corrected for clustering (design effect, still Wilson), and cluster-bootstrap intervals for the paired difference of the binary and the point score. Clusters come from a question's `session_id` (or `origin.session_id`); questions without one count as their own cluster. With a single cluster the bootstrap refuses to give an interval instead of a falsely narrow one. `memory-eval.py clusters --group holdout` shows how concentrated a group is (shares only).
- **Blind screening.** `eval-blind-screen.py` asks models the questions with no memory at all and flags those answered correctly anyway (they inflate the score). It is a dry run by default; `--apply` calls models through the single budget-guarded model entry.

### 5.2 The sealed set: aggregates only, retired after use

Once a holdout has been looked at question by question many times, keeping or dropping changes by its score leaks information. The sealed set is a separate batch with stricter rules:

- Questions live in their own file next to the bank, `sealed-v1.jsonl` (same format, `group` is always `sealed`). It never runs by default; use `memory-eval.py run --group sealed`, which cannot be mixed with other groups.
- The terminal, the result file (`results/sealed/<timestamp>.json`), `compare` and `stats` show aggregates only: pass count, rate, Wilson interval, the paired difference and exact McNemar against the previous run, and per-kind subtotals (cells under 10 questions are not shown). No question ids, text, sources or failure reasons.
- Per-question outcomes go to `results/sealed/<timestamp>.rows.json`, headed with a do-not-debug notice; only the statistics functions read it, for the next paired comparison.
- Exposure ledger `sealed-ledger.jsonl`: one row per run (time, label, code version, score). After the limit (default 12, `EP_EVAL_SEALED_LIMIT`) the run prints a prominent "time to replace this sealed batch" notice and the daily health check raises an alert; later runs still work but are marked as an expired batch. `memory-eval.py sealed status` shows the size, uses and remaining uses (read only).
- "Not in memory" questions come in twins: one answerable and one unanswerable question about the same subject (`check: abstain`, empty `source_ids`), marked `twin: {"pair", "role": "answerable"|"absent", "type"}`; the summary reports both the abstention rate and the false-refusal rate on the answerable twins.
- While writing the questions, do not run them through the current system and then edit them; that tunes the questions to what the system already gets right.

## 6. Why a holdout set

Tuning and changes are made on data you have looked at, so they overfit that data by nature. The holdout set exists so that **parameters are chosen on the dev set only and the holdout is reported separately**:
if dev rises and holdout does not, you may be gaming the evaluation. The author's practice: parameters such as the first-page size were chosen only on the dev curve, and holdout, anchors and traps were used only to verify.

Its limits, honestly:

- The author did **not** isolate the holdout from the agent: it is reported separately, not run blind. So dev scores are indicative only, and conclusions should rest on holdout and on "new phrasings" (wordings that are not in the bank).
- With a holdout of a few dozen questions the interval is wide (the author's holdout, at a hit rate of about three in four, has a 95% interval about twenty percentage points wide); small differences cannot be told apart.
- The author's dev and holdout sets are split by a hash of the question text, with deliberately paired "direct / vague" questions placed on opposite sides; check your own bank for near-duplicates across groups too.
- The bank comes from one person's history and **cannot represent anyone else's distribution**.

## 7. The change gate (optional)

`scripts/eval-gate.py` and `config/eval-gate.json` attach the evaluation to commits: a commit touching a protected path (retrieval config, injection templates and contracts, memory-use instructions, ...)
first runs the anchor questions plus a fixed small sample and compares them with the baseline, rejecting on an invalid bank, a failed anchor or a significant regression; a commit that touches no protected path passes without running anything.
The hook sample is `scripts/hooks/pre-commit-eval-gate.sh`; it is **never installed automatically**; copy it into `.git/hooks/` yourself if you want it.
With insufficient evidence it only warns by default; set `insufficient_evidence` to `block` to reject. The gate only makes sense once every anchor passes:
enabling it while the baseline has failing anchors rejects every change to a protected path.

## 8. Relation to other evaluations

- The knowledge-base side has its own golden questions and regression (inside the knowledge plane) and shares the same statistical functions.
- `benchmarks/` holds reproduction scripts for public benchmarks (PersonaMem-32K, LongMemEval-S). They are a different thing from this self-built evaluation: those look at general ability, this looks at whether your own memory helps.
- The utility loop (`host-adapter/utility-replay.py`) is another layer: it answers "did the memory we delivered make the result better". On the author's machine there are not yet enough samples; see the changelog.
