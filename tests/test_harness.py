"""Acceptance tests 1-6 from HARNESS.md section 9, with a scripted model (no API key)."""

import json
import shutil
import subprocess

import pytest
from pydantic import ValidationError

from minisweagent.environments.local import LocalEnvironment

from harness import toy
from harness import agents as agents_module
from harness.agents import AGENTS, cut_point
from harness.checks import pairing_violations
from harness.live import GenerationCut
from harness.pieces import TaskPieces, load_pieces
from harness.snapshots import Snapshotter


def pieces(release: dict | None = None) -> TaskPieces:
    return TaskPieces.model_validate(
        {
            "pieces": [
                {"id": "p0", "text": toy.PIECES.pieces[0].text},
                {"id": "p1", "text": toy.PIECES.pieces[1].text, "release": release or {"after_first_edit": True}},
            ]
        }
    )


def run(tmp_path, condition, script, task_pieces=toy.PIECES, **kwargs):
    repo = toy.make_repo(tmp_path / f"repo-{condition}")
    agent = AGENTS[condition](
        toy.scripted_model(script),
        LocalEnvironment(cwd=str(repo)),
        pieces=task_pieces,
        system_template=toy.SYSTEM,
        instance_template=toy.INSTANCE,
        cost_limit=0,
        output_path=tmp_path / f"{condition}.traj.json",
        **kwargs,
    )
    info = agent.run()
    return agent, info, repo


def injected(messages):
    return [i for i, m in enumerate(messages) if m.get("extra", {}).get("interrupt_type") == "InjectedInstruction"]


# 1. Message order per condition


def test_upfront_puts_all_pieces_in_the_task(tmp_path):
    agent, info, repo = run(tmp_path, "upfront", toy.SCRIPTS["upfront"])
    roles = [m["role"] for m in agent.messages]
    assert roles == ["system", "user"] + ["assistant", "tool"] * 4 + ["exit"]
    assert all(p.text in agent.messages[1]["content"] for p in toy.PIECES.pieces)
    assert injected(agent.messages) == []
    assert [d["status"] for d in agent.deliveries] == ["delivered", "delivered"]
    assert info["exit_status"] == "Submitted"
    assert toy.toy_checks(repo) == {"p0": True, "p1": True}


def test_interrupt_piece_lands_right_after_trigger_steps_tool_messages(tmp_path):
    agent, info, repo = run(tmp_path, "interrupt", toy.SCRIPTS["interrupt"])
    # 0 system, 1 task, 2-3 step 1 (cat), 4-5 step 2 (first edit) -> piece at 6
    assert injected(agent.messages) == [6]
    assert agent.messages[5]["role"] == "tool"
    extra = agent.messages[6]["extra"]
    assert (extra["piece_id"], extra["trigger"], extra["step"], extra["early_submit"]) == ("p1", "after_first_edit+0", 2, False)
    assert "<user_update>" in agent.messages[6]["content"]
    assert agent.first_edit_step == 2
    assert info["exit_status"] == "Submitted"
    assert toy.toy_checks(repo) == {"p0": True, "p1": True}


def test_wait_piece_lands_after_submit(tmp_path):
    agent, info, repo = run(tmp_path, "wait", toy.SCRIPTS["wait"])
    # steps 1-4 fill 2..9; step 4 is the submit, its tool message at 9 -> piece at 10
    assert injected(agent.messages) == [10]
    assert agent.messages[9]["role"] == "tool"
    assert "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in agent.messages[9]["content"]
    assert agent.messages[10]["extra"]["trigger"] == "on_submit"
    assert toy.toy_checks(repo) == {"p0": True, "p1": True}


# 2. No user message between a tool call and its reply


@pytest.mark.parametrize("condition", list(AGENTS))
def test_saved_trajectories_keep_tool_calls_paired(tmp_path, condition):
    agent, _, _ = run(tmp_path, condition, toy.SCRIPTS[condition], **({"step_seconds": 1e-6} if condition == "live" else {}))
    saved = json.loads(agent.config.output_path.read_text())
    assert pairing_violations(saved["messages"]) == []
    assert saved["harness"]["condition"] == condition


def test_pairing_checker_catches_a_user_message_inside_a_step():
    bad = [
        {"role": "assistant", "tool_calls": [{"id": "a"}]},
        {"role": "user", "content": "too early"},
        {"role": "tool", "tool_call_id": "a"},
    ]
    assert len(pairing_violations(bad)) == 2


# 3. Wait: two submissions -> two rounds, one final


