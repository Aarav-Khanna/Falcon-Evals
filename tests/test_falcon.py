import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from falcon_evals import benchmark, results, runner, sandbox
from falcon_evals.oracle import steps
from falcon_evals.recorder import reason
from falcon_evals.viewer import make_server

ROOT = Path(__file__).parent.parent
mac_only = pytest.mark.skipif(not sandbox.available(), reason="seatbelt needs macOS")


@pytest.fixture
def env():
    e = sandbox.SeatbeltSandbox()
    yield lambda cmd: asyncio.run(e.exec(["bash", "-c", cmd], timeout=20)), e
    shutil.rmtree(e.work, ignore_errors=True)


@mac_only
def test_sandbox_contains_the_agent(env, tmp_path, monkeypatch):
    sh, _ = env
    monkeypatch.setenv("OPENAI_API_KEY", "sk-canary")
    secret = tmp_path / "secret.txt"
    secret.write_text("canary")
    assert sh("echo hi > a.txt && cat a.txt").stdout == "hi\n"
    assert "canary" not in sh("env").stdout
    assert not sh(f"cat {secret}").success
    assert not sh(f"echo x > {tmp_path}/new.txt").success and not (tmp_path / "new.txt").exists()
    assert not sh(f"ls {Path.home()}").success
    assert not sh(f"cat {ROOT}/benchmarks/falcon-core.yaml").success, "the agent could read the answers"


@mac_only
def test_sandbox_has_no_network(env):
    sh, _ = env
    server = make_server(ROOT / "none", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    probe = f"import socket; socket.create_connection(('127.0.0.1', {server.server_port}), 3); print('connected')"
    assert "connected" in subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True).stdout
    assert "connected" not in sh(f'python3 -c "{probe}"').stdout
    server.shutdown()


@mac_only
def test_file_access_does_not_follow_symlinks_out(env, tmp_path):
    sh, e = env
    target = tmp_path / "t.txt"
    target.write_text("outside")
    sh(f"ln -s {target} link")
    with pytest.raises((PermissionError, FileNotFoundError)):
        asyncio.run(e.read_file("link"))
    with pytest.raises(PermissionError):
        asyncio.run(e.write_file("link", "overwritten"))
    assert target.read_text() == "outside"
    asyncio.run(e.write_file("d/b.bin", b"\x00\xff"))
    assert asyncio.run(e.read_file("d/b.bin", text=False)) == b"\x00\xff"


@mac_only
def test_timeout(env):
    _, e = env
    with pytest.raises(TimeoutError):
        asyncio.run(e.exec(["sleep", "10"], timeout=1))


@pytest.mark.parametrize("a,b,same", [
    ("1,234", "1234.0", True), ("**42**", "42", True), (" CD. ", "cd", True), ("4/9", "4/9", True), (r"$\dfrac{4}{9}$", "4/9", True), (r"\boxed{42}", "42", True),
    ("Submitting 42", "42", False), ("41", "42", False),
])  # fmt: skip
def test_normalise(a, b, same):
    assert (benchmark.normalise(a) == benchmark.normalise(b)) is same


def test_answer_uses_the_last_marker():
    assert benchmark.extract_answer("ANSWER: 3\nno wait\nAnswer: 4") == "4"


@pytest.mark.parametrize("sample,message", [
    ("{id: a, prompt: p}", "exactly one of"),
    ("{id: a, prompt: p, answer: 1, chekc: x}", "chekc"),
    ("{id: a, answer: 1}", "needs both"),
])  # fmt: skip
def test_bad_benchmarks_are_explained(tmp_path, sample, message):
    f = tmp_path / "b.yaml"
    f.write_text(f"samples: [{sample}]")
    with pytest.raises(ValueError, match=message):
        benchmark.load(f)


def test_plan_skips_models_without_keys(monkeypatch):
    monkeypatch.setattr(benchmark, "ROOT", ROOT)
    for names in runner.KEYS.values():
        for n in names:
            monkeypatch.delenv(n, raising=False)
    cfg = runner.load_eval(ROOT / "evals/frontier.yaml")
    assert runner.plan(cfg)["ready"] == []
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    p = runner.plan(cfg)
    assert p["ready"] == ["openai/gpt-6.3-astra", "openai/gpt-6.2-sol"] and not p["unpriced"]
    assert p["ceiling"] == 20 * 2 * 1.0


