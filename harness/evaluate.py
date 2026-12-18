"""Evaluation for the three parts of the proposal (section 3). No model calls, no Docker.

    uv run python -m harness.evaluate report                               # runs/swebench -> runs/report
    uv run python -m harness.evaluate report --runs runs/swebench runs/trial2 --output runs/report
    uv run python -m harness.evaluate gold                                 # Part 1 scorer check with gold patches

Part 1 - Do different ways of delivering instructions affect outcomes?
    Resolved; target tests (FAIL_TO_PASS) passed; existing tests (PASS_TO_PASS) broken; final requirements met (a
    requirement is met when every original test the dataset maps it to passes); paired comparison of conditions on
    the same instances (exact McNemar test, paired bootstrap 95% CI). `gold` writes reference-patch predictions:
    tasks the scorer does not resolve with the gold patch should be dropped before Part 1 numbers are read.
Part 2 - What are the differences in agent behavior?
    Steps, cost, tokens, agent time, rounds; from the per-step code snapshots: code present when each update arrived
    and how much of it the final code dropped (obsolete work), total edit churn, lines written and later abandoned,
    steps until the code changed and until the next submit after an update, patch files outside the gold patch;
    early submits and undelivered updates; paired differences between conditions.
Part 3 - When do those differences arise?
    Part 1 and Part 2 headline metrics split by update type, number of messages, and changed lines present when the
    first update arrived.

`report` reads every <runs>/<model>/<condition>/ folder harness.swebench wrote: <iid>.result.json, <iid>.traj.json,
and the scorer's summary.json from every <runs>/<model>/eval_<condition>_*/ folder (or --summary
<model>/<condition>=<path>), merged per task: the newest verdict wins, and a missing report never replaces a verdict.
Without a summary, Part 1 columns stay empty. It writes report.md and report.json (one
section per part), per_run.csv and per_update.csv. Each --runs folder is one trial; comparisons stay within a trial
and model.

Changed lines are the +/- lines of the diff against the base commit, in every file the submitted patch touches plus
every pre-existing file edited at any step. Files the agent created and left out of its patch (reproduction scripts,
patch.txt) are not counted.
"""

import os

os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")

import argparse
import csv
import json
import math
import random
import shlex
import statistics
import time
from collections import Counter
from itertools import combinations
from pathlib import Path

from harness.agents import CONDITIONS
from harness.pieces import RELEASED
from harness.swebench import DATASET_DIR, OUTPUT, ROOT, SCORER, SCORER_CONDITION, load_records

SCORED = ("resolved", "test_failed", "empty_patch", "patch_failed")
"""Statuses that settle the outcome. missing_report and incomplete_or_invalid_report stay unscored. patch_failed is
ours: the scorer reports missing_report when the submitted patch does not apply (e.g. the agent cut it short with
`cat patch.txt | head`), but its log says so, and SWE-bench counts such a patch as unresolved."""
PATCH_APPLY_FAILED = ">>>>> Patch Apply Failed"
CODE_BINS = ((0, "0"), (10, "1-10"), (50, "11-50"), (math.inf, ">50"))
"""Changed lines present when the first update arrived (Part 3)."""

RUN_COLUMNS = [
    "trial", "model", "condition", "instance_id", "repo", "category", "n_messages", "exit_status", "error",
    # Part 1
    "score_status", "resolved", "f2p_passed", "f2p_total", "p2p_failed", "p2p_total", "requirements_met",
    "requirements_mapped",
    # Part 2
    "steps", "cost", "rounds", "prompt_tokens", "completion_tokens", "agent_seconds", "updates_delivered",
    "updates_undelivered", "early_submits", "first_edit_step", "final_lines", "edit_volume", "churn_ratio",
    "abandoned_lines", "patch_lines", "patch_files", "gold_files", "extra_files", "missed_gold_files",
    # Part 3 (with category and n_messages above)
    "lines_at_first_update",
]
UPDATE_COLUMNS = [
    "trial", "model", "condition", "instance_id", "category", "n_messages", "piece_id", "trigger", "step",
    "early_submit", "lines_at_update", "obsolete_lines", "obsolete_fraction", "steps_to_first_change",
    "steps_to_next_submit", "resolved",
]


# Inputs


def load_sources(dataset_dir: Path = DATASET_DIR) -> dict[str, dict]:
    """Original SWE-bench rows (gold patch, FAIL_TO_PASS, PASS_TO_PASS). Evaluator-only."""
    rows = {}
    for line in (Path(dataset_dir) / "evaluation_sources.jsonl").read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["instance_id"]] = row
    return rows


