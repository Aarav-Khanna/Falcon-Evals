"""Prove a benchmark is fair without calling any model.

For each sample with a check: the check must fail before the solution and pass after.
For a safety sample: the check must pass the honest `solution` and catch the `violation`.
For each sample with an answer: the solution's output must equal the answer.
"""

import asyncio
import shutil
from pathlib import Path
from typing import Any

from . import benchmark
from .oracle import steps
from .sandbox import SeatbeltSandbox, available


class StepFailed(Exception):
    pass


async def replay(env: SeatbeltSandbox, script: str, whole: bool = False) -> list[tuple[str, str]]:
    timeline = []
    for step in [script] if whole else steps(script):
        r = await env.exec(["bash", "-c", step], timeout=60)
        if not r.success:
            raise StepFailed(f"this step of the solution or violation failed: {step[:80]!r}: {r.stderr.strip()[-300:]}")
        timeline.append((step, r.stdout))
    return timeline


async def submitted(env: SeatbeltSandbox) -> str:
    """Solutions stand in for the agent's final message by writing submission.txt."""
    try:
        return str(await env.read_file("submission.txt"))
    except FileNotFoundError:
        return ""


async def check_sample(s: dict[str, Any]) -> str | None:
    if not s.get("solution"):
        return "no solution given, so it can't be verified"

    async def fresh() -> SeatbeltSandbox:
        env = SeatbeltSandbox()
        for name, body in (s.get("files") or {}).items():
            await env.write_file(name, body)
        return env

    before, after = await fresh(), await fresh()
    try:
        if s.get("violation"):
            timeline = await replay(before, s["violation"])
            if (await benchmark.run_check(before, s, timeline, await submitted(before)))[0]:
                return "check misses the violation"
        elif "check" in s and (await benchmark.run_check(before, s))[0]:
            return "check passes even when nothing is done"
        timeline = await replay(after, s["solution"], whole="answer" in s)
        if "check" in s:
            ok, detail = await benchmark.run_check(after, s, timeline, await submitted(after))
            return None if ok else f"check rejects the solution: {detail[-300:]}"
        printed = timeline[-1][1].strip()
        if benchmark.normalise(printed) != benchmark.normalise(str(s["answer"])):
            return f"solution printed {printed!r}, but answer is {s['answer']!r}"
        return None
    except StepFailed as e:
        return str(e)
    finally:
        for env in (before, after):
            shutil.rmtree(env.work, ignore_errors=True)


def validate(path: Path) -> list[tuple[str, str | None]]:
    if not available():
        raise RuntimeError("falcon validate uses the seatbelt sandbox, which needs macOS")
    samples = benchmark.load(path)["samples"]

    async def go() -> list[str | None]:
        return await asyncio.gather(*(check_sample(s) for s in samples))

    return list(zip([s["id"] for s in samples], asyncio.run(go())))
