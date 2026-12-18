"""Run the swe_lite_dialogues conversations through the harness on SWE-bench Lite (Docker).

Each conversation's user messages (U0, U1, optional U2) become harness pieces. The agent works in the
task's official SWE-bench image, and its final submitted patch goes to predictions.jsonl in the format
swe_lite_dialogues/split_pilot/evaluate_benchmark.py scores. Future messages stay in this process;
the agent only sees what has been delivered.

    uv run python -m harness.swebench --condition wait --instances django__django-12983 --dry-run
    uv run python -m harness.swebench --condition wait --instances django__django-12983
    uv run python -m harness.swebench --condition interrupt --all --workers 2
    uv run python -m harness.swebench --condition fork --instances django__django-12983   # fork_interrupt + fork_wait

Needs Docker (or Podman: set MSWEA_DOCKER_EXECUTABLE=podman) and the model's API key: put ANTHROPIC_API_KEY (default model: Claude Sonnet 5.5)
in .env at the repo root. That file is git-ignored; a key already set in the environment takes precedence.
"""

import os

os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")

import argparse
import concurrent.futures
import functools
import hashlib
import importlib.metadata
import json
import platform
import re
import shlex
import socket
import subprocess
import time
import traceback
import urllib.parse
import uuid
from collections import Counter
from pathlib import Path

import dotenv
import litellm
import yaml

from minisweagent.environments import get_environment
from minisweagent.models import get_model
from minisweagent.run.benchmarks.swebench import get_swebench_docker_image_name

from harness.agents import AGENTS, FORK_ARMS, ForkAgent, relabel
from harness.pieces import RELEASED
from harness.pieces import TaskPieces

ROOT = Path(__file__).resolve().parent.parent
DATASET_DIR = ROOT / "swe_lite_dialogues/split_pilot/benchmark_output/basic_v34"
SCORER = ROOT / "swe_lite_dialogues/split_pilot/evaluate_benchmark.py"
CONFIG = Path(__file__).resolve().parent / "config/interactive_swebench.yaml"
OUTPUT = ROOT / "runs/swebench"
KEYS_FILE = ROOT / ".env"
"""Project-only API keys (git-ignored, mode 600)."""
MODEL_PRICES = Path(__file__).resolve().parent / "config/model_prices.json"
"""litellm prices for deployments litellm cannot price by name (cost tracking and the batch budget need a price)."""
SCORER_CONDITION = {"upfront": "full", "interrupt": "interrupt", "wait": "wait", "cancel": "interrupt",
                    "truncate": "interrupt", "live": "interrupt", "fork_interrupt": "interrupt", "fork_wait": "wait"}
"""evaluate_benchmark.py calls the upfront condition `full`; the interrupt variants and the fork arms deliver what
interrupt or wait does."""
FORK = "fork"
"""The condition name that runs a fork pair: its arms are FORK_ARMS, its shared start goes to <model folder>/fork/."""
EMULATE_AMD64 = platform.machine().lower() in ("arm64", "aarch64")
"""SWE-bench images are x86_64 only; on Apple Silicon they run under emulation."""


def load_keys(path: Path = KEYS_FILE) -> None:
    """Copy keys from the project's .env into this process. Blank entries are skipped; the environment wins."""
    if path.exists():
        for name, value in dotenv.dotenv_values(path).items():
            if value and name not in os.environ:
                os.environ[name] = value