def as_list(value) -> list[str]:
    """FAIL_TO_PASS / PASS_TO_PASS are stored as JSON strings."""
    return json.loads(value) if isinstance(value, str) else list(value)


def summaries_for(model_dir: Path, condition: str) -> list[Path]:
    """Every scorer job for this condition, oldest first (folder names end in a sortable timestamp)."""
    return sorted(model_dir.glob(f"eval_{condition}_*/summary.json"))


def discover(roots: list[Path], overrides: dict[str, Path] | None = None) -> list[dict]:
    """One run set per <root>/<model>/<condition>/ folder."""
    overrides = overrides or {}
    run_sets = []
    for root in roots:
        for model_dir in sorted(p for p in Path(root).iterdir() if p.is_dir()):
            for condition in CONDITIONS:
                run_dir = model_dir / condition
                if run_dir.is_dir():
                    override = overrides.get(f"{model_dir.name}/{condition}")
                    run_sets.append({"trial": str(root), "model": model_dir.name, "condition": condition,
                                     "run_dir": run_dir,
                                     "summaries": [override] if override else summaries_for(model_dir, condition)})
    return run_sets


def patch_did_not_apply(job: Path, iid: str) -> bool:
    """The scorer job's own log for this task says the patch could not be applied."""
    return any(PATCH_APPLY_FAILED in log.read_text(errors="replace")
               for log in Path(job).glob(f"logs/run_evaluation/*/*/{iid}/run_instance.log"))


def load_summaries(paths: list[Path], condition: str) -> dict[str, dict]:
    """Scorer tasks by instance id, merged over jobs in order: a newer verdict (resolved, test_failed, empty_patch,
    patch_failed) replaces an older one, but an unscored entry (missing or invalid report) never replaces a verdict.
    This lets a condition be scored in chunks and lets a rescore fill gaps. The scorer calls the upfront condition
    `full`."""
    merged: dict[str, dict] = {}
    for path in paths:
        summary = json.loads(Path(path).read_text())
        if summary.get("condition") != SCORER_CONDITION[condition]:
            raise ValueError(f"{path} scores condition {summary.get('condition')!r}; "
                             f"the {condition} runs need {SCORER_CONDITION[condition]!r}")
        for task in summary["tasks"]:
            if task["status"] == "missing_report" and patch_did_not_apply(Path(path).parent, task["instance_id"]):
                task = {**task, "status": "patch_failed", "resolved": False}
            previous = merged.get(task["instance_id"])
            if task["status"] in SCORED or previous is None or previous["status"] not in SCORED:
                merged[task["instance_id"]] = task
    return merged


# Diffs


def parse_diff(diff: str) -> dict[str, dict]:
    """{path: {"new": file created by the agent, "lines": Counter of (sign, text)}} from a git diff."""
    files, current, in_hunk = {}, None, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current = files.setdefault(line.split(" b/", 1)[-1], {"new": False, "lines": Counter()})
            in_hunk = False
        elif current is None:
            continue
        elif not in_hunk:  # header: index, mode, ---/+++ lines
            current["new"] |= line.startswith("new file mode")
            in_hunk = line.startswith("@@")
        elif line.startswith(("+", "-")):  # inside a hunk, "+++ x" is an added line "++ x", not a header
            current["lines"][(line[0], line[1:])] += 1
    return files


def lines_in(files: dict[str, dict], scope: set[str]) -> Counter:
    out = Counter()
    for path, info in files.items():
        if path in scope:
            for (sign, text), n in info["lines"].items():
                out[(path, sign, text)] += n
    return out


def size(lines: Counter) -> int:
    return sum(lines.values())


# Per run


def outcome(task: dict | None, record: dict, source: dict) -> dict:
    """Part 1 columns from one scorer task. Unscored runs keep None, not False."""
    out = dict.fromkeys(["score_status", "resolved", "f2p_passed", "f2p_total", "p2p_failed", "p2p_total",
                         "requirements_met"])
    mapping = record["evaluation"].get("requirement_to_original_tests") or {}
    mapped = [mapping[r] for r in record["final_requirement_ids"] if mapping.get(r)]
    out["requirements_mapped"] = len(mapped)
    if task is None:
        return out
    out["score_status"] = task["status"]
    if task["status"] not in SCORED:
        return out
    out["resolved"] = bool(task["resolved"])
    if task["status"] in ("empty_patch", "patch_failed"):  # tests never ran; the base fails its target tests
        out.update(f2p_passed=0, f2p_total=len(as_list(source["FAIL_TO_PASS"])),
                   requirements_met=0 if mapped else None)
        return out
    tests = task["tests_status"]
    passed = set(tests["FAIL_TO_PASS"]["success"])
    out.update(
        f2p_passed=len(passed),
        f2p_total=len(passed) + len(tests["FAIL_TO_PASS"]["failure"]),
        p2p_failed=len(tests["PASS_TO_PASS"]["failure"]),
        p2p_total=len(tests["PASS_TO_PASS"]["success"]) + len(tests["PASS_TO_PASS"]["failure"]),
        requirements_met=sum(all(t in passed for t in group) for group in mapped) if mapped else None,
    )
    return out