def test_wait_records_each_round(tmp_path):
    agent, info, _ = run(tmp_path, "wait", toy.SCRIPTS["wait"])
    assert [(r["round"], r["step"], r["final"]) for r in agent.rounds] == [(1, 4, False), (2, 7, True)]
    assert "a + b" in agent.rounds[0]["submission"] and "c=0" not in agent.rounds[0]["submission"]
    assert "c=0" in agent.rounds[1]["submission"]
    assert info["exit_status"] == "Submitted" and info["submission"] == agent.rounds[1]["submission"]
    # the piece's delivery record carries the code state the change arrived on
    assert agent.deliveries[1]["diffstat_at_delivery"]["files"] == ["calc.py"]


# 4. Early submit in interrupt


def test_interrupt_early_submit_still_delivers_and_flags(tmp_path):
    script = [("Look.", "cat calc.py"), ("Fix.", toy.FIX_BUG), ("Submit.", toy.SUBMIT), ("Add c.", toy.FIX_BOTH), ("Submit.", toy.SUBMIT)]
    agent, info, repo = run(tmp_path, "interrupt", script, task_pieces=pieces({"after_step": 10}))
    p1 = agent.deliveries[1]
    assert (p1["status"], p1["trigger"], p1["step"], p1["early_submit"]) == ("delivered", "on_submit", 3, True)
    assert agent.messages[injected(agent.messages)[0]]["extra"]["early_submit"] is True
    assert len(agent.rounds) == 2 and info["exit_status"] == "Submitted"
    assert toy.toy_checks(repo)["p1"]


# 5. Snapshots catch new files without touching the agent's git state


def test_snapshots_include_new_files_and_leave_git_status_alone(tmp_path):
    script = [("Note.", "echo hi > notes.txt"), ("Fix.", toy.FIX_BUG), ("Submit.", toy.SUBMIT)]
    single = TaskPieces.model_validate({"pieces": [{"id": "p0", "text": "fix add"}]})
    agent, _, repo = run(tmp_path, "upfront", script, task_pieces=single)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert agent.snapshotter.base_sha == head
    assert agent.snapshots[0]["diffstat"]["files"] == ["notes.txt"]
    assert sorted(agent.snapshots[-1]["diffstat"]["files"]) == ["calc.py", "notes.txt"]
    assert all(s["seconds"] >= 0 for s in agent.snapshots)
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    assert "?? notes.txt" in status and "A  notes.txt" not in status
    assert " M calc.py" in status


def test_snapshot_sees_same_size_edit_right_after_commit(tmp_path):
    repo = toy.make_repo(tmp_path / "repo")
    snapshotter = Snapshotter(LocalEnvironment(cwd=str(repo)))
    (repo / "calc.py").write_text(toy.BUGGY.replace("a - b", "a + b"))  # same size, same second
    assert snapshotter.take(1)["diffstat"] == {"files": ["calc.py"], "added": 1, "removed": 1}


class FlakyEnv(LocalEnvironment):
    """The first `fails` commands time out (returncode -1), as in an overloaded container."""

    def __init__(self, fails: int, **kwargs):
        super().__init__(**kwargs)
        self.fails = fails

    def execute(self, action, **kwargs):
        if self.fails > 0:
            self.fails -= 1
            return {"output": "", "returncode": -1, "exception_info": "TimeoutExpired"}
        return super().execute(action, **kwargs)


def test_snapshot_base_retries_and_never_falls_back_to_the_empty_tree_in_a_repo(tmp_path, monkeypatch):
    from harness import snapshots

    monkeypatch.setattr(snapshots, "RETRY_SECONDS", 0)
    repo = toy.make_repo(tmp_path / "repo")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    snapshotter = Snapshotter(FlakyEnv(fails=snapshots.RETRIES - 1, cwd=str(repo)))
    assert snapshotter.base_sha == head
    snapshotter.env.fails = 1  # a snapshot that times out once is retaken
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert snapshotter.take(1)["diffstat"]["files"] == ["calc.py"]
    with pytest.raises(RuntimeError, match="rev-parse"):
        Snapshotter(FlakyEnv(fails=snapshots.RETRIES, cwd=str(repo)))
    plain = tmp_path / "plain"  # not a repo at all: the empty tree is the right base
    plain.mkdir()
    assert Snapshotter(LocalEnvironment(cwd=str(plain))).base_sha == snapshots.EMPTY_TREE


# 6. Step limit hit before a piece is due -> undelivered


