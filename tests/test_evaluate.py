"""harness.evaluate on scripted runs and hand-written scorer summaries. No Docker or API key.

The scripts make the Part 2 numbers known in advance: the agent writes `a = 1`, an update arrives, and the agent
replaces it with `a = 2`, so the line present at the first update is obsolete and churn is 3 lines for 1 kept.
"""

import json
import sys

import pytest

from minisweagent.environments.local import LocalEnvironment

from harness import evaluate, swebench, toy

RECORDS = swebench.load_records()
SOURCES = evaluate.load_sources()
THREE = "django__django-12983"  # slugify: U0 -> U1 -> U2, no requirement-to-test mapping
MAPPED = "astropy__astropy-12907"  # r1 -> two FAIL_TO_PASS tests
MODEL = "scripted"
SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT && cat patch.txt"
PATCH = "git diff -- calc.py > patch.txt"
WRITE = f"echo 'a = 1' >> calc.py && {PATCH}"
REPLACE = f"sed -i 's/a = 1/a = 2/' calc.py && {PATCH}"
LOOK = "cat calc.py"

SCRIPTS = {
    "upfront": [("Work.", f"echo 'a = 2' >> calc.py && {PATCH}"), ("Submit.", SUBMIT)],
    # U1 arrives on the submit at step 2, U2 on the submit at step 4
    "wait": [("U0", WRITE), ("Submit.", SUBMIT), ("U1", REPLACE), ("Submit.", SUBMIT), ("U2", LOOK), ("Submit.", SUBMIT)],
    # gap 2: U1 after the first edit (step 2), U2 two steps later (step 4)
    "interrupt": [("Look.", LOOK), ("U0", WRITE), ("U1", REPLACE), ("Look.", LOOK), ("Submit.", SUBMIT)],
}


def run(tmp_path, condition):
    repo = toy.make_repo(tmp_path / f"repo-{condition}")
    return swebench.run_one(
        RECORDS[THREE],
        condition,
        swebench.load_config(cost_limit=0),
        tmp_path / "runs" / MODEL / condition,
        interrupt_gap=2,
        make_env=lambda record, cfg: LocalEnvironment(cwd=str(repo)),
        make_model=lambda: toy.scripted_model(SCRIPTS[condition]),
    )


def write_summary(tmp_path, condition, status, f2p_fail=(), p2p_fail=(), scorer_condition=None,
                  stamp="20261112-000000"):
    f2p = evaluate.as_list(SOURCES[THREE]["FAIL_TO_PASS"])
    p2p = evaluate.as_list(SOURCES[THREE]["PASS_TO_PASS"])
    tests = {
        "FAIL_TO_PASS": {"success": [t for t in f2p if t not in f2p_fail], "failure": list(f2p_fail)},
        "PASS_TO_PASS": {"success": [t for t in p2p if t not in p2p_fail], "failure": list(p2p_fail)},
    }
    task = {"instance_id": THREE, "status": status, "resolved": status == "resolved", "tests_status": tests}
    folder = tmp_path / "runs" / MODEL / f"eval_{condition}_{stamp}"
    folder.mkdir(parents=True)
    summary = {"condition": scorer_condition or swebench.SCORER_CONDITION[condition], "tasks": [task]}
    (folder / "summary.json").write_text(json.dumps(summary))


@pytest.fixture
def three_conditions(tmp_path):
    for condition in SCRIPTS:
        assert run(tmp_path, condition)["exit_status"] == "Submitted"
    write_summary(tmp_path, "upfront", "resolved")
    write_summary(tmp_path, "wait", "resolved")
    f2p = evaluate.as_list(SOURCES[THREE]["FAIL_TO_PASS"])
    p2p = evaluate.as_list(SOURCES[THREE]["PASS_TO_PASS"])
    write_summary(tmp_path, "interrupt", "test_failed", f2p_fail=f2p[:1], p2p_fail=p2p[:1])
    return tmp_path


def by(rows, **match):
    return [r for r in rows if all(r[k] == v for k, v in match.items())]


# Diffs