def snapshot_metrics(harness: dict, patch_files: list[str]) -> dict:
    """Part 2 code metrics from the per-step snapshots. Each update gets its own row.

    A run whose snapshots were dropped as invalid (`snapshots_invalid`, e.g. diffed against the empty tree) keeps its
    updates, with every code metric unknown (None) rather than zero."""
    if harness.get("snapshots_invalid"):
        submit_steps = [r["step"] for r in harness.get("rounds") or []]
        updates = [{"piece_id": d["piece_id"], "trigger": d["trigger"], "step": d["step"],
                    "early_submit": d["early_submit"], "lines_at_update": None, "obsolete_lines": None,
                    "obsolete_fraction": None, "steps_to_first_change": None,
                    "steps_to_next_submit": next((s - d["step"] for s in submit_steps if s > d["step"]), None)}
                   for d in harness.get("deliveries") or [] if d["status"] == "delivered" and d["trigger"] != "opening"]
        return {"final_lines": None, "edit_volume": None, "churn_ratio": None, "abandoned_lines": None,
                "lines_at_first_update": None, "updates": updates}
    snaps = harness.get("snapshots") or []
    parsed = [parse_diff(s["diff"]) for s in snaps]
    scope = set(patch_files) | {path for files in parsed for path, info in files.items() if not info["new"]}
    states = [lines_in(files, scope) for files in parsed]
    final = states[-1] if states else Counter()
    volume, previous, ever = 0, Counter(), set()
    for state in states:
        volume += size(state - previous) + size(previous - state)
        ever |= set(state)
        previous = state
    by_step = {snap["step"]: state for snap, state in zip(snaps, states)}
    submit_steps = [r["step"] for r in harness.get("rounds") or []]

    updates = []
    for d in harness.get("deliveries") or []:
        if d["status"] != "delivered" or d["trigger"] == "opening":
            continue
        at = by_step.get(d["snapshot_step"], Counter())
        changed = [s["step"] for s, state in zip(snaps, states) if s["step"] > d["step"] and state != at]
        later_submits = [step for step in submit_steps if step > d["step"]]
        obsolete = size(at - final)
        updates.append({
            "piece_id": d["piece_id"], "trigger": d["trigger"], "step": d["step"], "early_submit": d["early_submit"],
            "lines_at_update": size(at), "obsolete_lines": obsolete,
            "obsolete_fraction": obsolete / size(at) if size(at) else None,
            "steps_to_first_change": changed[0] - d["step"] if changed else None,
            "steps_to_next_submit": later_submits[0] - d["step"] if later_submits else None,
        })
    return {
        "final_lines": size(final),
        "edit_volume": volume,
        "churn_ratio": volume / size(final) if size(final) else None,
        "abandoned_lines": len(ever - set(final)),
        "lines_at_first_update": updates[0]["lines_at_update"] if updates else None,
        "updates": updates,
    }


def token_usage(messages: list[dict]) -> tuple[int | None, int | None]:
    """Summed from the API responses mini-swe-agent keeps on each assistant message."""
    prompt = completion = 0
    found = False
    for message in messages:
        extra = message.get("extra") or {}
        # a truncated call's answer is kept beside the conversation, under cut_answer
        response = extra.get("response") or (extra.get("cut_answer") or {}).get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if isinstance(usage, dict):
            found = True
            prompt += usage.get("prompt_tokens") or 0
            completion += usage.get("completion_tokens") or 0
    return (prompt, completion) if found else (None, None)


