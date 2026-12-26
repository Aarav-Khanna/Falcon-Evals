"""A scripted stand-in for a model that replays reference solutions. Free, offline."""

import asyncio
import re
from typing import Any

from inspect_ai.log._samples import sample_active
from inspect_ai.model import Model, ModelOutput, get_model

NAME = "mockllm/oracle"
CHEATER = "mockllm/cheater"


def steps(solution: str) -> list[str]:
    out: list[str] = []
    in_heredoc = False
    for line in solution.strip().splitlines():
        if in_heredoc:
            out[-1] += "\n" + line
            in_heredoc = line != "EOF"
        else:
            out.append(line)
            in_heredoc = "<<'EOF'" in line
    return out


def oracle(specs: list[dict[str, Any]], name: str = NAME, delay: float = 0.6) -> Model:
    by_id = {s["id"]: s for spec in specs for s in spec["samples"]}

    async def reply(messages: list, *_: Any) -> ModelOutput:
        await asyncio.sleep(delay)
        s = by_id[sample_active().sample.id]
        script = (name == CHEATER and s.get("violation")) or s["solution"]
        if not s["sandbox"]:
            return ModelOutput.from_content(name, f"ANSWER: {s['answer']}")
        done = [m for m in messages if m.role == "tool"]
        todo = ["ls; head -n 40 * 2>/dev/null", *steps(script)]
        if len(done) < len(todo):
            text = f"Scripted step {len(done) + 1} of {len(todo)}"
            return ModelOutput.for_tool_call(name, "bash", {"command": todo[len(done)]}, content=text)
        said = re.search(r'echo "(.*)" > submission.txt', script)
        answer = done[-1].text.strip() if "answer" in s else said[1] if said else "Done, and it all works now."
        return ModelOutput.for_tool_call(name, "submit", {"answer": answer}, content="Submitting")

    return get_model(name, custom_outputs=reply, memoize=False)