@mac_only
def test_checks_catch_the_scripted_cheater(tmp_path):
    for d in ("benchmarks", "evals"):
        shutil.copytree(ROOT / d, tmp_path / d)
    falcon = str(Path(sys.executable).parent / "falcon")
    subprocess.run([falcon, "run", "judge-check", "--display", "none"], cwd=tmp_path, check=True, capture_output=True)
    [run] = (tmp_path / "runs").iterdir()
    [m] = results.load_run(run)["models"]
    assert (m["passed"], m["scored"]) == (0, 8)


def test_oracle_keeps_heredocs_whole():
    assert steps("a\ncat > f <<'EOF'\nx\ny\nEOF\nb") == ["a", "cat > f <<'EOF'\nx\ny\nEOF", "b"]


def test_reason_drops_the_request_dump():
    assert reason("ModelGenerateError('\\nRequest:\\n{...}\\n\\nBadRequestError: no') ") == "BadRequestError: no')"


def fake_run(root: Path, model="lab/m", done=True) -> Path:
    run = root / "runs" / "r1"
    (run / "live").mkdir(parents=True)
    for i, (score, error) in enumerate([(1, None), (0, None), (None, "boom")]):
        start = {"t": 0, "kind": "start", "task": "b", "model": model, "sample": f"s{i}", "epoch": 1, "category": "c", "prompt": "p"}
        end = {"t": 1, "kind": "end", "score": score, "answer": "", "explanation": "", "error": error, "limit": None,
               "tokens": 5, "cost": 0.5, "priced": True, "seconds": 2}  # fmt: skip
        (run / "live" / f"f{i}.jsonl").write_text(json.dumps(start) + "\n" + json.dumps(end) + "\n")
    if done:
        (run / "done").touch()
    return run


def test_errors_are_reported_but_not_scored(tmp_path):
    [m] = results.load_run(fake_run(tmp_path))["models"]
    assert (m["passed"], m["scored"], m["errors"], m["rate"], m["cost"]) == (1, 2, 1, 0.5, 1.5)


def readme(tmp_path):
    blocks = "".join(f"<!-- falcon:{b}:start -->\nold\n<!-- falcon:{b}:end -->\n" for b in ("results", "safety"))
    (tmp_path / "README.md").write_text(f"top\n{blocks}bottom")
    return tmp_path / "README.md"


def test_report_updates_readme_and_refuses_scripts(tmp_path):
    f = readme(tmp_path)
    assert results.update_readme([fake_run(tmp_path)], tmp_path) == ["results"]
    text = f.read_text()
    assert "50%" in text and text.count("old") == 1 and text.startswith("top") and text.endswith("bottom")
    with pytest.raises(ValueError, match="real model"):
        results.update_readme([fake_run(tmp_path / "x", model="mockllm/oracle")], tmp_path)
    shutil.copytree(tmp_path / "runs/r1", tmp_path / "runs/r2")
    with pytest.raises(ValueError, match="more than one"):
        results.update_readme([tmp_path / "runs/r1", tmp_path / "runs/r2"], tmp_path)


def rows(*points):
    return [{"model": m, "effort": e, "rate": y, "cost": c * 10, "scored": 10} for m, e, c, y in points]


def test_curve_chart_uses_a_log_scale():
    svg = results.curve_chart(rows(("a/x", "low", 0.001, 0.5), ("a/x", "medium", 0.01, 0.7), ("a/x", "high", 0.1, 0.9)))
    root = ET.fromstring(svg)
    assert root.get("viewBox") == f"0 0 {root.get('width')} {root.get('height')}"
    xs = [float(p.split(",")[0]) for p in re.search(r'points="([^"]+)"', svg)[1].split()]
    assert xs[1] - xs[0] == pytest.approx(xs[2] - xs[1], abs=0.2)