def test_parse_diff_separates_headers_from_content_and_marks_new_files():
    diff = (
        "diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n keep\n-old\n"
        "+++ counter\n"  # the added line "++ counter", inside a hunk
        "diff --git a/new.py b/new.py\nnew file mode 100644\nindex 0000000..3\n--- /dev/null\n+++ b/new.py\n"
        "@@ -0,0 +1 @@\n+print(1)\n"
    )
    files = evaluate.parse_diff(diff)
    assert files["x.py"]["new"] is False
    assert dict(files["x.py"]["lines"]) == {("-", "old"): 1, ("+", "++ counter"): 1}
    assert files["new.py"]["new"] is True and dict(files["new.py"]["lines"]) == {("+", "print(1)"): 1}


# Part 1


def test_outcome_scores_requirements_through_their_mapped_tests():
    record, source = RECORDS[MAPPED], SOURCES[MAPPED]
    tests = record["evaluation"]["requirement_to_original_tests"]["r1"]
    f2p = evaluate.as_list(source["FAIL_TO_PASS"])

    def task(failing):
        return {"status": "test_failed" if failing else "resolved", "resolved": not failing, "tests_status": {
            "FAIL_TO_PASS": {"success": [t for t in f2p if t not in failing], "failure": failing},
            "PASS_TO_PASS": {"success": [], "failure": []}}}

    assert evaluate.outcome(task([]), record, source)["requirements_met"] == 1
    assert evaluate.outcome(task([tests[0]]), record, source)["requirements_met"] == 0
    assert evaluate.outcome(task([]), record, source)["requirements_mapped"] == 1


def test_outcome_keeps_unscored_runs_out_of_the_denominator():
    record, source = RECORDS[MAPPED], SOURCES[MAPPED]
    assert evaluate.outcome(None, record, source)["resolved"] is None
    assert evaluate.outcome({"status": "missing_report", "resolved": False}, record, source)["resolved"] is None
    empty = evaluate.outcome({"status": "empty_patch", "resolved": False}, record, source)
    assert empty["resolved"] is False and empty["f2p_passed"] == 0 and empty["requirements_met"] == 0


def test_mcnemar_and_bootstrap():
    assert evaluate.mcnemar_exact(0, 5) == pytest.approx(0.0625)
    assert evaluate.mcnemar_exact(3, 3) == 1.0 and evaluate.mcnemar_exact(0, 0) == 1.0
    diffs = [1] * 8 + [0] * 12
    low, high = evaluate.bootstrap_ci(diffs, reps=500)
    assert low <= 0.4 <= high and evaluate.bootstrap_ci(diffs, reps=500) == [low, high]  # seeded
    assert evaluate.bootstrap_ci([]) is None


def test_gold_predictions_are_accepted_by_the_scorer(tmp_path, monkeypatch):
    predictions, ids = evaluate.write_gold(tmp_path / "gold", [THREE])
    row = json.loads(predictions.read_text())
    assert ids == [THREE] and row["model_patch"] == SOURCES[THREE]["patch"]
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # leave the checksummed dataset folder untouched
    monkeypatch.syspath_prepend(str(swebench.SCORER.parent))
    import evaluate_benchmark

    job = evaluate_benchmark.prepare(swebench.DATASET_DIR, predictions, "full", tmp_path / "job", [THREE])
    assert job["condition"] == "full" and job["model"] == "gold"


# Part 2


