"""A stand-in Anthropic client for the second opinion: answers by a word in the headlines."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from newsengine.clock import Clock

GUIDANCE = {"about_company": True, "event_type": "guidance", "happened": True}
TALK = {"about_company": True, "event_type": "exec_exit", "happened": False}
NOTHING = {"about_company": True, "event_type": "other", "happened": True}


class FakeClaude:
    """``answers``: word -> a dict, raw text, or an exception to raise. The first word found in
    the user message decides; without one the answer is ``other``."""

    def __init__(
        self, answers: dict[str, Any] | None = None, *, clock: Clock | None = None, delay: float = 0
    ) -> None:
        self.answers = answers or {}
        self.clock, self.delay = clock, delay
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        text = kwargs["messages"][0]["content"]
        if self.delay and self.clock is not None:
            await self.clock.sleep(self.delay)
        out = next((a for word, a in self.answers.items() if word in text), NOTHING)
        if isinstance(out, Exception):
            raise out
        return SimpleNamespace(
            model="claude-haiku-5-5",
            stop_reason="end_turn",
            content=[
                SimpleNamespace(type="text", text=out if isinstance(out, str) else json.dumps(out))
            ],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=40),
        )
