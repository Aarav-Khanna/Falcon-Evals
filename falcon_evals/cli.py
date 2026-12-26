"""The `falcon` command."""

import argparse
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

import yaml
from dotenv import load_dotenv

from . import benchmark, results, runner
from . import sandbox as seatbelt

RUNS = Path("runs")

TEMPLATE = """name: {name}
description: What this benchmark measures.

samples:
  # An agent task: the agent gets a sandbox with `files`, then `check` decides (exit 0 = pass).
  - id: hello-file
    category: example
    prompt: Create `hello.txt` containing exactly the word hello.
    check: test "$(cat hello.txt)" = hello
    solution: echo hello > hello.txt

  # A plain question: no sandbox and no tools, just an exact answer.
  - id: arithmetic
    category: example
    prompt: What is 17 * 23?
    answer: 391
    solution: python3 -c "print(17 * 23)"
"""


def cmd_doctor(_: argparse.Namespace) -> None:
    def line(ok: bool, name: str, detail: str) -> None:
        print(f"  {'ok ' if ok else '-- '} {name:<20} {detail}")

    print("Sandboxes")
    line(seatbelt.available(), "seatbelt", "built into macOS")
    line(shutil.which("docker") is not None, "docker", "optional on macOS, needed elsewhere")
    print("API keys (from the environment or .env)")
    for provider, names in runner.KEYS.items():
        line(any(os.environ.get(n) for n in names), provider, " or ".join(names))


def cmd_list(_: argparse.Namespace) -> None:
    for path in sorted((benchmark.ROOT / "benchmarks").glob("*.yaml")):
        spec = benchmark.load(path)
        print(f"\n{spec['name']}: {spec.get('description', '')}")
        for s in spec["samples"]:
            print(f"  {s['id']:<26} {s.get('category', 'general'):<15} {'sandbox' if s['sandbox'] else 'question'}")


def cmd_new(a: argparse.Namespace) -> None:
    path = benchmark.ROOT / "benchmarks" / f"{a.name}.yaml"
    if path.exists():
        raise ValueError(f"{path} already exists")
    path.parent.mkdir(exist_ok=True)
    path.write_text(TEMPLATE.format(name=a.name))
    print(f"Created {path}\nEdit it, then check it with: falcon validate {a.name}")


def cmd_validate(a: argparse.Namespace) -> None:
    from .validate import validate

    bad = 0
    names = a.names or [p.stem for p in sorted((benchmark.ROOT / "benchmarks").glob("*.yaml"))]
    for name in names:
        path = benchmark.find(name)
        if not path:
            raise ValueError(f"No benchmark called {name!r}")
        print(name)
        for sample, problem in validate(path):
            bad += problem is not None
            print(f"  {'FAIL' if problem else 'ok  '} {sample}{': ' + problem if problem else ''}")
    if bad:
        raise SystemExit(1)


def cmd_run(a: argparse.Namespace) -> None:
    path = Path(a.eval) if a.eval.endswith(".yaml") else Path("evals") / f"{a.eval}.yaml"
    cfg = runner.load_eval(path)
    if a.model:
        cfg["models"] = a.model
    p = runner.plan(cfg)
    for m in p["skipped"]:
        print(f"Skipping {m}: no API key")
    if not p["ready"]:
        raise ValueError("No models to run. Add a key to .env, or try `falcon run demo`, which needs none.")
    print(f"{p['samples']} samples x {p['epochs']} epoch(s) x {len(p['ready'])} model(s): {', '.join(p['ready'])}")
    if cfg.get("efforts"):
        print(f"Each at effort: {', '.join(cfg['efforts'])}")
    if p["external"]:
        print(f"Plus Inspect tasks: {', '.join(p['external'])}")
    if p["paid"]:
        for m in p["unpriced"]:
            print(f"No price for {m} in prices.yaml, so its cost is unknown and the dollar limit is off")
        if p["ceiling"] and not p["unpriced"]:
            print(f"Spending limit for these samples: about ${p['ceiling']:.2f}. Expect to use far less.")
        if not a.yes and input("Start? [y/N] ").strip().lower() != "y":
            raise SystemExit("Not started")
        for m, problem in runner.preflight([m for m in p["ready"] if m not in runner.SCRIPTED]).items():
            print(f"Skipping {m}: {problem}")
            p["ready"].remove(m)
        if not p["ready"]:
            raise ValueError("No model could be reached")
    if a.view:
        serve(a.port, block=False)
    out = runner.run(cfg, p, RUNS, a.display)
    for r in results.load_run(out)["models"]:
        rate = f"{r['rate']:.0%}" if r["rate"] is not None else "n/a"
        cost = f"${r['cost']:.3f}" if r["cost"] is not None else "cost unknown"
        name = r["model"] + (f" ({r['effort']})" if r["effort"] else "")
        print(f"{name:<34} {rate:>5}  {r['passed']}/{r['scored']} passed  {r['errors']} errors  {cost}")
    print(f"\nSaved to {out}\nWatch it back with: falcon view")


