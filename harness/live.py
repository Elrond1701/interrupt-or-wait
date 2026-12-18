"""Model calls the `live` condition can cut off mid-generation.

A call with a deadline is streamed. If the stream finishes first, it is rebuilt into an ordinary response and handled
exactly like a non-streamed call (same actions, same cost). If the deadline passes first, the stream is closed, which
ends the request, and GenerationCut carries what had arrived. Calls without a deadline are not streamed at all.
"""

import asyncio
import logging
import time

import litellm

from minisweagent.models.litellm_model import LitellmModel
from minisweagent.models.utils.actions_toolcall import BASH_TOOL

logger = logging.getLogger("live_model")


class GenerationCut(Exception):
    """The deadline passed while the model was still generating."""

    def __init__(self, partial: dict):
        super().__init__(f"generation cut after {partial['seconds']}s in phase {partial['phase']!r}")
        self.partial = partial


def summarize_chunks(chunks: list) -> dict:
    """What had arrived when the stream was cut: visible text, reasoning, tool-call arguments, and the phase the
    model was in (the kind of the last chunk with content: none, reasoning, text or tool_call)."""
    text, reasoning, tool_args, phase = [], [], [], "none"
    for chunk in chunks:
        if not getattr(chunk, "choices", None):
            continue
        delta = chunk.choices[0].delta
        if getattr(delta, "reasoning_content", None):
            reasoning.append(delta.reasoning_content)
            phase = "reasoning"
        for block in getattr(delta, "thinking_blocks", None) or []:
            if block.get("thinking"):
                reasoning.append(block["thinking"])
                phase = "reasoning"
        if getattr(delta, "content", None):
            text.append(delta.content)
            phase = "text"
        for call in getattr(delta, "tool_calls", None) or []:
            fn = getattr(call, "function", None)
            tool_args.append((getattr(fn, "arguments", None) or "") if fn else "")
            phase = "tool_call"
    return {"text": "".join(text), "reasoning": "".join(reasoning), "tool_args": "".join(tool_args), "phase": phase}


class LiveModel(LitellmModel):
    abort_exceptions = [*LitellmModel.abort_exceptions, GenerationCut]  # a cut is final, never retried

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.deadline: float | None = None
        """Clock time (time.time()) to cut the next call off at; set by the live agent around each call."""

    def query(self, messages: list[dict], **kwargs) -> dict:
        if self.deadline is not None:
            kwargs["_deadline"] = self.deadline
        return super().query(messages, **kwargs)

    def _query(self, messages: list[dict], _deadline: float | None = None, **kwargs):
        if _deadline is None:
            return super()._query(messages, **kwargs)
        return asyncio.run(self._stream(messages, _deadline, **kwargs))

    async def _stream(self, messages: list[dict], deadline: float, **kwargs):
        chunks: list = []
        started = time.time()

        async def consume():
            stream = await litellm.acompletion(
                model=self.config.model_name, messages=messages, tools=[BASH_TOOL], stream=True,
                stream_options={"include_usage": True}, **(self.config.model_kwargs | kwargs),
            )
            try:
                async for chunk in stream:
                    chunks.append(chunk)
            finally:
                await stream.aclose()  # also on cancellation: closing the connection ends the request

        try:
            await asyncio.wait_for(consume(), timeout=max(0.0, deadline - started))
        except TimeoutError:
            partial = summarize_chunks(chunks)
            partial |= {"seconds": round(time.time() - started, 2), "chunks": len(chunks),
                        "cost": self._estimate_cost(messages, partial), "cost_estimated": True}
            raise GenerationCut(partial) from None
        return litellm.stream_chunk_builder(chunks, messages=messages)

    def _estimate_cost(self, messages: list[dict], partial: dict) -> float:
        """A cut stream reports no usage: count the prompt and what had arrived. Hidden reasoning and prompt caching
        are not seen, so this is approximate."""
        try:
            prompt = litellm.token_counter(model=self.config.model_name, messages=messages)
            output = litellm.token_counter(model=self.config.model_name,
                                           text=partial["reasoning"] + partial["text"] + partial["tool_args"])
            cost_in, cost_out = litellm.cost_per_token(model=self.config.model_name, prompt_tokens=prompt,
                                                       completion_tokens=output)
            return round(cost_in + cost_out, 6)
        except Exception as e:  # unpriced (local) models
            logger.debug(f"no cost estimate for {self.config.model_name}: {e}")
            return 0.0