REQUIRED_KEYS = {
    "anthropic/": ("ANTHROPIC_API_KEY",),
    # Claude on Microsoft Foundry. The model is azure_ai/<deployment name>; litellm routes it to Claude only when the
    # name contains "claude", and prices it (for the cost cap) when the name is a known model such as claude-sonnet-5-5.
    "azure_ai/": ("AZURE_AI_API_BASE", "AZURE_AI_API_KEY"),
    # Other models on the same Foundry resource through its OpenAI-compatible endpoint (.../openai/v1), e.g.
    # openai/DeepSeek-V4.1-Flash-1017. OPENAI_API_BASE is required so the key never goes to api.openai.com.
    "openai/": ("OPENAI_API_BASE", "OPENAI_API_KEY"),
    # Open-weight models served by vLLM on the cluster (slurm/vllm_serve.sbatch), e.g. hosted_vllm/Qwen3.5-9B.
    # HOSTED_VLLM_API_KEY is optional (the server's --api-key).
    "hosted_vllm/": ("HOSTED_VLLM_API_BASE",),
}


def missing_keys(model_name: str) -> list[str]:
    """Settings the model's provider needs that are not in the environment (after load_keys)."""
    for prefix, names in REQUIRED_KEYS.items():
        if model_name.startswith(prefix):
            return [name for name in names if not os.environ.get(name)]
    return []


def load_records(dataset_dir: Path = DATASET_DIR) -> dict[str, dict]:
    records = {}
    for line in (Path(dataset_dir) / "candidates.jsonl").read_text().splitlines():
        if line.strip():
            record = json.loads(line)
            records[record["source"]["instance_id"]] = record
    return records


def to_pieces(record: dict, condition: str, interrupt_gap: int = 5) -> TaskPieces:
    """One user message per piece.

    Upfront gets the conversation's reconciled final task (`full_prompt`) as a single piece. Joining
    U0..U2 instead would also hand the agent requirements that later messages withdraw.
    Interrupt releases U1 right after the agent's first edit and each later message `interrupt_gap`
    steps after the previous one's trigger. This timing is provisional until the team fixes it.
    """
    if interrupt_gap < 1:
        raise ValueError("interrupt_gap must be >= 1, or later messages arrive on consecutive steps")
    tags = {
        "instance_id": record["source"]["instance_id"],
        "trajectory_type": record["trajectory_type"],
        "n_messages": len(record["messages"]),
    }
    if condition == "upfront":
        pieces = [{"id": "full", "text": record["full_prompt"]}]
    else:
        pieces = [{"id": m["id"], "text": m["content"]} for m in record["messages"]]
    if condition in RELEASED:
        for k, piece in enumerate(pieces[1:]):
            piece["release"] = {"after_first_edit": True, "plus_steps": k * interrupt_gap}
    task = TaskPieces.model_validate({"pieces": pieces, "tags": tags})
    task.check_for(condition)
    return task


INTERLEAVED_THINKING = {"anthropic-beta": "interleaved-thinking-2025-05-14"}
LOCAL = "hosted_vllm/"


def load_config(path: Path = CONFIG, *, model_name: str | None = None, step_limit: int | None = None,
                cost_limit: float | None = None, effort: str | None = None,
                interleaved_thinking: bool = False, thinking: bool | None = None) -> dict:
    config = yaml.safe_load(Path(path).read_text())
    config["model"].setdefault("litellm_model_registry", str(MODEL_PRICES))
    if model_name:
        config["model"]["model_name"] = model_name
    local = config["model"]["model_name"].startswith(LOCAL)
    if local and effort:
        raise ValueError("vLLM models have no effort levels; use thinking on/off")
    if thinking is not None and not local:
        raise ValueError("thinking on/off is for vLLM models; use effort for the others")
    if effort:
        config["model"].setdefault("model_kwargs", {})["reasoning_effort"] = effort
    if local:
        kwargs = config["model"].setdefault("model_kwargs", {})
        # Qwen's chat template switches thinking on or off (default on); the config's reasoning_effort means nothing.
        kwargs.pop("reasoning_effort", None)
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": thinking is not False}}
        config["model"]["cost_tracking"] = "ignore_errors"  # no price: runs cost $0 and the batch budget never stops them
    if interleaved_thinking:
        # Claude models with a fixed thinking budget (e.g. Haiku 4.5) otherwise think only when a user message starts a
        # turn, not between tool calls; adaptive-thinking models (Sonnet 5.5) interleave without it.
        config["model"].setdefault("model_kwargs", {})["extra_headers"] = dict(INTERLEAVED_THINKING)
    if step_limit is not None:
        config["agent"]["step_limit"] = step_limit
    if cost_limit is not None:
        config["agent"]["cost_limit"] = cost_limit
    env = config["environment"]
    # Same default as mini-swe-agent's DockerEnvironment, so MSWEA_DOCKER_EXECUTABLE=podman switches both
    # the pull below and the agent's container.
    env.setdefault("executable", os.getenv("MSWEA_DOCKER_EXECUTABLE", "docker"))
    if EMULATE_AMD64:
        env["run_args"] = [*env.get("run_args", ["--rm"]), "--platform", "linux/amd64"]
    return config