def test_piece_not_yet_due_at_step_limit_is_logged_undelivered(tmp_path):
    script = [("Look.", "cat calc.py")] * 5
    agent, info, _ = run(tmp_path, "interrupt", script, task_pieces=pieces({"after_step": 10}), step_limit=3)
    assert info["exit_status"] == "LimitsExceeded"
    assert agent.deliveries[1] == {"piece_id": "p1", "status": "undelivered", "condition": "interrupt"}
    saved = json.loads(agent.config.output_path.read_text())
    assert saved["harness"]["deliveries"][1]["status"] == "undelivered"


# Pieces file validation (HARNESS.md 3.1)


def test_pieces_file_validation(tmp_path):
    good = {"x": {"pieces": [{"id": "p0", "text": "a"}, {"id": "p1", "text": "b", "release": {"after_step": 2}}]}}
    path = tmp_path / "pieces.json"
    path.write_text(json.dumps(good))
    assert load_pieces(path, condition="interrupt")["x"].pieces[1].release.label == "after_step=2"
    with pytest.raises(ValidationError):
        TaskPieces.model_validate({"pieces": [{"id": "p0", "text": "a"}, {"id": "p0", "text": "b"}]})
    with pytest.raises(ValidationError):
        TaskPieces.model_validate({"pieces": [{"id": "p0", "text": "a", "release": {"after_step": 1, "after_first_edit": True}}]})
    with pytest.raises(ValueError):
        TaskPieces.model_validate({"pieces": [{"id": "p0", "text": "a"}, {"id": "p1", "text": "b"}]}).check_for("interrupt")


def test_snapshot_keeps_binary_contents_so_the_tree_can_be_rebuilt(tmp_path, monkeypatch):
    from harness import snapshots

    repo = toy.make_repo(tmp_path / "repo")
    payload = bytes(range(256)) * 4
    (repo / "blob.bin").write_bytes(payload)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    snap = Snapshotter(LocalEnvironment(cwd=str(repo))).take(1)
    assert snap["binary_omitted"] is False and "GIT binary patch" in snap["diff"]

    # Replaying the snapshot on a clean checkout of the base reproduces the working tree byte for byte.
    copy = tmp_path / "copy"
    subprocess.run(["git", "clone", "-q", str(repo), str(copy)], check=True)
    (tmp_path / "step1.diff").write_text(snap["diff"])
    subprocess.run(["git", "apply", str(tmp_path / "step1.diff")], cwd=copy, check=True)
    assert (copy / "blob.bin").read_bytes() == payload
    assert (copy / "calc.py").read_text() == (repo / "calc.py").read_text()

    monkeypatch.setattr(snapshots, "MAX_SNAPSHOT_CHARS", 100)  # too big: retaken without binary contents
    small = Snapshotter(LocalEnvironment(cwd=str(repo))).take(2)
    assert small["binary_omitted"] is True and "GIT binary patch" not in small["diff"]
    assert "Binary files" in small["diff"] and "+    return a + b" in small["diff"]


# 7. Interrupt variants: cancel (the next call's commands are not run) and live (releases on a clock)


def test_cancel_stops_the_next_calls_command_and_then_delivers(tmp_path):
    marker = "touch should_not_exist"
    script = list(toy.SCRIPTS["cancel"])
    script[2] = ("Check.", marker)
    agent, info, repo = run(tmp_path, "cancel", script)
    # 0 system, 1 task, 2-3 step 1, 4-5 step 2 (first edit), 6 step 3's answer, 7 its "not run" reply, 8 piece
    assert injected(agent.messages) == [8]
    assert agent.messages[7]["role"] == "tool" and "It was not run" in agent.messages[7]["content"]
    assert not (repo / "should_not_exist").exists()
    p1 = agent.deliveries[1]
    assert (p1["step"], p1["fired_step"], p1["landed"], p1["not_run"]) == (3, 2, "cancelled_call", [marker])
    assert pairing_violations(agent.messages) == []
    assert info["exit_status"] == "Submitted" and toy.toy_checks(repo) == {"p0": True, "p1": True}


def test_cancel_early_submit_still_delivers_on_submit(tmp_path):
    script = [("Look.", "cat calc.py"), ("Fix.", toy.FIX_BUG), ("Submit.", toy.SUBMIT), ("Add c.", toy.FIX_BOTH), ("Submit.", toy.SUBMIT)]
    agent, info, repo = run(tmp_path, "cancel", script, task_pieces=pieces({"after_step": 10}))
    assert agent.deliveries[1]["trigger"] == "on_submit" and agent.deliveries[1]["early_submit"] is True
    assert info["exit_status"] == "Submitted" and toy.toy_checks(repo)["p1"]


