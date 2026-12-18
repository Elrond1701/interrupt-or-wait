"""harness.swebench: dataset conversion, scripted end-to-end runs, and scorer-compatible predictions.

No Docker or API key: the environment is a local git repo and the model is scripted.
"""

import json
import shutil
import subprocess
import sys
import threading
import uuid

import pytest

from minisweagent.environments.local import LocalEnvironment

from harness import swebench, toy

RECORDS = swebench.load_records()
THREE = "django__django-12983"  # slugify: U0 -> U1 -> U2
SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT && cat patch.txt"  # as in interactive_swebench.yaml


def edit(n: int) -> str:
    return f"echo 'x = {n}' >> calc.py && git diff -- calc.py > patch.txt"


def run(tmp_path, condition, script, **kwargs):
    repo = toy.make_repo(tmp_path / "repo")
    config = swebench.load_config(cost_limit=0)  # the scripted model bills $1/call; 0 = no limit, as in test_harness
    return swebench.run_one(
        RECORDS[THREE],
        condition,
        config,
        tmp_path / "out",
        make_env=lambda record, cfg: LocalEnvironment(cwd=str(repo)),
        make_model=lambda: toy.scripted_model(script),
        **kwargs,
    )


def trajectory(tmp_path) -> dict:
    return json.loads((tmp_path / "out" / f"{THREE}.traj.json").read_text())


# Conversion


def test_dataset_has_152_conversations():
    assert len(RECORDS) == 152


@pytest.mark.parametrize("condition", ["upfront", "interrupt", "wait"])
def test_every_conversation_converts(condition):
    for record in RECORDS.values():
        pieces = swebench.to_pieces(record, condition).pieces
        if condition == "upfront":
            assert [p.text for p in pieces] == [record["full_prompt"]]
        else:
            assert [p.text for p in pieces] == [m["content"] for m in record["messages"]]


def test_interrupt_releases_are_staggered():
    pieces = swebench.to_pieces(RECORDS[THREE], "interrupt", interrupt_gap=4).pieces
    assert [p.release.label if p.release else None for p in pieces] == [
        None,
        "after_first_edit+0",
        "after_first_edit+4",
    ]
    with pytest.raises(ValueError):
        swebench.to_pieces(RECORDS[THREE], "interrupt", interrupt_gap=0)


# Scripted runs


def test_upfront_sends_only_the_reconciled_final_task(tmp_path):
    result = run(tmp_path, "upfront", [("Work.", edit(1)), ("Submit.", SUBMIT)])
    assert result["exit_status"] == "Submitted"
    assert result["delivered"] == ["full"] and result["rounds"] == 1
    opening = trajectory(tmp_path)["messages"][1]["content"]
    assert RECORDS[THREE]["full_prompt"] in opening
    assert RECORDS[THREE]["messages"][0]["content"] not in opening  # no withdrawn U0/U1 requirements


def test_wait_delivers_each_message_after_a_submit(tmp_path):
    script = [("U0", edit(1)), ("Submit.", SUBMIT), ("U1", edit(2)), ("Submit.", SUBMIT), ("U2", edit(3)),
              ("Submit.", SUBMIT)]
    result = run(tmp_path, "wait", script)
    assert result["exit_status"] == "Submitted"
    assert result["delivered"] == ["U0", "U1", "U2"] and result["rounds"] == 3
    assert "+x = 1" in result["model_patch"] and "+x = 3" in result["model_patch"]  # the final round's patch
    assert [d["trigger"] for d in trajectory(tmp_path)["harness"]["deliveries"]] == ["opening", "on_submit",
                                                                                      "on_submit"]


def test_interrupt_releases_after_first_edit_then_gap(tmp_path):
    script = [("Look.", "cat calc.py"), ("Edit.", edit(1)), ("Edit.", edit(2)), ("Edit.", edit(3)),
              ("Submit.", SUBMIT)]
    result = run(tmp_path, "interrupt", script, interrupt_gap=2)
    assert result["exit_status"] == "Submitted" and result["rounds"] == 1
    deliveries = trajectory(tmp_path)["harness"]["deliveries"]
    assert [(d["piece_id"], d["step"]) for d in deliveries] == [("U0", 0), ("U1", 2), ("U2", 4)]


