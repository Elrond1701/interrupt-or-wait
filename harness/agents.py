"""Agents for the delivery conditions (HARNESS.md 2 and 4).

All share one execute_actions (so submits are handled identically) and one snapshot per step.
They differ only in when pieces reach the model:
- UpfrontAgent: all pieces joined into the opening task.
- InterruptAgent: after the step where a piece's release trigger fires (or on an early submit).
- WaitAgent: each time the agent submits.
Two interrupt variants use the same release rules but let the piece land inside a step instead of between steps:
- CancelAgent: the piece arrives while the model is answering the next call. The model's answer is kept, but its
  commands are not run (each gets a "not run" tool reply), then the piece follows.
- TruncateAgent: same moment, but the answer is cut at a fixed random point of its output (reasoning, then text, then
  tool call): only the visible text before the cut is kept, then the piece follows. A reproducible stand-in for live.
- LiveAgent: releases run on a clock (the step rule times a per-model step length in seconds). A piece that comes due
  while the model is generating cuts the stream off: the visible text so far is kept, the unfinished reasoning and
  tool call are dropped, and the piece follows. One that comes due while a command runs lands right after it.
A fork pair compares interrupt and wait from one shared start instead of two independent runs:
- ForkAgent runs the start: everything up to the step where interrupt's release rule fires, the first point where
  the two would differ (before it, both deliver only on a submit). It keeps the state there (`fork_state`); the caller
  saves the container.
- ForkInterruptAgent and ForkWaitAgent each `resume` that state in a container started from the saved one. The
  interrupt arm gets the update at once; the wait arm finishes the current request and gets it on its next submit.
"""

import copy
import hashlib
import time

import litellm

from jinja2 import StrictUndefined, Template

from minisweagent.agents.default import AgentConfig, DefaultAgent
from minisweagent.exceptions import FormatError, InterruptAgentFlow, Submitted

from harness.live import GenerationCut
from harness.pieces import Piece, Release, TaskPieces
from harness.snapshots import Snapshotter

SUBMIT_MARKER = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
NOT_RUN = {"output": "", "returncode": -1,
           "exception_info": "Interrupted by the user before this command ran. It was not run."}
"""Tool reply for each command the cancel condition stops."""


def fixed_fraction(tags: dict, piece_id: str, salt: str = "") -> float:
    """A number in [0, 1) fixed per task and piece (the same for every model)."""
    key = f"{tags.get('instance_id', '')}:{piece_id}{salt}".encode()
    return int(hashlib.sha256(key).hexdigest()[:8], 16) / 2**32


def cut_point(fraction: float, total: int, text: int, tool: int) -> tuple[str, float]:
    """Where a cut at `fraction` of an answer's output tokens lands, assuming the order reasoning, text, tool call
    (reasoning = total - text - tool, the tokens not seen in the answer). Returns the phase and the share of the
    visible text already written."""
    reasoning = max(0, total - text - tool)
    at = fraction * (reasoning + text + tool)
    if at < reasoning:
        return "reasoning", 0.0
    if at < reasoning + text:
        return "text", (at - reasoning) / text
    return "tool_call", 1.0


class DeliveryAgentConfig(AgentConfig):
    piece_template: str = "<user_update>\n{{piece}}\n</user_update>\n"
    """Wrapper around every added piece. Identical across conditions."""
    snapshots: bool = True
    """Take a code snapshot after every step (needs a git repo in the environment's cwd)."""