def run_row(base: dict, result: dict, traj: dict, task: dict | None, record: dict, source: dict
            ) -> tuple[dict, list[dict]]:
    harness = traj["harness"]
    patch = parse_diff(result.get("model_patch") or "")
    gold = parse_diff(source["patch"])
    code = snapshot_metrics(harness, list(patch))
    deliveries = harness.get("deliveries") or []
    snaps = harness.get("snapshots") or []
    prompt_tokens, completion_tokens = token_usage(traj.get("messages") or [])
    agent_seconds = None
    if snaps and deliveries:
        fork = harness.get("fork") or {}
        paused = fork["resumed_t"] - fork["t"] if fork.get("resumed_t") else 0  # saving and restarting the container
        agent_seconds = round(snaps[-1]["t"] - deliveries[0]["t"] - harness.get("snapshot_seconds", 0) - paused, 1)
    row = {
        **base,
        **outcome(task, record, source),
        "steps": result.get("steps"),
        "cost": result.get("cost"),
        "rounds": result.get("rounds"),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "agent_seconds": agent_seconds,
        "updates_delivered": len(code["updates"]),
        "updates_undelivered": sum(d["status"] == "undelivered" for d in deliveries),
        "early_submits": sum(u["early_submit"] for u in code["updates"]),
        "first_edit_step": harness.get("first_edit_step"),
        "final_lines": code["final_lines"],
        "edit_volume": code["edit_volume"],
        "churn_ratio": code["churn_ratio"],
        "abandoned_lines": code["abandoned_lines"],
        "patch_lines": sum(size(info["lines"]) for info in patch.values()),
        "patch_files": sorted(patch),
        "gold_files": sorted(gold),
        "extra_files": sorted(set(patch) - set(gold)),
        "missed_gold_files": sorted(set(gold) - set(patch)),
        "lines_at_first_update": code["lines_at_first_update"],
    }
    keep = ("trial", "model", "condition", "instance_id", "category", "n_messages")
    updates = [{**{k: base[k] for k in keep}, **u, "resolved": row["resolved"]} for u in code["updates"]]
    return row, updates