def test_errors_are_recorded_and_left_out_of_predictions(tmp_path):
    def no_docker(record, config):
        raise RuntimeError("Cannot connect to the Docker daemon")

    result = swebench.run_one(RECORDS[THREE], "wait", swebench.load_config(), tmp_path, make_env=no_docker)
    assert result["exit_status"] == "RuntimeError" and "Docker daemon" in result["error"]
    assert not swebench.finished(tmp_path, THREE)
    assert swebench.write_predictions(tmp_path, "m")[1] == []


def test_predictions_are_accepted_by_the_scorer(tmp_path, monkeypatch):
    run(tmp_path, "wait", [("U0", edit(1)), ("Submit.", SUBMIT), ("U1", edit(2)), ("Submit.", SUBMIT),
                           ("U2", edit(3)), ("Submit.", SUBMIT)])
    predictions, ids = swebench.write_predictions(tmp_path / "out", "anthropic/claude-sonnet-4-5-20250929")
    assert ids == [THREE]
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # leave Sihong's checksummed folder untouched
    monkeypatch.syspath_prepend(str(swebench.SCORER.parent))
    import evaluate_benchmark

    job = evaluate_benchmark.prepare(swebench.DATASET_DIR, predictions, "wait", tmp_path / "job", [THREE])
    assert [t["instance_id"] for t in job["tasks"]] == [THREE] and job["condition"] == "wait"


def test_keys_come_from_the_project_env_file(tmp_path, monkeypatch):
    keys = tmp_path / ".env"
    keys.write_text("# comment\nANTHROPIC_API_KEY=\nOPENAI_API_KEY=from-file\nDEEPSEEK_API_KEY=from-file\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-env")
    swebench.load_keys(keys)
    assert "ANTHROPIC_API_KEY" not in swebench.os.environ  # blank entry: not set to ""
    assert swebench.os.environ["OPENAI_API_KEY"] == "from-file"
    assert swebench.os.environ["DEEPSEEK_API_KEY"] == "from-env"  # the environment wins
    monkeypatch.delenv("OPENAI_API_KEY")  # load_keys wrote it directly; don't leak into other tests


def test_container_executable_follows_mini_swe_agent_setting(monkeypatch):
    monkeypatch.delenv("MSWEA_DOCKER_EXECUTABLE", raising=False)
    assert swebench.load_config()["environment"]["executable"] == "docker"
    monkeypatch.setenv("MSWEA_DOCKER_EXECUTABLE", "podman")
    assert swebench.load_config()["environment"]["executable"] == "podman"


def test_effort_is_part_of_the_run_label():
    config = swebench.load_config()
    assert config["model"]["model_kwargs"]["reasoning_effort"] == "medium"
    assert swebench.run_label(config) == "anthropic/claude-sonnet-5-5_effort-medium"
    assert swebench.run_label(swebench.load_config(effort="high")).endswith("_effort-high")