def test_live_piece_due_during_a_command_lands_between_steps(tmp_path):
    agent, info, repo = run(tmp_path, "live", toy.SCRIPTS["live"], step_seconds=1e-6)
    assert injected(agent.messages) == [6]  # same place as interrupt: before step 3's call
    p1 = agent.deliveries[1]
    assert (p1["landed"], p1["step"]) == ("between_steps", 2) and p1["due_t"] <= p1["t"]
    assert "[The user interrupted" not in agent.messages[6]["content"]
    assert info["exit_status"] == "Submitted" and toy.toy_checks(repo) == {"p0": True, "p1": True}


class CuttingModel:
    """Scripted model that, like LiveModel, is cut off whenever a deadline is set (a piece is due mid-call)."""

    def __init__(self, script, text="I will check the"):
        self.inner, self.text, self.deadline, self.cut_calls = toy.scripted_model(script), text, None, 0

    def query(self, messages, **kwargs):
        if self.deadline is not None:
            self.cut_calls += 1
            raise GenerationCut({"text": self.text, "reasoning": "hmm", "tool_args": '{"comm', "phase": "tool_call",
                                 "seconds": 0.5, "chunks": 7, "cost": 0.25, "cost_estimated": True})
        return self.inner.query(messages, **kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


@pytest.mark.parametrize("text", ["I will check the", "  "])
def test_live_piece_due_during_generation_cuts_the_call(tmp_path, text):
    repo = toy.make_repo(tmp_path / "repo")
    model = CuttingModel(toy.SCRIPTS["live"], text=text)
    agent = AGENTS["live"](model, LocalEnvironment(cwd=str(repo)), pieces=toy.PIECES, system_template=toy.SYSTEM,
                           instance_template=toy.INSTANCE, cost_limit=0, output_path=tmp_path / "live.traj.json",
                           step_seconds=1000)
    info = agent.run()
    assert model.cut_calls == 1
    # 0 system, 1 task, 2-5 steps 1-2 (first edit), then the cut call 3: its visible text (if any) and the piece
    at = 6
    if text.strip():
        assert agent.messages[6] == {"role": "assistant", "content": text, "extra": {"cut": True, "cost": 0.25}}
        at = 7
    assert injected(agent.messages) == [at]
    assert agent.messages[at]["content"].startswith("[The user interrupted your response.]\n<user_update>")
    p1 = agent.deliveries[1]
    assert (p1["landed"], p1["step"], p1["cut"]["phase"], p1["cut"]["tool_args"]) == ("mid_generation", 3, "tool_call", 6)
    assert agent.n_calls == 5 + 1 and agent.cost == pytest.approx(5 * 1.0 + 0.25)  # the cut call counts and is billed
    assert pairing_violations(agent.messages) == []
    saved = json.loads(agent.config.output_path.read_text())["harness"]
    assert saved["step_seconds"] == 1000 and saved["cuts"][0]["step"] == 3 and saved["condition"] == "live"
    assert info["exit_status"] == "Submitted" and toy.toy_checks(repo) == {"p0": True, "p1": True}


def test_live_needs_a_step_length(tmp_path):
    with pytest.raises(ValueError, match="step_seconds"):
        run(tmp_path, "live", toy.SCRIPTS["live"])


def test_live_offsets_are_fixed_per_task_and_piece(tmp_path):
    agent = AGENTS["live"](toy.scripted_model([]), LocalEnvironment(cwd=str(tmp_path)), pieces=toy.PIECES,
                           system_template=toy.SYSTEM, instance_template=toy.INSTANCE, step_seconds=1,
                           output_path=tmp_path / "t.json")
    p1 = toy.PIECES.pieces[1]
    assert 0 <= agent.offset(p1) < 1 and agent.offset(p1) == agent.offset(p1)


def test_cut_point_follows_reasoning_then_text_then_tool_call():
    # 100 output tokens: 60 unseen reasoning, 20 text, 20 tool call
    assert cut_point(0.5, 100, 20, 20) == ("reasoning", 0.0)
    assert cut_point(0.7, 100, 20, 20) == ("text", pytest.approx(0.5))
    assert cut_point(0.9, 100, 20, 20) == ("tool_call", 1.0)
    assert cut_point(0.0, 10, 0, 10) == ("tool_call", 1.0)  # no reasoning, no text: straight into the tool call


@pytest.mark.parametrize("fraction, kept", [(0.99, "Check."), (0.0, "")])
def test_truncate_keeps_only_the_text_before_the_cut_and_runs_nothing(tmp_path, monkeypatch, fraction, kept):
    monkeypatch.setattr(agents_module, "fixed_fraction", lambda *a, **k: fraction)
    marker = "touch should_not_exist"
    script = list(toy.SCRIPTS["truncate"])
    script[2] = ("Check.", marker)
    agent, info, repo = run(tmp_path, "truncate", script)
    assert not (repo / "should_not_exist").exists()
    at = 6
    if kept:  # cut inside the tool call: the full text stays, the tool call goes
        assert agent.messages[6]["role"] == "assistant" and agent.messages[6]["content"] == kept
        assert "tool_calls" not in agent.messages[6]
        at = 7
    full = agent.messages[at]["extra"]["cut_answer"]
    assert full["content"] == "Check." and full["tool_calls"][0]["function"]["arguments"].endswith('should_not_exist"}')
    assert injected(agent.messages) == [at]
    assert agent.messages[at]["content"].startswith("[The user interrupted your response.]\n<user_update>")
    p1 = agent.deliveries[1]
    assert (p1["landed"], p1["step"], p1["fired_step"], p1["not_run"]) == ("truncated_call", 3, 2, [marker])
    assert p1["cut"]["phase"] == ("tool_call" if kept else "text") and p1["cut"]["text_chars"] == len(kept)
    assert pairing_violations(agent.messages) == []
    assert info["exit_status"] == "Submitted" and toy.toy_checks(repo) == {"p0": True, "p1": True}


def test_live_model_closes_the_stream_at_the_deadline(monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace

    from harness import live

    closed = []

    class SlowStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0.1)
            return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ab", reasoning_content=None,
                                                                                  thinking_blocks=None, tool_calls=None))])

        async def aclose(self):
            closed.append(True)

    async def fake_acompletion(**kwargs):
        assert kwargs["stream"] is True
        return SlowStream()

    monkeypatch.setattr(live.litellm, "acompletion", fake_acompletion)
    model = live.LiveModel(model_name="openai/fake", cost_tracking="ignore_errors")
    model.deadline = time.time() + 0.35
    with pytest.raises(GenerationCut) as e:
        model.query([{"role": "user", "content": "hi"}])
    p = e.value.partial
    assert p["phase"] == "text" and p["text"] == "ab" * p["chunks"] and 2 <= p["chunks"] <= 4
    assert closed == [True] and p["cost_estimated"] is True