class DeliveryAgent(DefaultAgent):
    condition = ""
    waits = False
    """True for the wait conditions: a piece their submit brings is on schedule, not an early submit."""

    def __init__(self, model, env, *, pieces: TaskPieces, config_class: type = DeliveryAgentConfig, **kwargs):
        super().__init__(model, env, config_class=config_class, **kwargs)
        pieces.check_for(self.condition)
        self.pieces = pieces
        self.next_piece = 0
        self.first_edit_step: int | None = None
        self.deliveries: list[dict] = []
        self.rounds: list[dict] = []
        self.snapshots: list[dict] = []
        self.snapshotter: Snapshotter | None = None
        self.fork: dict | None = None
        """Set when this run continues a fork pair's shared start (`resume`)."""

    def opening_pieces(self) -> list[Piece]:
        return self.pieces.pieces[:1]

    def run(self, task: str = "", **kwargs) -> dict:
        """The task is built from the opening pieces; `task` is ignored."""
        if self.config.snapshots:
            self.snapshotter = Snapshotter(self.env)
        opening = self.opening_pieces()
        self.next_piece = len(opening)
        self.deliveries = [self._delivery_record(p, "opening") for p in opening]
        try:
            return super().run("\n\n".join(p.text for p in opening), **kwargs)
        finally:
            self._finish()

    def _finish(self) -> None:
        for piece in self.pieces.pieces[self.next_piece :]:
            self.deliveries.append({"piece_id": piece.id, "status": "undelivered", "condition": self.condition})
        self.save(self.config.output_path)

    def export_state(self) -> dict:
        """Everything `resume` needs to continue this run from here (the code lives in the environment)."""
        return copy.deepcopy({
            "messages": self.messages,
            "n_calls": self.n_calls,
            "cost": self.cost,
            "template_vars": self.extra_template_vars,
            "next_piece": self.next_piece,
            "first_edit_step": self.first_edit_step,
            "deliveries": self.deliveries,
            "rounds": self.rounds,
            "snapshots": self.snapshots,
            "base_sha": self.snapshotter.base_sha if self.snapshotter else None,
            "t": time.time(),
        })

    def resume(self, state: dict) -> dict:
        """Continue a run from `state` (ForkAgent.fork_state) instead of starting one. This agent's environment must
        hold the code as it was at that point (a container started from the saved one); with snapshots on, that is
        checked first. From then on it runs exactly as `run` would."""
        state = copy.deepcopy(state)
        relabel(state["deliveries"], state["messages"], self.condition, self.waits)
        self.messages = state["messages"]
        self.n_calls, self.cost = state["n_calls"], state["cost"]
        self.extra_template_vars |= state["template_vars"]
        self.next_piece, self.first_edit_step = state["next_piece"], state["first_edit_step"]
        self.deliveries, self.rounds, self.snapshots = state["deliveries"], state["rounds"], state["snapshots"]
        identical = None
        if self.config.snapshots:
            self.snapshotter = Snapshotter(self.env, base_sha=state["base_sha"])
            restored, saved = self.snapshotter.take(self.n_calls), (self.snapshots or [None])[-1]
            identical = bool(saved) and restored["returncode"] == 0 and restored["diff"] == saved["diff"]
            if not identical:
                raise RuntimeError("resume: the environment's code differs from the saved state "
                                   f"({restored['diffstat']} vs {saved and saved['diffstat']})")
        self.fork = {"step": self.n_calls, "t": state["t"], "resumed_t": time.time(),
                     "prefix_cost": round(state["cost"], 6), "restored_identical": identical}
        try:
            self.on_resume()
            return self._loop()
        finally:
            self._finish()

    def on_resume(self) -> None:
        """Hook: what happens at the resume point before the next model call."""

    def _loop(self) -> dict:
        """DefaultAgent.run's loop (mini-swe-agent 2.4.6) without its reset, so a resumed run goes on the same way."""
        while True:
            try:
                self.step()
                self.n_consecutive_format_errors = 0
            except FormatError as e:
                self.cost += e.messages[0].get("extra", {}).get("cost", 0.0)
                self.n_consecutive_format_errors += 1
                if 0 < self.config.max_consecutive_format_errors <= self.n_consecutive_format_errors:
                    self.add_messages(*e.messages, {"role": "exit", "content": "RepeatedFormatError",
                                                    "extra": {"exit_status": "RepeatedFormatError", "submission": ""}})
                else:
                    self.add_messages(*e.messages)
            except InterruptAgentFlow as e:
                self.add_messages(*e.messages)
            except Exception as e:
                self.handle_uncaught_exception(e)
                raise
            finally:
                self.save(self.config.output_path)
            if self.messages[-1].get("role") == "exit":
                break
        return self.messages[-1].get("extra", {})

    def step(self) -> list[dict]:
        return super().step() + self.after_step()

    def after_step(self) -> list[dict]:
        """Hook for step-triggered delivery. All tool messages of the step are in place by now."""
        return []

    def execute_actions(self, message: dict) -> list[dict]:
        """Like InteractiveAgent.execute_actions: try/finally keeps tool messages when Submitted fires."""
        outputs, submitted = [], None
        try:
            for action in message.get("extra", {}).get("actions", []):
                outputs.append(self.env.execute(action))
        except Submitted as e:
            submitted = e
            # The env raised before returning the submit command's output; restore it so the tool
            # message shows what the command printed instead of "action was not executed".
            outputs.append({"output": f"{SUBMIT_MARKER}\n{self._submission(e)}", "returncode": 0, "exception_info": ""})
        finally:
            result = self.add_messages(
                *self.model.format_observation_messages(message, outputs, self.get_template_vars())
            )
            self.take_snapshot()
        if submitted is not None:
            self.on_submit(submitted)
        return result

    def on_submit(self, e: Submitted) -> None:
        """Record the round. If pieces remain, deliver the next one and keep going; else end the run."""
        final = self.next_piece >= len(self.pieces.pieces)
        self.rounds.append(
            {"round": len(self.rounds) + 1, "step": self.n_calls, "final": final, "submission": self._submission(e)}
        )
        if final:
            raise e
        raise InterruptAgentFlow(self.deliver(trigger="on_submit", early_submit=not self.waits))

    def deliver(self, *, trigger: str, early_submit: bool = False) -> dict:
        piece = self.pieces.pieces[self.next_piece]
        self.next_piece += 1
        record = self._delivery_record(piece, trigger, early_submit=early_submit)
        self.deliveries.append(record)
        content = Template(self.config.piece_template, undefined=StrictUndefined).render(piece=piece.text)
        tags = {k: record[k] for k in ("piece_id", "condition", "trigger", "step", "early_submit", "t")}
        return self.model.format_message(role="user", content=content, extra={"interrupt_type": "InjectedInstruction", **tags})

    def _delivery_record(self, piece: Piece, trigger: str, *, early_submit: bool = False) -> dict:
        last = self.snapshots[-1] if self.snapshots else None
        return {
            "piece_id": piece.id,
            "status": "delivered",
            "condition": self.condition,
            "trigger": trigger,
            "step": self.n_calls,
            "early_submit": early_submit,
            "t": time.time(),
            "snapshot_step": last["step"] if last else None,
            "diffstat_at_delivery": last["diffstat"] if last else None,
        }

    @staticmethod
    def _submission(e: Submitted) -> str:
        return e.messages[0].get("extra", {}).get("submission", "")

    def take_snapshot(self) -> None:
        if self.snapshotter is None:
            return
        snap = self.snapshotter.take(self.n_calls)
        self.snapshots.append(snap)
        if self.first_edit_step is None and snap["diff"].strip():
            self.first_edit_step = self.n_calls

    def serialize(self, *extra_dicts) -> dict:
        harness = {
            "condition": self.condition,
            "base_sha": self.snapshotter.base_sha if self.snapshotter else "",
            "tags": self.pieces.tags,
            "pieces": [p.model_dump() for p in self.pieces.pieces],
            "first_edit_step": self.first_edit_step,
            "deliveries": self.deliveries,
            "rounds": self.rounds,
            "snapshot_seconds": round(sum(s["seconds"] for s in self.snapshots), 4),
            "snapshots": self.snapshots,
        }
        if self.fork is not None:
            harness["fork"] = self.fork
        return super().serialize({"harness": harness}, *extra_dicts)