def run_label(config: dict) -> str:
    """Model name plus reasoning effort (e.g. anthropic/claude-sonnet-5-5_effort-medium) and `_interleaved` when the
    interleaved-thinking header is sent. Names the output folder and the scorer's model label, so runs with different
    thinking settings never mix."""
    kwargs = config["model"].get("model_kwargs") or {}
    effort = kwargs.get("reasoning_effort")
    interleaved = (kwargs.get("extra_headers") or {}) == INTERLEAVED_THINKING
    thinking = ((kwargs.get("extra_body") or {}).get("chat_template_kwargs") or {}).get("enable_thinking")
    return (config["model"]["model_name"] + (f"_effort-{effort}" if effort else "")
            + ("_interleaved" if interleaved else "")
            + ("" if thinking is None else f"_thinking-{'on' if thinking else 'off'}"))


RATE_LIMITED = ("toomanyrequests", "429", "rate limit")


def pull_image(image: str, executable: str = "docker", timeout: int = 3600, retry_seconds: float = 120,
               max_wait: float = 75 * 60, other_attempts: int = 3) -> None:
    """Pull before starting: `docker run`'s implicit pull is cut off by the environment's 120 s timeout.

    Docker Hub allows 100 anonymous pulls per rolling hour per address, shared by every machine behind it (all the
    Slurm nodes), so pulls fail in bursts. A rate-limited pull is retried every `retry_seconds` until `max_wait` has
    passed; any other failure is tried `other_attempts` times. The last error includes the CLI's own message.
    """
    platform_args = ["--platform", "linux/amd64"] if EMULATE_AMD64 else []
    deadline, attempts = time.monotonic() + max_wait, 0
    while True:
        if subprocess.run([executable, "image", "inspect", image], capture_output=True).returncode == 0:
            return  # already here, or another run of the same task pulled it meanwhile
        done = subprocess.run([executable, "pull", *platform_args, image], capture_output=True, text=True,
                              timeout=timeout)
        if done.returncode == 0:
            return
        attempts += 1
        message = (done.stderr or done.stdout or "").strip()
        limited = any(marker in message.lower() for marker in RATE_LIMITED)
        if (limited and time.monotonic() + retry_seconds > deadline) or (not limited and attempts >= other_attempts):
            raise RuntimeError(f"{executable} pull {image} failed after {attempts} attempts: {message[-300:]}")
        time.sleep(retry_seconds)


def docker_env(record: dict, config: dict):
    image = get_swebench_docker_image_name({"instance_id": record["source"]["instance_id"]})
    env_config = {**config["environment"], "image": image}
    pull_image(image, env_config.get("executable", "docker"))
    return get_environment(env_config)


