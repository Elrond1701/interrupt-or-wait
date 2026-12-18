"""Full evaluation: tasks x {upfront, interrupt, wait}, scored, under a spending limit.

    uv run python -m harness.batch --model azure_ai/claude-sonnet-5-5 --interrupt-gap 2 --budget 100
    uv run python -m harness.batch --model azure_ai/claude-sonnet-5-5 --instances django__django-11742   # a subset
    uv run python -m harness.batch --model azure_ai/claude-haiku-5-5 --conditions fork_interrupt fork_wait --budget 20

Per task: pull its image once, run the three conditions in parallel (harness.swebench), score each condition on that
same image with the official scorer (it keeps images that existed before it started), then delete the image.
A task is done once all three conditions have a result and a verdict, so running the command again resumes.
The fork arms (fork_interrupt, fork_wait) always run together, as one `harness.swebench --condition fork` run.

Spending: before starting each task, the cost of every run so far is added up; once it reaches --budget no new task
starts (tasks already running finish, and each run is still capped by the config's per-run cost limit).
Each finished task appends a line to <run folder>/progress.log: statuses, task cost, total so far, projected total.

Needs the model's keys in .env, a Docker-compatible socket for the scorer in DOCKER_HOST (e.g. `podman system
service`), and .venv-eval with swebench==4.1.0 (see EVALUATION.md). Set MSWEA_DOCKER_EXECUTABLE=podman for Podman.
"""

import os

os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")

import argparse
import json
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from minisweagent.run.benchmarks.swebench import get_swebench_docker_image_name

from harness import evaluate, swebench
from harness.agents import CONDITIONS as ALL_CONDITIONS, FORK_ARMS

CONDITIONS = ("upfront", "interrupt", "wait")
"""Run by default. --conditions adds or picks others (e.g. the interrupt variants cancel and live)."""
EVAL_PYTHON = swebench.ROOT / ".venv-eval/bin/python"
SCORER_PYTHON = Path(os.environ.get("IOW_SCORER_PYTHON") or EVAL_PYTHON)
"""Interpreter the scorer's jobs run under (recorded in each job.json). On Slurm compute nodes: slurm/scorer_python."""


def run_folder(output: Path, config: dict) -> Path:
    """Same folder harness.swebench writes to: <output>/<model>_effort-<effort>."""
    return Path(output) / re.sub(r"[^A-Za-z0-9._-]+", "_", swebench.run_label(config))


def spent(folder: Path) -> float:
    """Cost of every run so far, from the result files (errored runs included: they were billed too). A fork arm's
    `billed` counts the arms' shared start once."""
    total = 0.0
    for path in Path(folder).glob("*/*.result.json"):
        result = json.loads(path.read_text())
        total += result.get("billed", result.get("cost")) or 0
    return total


def task_state(folder: Path, iid: str, conditions=CONDITIONS) -> dict[str, dict]:
    """Per condition: ran (a result without an infrastructure error) and verdict (from any scorer job)."""
    state = {}
    for condition in conditions:
        path = Path(folder) / condition / f"{iid}.result.json"
        ran = path.exists() and "error" not in json.loads(path.read_text())
        tasks = evaluate.load_summaries(evaluate.summaries_for(Path(folder), condition), condition)
        status = (tasks.get(iid) or {}).get("status")
        state[condition] = {"ran": ran, "verdict": status if status in evaluate.SCORED else None}
    return state


def run_units(conditions) -> list[str]:
    """What to launch for these conditions: each on its own, except the fork arms, which always run together."""
    return list(dict.fromkeys(swebench.FORK if c in FORK_ARMS else c for c in conditions))


def is_done(state: dict[str, dict]) -> bool:
    return all(s["ran"] and s["verdict"] for s in state.values())


def run_queue(tasks: list[str], process, budget_reached, workers: int) -> list[str]:
    """Process tasks with `workers` threads; check the budget before taking each task. Returns the tasks skipped."""
    queue, lock, skipped = list(tasks), threading.Lock(), []

    def worker():
        while True:
            with lock:
                if not queue:
                    return
                if budget_reached():
                    skipped.extend(queue)
                    queue.clear()
                    return
                iid = queue.pop(0)
            process(iid)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in [pool.submit(worker) for _ in range(max(1, workers))]:
            future.result()
    return skipped


SUBMIT_PROBE = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