# 8. Fork pair: interrupt and wait continue from one shared start


def start_fork(tmp_path, script, task_pieces=toy.PIECES):
    repo = toy.make_repo(tmp_path / "repo-fork")
    agent = agents_module.ForkAgent(
        toy.scripted_model(script), LocalEnvironment(cwd=str(repo)), pieces=task_pieces,
        system_template=toy.SYSTEM, instance_template=toy.INSTANCE, cost_limit=0,
        output_path=tmp_path / "fork.traj.json",
    )
    info = agent.run()
    return agent, info, repo


def resume_arm(tmp_path, condition, start, repo, script, task_pieces=toy.PIECES):
    copy = tmp_path / f"repo-{condition}"
    shutil.copytree(repo, copy)  # stands in for a container started from the saved one
    agent = agents_module.FORK_ARMS[condition](
        toy.scripted_model(script), LocalEnvironment(cwd=str(copy)), pieces=task_pieces,
        system_template=toy.SYSTEM, instance_template=toy.INSTANCE, cost_limit=0,
        output_path=tmp_path / f"{condition}.traj.json",
    )
    return agent, agent.resume(start.fork_state), copy


def test_fork_start_stops_where_interrupt_would_deliver(tmp_path):
    start, info, _ = start_fork(tmp_path, toy.SCRIPTS["interrupt"][:2])
    assert info["exit_status"] == "ForkPoint"
    state = start.fork_state
    assert state["n_calls"] == 2 and state["first_edit_step"] == 2 and state["next_piece"] == 1
    assert [m["role"] for m in state["messages"]] == ["system", "user", "assistant", "tool", "assistant", "tool"]
    assert injected(state["messages"]) == []


