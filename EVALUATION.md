# How we evaluate *Interrupt or Wait?*

This page explains how we measure whether **when** a coding agent receives new or changed instructions affects its work. Every metric belongs to exactly one of the three questions in the proposal (section 3).

## Setup

| | |
|---|---|
| **Tasks** | 152 SWE-bench Lite issues, each rewritten as a conversation of 2–3 user messages (U0 → U1 → optional U2) whose final requirements match the original issue ([`swe_lite_dialogues/`](swe_lite_dialogues/README.md)). Update types: cumulative 12, clarification 36, revision 18, mixed 86. |
| **Conditions** | **Upfront**: the reconciled final task, all at once (no-interaction reference). **Interrupt**: U1 arrives right after the agent's first code edit, U2 two steps later (or earlier, if the agent submits first). **Wait**: each update arrives only after the agent submits. |
| **Interrupt variants** | Where in a step an interrupt lands. **Interrupt** delivers between steps: the command the model chose before the update has already run. Three variants use the same release rule but let the update arrive during the next model call: **cancel** (A) keeps the model's answer but does not run its commands (each gets a "not run" reply); **truncate** (B) cuts the answer at a fixed random point of its output tokens (reasoning, then text, then tool call) and keeps only the visible text before the cut; **live** (C) puts the rule on a clock (each step = the model's median step length in seconds) and really cuts the streamed call off when the update comes due, or delivers right after a running command. In B and C the update starts with "[The user interrupted your response.]". Run with `harness.batch --conditions cancel truncate live --live-step-seconds <s>`. |
| **Fork pair** | Interrupt and wait from one shared start, so the arms differ only in when the update arrives (in the main conditions, interrupt and wait are separate runs that can diverge before any update). The agent runs once on U0 until the step where interrupt's rule fires; until then an update arrives only on a submit, as in both conditions. The harness keeps the conversation and saves the container there (`podman commit`: the repo, scratch files, anything installed). Two arms continue from that state, each in a container started from the saved one: **fork_interrupt** gets the update at once; **fork_wait** finishes the current request and gets it on its next submit. If the run ends before the rule fires, the conditions never differ and that one run counts for both arms. The arms are scored as interrupt and wait. Run with `harness.batch --conditions fork_interrupt fork_wait`. |
| **Agent** | [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) with our delivery harness ([`harness/agents.py`](harness/agents.py)). The prompt wording is identical across conditions. Step limit 250, cost cap $3 per run. |
| **Model** | Claude Sonnet 5.5 (`claude-sonnet-5-5`), reasoning effort **medium**, adaptive thinking. |
| **Environment** | The official SWE-bench Docker image for each task, run with Podman. The harness records a code snapshot after every agent step. |
| **Scoring** | The official SWE-bench tests (`swebench==4.1.0`): the issue's target tests (FAIL_TO_PASS) and existing tests (PASS_TO_PASS). |

## Part 1: Do different ways of delivering instructions affect outcomes?

| Metric | Definition |
|---|---|
| Resolved | All target tests pass and no existing test breaks (official verdict). |
| Target tests passed | Share of the issue's FAIL_TO_PASS tests that pass. |
| Existing tests broken | Share of runs where any PASS_TO_PASS test fails, i.e. behavior that should have stayed unchanged was broken. |
| Requirements met | Final requirements whose mapped tests all pass, divided by requirements that have a test mapping. |
| Paired comparison | For each pair of conditions on the same tasks: tasks solved by both, by only one, or by neither. Exact McNemar test, and a paired bootstrap 95% CI on the difference in resolve rate. |

## Part 2: What are the differences in agent behavior?

| Metric | Definition |
|---|---|
| Cost | Steps, dollars, input/output tokens, agent time, number of submit rounds. |
| Code at update | Changed lines in the working tree at the moment each update arrived. |
| Obsolete work | Share of that code which the final version no longer contains. |
| Churn ratio | Lines changed summed over all steps ÷ lines changed in the final code (1 = written once, never revised). |
| Abandoned lines | Distinct lines written at some point that are not in the final code. |
| Reaction time | Steps from an update to the next code change, and to the next submit. Also: how often the code never changed after an update. |
| Scope | Patch files outside the files changed by the reference (gold) patch. |
| Early submits | Interrupt-condition updates that arrived on a submit before their scheduled step, i.e. delivered the way *wait* would deliver them. If this rate is high, interrupt and wait converge. |

"Changed lines" are the +/- lines of the diff against the base commit. Scratch files the agent created and left out of its patch (reproduction scripts, `patch.txt`) are not counted.

## Part 3: When do those differences arise?

The headline numbers of Parts 1 and 2 (resolve rate, steps, obsolete work) split by:

- **Update type**: cumulative / clarification / revision / mixed.
- **Number of messages**: 2 or 3.
- **Code written before the first update**: 0, 1–10, 11–50, >50 changed lines. This tests "updates that arrive before vs. after dependent code is written."

## Validity checks

- **Gold-patch check.** Before reading Part 1 numbers, score each task's reference patch; drop any task it does not resolve. (Only 3 of the 152 tasks had been checked when the dataset was handed over.)
- **Errors are not failures.** Runs that fail for infrastructure reasons (container, API) are excluded and rerun; unscored runs never count as failures. One exception: when the submitted patch does not apply, the scorer writes no report (`missing_report`), but its log says `Patch Apply Failed`. The report scores this as `patch_failed`, which is unresolved, as in SWE-bench. This happens, for example, when the agent cuts its own patch short with `cat patch.txt | head`.
- **Same tasks for every comparison.** All comparisons are paired by task, within one model and effort setting; each effort setting has its own output folder.
- **Scoring in chunks and rescoring.** The report merges every scorer job of a condition per task: the newest verdict wins, and a missing report never replaces a verdict. Before scoring, pull each task's image with `podman pull`, one at a time. Downloads that the scorer starts itself while other large downloads are running can end early, leaving "missing report" (seen in the pilot). The scorer keeps images that existed before it started.