class UpfrontAgent(DeliveryAgent):
    condition = "upfront"

    def opening_pieces(self) -> list[Piece]:
        return self.pieces.pieces


class InterruptAgent(DeliveryAgent):
    condition = "interrupt"

    def due(self) -> Release | None:
        """The next piece's release rule if it has fired by now."""
        if self.next_piece >= len(self.pieces.pieces):
            return None
        release = self.pieces.pieces[self.next_piece].release
        if release.after_first_edit:
            fires = self.first_edit_step is not None and self.n_calls >= self.first_edit_step + release.plus_steps
        else:
            fires = self.n_calls >= release.after_step
        return release if fires else None

    def after_step(self) -> list[dict]:
        """At most one piece per step, in order."""
        release = self.due()
        return self.add_messages(self.deliver(trigger=release.label)) if release else []


class WaitAgent(DeliveryAgent):
    condition = "wait"
    waits = True


class DuringCallAgent(InterruptAgent):
    """Same release steps as interrupt, but a fired piece lands during the next call instead of before it. Subclasses
    decide what is left of that call's answer (`land`). Its commands are never run."""

    cut_notice: str = "[The user interrupted your response.]\n"
    """Put before the piece when it cut a response off (truncate and live)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending: tuple[Release, int] | None = None  # (rule, step it fired on)

    def after_step(self) -> list[dict]:
        if self.pending is None and (release := self.due()):
            self.pending = (release, self.n_calls)
        return []

    def execute_actions(self, message: dict) -> list[dict]:
        actions = message.get("extra", {}).get("actions", [])
        if self.pending is None or not actions:
            return super().execute_actions(message)
        release, fired_step = self.pending
        self.pending = None
        result = self.land(message, release)
        self.deliveries[-1] |= {"fired_step": fired_step, "not_run": [a.get("command", "") for a in actions]}
        self.take_snapshot()  # nothing ran, but every step has a snapshot
        return result

    def land(self, message: dict, release: Release) -> list[dict]:
        raise NotImplementedError

    def deliver_after_cut(self, text: str, release: Release, extra: dict, piece_extra: dict | None = None) -> list[dict]:
        """The visible text written before the cut (if any) as an assistant message, then the piece with the notice."""
        added = []
        if text.strip():
            added += self.add_messages(self.model.format_message(role="assistant", content=text, extra=extra))
        piece = self.deliver(trigger=release.label)
        piece["content"] = self.cut_notice + piece["content"]
        piece["extra"] |= piece_extra or {}
        return added + self.add_messages(piece)


class CancelAgent(DuringCallAgent):
    """The answer stays, with a "not run" reply to each of its commands, then the piece."""

    condition = "cancel"

    def land(self, message: dict, release: Release) -> list[dict]:
        actions = message["extra"]["actions"]
        result = self.add_messages(
            *self.model.format_observation_messages(message, [dict(NOT_RUN) for _ in actions], self.get_template_vars())
        )
        result += self.add_messages(self.deliver(trigger=release.label))
        self.deliveries[-1]["landed"] = "cancelled_call"
        return result


class TruncateAgent(DuringCallAgent):
    """The answer is replaced by what was visible at a fixed random point of its output: the text before the cut, no
    reasoning (it cannot be replayed in part) and no tool call (APIs reject an unfinished one). The whole call was
    generated and is billed; a real cut would stop earlier."""

    condition = "truncate"

    def land(self, message: dict, release: Release) -> list[dict]:
        answer = self.messages.pop()  # query() added the full answer; it never reaches the model again
        assert answer is message
        text = message.get("content") or ""
        tool_args = "".join(c["function"]["arguments"] for c in message.get("tool_calls") or [])
        name = getattr(getattr(self.model, "config", None), "model_name", "") or "gpt-4o"
        count = lambda t: litellm.token_counter(model=name, text=t) if t else 0  # noqa: E731
        usage = (message["extra"].get("response") or {}).get("usage") or {}
        text_tokens, tool_tokens = count(text), count(tool_args)
        total = usage.get("completion_tokens") or text_tokens + tool_tokens
        fraction = fixed_fraction(self.pieces.tags, self.pieces.pieces[self.next_piece].id, ":truncate")
        phase, share = cut_point(fraction, total, text_tokens, tool_tokens)
        kept = text[: round(len(text) * share)]
        cut = {"step": self.n_calls, "fraction": round(fraction, 4), "phase": phase, "output_tokens": total,
               "text_tokens": text_tokens, "tool_tokens": tool_tokens, "text_chars": len(kept),
               "full_text_chars": len(text)}
        # The full answer (with its API response, for token counts) stays in the trajectory, never in the prompt.
        full = {"content": text, "tool_calls": message.get("tool_calls"), "cost": message["extra"].get("cost"),
                "response": message["extra"].get("response")}
        result = self.deliver_after_cut(kept, release, {"cut": True}, {"cut_answer": full})
        self.deliveries[-1] |= {"landed": "truncated_call", "cut": cut}
        return result


class LiveAgentConfig(DeliveryAgentConfig):
    step_seconds: float = 0.0
    """Seconds per release-rule step: the model's typical step length, so the clock matches the step rule on average."""