def test_snapshot_metrics_track_obsolete_work_and_churn(three_conditions):
    runs, updates = evaluate.collect(evaluate.discover([three_conditions / "runs"]), RECORDS, SOURCES)

    wait = by(runs, condition="wait")[0]
    assert (wait["final_lines"], wait["edit_volume"], wait["churn_ratio"], wait["abandoned_lines"]) == (1, 3, 3.0, 1)
    assert wait["patch_files"] == ["calc.py"] and wait["patch_lines"] == 1  # patch.txt is not counted
    assert wait["extra_files"] == ["calc.py"] and wait["missed_gold_files"] == ["django/utils/text.py"]
    assert wait["rounds"] == 3 and wait["updates_delivered"] == 2 and wait["lines_at_first_update"] == 1
    u1, u2 = by(updates, condition="wait")
    assert (u1["piece_id"], u1["step"], u1["obsolete_lines"], u1["obsolete_fraction"]) == ("U1", 2, 1, 1.0)
    assert (u1["steps_to_first_change"], u1["steps_to_next_submit"]) == (1, 2)
    assert (u2["piece_id"], u2["obsolete_fraction"], u2["steps_to_first_change"]) == ("U2", 0.0, None)

    interrupt = by(updates, condition="interrupt")
    assert [(u["piece_id"], u["step"], u["early_submit"]) for u in interrupt] == [("U1", 2, False), ("U2", 4, False)]
    assert [u["steps_to_next_submit"] for u in interrupt] == [3, 1]

    upfront = by(runs, condition="upfront")[0]
    assert (upfront["churn_ratio"], upfront["abandoned_lines"], upfront["lines_at_first_update"]) == (1.0, 0, None)
    assert by(updates, condition="upfront") == []


def test_invalid_snapshots_leave_code_metrics_unknown_but_keep_the_outcome_and_updates(three_conditions):
    path = three_conditions / "runs" / MODEL / "wait" / f"{THREE}.traj.json"
    traj = json.loads(path.read_text())
    traj["harness"] |= {"snapshots": [], "snapshots_invalid": "diffed against the empty tree"}
    path.write_text(json.dumps(traj))
    runs, updates = evaluate.collect(evaluate.discover([three_conditions / "runs"]), RECORDS, SOURCES)

    wait = by(runs, condition="wait")[0]
    assert not wait["error"] and wait["resolved"] is True and wait["updates_delivered"] == 2
    assert [wait[k] for k in ("final_lines", "edit_volume", "churn_ratio", "abandoned_lines")] == [None] * 4
    u1, u2 = by(updates, condition="wait")
    assert (u1["piece_id"], u1["step"], u1["steps_to_next_submit"]) == ("U1", 2, 2)
    assert (u1["lines_at_update"], u1["obsolete_fraction"], u1["steps_to_first_change"]) == (None, None, None)


# Report: Parts 1-3


def test_report_has_one_section_per_part(three_conditions):
    tmp_path = three_conditions
    # an infrastructure failure in the wait folder: counted as an error, not as a failed task
    other = next(i for i in RECORDS if i != THREE)
    swebench.run_one(RECORDS[other], "wait", swebench.load_config(), tmp_path / "runs" / MODEL / "wait",
                     make_env=lambda record, config: (_ for _ in ()).throw(RuntimeError("no Docker")))

    result = evaluate.report([tmp_path / "runs"], tmp_path / "report", reps=200)
    (group,) = result["groups"]
    assert set(group) == {"trial", "model", "part1_outcomes", "part2_behavior", "part3_when"}

    p1 = group["part1_outcomes"]["by_condition"]
    assert (p1["wait"]["runs"], p1["wait"]["errors"], p1["wait"]["resolve_rate"]) == (1, 1, 1.0)
    assert (p1["interrupt"]["resolve_rate"], p1["interrupt"]["f2p_pass_fraction"], p1["interrupt"]["p2p_break_rate"]) \
        == (0.0, 0.0, 1.0)
    assert p1["upfront"]["requirements_met_rate"] is None  # slugify has no requirement-to-test mapping
    paired = {(p["a"], p["b"]): p for p in group["part1_outcomes"]["paired"]}
    assert set(paired) == {("upfront", "interrupt"), ("upfront", "wait"), ("interrupt", "wait")}
    assert (paired[("interrupt", "wait")]["only_b"], paired[("interrupt", "wait")]["difference"]) == (1, -1.0)

    p2 = group["part2_behavior"]["by_condition"]
    assert p2["wait"]["obsolete_fraction"] == 0.5 and p2["interrupt"]["early_submit_rate"] == 0.0
    assert p2["upfront"]["updates"] == 0 and p2["wait"]["churn_ratio"] == 3.0
    steps = {(p["a"], p["b"]): p["steps"]["difference"] for p in group["part2_behavior"]["paired"]}
    assert steps[("interrupt", "wait")] == 5 - 6

    p3 = group["part3_when"]
    assert set(p3["by_update_type"]["wait"]) == {RECORDS[THREE]["trajectory_type"]}
    assert set(p3["by_messages"]["interrupt"]) == {"3"}
    assert set(p3["by_code_at_first_update"]) == {"interrupt", "wait"}
    assert p3["by_code_at_first_update"]["wait"]["1-10"]["resolve_rate"] == 1.0

    md = (tmp_path / "report" / "report.md").read_text()
    assert md.index("## Part 1") < md.index("## Part 2") < md.index("## Part 3")
    csv_lines = (tmp_path / "report" / "per_run.csv").read_text().splitlines()
    assert len(csv_lines) == 1 + 4 and csv_lines[0].startswith("trial,model,condition,instance_id")
    assert len((tmp_path / "report" / "per_update.csv").read_text().splitlines()) == 1 + 4