def test_fork_arms_continue_from_the_same_state(tmp_path):
    start, _, repo = start_fork(tmp_path, toy.SCRIPTS["interrupt"][:2])
    shared = len(start.fork_state["messages"])
    interrupt, i_info, i_repo = resume_arm(tmp_path, "fork_interrupt", start, repo, toy.SCRIPTS["interrupt"][2:])
    wait, w_info, w_repo = resume_arm(tmp_path, "fork_wait", start, repo, toy.SCRIPTS["wait"][2:])
    for agent in (interrupt, wait):
        assert [(m["role"], m.get("content")) for m in agent.messages[:shared]] == \
               [(m["role"], m.get("content")) for m in start.fork_state["messages"]]
        assert agent.n_calls > 2 and agent.fork["step"] == 2 and agent.fork["restored_identical"] is True
        saved = json.loads(agent.config.output_path.read_text())
        assert pairing_violations(saved["messages"]) == [] and saved["harness"]["fork"]["step"] == 2
        assert saved["harness"]["condition"] == agent.condition
    # interrupt arm: the update right at the fork point, exactly where the interrupt condition puts it
    plain, _, _ = run(tmp_path, "interrupt", toy.SCRIPTS["interrupt"])
    assert injected(interrupt.messages) == injected(plain.messages) == [shared]
    p1 = interrupt.deliveries[1]
    assert (p1["trigger"], p1["step"], p1["early_submit"], p1["condition"]) == ("after_first_edit+0", 2, False,
                                                                                "fork_interrupt")
    # wait arm: the agent finishes the request first; the update comes with its submit
    p1 = wait.deliveries[1]
    assert (p1["trigger"], p1["step"], p1["early_submit"], p1["condition"]) == ("on_submit", 4, False, "fork_wait")
    assert [r["step"] for r in wait.rounds] == [4, 7]
    assert i_info["exit_status"] == w_info["exit_status"] == "Submitted"
    assert toy.toy_checks(i_repo) == toy.toy_checks(w_repo) == {"p0": True, "p1": True}
    assert toy.toy_checks(repo) == {"p0": True, "p1": False}  # the saved state itself is untouched


def test_resume_refuses_an_environment_with_different_code(tmp_path):
    start, _, _ = start_fork(tmp_path, toy.SCRIPTS["interrupt"][:2])
    fresh = toy.make_repo(tmp_path / "fresh")  # the bug is not fixed here
    agent = agents_module.ForkWaitAgent(
        toy.scripted_model(toy.SCRIPTS["wait"][2:]), LocalEnvironment(cwd=str(fresh)), pieces=toy.PIECES,
        system_template=toy.SYSTEM, instance_template=toy.INSTANCE, cost_limit=0)
    with pytest.raises(RuntimeError, match="differs from the saved state"):
        agent.resume(start.fork_state)


def test_fork_arms_label_a_submit_delivered_update_as_each_condition_would(tmp_path):
    three = TaskPieces.model_validate({"pieces": [
        {"id": "p0", "text": "Fix add()."},
        {"id": "p1", "text": "Also accept c.", "release": {"after_first_edit": True, "plus_steps": 0}},
        {"id": "p2", "text": "Keep it short.", "release": {"after_first_edit": True, "plus_steps": 2}},
    ]})
    # p1 comes with a submit before any edit (both conditions deliver it then); p2 is due 2 steps after the first edit
    script = [("Submit.", toy.SUBMIT), ("Fix.", toy.FIX_BUG), ("Check.", toy.CHECK_BUG), ("Check.", toy.CHECK_BUG)]
    start, info, repo = start_fork(tmp_path, script, three)
    assert info["exit_status"] == "ForkPoint" and start.fork_state["n_calls"] == 4
    rest = [("Both.", toy.FIX_BOTH), ("Submit.", toy.SUBMIT)]
    interrupt, _, _ = resume_arm(tmp_path, "fork_interrupt", start, repo, rest, three)
    wait, _, _ = resume_arm(tmp_path, "fork_wait", start, repo, [("Submit.", toy.SUBMIT), *rest], three)
    for agent, early in ((interrupt, True), (wait, False)):
        p1 = agent.deliveries[1]
        assert (p1["trigger"], p1["early_submit"], p1["condition"]) == ("on_submit", early, agent.condition)
        tagged = agent.messages[injected(agent.messages)[0]]["extra"]
        assert (tagged["early_submit"], tagged["condition"]) == (early, agent.condition)
    assert start.deliveries[1]["condition"] == "fork"  # the shared start itself is not relabelled
    assert (interrupt.deliveries[2]["trigger"], interrupt.deliveries[2]["step"]) == ("after_first_edit+2", 4)
    assert (wait.deliveries[2]["trigger"], wait.deliveries[2]["step"]) == ("on_submit", 5)