class LiveAgent(InterruptAgent):
    """Release rules on a clock: a piece due during generation cuts the stream; one due during a command waits for it."""

    condition = "live"

    def __init__(self, *args, config_class: type = LiveAgentConfig, **kwargs):
        super().__init__(*args, config_class=config_class, **kwargs)
        if self.config.step_seconds <= 0:
            raise ValueError("the live condition needs step_seconds > 0")
        if any(p.release and not p.release.after_first_edit for p in self.pieces.pieces[1:]):
            raise ValueError("the live condition supports only after_first_edit release rules")
        self.due_at: dict[int, float] = {}  # piece index -> clock time it comes due
        self.cuts: list[dict] = []

    cut_notice = DuringCallAgent.cut_notice
    deliver_after_cut = DuringCallAgent.deliver_after_cut

    def offset(self, piece: Piece) -> float:
        """Where in its first step a piece comes due, as a fraction in [0, 1): fixed per task and piece, the same for
        every model, like a user who sends the message at some moment during the step after the first edit."""
        return fixed_fraction(self.pieces.tags, piece.id)

    def after_step(self) -> list[dict]:
        """Once the first edit shows up, put every remaining piece on the clock."""
        if self.first_edit_step is not None and not self.due_at:
            now = time.time()
            for i in range(self.next_piece, len(self.pieces.pieces)):
                piece = self.pieces.pieces[i]
                self.due_at[i] = now + (self.offset(piece) + piece.release.plus_steps) * self.config.step_seconds
        return []

    def next_due(self) -> float | None:
        return self.due_at.get(self.next_piece)

    def step(self) -> list[dict]:
        added = []
        due = self.next_due()
        if due is not None and due <= time.time():  # came due while a command ran (or between steps)
            added += self.add_messages(self.deliver(trigger=self.pieces.pieces[self.next_piece].release.label))
            self.deliveries[-1] |= {"landed": "between_steps", "due_t": due}
            due = None  # at most one piece per step: a next one already due lands at the next step's start
        self.model.deadline = due  # only a LiveModel reads it; it streams the call and cuts it off at `due`
        try:
            message = self.query()
        except GenerationCut as e:
            return added + self.on_cut(e.partial, due)
        finally:
            self.model.deadline = None
        return added + self.execute_actions(message) + self.after_step()

    def on_cut(self, partial: dict, due: float) -> list[dict]:
        """Keep the visible text that had arrived; drop the unfinished reasoning and tool call (APIs accept neither)."""
        self.cost += partial["cost"]
        self.cuts.append({"step": self.n_calls, **{k: v for k, v in partial.items() if k != "text"},
                          "reasoning": len(partial["reasoning"]), "tool_args": len(partial["tool_args"]),
                          "text_chars": len(partial["text"])})
        release = self.pieces.pieces[self.next_piece].release
        added = self.deliver_after_cut(partial["text"], release, {"cut": True, "cost": partial["cost"]})
        self.deliveries[-1] |= {"landed": "mid_generation", "due_t": due, "cut": self.cuts[-1]}
        self.take_snapshot()  # nothing ran, but every step has a snapshot
        return added

    def serialize(self, *extra_dicts) -> dict:
        return super().serialize({"harness": {"step_seconds": self.config.step_seconds, "cuts": self.cuts}}, *extra_dicts)