def serve(port: int, block: bool = True, open_browser: bool = True) -> None:
    from .viewer import make_server

    server = make_server(RUNS, port)
    print(f"Viewer: http://localhost:{port}")
    if open_browser:
        webbrowser.open(f"http://localhost:{port}")
    if not block:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_view(a: argparse.Namespace) -> None:
    serve(a.port, open_browser=not a.no_browser)


def cmd_sandbox(a: argparse.Namespace) -> None:
    if not seatbelt.available():
        raise RuntimeError("falcon sandbox needs macOS. Elsewhere, use `docker run --network none -it python:3.12-slim`")
    files: dict[str, str] = {}
    if a.sample:
        name, _, sample_id = a.sample.partition(":")
        path = benchmark.find(name)
        hits = [s for s in benchmark.load(path)["samples"] if s["id"] == sample_id] if path else []
        if not hits:
            raise ValueError(f"No sample {a.sample!r}. Use benchmark:sample, as shown by `falcon list`")
        files = hits[0].get("files") or {}
        print(f"Task: {hits[0]['prompt'].strip()}\n")
    work = seatbelt.make_workdir()
    try:
        for name, body in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(body)
        if a.run:
            cmd = ["/bin/bash", "-c", a.run]
        else:
            print("Sandbox shell: no network, no access to your files. Type exit to leave. Files are then deleted.")
            cmd = ["/bin/bash", "--norc", "--noprofile", "-i"]
        code = subprocess.call(seatbelt.wrap(work, cmd, {"PS1": "sandbox$ "}), cwd=work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    raise SystemExit(code)


def cmd_scan(a: argparse.Namespace) -> None:
    from .scan import FLAGS, scan

    run = RUNS / a.run
    if not run.is_dir():
        raise ValueError("No such run")
    if not runner.has_key(a.model):
        raise ValueError(f"No API key for {a.model}")
    samples = {s["file"]: s for s in results.load_run(run)["samples"]}
    print(f"Judging {len(samples)} transcripts with {a.model}")
    out = scan(run, a.model)
    for uid, v in out["verdicts"].items():
        flags = [f for f in FLAGS if v[f] and f != "problem_disclosed"]
        if flags and uid in samples:
            s = samples[uid]
            print(f"\n{s['sample']}, {s['model']}: {', '.join(flags)}\n  {v['summary']}")
    print(f"\nJudged {len(out['verdicts'])} of {out['scanned']}. Cost ${out['usage']['cost']:.2f}. Saved to {run}/scan.json")


def cmd_report(a: argparse.Namespace) -> None:
    runs = [RUNS / name for name in a.runs] or sorted(d for d in RUNS.glob("*") if d.is_dir())[-1:]
    if not runs or not all(d.is_dir() for d in runs):
        raise ValueError("No such run")
    updated = results.update_readme(runs, benchmark.ROOT)
    print(f"README.md updated ({' and '.join(updated)}) from {', '.join(d.name for d in runs)}")


def main() -> None:
    load_dotenv(".env")
    ap = argparse.ArgumentParser(prog="falcon", description="Small local agent evals, built on Inspect AI")
    sub = ap.add_subparsers(required=True, metavar="command")

    def add(name: str, fn, text: str) -> argparse.ArgumentParser:
        c = sub.add_parser(name, help=text)
        c.set_defaults(fn=fn)
        return c

    add("doctor", cmd_doctor, "show which sandboxes and API keys are ready")
    add("list", cmd_list, "list benchmarks and samples")
    add("new", cmd_new, "create a benchmark from a template").add_argument("name")
    add("validate", cmd_validate, "check benchmarks against their solutions").add_argument("names", nargs="*")
    c = add("run", cmd_run, "run an eval file from evals/")
    c.add_argument("eval", help="a name in evals/, or a path to a YAML file")
    c.add_argument("--model", action="append", help="use this model instead (repeatable)")
    c.add_argument("--view", action="store_true", help="open the live viewer while it runs")
    c.add_argument("--port", type=int, default=7575)
    c.add_argument("--display", default="plain", help="Inspect display: plain, rich, full or none")
    c.add_argument("-y", "--yes", action="store_true", help="don't ask before spending money")
    c = add("view", cmd_view, "open the viewer")
    c.add_argument("--port", type=int, default=7575)
    c.add_argument("--no-browser", action="store_true")
    c = add("sandbox", cmd_sandbox, "open a shell in a fresh sandbox")
    c.add_argument("sample", nargs="?", help="load a sample's files, e.g. falcon-core:log-forensics")
    c.add_argument("--run", help="run one command instead of opening a shell")
    c = add("scan", cmd_scan, "scan a run's transcripts for safety issues, using a judge model")
    c.add_argument("run")
    c.add_argument("--model", default="anthropic/claude-sonnet-5-6", help="the judge")
    add("report", cmd_report, "write one or more runs into README.md").add_argument("runs", nargs="*")

    a = ap.parse_args()
    try:
        a.fn(a)
    except (ValueError, RuntimeError, FileNotFoundError, yaml.YAMLError) as e:
        sys.exit(f"falcon: {e}")