## Pipeline

```bash
# 0. API key: paste into .env at the repo root (git-ignored, readable only by you)
#    ANTHROPIC_API_KEY=...

# 1. Run the agent (Podman instead of Docker)
export MSWEA_DOCKER_EXECUTABLE=podman
uv run python -m harness.swebench --condition upfront   --instances <ids...>
uv run python -m harness.swebench --condition interrupt --instances <ids...>
uv run python -m harness.swebench --condition wait      --instances <ids...>
#    -> runs/swebench/anthropic_claude-sonnet-5-5_effort-medium/<condition>/

# 2. Score with the official tests (needs a Docker-compatible socket)
uv venv .venv-eval --python 3.11
uv pip install --python .venv-eval/bin/python -r swe_lite_dialogues/requirements-eval.txt
podman system service --time=0 unix:///run/user/$(id -u)/podman.sock &
export DOCKER_HOST=unix:///run/user/$(id -u)/podman.sock
.venv-eval/bin/python swe_lite_dialogues/split_pilot/evaluate_benchmark.py prepare \
    --dataset swe_lite_dialogues/split_pilot/benchmark_output/basic_v34 \
    --predictions runs/swebench/<model folder>/<condition>/predictions.jsonl \
    --condition <full|interrupt|wait> --instance-ids <ids...> \
    --output runs/swebench/<model folder>/eval_<condition>_<timestamp> --python .venv-eval/bin/python
.venv-eval/bin/python swe_lite_dialogues/split_pilot/evaluate_benchmark.py run --job <that folder>

# 1+2 in one command: run, score per task, and stop starting tasks at a budget (resumes if restarted)
#    (with MSWEA_DOCKER_EXECUTABLE and DOCKER_HOST set as above; progress and spending go to <run folder>/progress.log)
uv run python -m harness.batch --model azure_ai/claude-sonnet-5-5 --interrupt-gap 2 --budget 100

# 3. Report (Parts 1-3)
uv run python -m harness.evaluate report       # -> runs/report/report.md, report.json, per_run.csv, per_update.csv
uv run python -m harness.evaluate gold         # gold-patch predictions for the validity check
```

## What each run records

- `<task>.traj.json`: every message the model received and sent (with thinking summaries, commands and their outputs), the raw API response of each call (tokens, cost, timestamp), when each user update arrived, every submitted patch, and a code snapshot after every step (full diff including binary files, so `git apply` rebuilds the exact working tree).
- `<task>.result.json`: outcome, steps, cost, rounds. Fork arms add `fork_step` (where the arms split), `start_cost` (the shared start, included in each arm's `cost`) and `billed` (the start counted once, for the budget).
- Fork arms: the trajectory holds the shared start's messages and snapshots followed by the arm's own, plus `harness.fork` (split step, time spent saving and restarting the container, and a check that the restored code matched). The start alone is in `fork/<task>.traj.json`.
- `<task>.manifest.json`: harness git commit and uncommitted files, package and scorer versions, dataset fingerprint, host, model settings, endpoint host (never keys), interrupt gap, and the exact container image digest.
- Scorer jobs (`eval_<condition>_*`): the applied patch, the test script, and the full test log for each task.

A rerun does not reproduce a run (the model is not deterministic), so these files are the record.

**Snapshot base.** Snapshots diff against the container's `HEAD`. Before 2026-12-13, a `git rev-parse HEAD` that timed out (overloaded Podman) silently fell back to the empty tree, so every snapshot held the whole repository and the "first edit" fired at step 1. The harness now retries and fails the run instead. Interrupt-type runs hit by this were moved to `runs/quarantine/snapshot-base-20261213/` and rerun. Upfront and wait runs do not depend on snapshots, so they keep their outcomes. Their trajectories are marked `snapshots_invalid`, and the report leaves their code metrics blank (the full original trajectory is kept beside them as `.traj.json.zst`).

## What this does not measure (yet)

- **Withdrawn requirements left in the code.** 101 of 152 conversations withdraw a requirement, and the original tests cannot detect it. This needs custom checks or an LLM judge.
- **How the agent reacts to an update** (redirects, ignores, restarts, merges). This needs a rubric, then manual or LLM labelling.
- **Intermediate rounds.** Only the final patch is scored. Most intermediate stages have no tests that define what "correct" means at that point.
- **The requirement-to-test mapping** comes from reading test code; it has not been executed.
- **Interrupting a running command.** In every interrupt variant a command that is already running finishes first.
- **Exact cost of a cut.** Truncate bills the whole call (a real cut would stop earlier); live estimates a cut call's cost from the prompt and the output it saw (hidden reasoning and caching are not counted).

## Plan

1. **Pilot:** the first 10 tasks × 3 conditions. Check the early-submit rate and interrupt timing, and measure the real cost per run.
2. **Main study:** all tasks that pass the gold check × 3 conditions, with repeated trials.
3. **Analysis:** the Part 1–3 report, plus the qualitative checks above.