def exec_output_is_clean(executable: str, image: str) -> tuple[bool, str]:
    """Run a command in a container the way mini-swe-agent does (stdout and stderr merged) and check that the output
    is exactly what the command printed. Extra lines (e.g. podman warnings on a node without a systemd user session)
    hide the submit marker, and every run then loops to its step limit while still being billed."""
    expected = f"{SUBMIT_PROBE}\nsecond"
    started = subprocess.run([executable, "run", "-d", "--rm", image, "sleep", "120"], capture_output=True, text=True)
    container = started.stdout.strip().splitlines()[-1] if started.returncode == 0 and started.stdout.strip() else ""
    if not container:
        return False, f"could not start a container: {(started.stdout + started.stderr).strip()[-300:]}"
    try:
        probe = subprocess.run([executable, "exec", "-w", "/", container, "bash", "-c",
                                f"echo {SUBMIT_PROBE}; echo second"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, timeout=120)
        output = probe.stdout.rstrip("\n")
        return output == expected, repr(output[:300])
    finally:
        subprocess.run([executable, "rm", "-f", "-t", "0", container], capture_output=True)


class Batch:
    def __init__(self, args, config: dict):
        self.args, self.config = args, config
        self.conditions = tuple(args.conditions)
        self.folder = run_folder(args.output, config)
        self.label = swebench.run_label(config)
        self.executable = config["environment"]["executable"]
        self.logs = self.folder / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()  # progress.log writes
        self.count_lock = threading.Lock()  # self.done
        self.setup_lock = threading.Lock()  # one setup check per process
        self.setup_checked = False
        self.stop = False  # set when the setup check fails: no task runs
        self.started = time.time()

    def setup_ok(self, image: str) -> bool:
        """Before the first run of this process, check command output in a real task container (no API cost)."""
        with self.setup_lock:
            if not self.setup_checked:
                self.setup_checked = True
                clean, output = exec_output_is_clean(self.executable, image)
                if clean:
                    self.log("SETUP CHECK ok: command output in the container is exact")
                else:
                    self.stop = True
                    self.log(f"SETUP CHECK FAILED: command output in the container is not exact: {output}. "
                             "No runs started; fix the container setup and run again.")
            return not self.stop

    def log(self, line: str) -> None:
        line = f"{time.strftime('%F %T')} | {line}"
        with self.lock:
            with (self.folder / "progress.log").open("a") as f:
                f.write(line + "\n")
            print(line, flush=True)

    def budget_reached(self) -> bool:
        total = spent(self.folder)
        if total >= self.args.budget:
            self.log(f"BUDGET reached: ${total:.2f} >= ${self.args.budget:.2f}; no new tasks will start")
            return True
        return False

    def run_condition(self, iid: str, condition: str) -> None:
        cmd = [sys.executable, "-m", "harness.swebench", "--condition", condition, "--instances", iid,
               "--model", self.config["model"]["model_name"], "--interrupt-gap", str(self.args.interrupt_gap),
               "--output", str(self.args.output)]
        if self.args.effort:
            cmd += ["--effort", self.args.effort]
        if self.args.interleaved_thinking:
            cmd += ["--interleaved-thinking"]
        if self.args.thinking:
            cmd += ["--thinking", self.args.thinking]
        if condition == "live":
            cmd += ["--live-step-seconds", str(self.args.live_step_seconds)]
        with (self.logs / f"{iid}.{condition}.log").open("w") as out:
            subprocess.run(cmd, cwd=swebench.ROOT, stdout=out, stderr=subprocess.STDOUT)

    def score(self, iid: str, condition: str) -> None:
        result = json.loads((self.folder / condition / f"{iid}.result.json").read_text())
        predictions = self.logs / f"{iid}.{condition}.predictions.jsonl"
        predictions.write_text(json.dumps({"instance_id": iid, "model_name_or_path": self.label,
                                           "model_patch": result.get("model_patch") or ""}) + "\n")
        job = self.folder / f"eval_{condition}_{time.strftime('%Y%m%d-%H%M%S')}_{iid}"
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}  # keep the checksummed dataset folder clean
        with (self.logs / f"{iid}.{condition}.score.log").open("w") as out:
            for step in (["prepare", "--dataset", str(self.args.dataset), "--predictions", str(predictions),
                          "--condition", swebench.SCORER_CONDITION[condition], "--output", str(job),
                          "--instance-ids", iid, "--python", str(SCORER_PYTHON)],
                         ["run", "--job", str(job)]):
                if subprocess.run([str(EVAL_PYTHON), str(swebench.SCORER), *step], cwd=swebench.ROOT, env=env,
                                  stdout=out, stderr=subprocess.STDOUT).returncode != 0:
                    return

    def process(self, iid: str) -> None:
        before = spent(self.folder)
        state = task_state(self.folder, iid, self.conditions)
        image = get_swebench_docker_image_name({"instance_id": iid})
        try:
            swebench.pull_image(image, self.executable)
        except Exception as e:  # each run retries the pull and records its own error
            self.log(f"{iid} | pull failed: {str(e)[-200:]}")
        to_run = [c for c in self.conditions if not state[c]["ran"]]
        if to_run and not self.setup_ok(image):
            subprocess.run([self.executable, "rmi", "-f", image], capture_output=True)
            return
        with ThreadPoolExecutor(max_workers=len(self.conditions)) as pool:
            list(pool.map(lambda c: self.run_condition(iid, c), run_units(to_run)))
        state = task_state(self.folder, iid, self.conditions)
        to_score = [c for c in self.conditions if state[c]["ran"] and not state[c]["verdict"]]
        with ThreadPoolExecutor(max_workers=len(self.conditions)) as pool:
            list(pool.map(lambda c: self.score(iid, c), to_score))
        subprocess.run([self.executable, "rmi", "-f", image], capture_output=True)
        state = task_state(self.folder, iid, self.conditions)
        total = spent(self.folder)
        statuses = " ".join(f"{c}={s['verdict'] or ('unscored' if s['ran'] else 'error')}" for c, s in state.items())
        with self.count_lock:
            self.done += is_done(state)
            done = self.done
        projected = total / done * self.n_tasks if done else 0
        self.log(f"{iid} | {statuses} | task ${total - before:.2f} | total ${total:.2f} of ${self.args.budget:.0f}"
                 f" | {done}/{self.n_tasks} tasks done | projected ${projected:.0f}")

    def run(self, ids: list[str]) -> None:
        self.n_tasks = len(ids)
        todo = [i for i in ids if not is_done(task_state(self.folder, i, self.conditions))]
        self.done = self.n_tasks - len(todo)
        self.log(f"START {self.label} | {' '.join(self.conditions)} | gap {self.args.interrupt_gap}"
                 + (f" | live step {self.args.live_step_seconds}s" if "live" in self.conditions else "")
                 + f" | budget ${self.args.budget:.0f} | "
                 f"{len(todo)} to do, {self.done} already done | spent so far ${spent(self.folder):.2f}")
        skipped = run_queue(todo, self.process, lambda: self.stop or self.budget_reached(), self.args.task_workers)
        for condition in self.conditions:  # one consistent predictions.jsonl per condition, after parallel writers
            if (self.folder / condition).is_dir():
                swebench.write_predictions(self.folder / condition, self.label)
        self.log(f"END | total ${spent(self.folder):.2f} | {self.done}/{self.n_tasks} done | "
                 f"{len(skipped)} not started (budget) | {(time.time() - self.started) / 3600:.1f} h")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--instances", nargs="+", help="Default: all tasks in the dataset")
    parser.add_argument("--model", help="litellm model name (default: the config's)")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--interleaved-thinking", action="store_true",
                        help="Thinking between tool calls on fixed-budget Claude models such as Haiku 4.5")
    parser.add_argument("--thinking", choices=["on", "off"], help="vLLM (Qwen) models: thinking mode (default on)")
    parser.add_argument("--interrupt-gap", type=int, default=2, help="Steps between interrupt releases (default 2)")
    parser.add_argument("--conditions", nargs="+", choices=list(ALL_CONDITIONS), default=list(CONDITIONS),
                        help=f"Conditions to run and score (default: {' '.join(CONDITIONS)})")
    parser.add_argument("--live-step-seconds", type=float,
                        help="live condition: seconds per release step (the model's typical step length)")
    parser.add_argument("--budget", type=float, required=True, help="USD: no new task starts once this is spent")
    parser.add_argument("--task-workers", type=int, default=2, help="Tasks in parallel (each runs 3 conditions)")
    parser.add_argument("--dataset", type=Path, default=swebench.DATASET_DIR)
    parser.add_argument("--output", type=Path, default=swebench.OUTPUT)
    args = parser.parse_args()

    config = swebench.load_config(model_name=args.model, effort=args.effort,
                                  interleaved_thinking=args.interleaved_thinking,
                                  thinking=None if args.thinking is None else args.thinking == "on")
    swebench.load_keys()
    if missing := swebench.missing_keys(config["model"]["model_name"]):
        parser.error(f"missing {', '.join(missing)}: set them in {swebench.KEYS_FILE}")
    if not os.environ.get("DOCKER_HOST") and config["environment"]["executable"] != "docker":
        parser.error("the scorer needs DOCKER_HOST (e.g. a `podman system service` socket); see EVALUATION.md")
    if not EVAL_PYTHON.exists():
        parser.error(f"missing scorer environment {EVAL_PYTHON}; see EVALUATION.md")
    if len(set(args.conditions) & set(FORK_ARMS)) == 1:
        parser.error(f"the fork arms run together: pass both {' and '.join(FORK_ARMS)}")
    if "live" in args.conditions and not (args.live_step_seconds or 0) > 0:
        parser.error("the live condition needs --live-step-seconds (the model's typical seconds per step)")
    records = swebench.load_records(args.dataset)
    ids = args.instances or sorted(records)
    if unknown := [i for i in ids if i not in records]:
        parser.error(f"not in the dataset: {unknown}")
    Batch(args, config).run(ids)


if __name__ == "__main__":
    main()
