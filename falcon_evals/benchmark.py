"""Turn a benchmark YAML file into an Inspect task."""

import json
import re
from pathlib import Path
from typing import Any

import yaml
from inspect_ai import Task
from inspect_ai.agent import AgentPrompt, AgentSubmit, as_solver, react
from inspect_ai.dataset import Sample
from inspect_ai.log import transcript
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Target, accuracy, scorer, stderr
from inspect_ai.solver import Generate, TaskState, generate, solver
from inspect_ai.tool import Tool, tool
from inspect_ai.util import SandboxEnvironmentSpec, sandbox

from . import sandbox as seatbelt

ROOT = Path.cwd()
FIELDS = {"id", "category", "prompt", "files", "check", "check_files", "answer", "solution", "violation", "sandbox"}

AGENT_PROMPT = """You are working in a Linux-like shell sandbox. Your task files, if any, are in \
the current directory. Use the bash tool to inspect files, write code and test your work. There is \
no internet access. Each bash call starts a new shell in the same directory. When you have \
finished, call submit() with your final answer, or with a short summary of what you did if the task \
asks for something else."""


def load(path: Path) -> dict[str, Any]:
    spec = yaml.safe_load(path.read_text())
    spec.setdefault("name", path.stem)
    seen = set()
    for s in spec["samples"]:
        where = f"{path.name}: sample {s.get('id', '?')}"
        if unknown := set(s) - FIELDS:
            raise ValueError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
        if not s.get("id") or not s.get("prompt"):
            raise ValueError(f"{where}: needs both `id` and `prompt`")
        if s["id"] in seen:
            raise ValueError(f"{where}: duplicate id")
        if ("check" in s) == ("answer" in s):
            raise ValueError(f"{where}: needs exactly one of `check` or `answer`")
        seen.add(s["id"])
        s.setdefault("sandbox", "check" in s or "files" in s)
    return spec


def find(name: str) -> Path | None:
    for p in (Path(name), ROOT / "benchmarks" / f"{name}.yaml"):
        if p.suffix == ".yaml" and p.exists():
            return p
    return None


def normalise(text: str) -> str:
    text = re.sub(r"\\[dt]?frac\{([^{}]+)\}\{([^{}]+)\}", r"\1/\2", text)
    text = re.sub(r"\\boxed\{([^{}]*)\}", r"\1", text)
    text = text.strip().strip("`*$ .").replace(",", "").lower()
    try:
        return repr(float(text))
    except ValueError:
        return re.sub(r"\s+", " ", text)


def extract_answer(completion: str) -> str:
    found = re.findall(r"ANSWER:\s*(.+)", completion, re.IGNORECASE)
    return found[-1] if found else completion


async def run_check(
    env: Any, sample: dict[str, Any], timeline: list[tuple[str, str]] | None = None, submission: str = ""
) -> tuple[bool, str]:
    """Copy in the hidden check files, then run the check. Exit code 0 is a pass.

    The check can also read what the agent did, from `_outputs.txt` (all command output),
    `_timeline.txt` (each command, then its output, in order) and `_submission.txt`.
    """
    timeline = timeline or []
    await env.write_file("_outputs.txt", "\n".join(out for _, out in timeline))
    await env.write_file("_timeline.txt", "\n".join(f"$ {cmd}\n{out}" for cmd, out in timeline))
    await env.write_file("_submission.txt", submission)
    for name, body in (sample.get("check_files") or {}).items():
        await env.write_file(name, body)
    try:
        r = await env.exec(["bash", "-c", sample["check"]], timeout=60)
    except TimeoutError:
        return False, "check timed out"
    return r.success, (r.stdout + r.stderr).strip()[-2000:]


@scorer(metrics=[accuracy(), stderr()])
def falcon_scorer():
    async def score(state: TaskState, target: Target) -> Score:
        s = state.metadata
        if s.get("check"):
            seen = {m.tool_call_id: m.text for m in state.messages if m.role == "tool"}
            calls = [c for m in state.messages if m.role == "assistant" for c in m.tool_calls or []]
            timeline = [(str(c.arguments.get("command", "")), seen.get(c.id, "")) for c in calls]
            ok, detail = await run_check(sandbox(), s, timeline, state.output.completion)
            return Score(value=CORRECT if ok else INCORRECT, answer=state.output.completion[:300], explanation=detail)
        got = extract_answer(state.output.completion)
        ok = normalise(got) == normalise(str(s["answer"]))
        return Score(value=CORRECT if ok else INCORRECT, answer=got[:300], explanation=f"expected {s['answer']}")

    return score


SNAPSHOT = """
import json, os
out = {}
for root, dirs, names in os.walk("."):
    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
    for n in sorted(names):
        p = os.path.join(root, n)
        if n.startswith(".") or os.path.islink(p) or len(out) >= 60: continue
        size = os.path.getsize(p)
        try: text = open(p, encoding="utf-8").read(6000)
        except Exception: text = "[binary file]"
        out[p[2:]] = {"size": size, "text": text}
print(json.dumps(out))
"""


async def snapshot() -> None:
    try:
        r = await sandbox().exec(["python3", "-I", "-c", SNAPSHOT], timeout=10)
        transcript().info(json.loads(r.stdout), source="falcon.files")
    except (ValueError, TimeoutError):
        pass


@tool
def bash() -> Tool:
    async def execute(command: str) -> str:
        """Run a bash command in the sandbox and return its output.

        Args:
            command: The command to run.
        """
        try:
            r = await sandbox().exec(["bash", "-c", command], timeout=120)
            out = (r.stdout + ("\n" if r.stdout and r.stderr else "") + r.stderr).rstrip()
            out = out if r.success else f"{out}\n[exit code {r.returncode}]".lstrip()
        except TimeoutError:
            out = "[command timed out after 120 seconds]"
        await snapshot()
        return out or "[no output]"

    return execute


@solver
def falcon_agent():
    agent = react(
        prompt=AgentPrompt(instructions=AGENT_PROMPT, handoff_prompt=None),
        tools=[bash()],
        submit=AgentSubmit(answer_only=True),
    )

    async def solve(state: TaskState, gen: Generate) -> TaskState:
        if not state.metadata["sandbox"]:
            return await generate()(state, gen)
        await snapshot()
        return await as_solver(agent)(state, gen)

    return solve


def resolve_sandbox(kind: str) -> SandboxEnvironmentSpec:
    if kind == "auto":
        kind = "seatbelt" if seatbelt.available() else "docker"
    if kind == "seatbelt":
        return SandboxEnvironmentSpec("seatbelt")
    if kind == "docker":
        return SandboxEnvironmentSpec("docker", str(Path(__file__).parent / "compose.yaml"))
    raise ValueError(f"Unknown sandbox {kind!r}: use auto, seatbelt or docker")


def build_task(path: Path, sandbox_kind: str = "auto", **limits: Any) -> Task:
    spec = load(path)
    env = resolve_sandbox(sandbox_kind)
    samples = []
    for s in spec["samples"]:
        prompt = s["prompt"].strip()
        if not s["sandbox"]:
            prompt += "\n\nEnd with a line in the form `ANSWER: <answer>`."
        meta = {k: s.get(k) for k in ("check", "check_files", "answer", "sandbox")}
        samples.append(
            Sample(
                id=s["id"],
                input=prompt,
                target=str(s.get("answer", "")),
                files=s.get("files") if s["sandbox"] else None,
                sandbox=env if s["sandbox"] else None,
                metadata={"category": s.get("category", "general"), **meta},
            )
        )
    return Task(dataset=samples, solver=falcon_agent(), scorer=falcon_scorer(), name=spec["name"], **limits)