def test_each_provider_names_its_missing_settings(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "AZURE_AI_API_BASE", "AZURE_AI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert swebench.missing_keys("anthropic/claude-sonnet-5-5") == ["ANTHROPIC_API_KEY"]
    assert swebench.missing_keys("azure_ai/claude-sonnet-5-5") == ["AZURE_AI_API_BASE", "AZURE_AI_API_KEY"]
    monkeypatch.setenv("AZURE_AI_API_BASE", "https://example.services.ai.azure.com/anthropic")
    monkeypatch.setenv("AZURE_AI_API_KEY", "x")
    assert swebench.missing_keys("azure_ai/claude-sonnet-5-5") == []
    assert swebench.missing_keys("ollama_chat/some-model") == []


def test_foundry_openai_endpoint_needs_its_base_and_records_only_the_host(monkeypatch):
    """Without OPENAI_API_BASE litellm would send the Foundry key to api.openai.com, so the base is required."""
    for name in ("OPENAI_API_BASE", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert swebench.missing_keys("openai/DeepSeek-V4.1-Flash-1017") == ["OPENAI_API_BASE", "OPENAI_API_KEY"]
    monkeypatch.setenv("OPENAI_API_BASE", "https://example.services.ai.azure.com/openai/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    assert swebench.missing_keys("openai/DeepSeek-V4.1-Flash-1017") == []
    assert swebench.provider_endpoint("openai/DeepSeek-V4.1-Flash-1017") == "example.services.ai.azure.com"


def test_vllm_models_switch_thinking_instead_of_effort(monkeypatch):
    """Qwen on vLLM: thinking on/off through the chat template, no effort level, no price, and its own endpoint."""
    config = swebench.load_config(model_name="hosted_vllm/Qwen3.5-9B")
    kwargs = config["model"]["model_kwargs"]
    assert "reasoning_effort" not in kwargs  # the config's medium would mislabel the run
    assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert config["model"]["cost_tracking"] == "ignore_errors"
    assert swebench.run_label(config) == "hosted_vllm/Qwen3.5-9B_thinking-on"
    off = swebench.load_config(model_name="hosted_vllm/Qwen3.5-9B", thinking=False)
    assert swebench.run_label(off) == "hosted_vllm/Qwen3.5-9B_thinking-off"
    with pytest.raises(ValueError):
        swebench.load_config(model_name="hosted_vllm/Qwen3.5-9B", effort="low")
    with pytest.raises(ValueError):
        swebench.load_config(model_name="openai/DeepSeek-V4.1-Flash-1017", thinking=True)
    monkeypatch.delenv("HOSTED_VLLM_API_BASE", raising=False)
    assert swebench.missing_keys("hosted_vllm/Qwen3.5-9B") == ["HOSTED_VLLM_API_BASE"]
    monkeypatch.setenv("HOSTED_VLLM_API_BASE", "http://tron02.example:8000/v1")
    assert swebench.missing_keys("hosted_vllm/Qwen3.5-9B") == []
    assert swebench.provider_endpoint("hosted_vllm/Qwen3.5-9B") == "tron02.example:8000"


def test_outgrowing_the_context_is_a_model_limit_not_an_error(tmp_path):
    """Like the step limit: scored (empty patch) and not rerun as an infrastructure error."""
    import litellm

    class Overflowing(type(toy.scripted_model([("t", "echo hi")]))):
        def query(self, *args, **kwargs):
            raise litellm.exceptions.ContextWindowExceededError(message="too long", model="m", llm_provider="hosted_vllm")

    repo = toy.make_repo(tmp_path / "repo")
    result = swebench.run_one(RECORDS[THREE], "wait", swebench.load_config(cost_limit=0), tmp_path / "out",
                              make_env=lambda record, cfg: LocalEnvironment(cwd=str(repo)),
                              make_model=lambda: Overflowing(outputs=[], cost_per_call=0.0))
    assert result["exit_status"] == "ContextWindowExceeded" and "error" not in result
    assert swebench.finished(tmp_path / "out", THREE)


def test_foundry_deepseek_has_a_price_for_cost_tracking():
    import litellm
    config = swebench.load_config(model_name="openai/DeepSeek-V4.1-Flash-1017", effort="low")
    registry = json.loads(open(config["model"]["litellm_model_registry"]).read())
    litellm.utils.register_model(registry)
    prompt, completion = litellm.cost_per_token(model="openai/DeepSeek-V4.1-Flash-1017", prompt_tokens=1_000_000,
                                                completion_tokens=1_000_000)
    assert round(prompt, 2) == 0.30 and round(completion, 2) == 1.20
    assert swebench.run_label(config) == "openai/DeepSeek-V4.1-Flash-1017_effort-low"


def test_each_run_writes_a_manifest_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    run(tmp_path, "wait", [("U0", edit(1)), ("Submit.", SUBMIT), ("U1", edit(2)), ("Submit.", SUBMIT),
                           ("U2", edit(3)), ("Submit.", SUBMIT)])
    text = (tmp_path / "out" / f"{THREE}.manifest.json").read_text()
    manifest = json.loads(text)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=swebench.ROOT, capture_output=True, text=True).stdout
    assert manifest["harness_commit"] == head.strip()
    assert manifest["packages"]["litellm"] and manifest["packages"]["mini-swe-agent"]
    assert manifest["scorer"] == "swebench==4.1.0" and len(manifest["dataset_manifest_sha256"]) == 64
    assert manifest["model_kwargs"]["reasoning_effort"] == "medium" and manifest["endpoint"] == "api.anthropic.com"
    assert manifest["container"] is None  # local environment: no image
    assert "sk-ant-test-secret" not in text


def test_image_identity_records_id_and_digest(tmp_path):
    fake = tmp_path / "fake-docker"
    fake.write_text('#!/bin/sh\necho \'sha256:abc ["docker.io/swebench/x@sha256:def"]\'\n')
    fake.chmod(0o755)
    assert swebench.image_identity("swebench/x:latest", str(fake)) == {
        "image": "swebench/x:latest", "id": "sha256:abc", "repo_digests": ["docker.io/swebench/x@sha256:def"]}
    broken = tmp_path / "broken-docker"
    broken.write_text("#!/bin/sh\necho 'no such image' >&2\nexit 1\n")
    broken.chmod(0o755)
    assert swebench.image_identity("x", str(broken)) == {"image": "x", "error": "no such image"}


def fake_puller(tmp_path, failures: int, message: str) -> tuple[str, object]:
    """`pull` fails `failures` times with `message`, then succeeds; `image inspect` succeeds once pulled."""
    state = tmp_path / "pulls"
    script = tmp_path / "fake-podman"
    script.write_text(f"""#!/bin/sh
n=$(cat {state} 2>/dev/null || echo 0)
case "$1" in
  image) [ -f {state}.done ] && exit 0 || exit 1 ;;
  pull) n=$((n+1)); echo $n > {state}
        if [ $n -le {failures} ]; then echo "Error: {message}" >&2; exit 125; fi
        touch {state}.done ;;
esac
""")
    script.chmod(0o755)
    return str(script), lambda: int(state.read_text())


def test_rate_limited_pulls_wait_and_retry(tmp_path):
    """Docker Hub's shared anonymous limit: keep retrying until the quota frees up."""
    cli, pulls = fake_puller(tmp_path, 4, "reading manifest: toomanyrequests: You have reached your pull rate limit")
    swebench.pull_image("img", cli, retry_seconds=0, max_wait=60)
    assert pulls() == 5


def test_other_pull_failures_give_up_with_the_cli_message(tmp_path):
    cli, pulls = fake_puller(tmp_path, 99, "manifest unknown")
    with pytest.raises(RuntimeError, match="failed after 3 attempts: Error: manifest unknown"):
        swebench.pull_image("img", cli, retry_seconds=0, max_wait=60)
    assert pulls() == 3


def test_foundry_endpoint_is_recorded_as_host_only(monkeypatch):
    monkeypatch.setenv("AZURE_AI_API_BASE", "https://my-resource.services.ai.azure.com/anthropic")
    assert swebench.provider_endpoint("azure_ai/claude-sonnet-5-5") == "my-resource.services.ai.azure.com"
    monkeypatch.delenv("AZURE_AI_API_BASE")
    assert swebench.provider_endpoint("azure_ai/claude-sonnet-5-5") is None


def test_every_condition_has_a_scorer_condition_and_the_interrupt_variants_get_release_rules():
    from harness.agents import CONDITIONS
    from harness.pieces import RELEASED
    assert set(swebench.SCORER_CONDITION) == set(CONDITIONS)
    record = next(iter(swebench.load_records().values()))
    for condition in RELEASED:
        pieces = swebench.to_pieces(record, condition, 2)
        assert [p.release.plus_steps for p in pieces.pieces[1:]] == [2 * k for k in range(len(pieces.pieces) - 1)]


# Fork pair


class LocalFork:
    """Stands in for ContainerFork: saving copies the repo; each arm starts in its own copy of the saved one."""

    def __init__(self, root, fail_first_start=False):
        self.root, self.fail, self.lock, self.dropped = root, fail_first_start, threading.Lock(), []

    def save(self, env, name):
        saved = self.root / f"saved-{uuid.uuid4().hex[:6]}"
        shutil.copytree(env.config.cwd, saved)
        return str(saved)

    def identity(self, image):
        return {"image": image}

    def start(self, image, record):
        with self.lock:
            fail, self.fail = self.fail, False
        if fail:
            raise RuntimeError("container did not start")
        arm = self.root / f"arm-{uuid.uuid4().hex[:6]}"
        shutil.copytree(image, arm)
        return LocalEnvironment(cwd=str(arm))

    def drop(self, image):
        self.dropped.append(image)


PAIR = {
    "fork": [("Look.", "cat calc.py"), ("Edit.", edit(1))],  # U1 comes due after the first edit (step 2)
    "fork_interrupt": [("U1.", edit(2)), ("Edit.", edit(3)), ("Submit.", SUBMIT)],  # U2 due 2 steps after the edit
    "fork_wait": [("Submit.", SUBMIT), ("U1.", edit(2)), ("Submit.", SUBMIT), ("U2.", edit(3)), ("Submit.", SUBMIT)],
}


def run_pair(tmp_path, scripts, forker=None):
    repo = toy.make_repo(tmp_path / "repo")
    forker = forker or LocalFork(tmp_path)
    results = swebench.run_fork(RECORDS[THREE], swebench.load_config(cost_limit=0), tmp_path / "out",
                                make_env=lambda record, cfg: LocalEnvironment(cwd=str(repo)),
                                make_model=lambda role: toy.scripted_model(scripts[role]), forker=forker,
                                interrupt_gap=2)
    return results, forker


def arm_trajectory(tmp_path, arm) -> dict:
    return json.loads((tmp_path / "out" / arm / f"{THREE}.traj.json").read_text())


def test_fork_pair_runs_both_arms_from_one_saved_start(tmp_path):
    from harness import batch, evaluate
    results, forker = run_pair(tmp_path, PAIR)
    interrupt, wait = results["fork_interrupt"], results["fork_wait"]
    assert "error" not in interrupt and "error" not in wait
    assert interrupt["exit_status"] == wait["exit_status"] == "Submitted"
    assert interrupt["fork_step"] == wait["fork_step"] == 2 and interrupt["start_cost"] == 2
    assert interrupt["delivered"] == wait["delivered"] == ["U0", "U1", "U2"]
    assert "+x = 3" in interrupt["model_patch"] and "+x = 3" in wait["model_patch"]
    # $1 per scripted call: each arm's cost includes the shared start; the budget counts the start once
    assert (interrupt["cost"], wait["cost"]) == (5, 7) and (interrupt["billed"], wait["billed"]) == (5, 5)
    assert batch.spent(tmp_path / "out") == 10
    triggers = {arm: [(d["trigger"], d["step"]) for d in arm_trajectory(tmp_path, arm)["harness"]["deliveries"]]
                for arm in ("fork_interrupt", "fork_wait")}
    assert triggers == {"fork_interrupt": [("opening", 0), ("after_first_edit+0", 2), ("after_first_edit+2", 4)],
                        "fork_wait": [("opening", 0), ("on_submit", 3), ("on_submit", 5)]}
    shared = arm_trajectory(tmp_path, "fork_interrupt")["messages"][:6]
    assert [m.get("content") for m in arm_trajectory(tmp_path, "fork_wait")["messages"][:6]] == \
           [m.get("content") for m in shared]
    assert (tmp_path / "out" / "fork" / f"{THREE}.traj.json").exists() and len(forker.dropped) == 1
    for arm in ("fork_interrupt", "fork_wait"):
        assert swebench.write_predictions(tmp_path / "out" / arm, "m")[1] == [THREE]
        manifest = json.loads((tmp_path / "out" / arm / f"{THREE}.manifest.json").read_text())
        assert manifest["condition"] == arm and manifest["fork"]["step"] == 2
    assert [(s["model"], s["condition"]) for s in evaluate.discover([tmp_path])] == [("out", "fork_interrupt"),
                                                                                      ("out", "fork_wait")]


def test_a_run_that_never_reaches_the_split_counts_for_both_arms(tmp_path):
    no_edits = {"fork": [("Submit.", toy.SUBMIT)] * 3}  # no file changes; U1 and U2 come with submits, as in either
    results, forker = run_pair(tmp_path, no_edits)
    for arm, early in (("fork_interrupt", True), ("fork_wait", False)):
        result = results[arm]
        assert "error" not in result and result["exit_status"] == "Submitted" and result["fork_step"] is None
        assert result["delivered"] == ["U0", "U1", "U2"] and result["cost"] == 3
        harness = arm_trajectory(tmp_path, arm)["harness"]
        assert harness["condition"] == arm and harness["fork"] == {"step": None, "reason": "Submitted"}
        assert [d["early_submit"] for d in harness["deliveries"][1:]] == [early, early]
    assert (results["fork_interrupt"]["billed"], results["fork_wait"]["billed"]) == (3, 0)
    assert forker.dropped == []


def test_an_arm_error_fails_the_pair_so_both_rerun_together(tmp_path):
    from harness import batch
    results, forker = run_pair(tmp_path, PAIR, LocalFork(tmp_path, fail_first_start=True))
    assert all("error" in r for r in results.values())
    assert sorted("paired arm" in r["error"] for r in results.values()) == [False, True]
    assert [swebench.finished(tmp_path / "out" / arm, THREE) for arm in ("fork_interrupt", "fork_wait")] == [False,
                                                                                                           False]
    ran = next(arm for arm, r in results.items() if "paired arm" in r["error"])
    assert batch.spent(tmp_path / "out") == 2 + len(PAIR[ran])  # the start once, plus the arm that ran
    assert len(forker.dropped) == 1
