"""harness.batch bookkeeping: spending, resume state, and the budget gate. No Docker, API key or scorer."""

import json

from harness import batch, swebench

IID = "django__django-12983"


def result(folder, condition, iid=IID, cost=0.05, error=False):
    path = folder / condition / f"{iid}.result.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"instance_id": iid, "cost": cost, **({"error": "boom"} if error else {})}))


def summary(folder, condition, status, stamp="20261129-000000", iid=IID):
    job = folder / f"eval_{condition}_{stamp}_{iid}"
    job.mkdir(parents=True)
    task = {"instance_id": iid, "status": status, "resolved": status == "resolved"}
    (job / "summary.json").write_text(json.dumps({"condition": swebench.SCORER_CONDITION[condition], "tasks": [task]}))


def test_run_folder_matches_harness_swebench(tmp_path):
    config = swebench.load_config(model_name="azure_ai/claude-sonnet-5-5")
    assert batch.run_folder(tmp_path, config) == tmp_path / "azure_ai_claude-sonnet-5-5_effort-medium"


def test_interleaved_thinking_sends_the_header_and_gets_its_own_folder(tmp_path):
    config = swebench.load_config(model_name="azure_ai/claude-haiku-4-5", effort="medium", interleaved_thinking=True)
    assert config["model"]["model_kwargs"]["extra_headers"] == {"anthropic-beta": "interleaved-thinking-2025-05-14"}
    assert batch.run_folder(tmp_path, config) == tmp_path / "azure_ai_claude-haiku-4-5_effort-medium_interleaved"
    plain = swebench.load_config(model_name="azure_ai/claude-haiku-4-5", effort="medium")
    assert "extra_headers" not in plain["model"]["model_kwargs"]
    assert batch.run_folder(tmp_path, plain) == tmp_path / "azure_ai_claude-haiku-4-5_effort-medium"


def test_spent_counts_every_run_including_errors(tmp_path):
    result(tmp_path, "upfront", cost=0.02)
    result(tmp_path, "wait", cost=0.05)
    result(tmp_path, "interrupt", cost=0.01, error=True)
    assert round(batch.spent(tmp_path), 4) == 0.08


def test_spent_counts_a_fork_pairs_shared_start_once(tmp_path):
    for condition, cost, billed in (("fork_interrupt", 0.05, 0.05), ("fork_wait", 0.07, 0.05)):  # start cost 0.02
        path = tmp_path / condition / f"{IID}.result.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"instance_id": IID, "cost": cost, "billed": billed}))
    assert round(batch.spent(tmp_path), 4) == 0.10


def test_fork_arms_run_as_one_unit_and_are_scored_separately(tmp_path):
    assert batch.run_units(["upfront", "fork_interrupt", "fork_wait"]) == ["upfront", "fork"]
    assert batch.run_units(["fork_wait"]) == ["fork"]
    conditions = ("interrupt", "wait", "fork_interrupt", "fork_wait")
    for condition in conditions:
        result(tmp_path, condition)
    summary(tmp_path, "fork_wait", "resolved")
    summary(tmp_path, "fork_interrupt", "test_failed")
    state = batch.task_state(tmp_path, IID, conditions)  # eval_fork_wait_* is not read as a wait job, and so on
    assert {c: s["verdict"] for c, s in state.items()} == {"interrupt": None, "wait": None,
                                                           "fork_interrupt": "test_failed", "fork_wait": "resolved"}


def test_task_is_done_only_when_every_condition_ran_and_has_a_verdict(tmp_path):
    for condition in batch.CONDITIONS:
        result(tmp_path, condition)
    state = batch.task_state(tmp_path, IID)
    assert not batch.is_done(state) and all(s["ran"] and s["verdict"] is None for s in state.values())

    summary(tmp_path, "upfront", "resolved")
    summary(tmp_path, "interrupt", "test_failed")
    summary(tmp_path, "wait", "missing_report")  # unscored: still to do
    assert not batch.is_done(batch.task_state(tmp_path, IID))
    summary(tmp_path, "wait", "resolved", stamp="20261129-010000")
    assert batch.is_done(batch.task_state(tmp_path, IID))

    result(tmp_path, "wait", error=True)  # an infrastructure error means the run must be redone
    assert not batch.task_state(tmp_path, IID)["wait"]["ran"]


def test_budget_gate_stops_new_tasks(tmp_path):
    processed, cost = [], {"total": 0.0}

    def process(iid):
        processed.append(iid)
        cost["total"] += 4.0

    skipped = batch.run_queue([f"t{i}" for i in range(10)], process, lambda: cost["total"] >= 10, workers=1)
    assert processed == ["t0", "t1", "t2"] and skipped == [f"t{i}" for i in range(3, 10)]


def test_queue_runs_everything_under_budget(tmp_path):
    processed = []
    skipped = batch.run_queue(list("abcde"), processed.append, lambda: False, workers=2)
    assert sorted(processed) == list("abcde") and skipped == []


def fake_container_cli(tmp_path, exec_output):
    """A docker/podman stand-in: `run` prints a container id, `exec` prints exec_output, `rm` succeeds."""
    script = tmp_path / "fake-podman"
    script.write_text("#!/bin/sh\ncase \"$1\" in\n  run) echo abc123 ;;\n"
                      f"  exec) printf '%b\\n' {json.dumps(exec_output)} ;;\n  *) ;;\nesac\n")
    script.chmod(0o755)
    return str(script)


def test_setup_check_accepts_exact_output(tmp_path):
    cli = fake_container_cli(tmp_path, f"{batch.SUBMIT_PROBE}\nsecond")
    assert batch.exec_output_is_clean(cli, "image")[0] is True


def test_setup_check_rejects_warnings_before_the_output(tmp_path):
    """The failure seen on Slurm nodes: podman warnings ahead of every command's output."""
    polluted = f'time="..." level=warning msg="The cgroupv2 manager is set to systemd"\n{batch.SUBMIT_PROBE}\nsecond'
    clean, output = batch.exec_output_is_clean(fake_container_cli(tmp_path, polluted), "image")
    assert clean is False and "level=warning" in output