@functools.lru_cache(maxsize=None)
def process_manifest(dataset_dir: Path = DATASET_DIR) -> dict:
    """What every run of this process shares: harness code version, package versions, scorer pin, dataset, host."""
    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
        return proc.stdout if proc.returncode == 0 else ""

    packages = {}
    for name in ("mini-swe-agent", "litellm"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    uncommitted = git("diff", "HEAD")  # only its hash is kept, never its text
    return {
        "harness_commit": git("rev-parse", "HEAD").strip() or None,
        "harness_branch": git("rev-parse", "--abbrev-ref", "HEAD").strip() or None,
        "uncommitted_files": git("status", "--porcelain").splitlines(),
        "uncommitted_diff_sha256": hashlib.sha256(uncommitted.encode()).hexdigest() if uncommitted else None,
        "python": platform.python_version(),
        "packages": packages,
        "scorer": json.loads((SCORER.parent / "evaluation_config.json").read_text()).get("harness_package"),
        "dataset_manifest_sha256": hashlib.sha256((Path(dataset_dir) / "manifest.json").read_bytes()).hexdigest(),
        "host": socket.gethostname(),
    }


def image_identity(image: str, executable: str = "docker") -> dict:
    """The exact image behind a tag; a later pull of :latest can give a different one."""
    proc = subprocess.run([executable, "image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", image],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return {"image": image, "error": proc.stderr.strip()[-300:]}
    image_id, _, digests = proc.stdout.strip().partition(" ")
    return {"image": image, "id": image_id, "repo_digests": json.loads(digests or "null")}


def provider_endpoint(model_name: str) -> str | None:
    """Host the requests went to. Hosts only: keys and full URLs are never recorded."""
    if model_name.startswith("azure_ai/"):
        base = os.environ.get("AZURE_AI_API_BASE")
    elif model_name.startswith("anthropic/"):
        base = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    elif model_name.startswith("openai/"):
        base = os.environ.get("OPENAI_API_BASE")
    elif model_name.startswith(LOCAL):
        base = os.environ.get("HOSTED_VLLM_API_BASE")
    else:
        return None
    return urllib.parse.urlsplit(base).netloc or None if base else None


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t))