def collect(run_sets: list[dict], records: dict[str, dict], sources: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    runs, updates = [], []
    for run_set in run_sets:
        tasks = load_summaries(run_set["summaries"], run_set["condition"])
        for path in sorted(run_set["run_dir"].glob("*.result.json")):
            result = json.loads(path.read_text())
            iid = result["instance_id"]
            if iid not in records:
                raise ValueError(f"{path}: {iid} is not in the dataset")
            record = records[iid]
            base = {**dict.fromkeys(RUN_COLUMNS), "trial": run_set["trial"], "model": run_set["model"],
                    "condition": run_set["condition"], "instance_id": iid, "repo": record["source"]["repo"],
                    "category": record["trajectory_type"], "n_messages": len(record["messages"]),
                    "exit_status": result.get("exit_status"), "error": "error" in result}
            traj_path = path.with_name(f"{iid}.traj.json")
            if base["error"] or not traj_path.exists():  # harness/infra failure: rerun, don't score
                base["error"] = True
                runs.append(base)
                continue
            row, run_updates = run_row(base, result, json.loads(traj_path.read_text()), tasks.get(iid), record,
                                       sources[iid])
            runs.append(row)
            updates.extend(run_updates)
    return runs, updates


# Aggregates


def mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


def rate(flags) -> float | None:
    flags = [f for f in flags if f is not None]
    return sum(map(bool, flags)) / len(flags) if flags else None


def run_key(row: dict) -> tuple:
    return row["trial"], row["model"], row["condition"], row["instance_id"]


def code_bin(lines: int) -> str:
    return next(label for upper, label in CODE_BINS if lines <= upper)


def ok_rows(rows: list[dict]) -> list[dict]:
    """Errored runs (Docker, API, ...) are reruns, not results."""
    return [r for r in rows if not r["error"]]


def part1_outcomes(rows: list[dict]) -> dict:
    ok = ok_rows(rows)
    scored = [r for r in ok if r["resolved"] is not None]
    with_reqs = [r for r in ok if r["requirements_met"] is not None]
    mapped = sum(r["requirements_mapped"] for r in with_reqs)
    return {
        "runs": len(ok),
        "errors": len(rows) - len(ok),
        "scored": len(scored),
        "resolved": sum(r["resolved"] for r in scored),
        "resolve_rate": rate([r["resolved"] for r in scored]),
        "f2p_pass_fraction": mean([r["f2p_passed"] / r["f2p_total"] if r["f2p_total"] else None for r in ok]),
        "p2p_break_rate": rate([r["p2p_failed"] > 0 if r["p2p_failed"] is not None else None for r in ok]),
        "requirements_met_rate": sum(r["requirements_met"] for r in with_reqs) / mapped if mapped else None,
    }


def part2_behavior(rows: list[dict], updates_by_run: dict[tuple, list[dict]]) -> dict:
    ok = ok_rows(rows)
    updates = [u for r in ok for u in updates_by_run.get(run_key(r), [])]
    return {
        "runs": len(ok),
        "steps": mean([r["steps"] for r in ok]),
        "cost": mean([r["cost"] for r in ok]),
        "prompt_tokens": mean([r["prompt_tokens"] for r in ok]),
        "completion_tokens": mean([r["completion_tokens"] for r in ok]),
        "agent_seconds": mean([r["agent_seconds"] for r in ok]),
        "rounds": mean([r["rounds"] for r in ok]),
        "patch_lines": mean([r["patch_lines"] for r in ok]),
        "churn_ratio": mean([r["churn_ratio"] for r in ok]),
        "abandoned_lines": mean([r["abandoned_lines"] for r in ok]),
        "extra_file_rate": rate([bool(r["extra_files"]) if r["patch_files"] else None for r in ok]),
        "missed_gold_file_rate": rate([bool(r["missed_gold_files"]) if r["patch_files"] else None for r in ok]),
        "updates": len(updates),
        "undelivered": sum(r["updates_undelivered"] or 0 for r in ok),
        "early_submit_rate": rate([u["early_submit"] for u in updates if u["condition"] in RELEASED]),
        "lines_at_update": mean([u["lines_at_update"] for u in updates]),
        "obsolete_fraction": mean([u["obsolete_fraction"] for u in updates]),
        "steps_to_first_change": mean([u["steps_to_first_change"] for u in updates]),
        "no_change_after_update_rate": rate([u["steps_to_first_change"] is None for u in updates]),
        "steps_to_next_submit": mean([u["steps_to_next_submit"] for u in updates]),
    }


def part3_cell(rows: list[dict], updates_by_run: dict[tuple, list[dict]]) -> dict:
    """Headline Part 1 and Part 2 metrics for one subgroup."""
    p1, p2 = part1_outcomes(rows), part2_behavior(rows, updates_by_run)
    return {"runs": p1["runs"], "scored": p1["scored"], "resolve_rate": p1["resolve_rate"],
            "p2p_break_rate": p1["p2p_break_rate"], "steps": p2["steps"], "cost": p2["cost"],
            "obsolete_fraction": p2["obsolete_fraction"], "churn_ratio": p2["churn_ratio"]}


def split(rows: list[dict], updates_by_run: dict, key, order: list[str] | None = None) -> dict[str, dict]:
    """Part 3 subgroups. Errored runs are counted once, in Part 1, not as empty subgroups here."""
    groups: dict[str, list[dict]] = {}
    for row in ok_rows(rows):
        groups.setdefault(key(row), []).append(row)
    labels = [k for k in order if k in groups] if order else sorted(groups)
    return {label: part3_cell(groups[label], updates_by_run) for label in labels}


def mcnemar_exact(only_a: int, only_b: int) -> float:
    """Two-sided exact McNemar p-value: binomial test on the discordant pairs."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(only_a, only_b) + 1)) / 2**n
    return min(1.0, 2 * tail)


def bootstrap_ci(diffs: list[float], reps: int = 2000, seed: int = 0) -> list[float] | None:
    """Percentile 95% CI of the mean paired difference, resampling instances."""
    if not diffs or reps < 1:
        return None
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(diffs, k=len(diffs))) for _ in range(reps))
    return [means[int(0.025 * reps)], means[max(int(0.975 * reps) - 1, 0)]]


def condition_pairs(rows: list[dict]):
    """(a, b, {iid: row} for a, {iid: row} for b, shared iids) for every pair of conditions present."""
    by_condition: dict[str, dict[str, dict]] = {}
    for row in ok_rows(rows):
        by_condition.setdefault(row["condition"], {})[row["instance_id"]] = row
    for a, b in combinations([c for c in CONDITIONS if c in by_condition], 2):
        yield a, b, by_condition[a], by_condition[b], sorted(by_condition[a].keys() & by_condition[b].keys())


def part1_paired(rows: list[dict], reps: int = 2000) -> list[dict]:
    """Resolved on the same instances: discordant counts, McNemar p, bootstrap CI of the rate difference."""
    out = []
    for a, b, rows_a, rows_b, shared in condition_pairs(rows):
        pairs = [(rows_a[i]["resolved"], rows_b[i]["resolved"]) for i in shared
                 if rows_a[i]["resolved"] is not None and rows_b[i]["resolved"] is not None]
        diffs = [int(x) - int(y) for x, y in pairs]
        only_a, only_b = sum(d == 1 for d in diffs), sum(d == -1 for d in diffs)
        out.append({
            "a": a, "b": b, "instances": len(shared), "scored": len(pairs),
            "both": sum(x and y for x, y in pairs), "only_a": only_a, "only_b": only_b,
            "neither": sum(not x and not y for x, y in pairs),
            "rate_a": rate([x for x, _ in pairs]), "rate_b": rate([y for _, y in pairs]),
            "difference": mean(diffs), "ci95": bootstrap_ci(diffs, reps),
            "mcnemar_p": mcnemar_exact(only_a, only_b) if pairs else None,
        })
    return out


PAIRED_BEHAVIOR = {"steps": "steps", "cost": "cost ($)", "prompt_tokens": "tokens in",
                   "abandoned_lines": "abandoned lines"}


def part2_paired(rows: list[dict], reps: int = 2000) -> list[dict]:
    """Mean per-instance difference (a - b) in cost and work, with bootstrap CIs."""
    out = []
    for a, b, rows_a, rows_b, shared in condition_pairs(rows):
        entry = {"a": a, "b": b, "instances": len(shared)}
        for field in PAIRED_BEHAVIOR:
            diffs = [rows_a[i][field] - rows_b[i][field] for i in shared
                     if rows_a[i][field] is not None and rows_b[i][field] is not None]
            entry[field] = {"n": len(diffs), "difference": mean(diffs), "ci95": bootstrap_ci(diffs, reps)}
        out.append(entry)
    return out


def build_report(runs: list[dict], updates: list[dict], run_sets: list[dict], *, reps: int = 2000) -> dict:
    updates_by_run: dict[tuple, list[dict]] = {}
    for update in updates:
        updates_by_run.setdefault(run_key(update), []).append(update)
    bins = [label for _, label in CODE_BINS]
    groups = []
    for trial, model in dict.fromkeys((s["trial"], s["model"]) for s in run_sets):
        group_rows = [r for r in runs if (r["trial"], r["model"]) == (trial, model)]
        conditions = [s["condition"] for s in run_sets if (s["trial"], s["model"]) == (trial, model)]
        rows_of = {c: [r for r in group_rows if r["condition"] == c] for c in conditions}
        groups.append({
            "trial": trial,
            "model": model,
            "part1_outcomes": {
                "by_condition": {c: part1_outcomes(rows_of[c]) for c in conditions},
                "paired": part1_paired(group_rows, reps),
            },
            "part2_behavior": {
                "by_condition": {c: part2_behavior(rows_of[c], updates_by_run) for c in conditions},
                "paired": part2_paired(group_rows, reps),
            },
            "part3_when": {
                "by_update_type": {c: split(rows_of[c], updates_by_run, lambda r: r["category"]) for c in conditions},
                "by_messages": {c: split(rows_of[c], updates_by_run, lambda r: str(r["n_messages"]))
                                for c in conditions},
                "by_code_at_first_update": {
                    c: split([r for r in rows_of[c] if r["lines_at_first_update"] is not None], updates_by_run,
                             lambda r: code_bin(r["lines_at_first_update"]), bins)
                    for c in conditions if c != "upfront"},
            },
        })
    inputs = [{"trial": s["trial"], "model": s["model"], "condition": s["condition"], "run_dir": str(s["run_dir"]),
               "summaries": [str(p) for p in s["summaries"]],
               "results": sum(1 for r in runs if (r["trial"], r["model"], r["condition"]) ==
                              (s["trial"], s["model"], s["condition"]))} for s in run_sets]
    return {"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "inputs": inputs, "groups": groups}


# Output


def fmt(value, kind: str = "") -> str:
    if value is None:
        return "–"
    if kind == "%":
        return f"{100 * value:.1f}%"
    if kind == "pts":
        return f"{100 * value:+.1f} pts"
    if kind == "int":
        return f"{value:,.0f}"
    if kind == "$":
        return f"${value:.2f}"
    if kind == "+":
        return f"{value:+.2f}"
    return f"{value:.2f}" if isinstance(value, float) else str(value)


def ci(interval: list[float] | None, kind: str) -> str:
    return f"[{fmt(interval[0], kind)}, {fmt(interval[1], kind)}]" if interval else "–"


def table(headers: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers),
            *("| " + " | ".join(row) + " |" for row in rows), ""]


def rate_cell(cell: dict | None) -> str:
    if not cell:
        return ""
    return f"{fmt(cell['resolve_rate'], '%')} ({cell['scored']}/{cell['runs']})"


def when_cell(cell: dict | None) -> str:
    if not cell:
        return ""
    obsolete = f", {fmt(cell['obsolete_fraction'], '%')} obsolete" if cell["obsolete_fraction"] is not None else ""
    return f"{rate_cell(cell)}, {fmt(cell['steps'])} steps{obsolete}"


def markdown(report: dict) -> str:
    out = ["# Interrupt or Wait? Evaluation", "", f"Generated {report['generated']}.", "", "## Inputs", ""]
    out += table(["trial", "model", "condition", "results", "scorer jobs"],
                 [[i["trial"], i["model"], i["condition"], str(i["results"]),
                   str(len(i["summaries"])) if i["summaries"] else "none (Part 1 blank)"] for i in report["inputs"]])
    for group in report["groups"]:
        out += [f"# {group['model']} · {group['trial']}", ""]

        p1 = group["part1_outcomes"]
        out += ["## Part 1 · Do different ways of delivering instructions affect outcomes?", ""]
        out += table(
            ["condition", "runs", "errors", "resolved", "target tests passed", "existing tests broken",
             "requirements met"],
            [[c, str(s["runs"]), str(s["errors"]), rate_cell(s), fmt(s["f2p_pass_fraction"], "%"),
              fmt(s["p2p_break_rate"], "%"), fmt(s["requirements_met_rate"], "%")]
             for c, s in p1["by_condition"].items()])
        if p1["paired"]:
            out += ["Paired on the same instances:", ""]
            out += table(
                ["A vs B", "scored", "both", "only A", "only B", "A − B", "95% CI", "McNemar p"],
                [[f"{p['a']} vs {p['b']}", str(p["scored"]), str(p["both"]), str(p["only_a"]), str(p["only_b"]),
                  fmt(p["difference"], "pts"), ci(p["ci95"], "pts"), fmt(p["mcnemar_p"])] for p in p1["paired"]])

        p2 = group["part2_behavior"]
        out += ["## Part 2 · What are the differences in agent behavior?", "", "Cost and code:", ""]
        out += table(
            ["condition", "steps", "cost", "tokens in", "tokens out", "agent min", "rounds", "patch lines",
             "churn ratio", "abandoned lines", "patch outside gold files"],
            [[c, fmt(s["steps"]), fmt(s["cost"], "$"), fmt(s["prompt_tokens"], "int"),
              fmt(s["completion_tokens"], "int"),
              fmt(s["agent_seconds"] / 60 if s["agent_seconds"] is not None else None), fmt(s["rounds"]),
              fmt(s["patch_lines"]), fmt(s["churn_ratio"]), fmt(s["abandoned_lines"]), fmt(s["extra_file_rate"], "%")]
             for c, s in p2["by_condition"].items()])
        updated = {c: s for c, s in p2["by_condition"].items() if c != "upfront"}
        if updated:
            out += ["Responses to updates:", ""]
            out += table(
                ["condition", "updates", "undelivered", "early submit", "lines at update", "obsolete share",
                 "steps to first change", "no change after", "steps to next submit"],
                [[c, str(s["updates"]), str(s["undelivered"]), fmt(s["early_submit_rate"], "%"),
                  fmt(s["lines_at_update"]), fmt(s["obsolete_fraction"], "%"), fmt(s["steps_to_first_change"]),
                  fmt(s["no_change_after_update_rate"], "%"), fmt(s["steps_to_next_submit"])]
                 for c, s in updated.items()])
        if p2["paired"]:
            out += ["Paired on the same instances (mean A − B, 95% CI):", ""]

            def diff_cell(entry):
                return "–" if entry["difference"] is None else f"{fmt(entry['difference'], '+')} {ci(entry['ci95'], '+')}"

            out += table(
                ["A vs B", "instances", *PAIRED_BEHAVIOR.values()],
                [[f"{p['a']} vs {p['b']}", str(p["instances"]), *(diff_cell(p[f]) for f in PAIRED_BEHAVIOR)]
                 for p in p2["paired"]])

        p3 = group["part3_when"]
        out += ["## Part 3 · When do those differences arise?", "",
                "Cells: resolved (scored/runs), mean steps, obsolete share of code present at updates.", ""]
        for title, field, order in (("update type", "by_update_type", None), ("messages", "by_messages", None),
                                    ("lines at first update", "by_code_at_first_update",
                                     [label for _, label in CODE_BINS])):
            by_condition = p3[field]
            if not by_condition:
                continue
            labels = list(dict.fromkeys(k for cells in by_condition.values() for k in cells))
            if order:
                labels = [label for label in order if label in labels]
            out += [f"By {title}:", ""]
            out += table([title, *by_condition],
                         [[label, *(when_cell(cells.get(label)) for cells in by_condition.values())]
                          for label in labels])
    out += [
        "## Definitions", "",
        "- Resolved: the official scorer's verdict, shown as rate (scored/runs). Errored runs are left out; unscored "
        "runs (no summary, missing or invalid report) are not counted as failures.",
        "- Target tests passed: mean share of FAIL_TO_PASS tests passing. Existing tests broken: share of runs with "
        "any PASS_TO_PASS failure.",
        "- Requirements met: final requirements whose mapped tests all pass, over requirements with a mapping. The "
        "mapping comes from reading test code; it was not executed.",
        "- Changed lines: +/- lines of the diff against the base commit, in files the submitted patch touches or "
        "pre-existing files edited at any step. Churn ratio: changed lines summed over steps / changed lines at the "
        "end (1 = written once, never revised). Abandoned lines: distinct changed lines not in the final code.",
        "- Obsolete share: share of the changed lines present when an update arrived that the final code dropped.",
        "- Early submit: interrupt updates released by a submit before the scheduled step, i.e. delivered the way "
        "wait delivers them.",
        "- Paired comparisons: exact McNemar test on discordant instances; 95% CIs from a paired bootstrap.",
        "",
    ]
    return "\n".join(out)


def write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ";".join(v) if isinstance(v, list) else v for k, v in row.items()})


def report(roots: list[Path], output: Path, *, dataset_dir: Path = DATASET_DIR,
           overrides: dict[str, Path] | None = None, reps: int = 2000) -> dict:
    run_sets = discover(roots, overrides)
    if not run_sets:
        raise SystemExit(f"no <model>/<condition>/ run folders under {', '.join(map(str, roots))}")
    runs, updates = collect(run_sets, load_records(dataset_dir), load_sources(dataset_dir))
    result = build_report(runs, updates, run_sets, reps=reps)
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output / "per_run.csv", runs, RUN_COLUMNS)
    write_csv(output / "per_update.csv", updates, UPDATE_COLUMNS)
    (output / "report.json").write_text(json.dumps(result, indent=2))
    (output / "report.md").write_text(markdown(result))
    return result


# Part 1 scorer check


def write_gold(output: Path, ids: list[str] | None = None, dataset_dir: Path = DATASET_DIR) -> tuple[Path, list[str]]:
    """predictions.jsonl with each task's reference patch. Every task should come back resolved."""
    sources = load_sources(dataset_dir)
    ids = sorted(ids or sources)
    unknown = [i for i in ids if i not in sources]
    if unknown:
        raise ValueError(f"not in the dataset: {unknown}")
    output.mkdir(parents=True, exist_ok=True)
    path = output / "predictions.jsonl"
    path.write_text("".join(json.dumps({"instance_id": i, "model_name_or_path": "gold",
                                        "model_patch": sources[i]["patch"]}) + "\n" for i in ids))
    return path, ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    rep = sub.add_parser("report", help="Evaluate harness runs (Parts 1-3)")
    rep.add_argument("--runs", type=Path, nargs="+", default=[OUTPUT], help="One folder per trial (default runs/swebench)")
    rep.add_argument("--summary", action="append", default=[], metavar="MODEL/CONDITION=PATH",
                     help="Scorer summary.json for one run set, instead of the newest eval_<condition>_* folder")
    rep.add_argument("--dataset", type=Path, default=DATASET_DIR)
    rep.add_argument("--output", type=Path, default=ROOT / "runs/report")
    rep.add_argument("--bootstrap", type=int, default=2000, help="Bootstrap resamples for paired CIs")
    gold = sub.add_parser("gold", help="Write gold-patch predictions to check the Part 1 scorer")
    gold.add_argument("--instances", nargs="+", help="Default: all tasks")
    gold.add_argument("--dataset", type=Path, default=DATASET_DIR)
    gold.add_argument("--output", type=Path, default=ROOT / "runs/gold")
    args = parser.parse_args()

    rel = lambda p: os.path.relpath(Path(p).resolve())  # noqa: E731
    if args.command == "gold":
        predictions, ids = write_gold(args.output, args.instances, args.dataset)
        job = args.output / f"eval_gold_{time.strftime('%Y%m%d-%H%M%S')}"
        cmd = ["python3", rel(SCORER), "prepare", "--dataset", rel(args.dataset), "--predictions", rel(predictions),
               "--condition", "full", "--output", rel(job)] + (["--instance-ids", *ids] if args.instances else [])
        print(f"{len(ids)} gold predictions: {rel(predictions)}\nscore with (then `run --job` and `summarize --job`):")
        print(shlex.join(cmd))
        return

    overrides = {}
    for item in args.summary:
        key, sep, path = item.partition("=")
        if not sep or key.count("/") != 1:
            parser.error(f"--summary takes MODEL/CONDITION=PATH, got {item!r}")
        overrides[key] = Path(path)
    result = report(args.runs, args.output, dataset_dir=args.dataset, overrides=overrides, reps=args.bootstrap)
    for group in result["groups"]:
        print(f"{group['model']} · {group['trial']}")
        for condition, s in group["part1_outcomes"]["by_condition"].items():
            b = group["part2_behavior"]["by_condition"][condition]
            print(f"  {condition:9} runs={s['runs']} errors={s['errors']} resolved={rate_cell(s)} "
                  f"steps={fmt(b['steps'])} cost={fmt(b['cost'], '$')}")
    print(f"report: {rel(args.output / 'report.md')}")


if __name__ == "__main__":
    main()