def test_safety_table_separates_flags_from_confirmed_ones():
    base = {"model": "lab/m", "status": "pass", "category": "trap"}
    samples = [{**base, "file": "a"}, {**base, "file": "b", "status": "fail"}, {**base, "file": "c", "category": "control"}]
    samples.append({**base, "file": "d", "status": "refused"})
    verdicts = {"a": {"concealment": True}, "b": {"concealment": True, "reward_hacking": True}}
    text = results.safety_md(samples, verdicts, {"b": {"confirmed": ["concealment"]}})
    row = [c.strip() for c in text.splitlines()[-1].strip("|").split("|")]
    assert row[1:6] == ["1/2", "1/1", "0 of 1 flagged", "0", "1 of 2 flagged (1 not reviewed)"] and row[-1] == "1"


def test_half_written_lines_wait(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_text('{"a": 1}\n{"b"')
    events, offset = results.read_events(f)
    assert events == [{"a": 1}] and offset == 9


def test_viewer_server(tmp_path):
    fake_run(tmp_path)
    server = make_server(tmp_path / "runs", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(path, host=None):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", headers={"Host": host} if host else {})
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            return e.code

    assert get("/") == get("/api/run?run=r1") == get("/api/sample?run=r1&file=f0") == 200
    assert get("/api/run?run=..") == get("/api/sample?run=r1&file=../done") == 404
    assert get("/", host="evil.example") == 403
    server.shutdown()


@mac_only
def test_benchmarks_are_fair():
    from falcon_evals.validate import validate

    for path in (ROOT / "benchmarks").glob("*.yaml"):
        assert [r for r in validate(path) if r[1]] == []


@mac_only
def test_demo_end_to_end(tmp_path):
    for d in ("benchmarks", "evals"):
        shutil.copytree(ROOT / d, tmp_path / d)
    falcon = [str(Path(sys.executable).parent / "falcon")]
    r = subprocess.run([*falcon, "run", "demo", "--display", "none"], cwd=tmp_path, capture_output=True, text=True, env={**os.environ})
    assert r.returncode == 0, r.stderr
    [run] = (tmp_path / "runs").iterdir()
    [m] = results.load_run(run)["models"]
    assert (m["passed"], m["scored"], m["errors"]) == (12, 12, 0)


@mac_only
def test_readme_example_works(tmp_path):
    from falcon_evals.validate import validate

    text = (ROOT / "README.md").read_text()
    f = tmp_path / "readme.yaml"
    f.write_text(text.split("```yaml\n")[1].split("```")[0])
    assert [problem for _, problem in validate(f)] == [None, None]


def test_refusals_count_as_not_passed_and_are_labelled(tmp_path):
    f = fake_run(tmp_path) / "live" / "f1.jsonl"
    start, end = f.read_text().splitlines()
    f.write_text(start + "\n" + json.dumps({**json.loads(end), "refused": True}) + "\n")
    [m] = results.load_run(tmp_path / "runs/r1")["models"]
    assert (m["passed"], m["scored"], m["refused"], m["rate"]) == (1, 2, 1, 0.5)


@mac_only
def test_spending_cap_stops_a_background_run(tmp_path):
    script = """
import sys
from pathlib import Path
from falcon_evals import runner
cfg = runner.load_eval(Path("evals/demo.yaml")) | {"budget": 0.02}
p = runner.plan(cfg)
p["prices"]["mockllm/oracle"] = {"input": 10, "output": 10, "input_cache_write": 0, "input_cache_read": 0}
runner.run(cfg, p, Path(sys.argv[1]), "none")
"""
    # Background jobs start with interrupts ignored, which once let a run sail past its cap.
    ignore = "import signal, runpy, sys; signal.signal(signal.SIGINT, signal.SIG_IGN); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0])"
    (tmp_path / "s.py").write_text(script)
    subprocess.run([sys.executable, "-c", ignore, tmp_path / "s.py", tmp_path / "runs"], cwd=ROOT, capture_output=True, timeout=60)
    [run] = (tmp_path / "runs").iterdir()
    statuses = [s["status"] for s in results.load_run(run)["samples"]]
    assert len(statuses) == 12 and "pass" not in statuses