def relabel(deliveries: list[dict], messages: list[dict], condition: str, waits: bool) -> None:
    """Make a shared start's delivery records and update messages read as the arm `condition` made them (in place). An
    update that a submit brought was early for the interrupt arm and on schedule for the wait arm."""
    tagged = [m["extra"] for m in messages if (m.get("extra") or {}).get("interrupt_type") == "InjectedInstruction"]
    for record in [*deliveries, *tagged]:
        record["condition"] = condition
        if record.get("trigger") == "on_submit":
            record["early_submit"] = not waits


class ForkPoint(InterruptAgentFlow):
    """Ends a fork pair's shared start where interrupt and wait first differ."""


class ForkAgent(InterruptAgent):
    """The shared start of a fork pair. Runs as interrupt and wait both would while they agree: the opening message,
    and any update a submit brings (both deliver on submit). Stops after the step where interrupt's release rule fires,
    keeping the state there in `fork_state`. If the run ends first (final submit, a limit), the two never differ and
    `fork_state` stays None."""

    condition = "fork"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fork_state: dict | None = None

    def after_step(self) -> list[dict]:
        if self.due() is None:
            return []
        self.fork_state = self.export_state()
        raise ForkPoint({"role": "exit", "content": "ForkPoint", "extra": {"exit_status": "ForkPoint", "submission": ""}})


class ForkInterruptAgent(InterruptAgent):
    """Fork pair, interrupt arm: the update that came due at the fork point is delivered at once."""

    condition = "fork_interrupt"

    def on_resume(self) -> None:
        if release := self.due():
            self.add_messages(self.deliver(trigger=release.label))


class ForkWaitAgent(WaitAgent):
    """Fork pair, wait arm: the agent finishes the current request; the update comes with its next submit."""

    condition = "fork_wait"


AGENTS = {"upfront": UpfrontAgent, "interrupt": InterruptAgent, "wait": WaitAgent,
          "cancel": CancelAgent, "truncate": TruncateAgent, "live": LiveAgent}
"""Conditions that run on their own."""
FORK_ARMS = {"fork_interrupt": ForkInterruptAgent, "fork_wait": ForkWaitAgent}
"""The two arms of a fork pair, run together from one ForkAgent start (harness.swebench --condition fork)."""
CONDITIONS = (*AGENTS, *FORK_ARMS)
"""Every condition with its own output folder, in report order."""