def run_one(record: dict, condition: str, config: dict, out_dir: Path, *, interrupt_gap: int = 5,
            live_step_seconds: float | None = None, make_env=docker_env, make_model=None) -> dict:
    """Run one conversation and write <instance>.traj.json, .result.json and .manifest.json to out_dir.

    Agent outcomes (Submitted, LimitsExceeded, ...) are results. An exception (Docker, API, ...) is
    recorded under `error`; those instances are left out of predictions and rerun next time.
    The manifest records the setup that produced the run (versions, image digest, endpoint), never keys.
    """
    iid = record["source"]["instance_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    result = base_result(record, condition, config)
    env = agent = container = None
    try:
        pieces = to_pieces(record, condition, interrupt_gap)
        env = make_env(record, config)
        container = container_of(env)
        agent_kwargs = dict(config["agent"])
        model_config = config["model"]
        if condition == "live":  # streamed calls that a piece coming due can cut off
            agent_kwargs["step_seconds"] = live_step_seconds or 0
            model_config = {**model_config, "model_class": "harness.live.LiveModel"}
        model = make_model() if make_model else get_model(config=model_config)
        agent = AGENTS[condition](model, env, pieces=pieces, output_path=out_dir / f"{iid}.traj.json", **agent_kwargs)
        info = agent.run()
        result |= {"exit_status": info.get("exit_status", ""), "model_patch": info.get("submission") or ""}
    except litellm.exceptions.ContextWindowExceededError:
        # The conversation outgrew the model's context: a model limit like the step limit, not an infrastructure error
        # (no "error" key, so it is scored and not rerun).
        result |= {"exit_status": "ContextWindowExceeded", "model_patch": ""}
    except Exception as e:
        result |= {"exit_status": type(e).__name__, "model_patch": "", "error": traceback.format_exc()}
    finally:
        if agent is not None:
            result |= agent_fields(agent, record)
        if env is not None and hasattr(env, "cleanup"):
            env.cleanup()
    manifest = run_manifest(iid, condition, config, started, interrupt_gap=interrupt_gap, container=container,
                            live_step_seconds=live_step_seconds if condition == "live" else None)
    (out_dir / f"{iid}.result.json").write_text(json.dumps(result, indent=2))
    (out_dir / f"{iid}.manifest.json").write_text(json.dumps(manifest, indent=2))
    return result


def base_result(record: dict, condition: str, config: dict) -> dict:
    return {"instance_id": record["source"]["instance_id"], "condition": condition,
            "model": config["model"]["model_name"],
            "effort": (config["model"].get("model_kwargs") or {}).get("reasoning_effort"),
            "trajectory_type": record["trajectory_type"], "n_messages": len(record["messages"])}


def agent_fields(agent, record: dict) -> dict:
    base_sha = agent.snapshotter.base_sha if agent.snapshotter else ""
    return {
        "steps": agent.n_calls,
        "cost": round(agent.cost, 4),
        "rounds": len(agent.rounds),
        "delivered": [d["piece_id"] for d in agent.deliveries if d["status"] == "delivered"],
        "base_sha_matches": base_sha == record["source"]["base_commit"],
    }


def run_manifest(iid: str, condition: str, config: dict, started: float, *, interrupt_gap: int,
                 container: dict | None, live_step_seconds: float | None = None, **extra) -> dict:
    model_name = config["model"]["model_name"]
    return {
        "instance_id": iid,
        "condition": condition,
        "started": iso(started),
        "finished": iso(time.time()),
        "model": model_name,
        "model_kwargs": config["model"].get("model_kwargs") or {},
        "endpoint": provider_endpoint(model_name),
        "deployment_type": os.environ.get("FOUNDRY_DEPLOYMENT_TYPE") if model_name.startswith("azure_ai/") else None,
        "interrupt_gap": interrupt_gap,
        "live_step_seconds": live_step_seconds,
        "step_limit": config["agent"].get("step_limit"),
        "cost_limit": config["agent"].get("cost_limit"),
        "container": container,
        **extra,
        **process_manifest(),
    }


def container_of(env) -> dict | None:
    env_config = getattr(env, "config", None)
    if getattr(env_config, "image", None):  # container environments only
        return image_identity(env_config.image, getattr(env_config, "executable", "docker"))
    return None


class ContainerFork:
    """Saves the agent's container at the fork point (`commit`) and starts each arm's container from that image, so
    both arms begin with the same files: the repo, scratch files, and anything installed outside the repo."""

    def __init__(self, config: dict):
        self.env_config = config["environment"]
        self.executable = self.env_config.get("executable", "docker")

    def save(self, env, name: str) -> str:
        image = f"localhost/iow-fork-{re.sub(r'[^a-z0-9._-]+', '-', name.lower())}:{uuid.uuid4().hex[:8]}"
        done = subprocess.run([self.executable, "commit", "--pause=false", env.container_id, image],
                              capture_output=True, text=True, timeout=1800)
        if done.returncode != 0:
            raise RuntimeError(f"{self.executable} commit failed: {(done.stderr or done.stdout).strip()[-300:]}")
        return image

    def start(self, image: str, record: dict):
        return get_environment({**self.env_config, "image": image})

    def identity(self, image: str) -> dict:
        return image_identity(image, self.executable)

    def drop(self, image: str) -> None:
        subprocess.run([self.executable, "rmi", "-f", image], capture_output=True)


def run_fork(record: dict, config: dict, model_dir: Path, *, interrupt_gap: int = 5, make_env=docker_env,
             make_model=None, forker=None) -> dict[str, dict]:
    """Run one conversation's fork pair: a shared start (ForkAgent) up to the step where interrupt's release rule
    fires, then two arms from that same state (conversation, counters, and the saved container): fork_interrupt gets
    the update at once, fork_wait on its next submit. Writes each arm's <instance>.traj.json, .result.json and
    .manifest.json to <model_dir>/<arm>/ like run_one, and the shared start's trajectory to <model_dir>/fork/.

    If the run ends before the rule ever fires, interrupt and wait never differ, and that one run counts for both arms.
    The pair is one unit: if either arm (or the start) hits an infrastructure error, both arms are recorded as errors
    and rerun together, so they always share their start. `billed` counts the shared start once (in the interrupt arm),
    for the batch budget; `cost` is each arm's full cost, comparable with other conditions.
    `make_model(role)` gets "fork", "fork_interrupt" or "fork_wait" (tests); `forker` saves and restores the
    environment (default: ContainerFork)."""
    iid = record["source"]["instance_id"]
    forker = forker or ContainerFork(config)
    new_model = (lambda role: make_model(role)) if make_model else (lambda role: get_model(config=config["model"]))
    started = time.time()
    results = {arm: base_result(record, arm, config) for arm in FORK_ARMS}
    outcomes: dict[str, dict] = {}
    agents: dict[str, object] = {}
    env = start = image = container = saved = None
    try:
        pieces = to_pieces(record, FORK, interrupt_gap)
        env = make_env(record, config)
        container = container_of(env)
        start = ForkAgent(new_model(FORK), env, pieces=pieces, output_path=model_dir / FORK / f"{iid}.traj.json",
                          **config["agent"])
        try:
            info = start.run()
        except litellm.exceptions.ContextWindowExceededError:
            info = {"exit_status": "ContextWindowExceeded", "submission": ""}
        if start.fork_state is None:  # interrupt and wait never differed: the one run is both arms
            traj = json.loads(start.config.output_path.read_text())
            for arm, agent_class in FORK_ARMS.items():
                arm_traj = json.loads(json.dumps(traj))
                harness = arm_traj["harness"]
                relabel(harness["deliveries"], arm_traj["messages"], arm, agent_class.waits)
                harness["condition"] = arm
                harness["fork"] = {"step": None, "reason": info.get("exit_status", "")}
                (model_dir / arm).mkdir(parents=True, exist_ok=True)
                (model_dir / arm / f"{iid}.traj.json").write_text(json.dumps(arm_traj, indent=2))
                outcomes[arm] = {"exit_status": info.get("exit_status", ""), "model_patch": info.get("submission") or ""}
                agents[arm] = start
        else:
            image = forker.save(env, iid)
            saved = forker.identity(image)
            if hasattr(env, "cleanup"):
                env.cleanup()
            env = None

            def run_arm(arm: str) -> dict:
                arm_env = None
                try:
                    arm_env = forker.start(image, record)
                    agent = FORK_ARMS[arm](new_model(arm), arm_env, pieces=pieces,
                                           output_path=model_dir / arm / f"{iid}.traj.json", **config["agent"])
                    agents[arm] = agent
                    try:
                        info = agent.resume(start.fork_state)
                    except litellm.exceptions.ContextWindowExceededError:
                        info = {"exit_status": "ContextWindowExceeded", "submission": ""}
                    return {"exit_status": info.get("exit_status", ""), "model_patch": info.get("submission") or ""}
                except Exception as e:
                    return {"exit_status": type(e).__name__, "model_patch": "", "error": traceback.format_exc()}
                finally:
                    if arm_env is not None and hasattr(arm_env, "cleanup"):
                        arm_env.cleanup()

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(FORK_ARMS)) as pool:
                outcomes = dict(zip(FORK_ARMS, pool.map(run_arm, FORK_ARMS)))
    except Exception as e:
        failed = {"exit_status": type(e).__name__, "model_patch": "", "error": traceback.format_exc()}
        outcomes = {arm: dict(failed) for arm in FORK_ARMS}
    finally:
        if env is not None and hasattr(env, "cleanup"):
            env.cleanup()
        if image is not None:
            forker.drop(image)
    if failed_arms := [arm for arm in FORK_ARMS if "error" in outcomes[arm]]:
        for arm in FORK_ARMS:  # one arm alone would no longer share its start with the rerun of the other
            if "error" not in outcomes[arm]:
                outcomes[arm] = {**outcomes[arm], "error": f"paired arm {', '.join(failed_arms)} failed; the pair reruns"}
    start_cost = start.cost if start is not None else 0.0
    fork_step = start.fork_state["n_calls"] if start is not None and start.fork_state else None
    for arm in FORK_ARMS:
        agent = agents.get(arm) or start
        results[arm] |= outcomes[arm]
        if agent is not None:
            results[arm] |= agent_fields(agent, record)
        cost = agent.cost if agent is not None else 0.0
        own_run = agents.get(arm) not in (None, start)  # this arm continued past the shared start
        billed = cost if arm == "fork_interrupt" else (cost - start_cost if own_run else 0.0)
        results[arm] |= {"fork_step": fork_step, "start_cost": round(start_cost, 4), "billed": round(billed, 4)}
        (model_dir / arm).mkdir(parents=True, exist_ok=True)
        manifest = run_manifest(iid, arm, config, started, interrupt_gap=interrupt_gap, container=container,
                                fork={"step": fork_step, "saved_container": saved})
        (model_dir / arm / f"{iid}.result.json").write_text(json.dumps(results[arm], indent=2))
        (model_dir / arm / f"{iid}.manifest.json").write_text(json.dumps(manifest, indent=2))
    return results


