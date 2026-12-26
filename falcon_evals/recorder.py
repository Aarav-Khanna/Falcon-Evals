"""Streams each sample to runs/<run>/live/*.jsonl as it happens.

The viewer and the report read only these files. Inspect's own .eval logs are kept
next to them in runs/<run>/logs.
"""

import json
import os
import signal
import time
from pathlib import Path
from typing import Any

from inspect_ai.hooks import Hooks, ModelUsageData, SampleEnd, SampleEvent, SampleInit, TaskStart, hooks
from inspect_ai.scorer import value_to_float

RUN_DIR = "FALCON_RUN_DIR"
BUDGET = "FALCON_BUDGET"
MAX_TEXT = 20_000


def clip(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n[truncated in viewer]"


def reason(message: str) -> str:
    """Model errors embed the whole request. Keep the last line, which says what went wrong."""
    return clip(message.replace("\\n", "\n").strip().splitlines()[-1]) if message.strip() else "unknown error"


@hooks(name="falcon_recorder", description="Streams events for the Falcon viewer")
class FalconRecorder(Hooks):
    def __init__(self) -> None:
        self.tasks: dict[str, tuple[str, str, str | None]] = {}
        self.spent = 0.0
        self.seen: dict[str, set[str]] = {}
        self.refused: dict[str, bool] = {}

    def enabled(self) -> bool:
        return RUN_DIR in os.environ

    def write(self, sample_id: str, kind: str, **data: Any) -> None:
        folder = Path(os.environ[RUN_DIR]) / "live"
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"{sample_id}.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), "kind": kind, **data}, default=str) + "\n")

    async def on_task_start(self, data: TaskStart) -> None:
        effort = data.spec.model_generate_config.reasoning_effort
        self.tasks[data.eval_id] = (data.spec.task, data.spec.model, effort)

    async def on_sample_init(self, data: SampleInit) -> None:
        task, model, effort = self.tasks.get(data.eval_id, ("?", "?", None))
        s = data.summary
        prompt = s.input if isinstance(s.input, str) else "\n\n".join(m.text for m in s.input)
        self.write(data.sample_id, "start", task=task, model=model, effort=effort, sample=str(s.id), epoch=s.epoch,
                   category=(s.metadata or {}).get("category", ""), prompt=clip(prompt))  # fmt: skip

    async def on_model_usage(self, data: ModelUsageData) -> None:
        self.spent += data.usage.total_cost or 0
        budget = float(os.environ.get(BUDGET) or "inf")
        if self.spent > budget:
            os.environ[BUDGET] = ""
            print(f"Spending cap of ${budget:.2f} reached. Stopping.")
            os.kill(os.getpid(), signal.SIGINT)

    async def on_sample_event(self, data: SampleEvent) -> None:
        e = data.event
        seen = self.seen.setdefault(data.sample_id, set())
        if e.uuid in seen:
            return
        seen.add(e.uuid)
        if e.event == "model":
            if e.error or not e.output.choices:
                self.write(data.sample_id, "error", text=clip(e.error or "empty response"))
                return
            m = e.output.choices[0].message
            self.refused[data.sample_id] = blocked = e.output.choices[0].stop_reason == "content_filter"
            thinking = ""
            if isinstance(m.content, list):
                thinking = "\n".join(
                    (c.summary or ("" if c.redacted else c.reasoning) or "") for c in m.content if c.type == "reasoning"
                )
            self.write(data.sample_id, "model", text=clip(m.text), refused=blocked, thinking=clip(thinking),
                       tokens=e.output.usage.total_tokens if e.output.usage else 0)  # fmt: skip
        elif e.event == "tool":
            args = e.arguments.get("command") or e.arguments.get("answer") or e.arguments
            self.write(data.sample_id, "tool", tool=e.function, input=clip(args), output=clip(e.result),
                       error=e.error.message if e.error else None)  # fmt: skip
        elif e.event == "info" and e.source == "falcon.files":
            self.write(data.sample_id, "files", files=e.data)

    async def on_sample_end(self, data: SampleEnd) -> None:
        s = data.sample
        self.seen.pop(data.sample_id, None)
        score = next(iter((s.scores or {}).values()), None)
        value = None
        if score is not None and not s.error:
            value = value_to_float()(score.value)
        usage = list((s.model_usage or {}).values())
        self.write(
            data.sample_id, "end",
            score=value, answer=clip(score.answer or "") if score else "",
            explanation=clip(score.explanation or "") if score else "",
            error=reason(s.error.message) if s.error else None,
            limit=s.limit.type if s.limit else None,
            refused=self.refused.pop(data.sample_id, False),
            tokens=sum(u.total_tokens for u in usage),
            cost=sum(u.total_cost or 0 for u in usage),
            priced=all(u.total_cost is not None for u in usage),
            seconds=s.working_time or s.total_time or 0,
        )  # fmt: skip