def test_summary_for_the_wrong_condition_is_rejected(tmp_path):
    run(tmp_path, "wait")
    write_summary(tmp_path, "wait", "resolved", scorer_condition="full")
    with pytest.raises(ValueError, match="'wait'"):
        evaluate.report([tmp_path / "runs"], tmp_path / "report")


def test_report_without_scorer_summary_leaves_part1_blank(tmp_path):
    run(tmp_path, "wait")
    result = evaluate.report([tmp_path / "runs"], tmp_path / "report", reps=10)
    p1 = result["groups"][0]["part1_outcomes"]["by_condition"]["wait"]
    assert (p1["runs"], p1["scored"], p1["resolve_rate"]) == (1, 0, None)
    assert result["groups"][0]["part2_behavior"]["by_condition"]["wait"]["steps"] == 6


def test_scorer_jobs_merge_per_task(tmp_path):
    """A rescore fills a missing report; a later missing report never erases a verdict."""
    run(tmp_path, "wait")
    write_summary(tmp_path, "wait", "missing_report", stamp="20261112-000000")
    write_summary(tmp_path, "wait", "resolved", stamp="20261112-010000")
    write_summary(tmp_path, "wait", "missing_report", stamp="20261112-020000")
    runs, _ = evaluate.collect(evaluate.discover([tmp_path / "runs"]), RECORDS, SOURCES)
    assert (runs[0]["score_status"], runs[0]["resolved"]) == ("resolved", True)
    write_summary(tmp_path, "wait", "test_failed", stamp="20261112-030000")  # newest verdict wins
    runs, _ = evaluate.collect(evaluate.discover([tmp_path / "runs"]), RECORDS, SOURCES)
    assert (runs[0]["score_status"], runs[0]["resolved"]) == ("test_failed", False)


def test_a_patch_that_does_not_apply_is_a_failure_not_a_gap(tmp_path):
    """The scorer reports missing_report for a malformed patch (e.g. the agent submitted `cat patch.txt | head`);
    its log says the patch did not apply, which SWE-bench counts as unresolved."""
    run(tmp_path, "wait")
    write_summary(tmp_path, "wait", "missing_report")
    job = tmp_path / "runs" / MODEL / "eval_wait_20261112-000000"
    log = job / "logs/run_evaluation/split-wait-x" / MODEL / THREE / "run_instance.log"
    log.parent.mkdir(parents=True)
    log.write_text("Some other error\n")  # an unexplained missing report stays unscored
    runs, _ = evaluate.collect(evaluate.discover([tmp_path / "runs"]), RECORDS, SOURCES)
    assert (runs[0]["score_status"], runs[0]["resolved"]) == ("missing_report", None)
    log.write_text(">>>>> Patch Apply Failed:\npatch: **** unexpected end of file in patch\n")
    runs, _ = evaluate.collect(evaluate.discover([tmp_path / "runs"]), RECORDS, SOURCES)
    assert (runs[0]["score_status"], runs[0]["resolved"], runs[0]["f2p_passed"]) == ("patch_failed", False, 0)
