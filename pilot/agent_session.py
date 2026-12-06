"""Shared pieces of a pilot trial: the pinned model settings and the JSON event sink."""
from __future__ import annotations

import json
import time
from pathlib import Path

MODEL = "gpt-6.2-sol"
EFFORT = "high"
MAX_COST_USD = 2.0
TIMEOUT_S = 1800


class Timed:
    """The JSON event sink, each line stamped with the seconds since the task was submitted."""

    def __init__(self, out, t0: float):
        self.out, self.t0, self.buf = out, t0, ""

    def write(self, text: str) -> int:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                event: dict
                try:
                    event = json.loads(line)
                except ValueError:
                    event = {"type": "raw", "text": line}
                event["t"] = round(time.time() - self.t0, 1)
                line = json.dumps(event, ensure_ascii=False)
            self.out.write(line + "\n")
        return len(text)

    def flush(self) -> None:
        self.out.flush()


def result_of(events: Path) -> dict:
    """The last result line of a run: its status and usage, or nothing when the run never got that far."""
    event = None
    if events.is_file():
        with events.open(encoding="utf-8") as f:
            for line in f:
                try:
                    candidate = json.loads(line)
                except ValueError:
                    continue
                if candidate.get("type") == "result":
                    event = candidate
    if event is None:
        return {}
    usage = event.get("usage") or {}
    return {"status": event.get("status"), "summary": event.get("summary"),
            **{k: usage.get(k) for k in ("model_calls", "tool_calls", "input_tokens", "cached_tokens",
                                         "cache_write_tokens", "output_tokens", "cost_usd")}}


def trial_overrides() -> dict:
    """The pinned model, effort and per-run cap, as session overrides."""
    from freehand.runtime import providers

    provider = providers.get(providers.RESPONSES)
    return {"model": MODEL, "reasoning_effort": EFFORT, "max_cost_usd": MAX_COST_USD,
            "provider": provider.name, "api_base": provider.api_base, "auth": "chatgpt", "api_key_env": None}