def write_predictions(out_dir: Path, model_label: str) -> tuple[Path, list[str]]:
    """predictions.jsonl with exactly the three fields evaluate_benchmark.py accepts. Empty patches stay in
    (the scorer counts them as failures); instances that hit an error are left out until rerun."""
    rows = []
    for path in sorted(out_dir.glob("*.result.json")):
        result = json.loads(path.read_text())
        if "error" not in result:
            rows.append({"instance_id": result["instance_id"], "model_name_or_path": model_label,
                         "model_patch": result["model_patch"]})
    path = out_dir / "predictions.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path, [row["instance_id"] for row in rows]


def finished(out_dir: Path, iid: str) -> bool:
    path = out_dir / f"{iid}.result.json"
    return path.exists() and "error" not in json.loads(path.read_text())


def dry_run(records: list[dict], condition: str, interrupt_gap: int) -> None:
    for record in records:
        iid = record["source"]["instance_id"]
        print(f"=== {iid} | {record['trajectory_type']} | {condition} | "
              f"{get_swebench_docker_image_name({'instance_id': iid})}")
        for i, piece in enumerate(to_pieces(record, condition, interrupt_gap).pieces):
            if i == 0:
                when = "opening task"
            elif piece.release and condition == FORK:
                when = (f"arms split at {piece.release.label}: fork_interrupt gets it then, fork_wait on its next "
                        "submit (both on an earlier submit)")
            elif piece.release:
                when = f"interrupt at {piece.release.label}, or on an earlier submit"
            else:
                when = "after the agent submits"
            print(f"--- {piece.id} [{when}]\n{piece.text}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--condition", choices=[*sorted(AGENTS), FORK], required=True,
                        help=f"{FORK}: run the fork pair ({' and '.join(FORK_ARMS)}) from one shared start")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--instances", nargs="+", help="Instance IDs from the dataset")
    selection.add_argument("--all", action="store_true", help="All conversations in the dataset")
    parser.add_argument("--model", help="litellm model name (default: the config's, Claude Sonnet 5.5)")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"],
                        help="Reasoning effort (default: the config's, medium)")
    parser.add_argument("--interleaved-thinking", action="store_true",
                        help="Send the interleaved-thinking beta header (thinking between tool calls on Haiku 4.5)")
    parser.add_argument("--thinking", choices=["on", "off"], help="vLLM (Qwen) models: thinking mode (default on)")
    parser.add_argument("--interrupt-gap", type=int, default=5, help="Steps between interrupt releases")
    parser.add_argument("--live-step-seconds", type=float,
                        help="live condition: seconds per release step (the model's typical step length)")
    parser.add_argument("--step-limit", type=int, help="Override the config's step limit (250)")
    parser.add_argument("--cost-limit", type=float, help="Override the config's per-task USD limit (3)")
    parser.add_argument("--workers", type=int, default=1, help="Tasks to run in parallel")
    parser.add_argument("--dataset", type=Path, default=DATASET_DIR)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--redo", action="store_true", help="Rerun instances that already have a result")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be delivered; no Docker or model")
    args = parser.parse_args()

    all_records = load_records(args.dataset)
    ids = sorted(all_records) if args.all else args.instances
    unknown = [i for i in ids if i not in all_records]
    if unknown:
        parser.error(f"not in the dataset: {unknown}")
    records = [all_records[i] for i in ids]
    if args.condition == "live" and not (args.live_step_seconds or 0) > 0:
        parser.error("the live condition needs --live-step-seconds (the model's typical seconds per step)")
    if args.dry_run:
        dry_run(records, args.condition, args.interrupt_gap)
        return

    config = load_config(model_name=args.model, step_limit=args.step_limit, cost_limit=args.cost_limit,
                         effort=args.effort, interleaved_thinking=args.interleaved_thinking,
                         thinking=None if args.thinking is None else args.thinking == "on")
    model_label = run_label(config)
    load_keys()
    if missing := missing_keys(config["model"]["model_name"]):
        parser.error(f"missing {', '.join(missing)}: set them in {KEYS_FILE}")
    model_dir = args.output / re.sub(r"[^A-Za-z0-9._-]+", "_", model_label)
    outputs = list(FORK_ARMS) if args.condition == FORK else [args.condition]  # condition folders this run fills
    todo = [r for r in records
            if args.redo or not all(finished(model_dir / c, r["source"]["instance_id"]) for c in outputs)]
    print(f"{args.condition} | {model_label} | {len(todo)} to run, {len(records) - len(todo)} already done "
          f"| output {', '.join(str(model_dir / c) for c in outputs)}")

    def task(record):
        if args.condition == FORK:
            results = run_fork(record, config, model_dir, interrupt_gap=args.interrupt_gap)
        else:
            results = {args.condition: run_one(record, args.condition, config, model_dir / args.condition,
                                               interrupt_gap=args.interrupt_gap,
                                               live_step_seconds=args.live_step_seconds)}
        for condition, result in results.items():
            print(f"{result['instance_id']} {condition}: {result['exit_status']} | steps={result.get('steps')} "
                  f"rounds={result.get('rounds')} cost=${result.get('cost', 0)}", flush=True)
        return list(results.values())

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = [r for rs in pool.map(task, todo) for r in rs]

    print(f"\nexit statuses: {dict(Counter(r['exit_status'] for r in results))}")
    print(f"cost this run: ${sum(r.get('billed', r.get('cost', 0)) for r in results):.2f}")
    if errors := sorted({r["instance_id"] for r in results if "error" in r}):
        print(f"errors (left out of predictions; rerun to retry): {errors} — see <id>.result.json")
    for condition in outputs:
        out_dir = model_dir / condition
        predictions, done = write_predictions(out_dir, model_label)
        selected = [i for i in ids if i in done]
        if selected:
            rel = lambda p: os.path.relpath(Path(p).resolve())  # noqa: E731
            job = model_dir / f"eval_{condition}_{time.strftime('%Y%m%d-%H%M%S')}"  # prepare needs a new folder
            cmd = ["python3", rel(SCORER), "prepare", "--dataset", rel(args.dataset), "--predictions",
                   rel(predictions), "--condition", SCORER_CONDITION[condition], "--output", rel(job),
                   "--instance-ids", *selected]
            print(f"\npredictions: {rel(predictions)}\nscore with (then `run --job` and `summarize --job` on that "
                  "folder):")
            print(shlex.join(cmd))


if __name__ == "__main__":
    main()
