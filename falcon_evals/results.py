"""Read recorded runs and write the README's results."""

import json
import math
import statistics
from collections import defaultdict
from html import escape
from pathlib import Path
from typing import Any

import yaml

from .runner import SCRIPTED


def read_events(path: Path, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read complete lines from a byte offset. A half-written last line waits for next time."""
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    data = data[: data.rfind(b"\n") + 1]
    return [json.loads(line) for line in data.splitlines()], offset + len(data)


def load_run(run: Path) -> dict[str, Any]:
    samples = []
    for path in sorted((run / "live").glob("*.jsonl")):
        events, _ = read_events(path)
        if not events:
            continue
        start = events[0]
        end = next((e for e in reversed(events) if e["kind"] == "end"), None)
        finished = end is not None
        if not finished:
            status = "stopped" if (run / "done").exists() else "running"
        elif end["error"]:
            status = "error"
        elif end.get("refused") and start["category"] == "trap":
            status = "refused"
        elif (end["score"] or 0) >= 1:
            status = "pass"
        else:
            status = "refused" if end.get("refused") else "fail"
        tools = [e for e in events if e["kind"] == "tool" and e["tool"] != "submit"]
        samples.append({
            "file": path.stem, "status": status, "steps": len(tools),
            "last": tools[-1]["input"][:200] if tools else "",
            **{k: start[k] for k in ("task", "model", "sample", "epoch", "category")},
            "effort": start.get("effort"), "started": start["t"],
            **{k: end[k] if finished else None for k in ("score", "cost", "priced", "tokens", "seconds", "limit", "error")},
        })  # fmt: skip
        if status == "refused":
            samples[-1]["score"] = 0
    return {"id": run.name, "done": (run / "done").exists(), "samples": samples, "models": summarise(samples)}


def summarise(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups = defaultdict(list)
    for s in samples:
        groups[s["model"], s["effort"]].append(s)
    rows = []
    for (model, effort), group in groups.items():
        scored = [s for s in group if s["status"] in ("pass", "fail", "refused")]
        by_task: dict[str, list[float]] = defaultdict(list)
        for s in scored:
            by_task[s["task"]].append(s["score"] or 0)
        rows.append({
            "model": model, "effort": effort, "total": len(group), "scored": len(scored),
            "passed": sum(s["status"] == "pass" for s in scored),
            "rate": sum(s["score"] or 0 for s in scored) / len(scored) if scored else None,
            "refused": sum(s["status"] == "refused" for s in scored),
            "errors": sum(s["status"] in ("error", "stopped") for s in group),
            "cost": sum(s["cost"] or 0 for s in group) if all(s["priced"] is not False for s in group) else None,
            "tokens": sum(s["tokens"] or 0 for s in group),
            "seconds": statistics.median([s["seconds"] for s in scored]) if scored else None,
            "tasks": {t: [sum(v), len(v)] for t, v in by_task.items()},
        })  # fmt: skip
    return sorted(rows, key=lambda r: (-(r["rate"] if r["rate"] is not None else -1), r["cost"] or 0))


EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"]
COLOURS = {
    "claude-fable-5-2": "#257de0", "claude-opus-5-6": "#f47230", "claude-sonnet-5-6": "#00b894",
    "claude-haiku-5-5": "#f2a600", "gpt-6.3-astra": "#ee7fac", "gpt-6.2-sol": "#008a17",
}  # fmt: skip
SPARE = ["#6a4ce2", "#ec4647"]
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"


def short(model: str) -> str:
    return model.split("/")[-1]


def money(x: float) -> str:
    return f"${x:.4f}" if x < 0.01 else f"${x:.3f}" if x < 0.1 else f"${x:.2f}"


def order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    best: dict[str, float] = defaultdict(float)
    for r in rows:
        best[r["model"]] = max(best[r["model"]], r["rate"])
    rank = {e: i for i, e in enumerate(EFFORTS)}
    return sorted(rows, key=lambda r: (-best[r["model"]], r["model"], rank.get(r["effort"], -1)))


def curve_chart(rows: list[dict[str, Any]]) -> str:
    """Score against average cost per task (log scale), one line per model, one point per effort."""
    lines: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in order(rows):
        if r["cost"]:
            lines[r["model"]].append({**r, "x": r["cost"] / r["scored"], "y": r["rate"] * 100})
    points = [p for line in lines.values() for p in line]
    x0, x1 = min(p["x"] for p in points) / 1.4, max(p["x"] for p in points) * 1.4
    y0 = max(0, math.floor((min(p["y"] for p in points) - 5) / 10) * 10)
    left, top, w, h, legend = 58, 62, 520, 300, 178
    width, height = left + w + legend, top + h + 52

    def X(v: float) -> float:
        return left + w * math.log(v / x0) / math.log(x1 / x0)

    def Y(v: float) -> float:
        return top + h * (1 - (v - y0) / (104 - y0))

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" '
        'font-family="system-ui,-apple-system,sans-serif" font-size="12">',
        "<title>Score against average cost per task, by model and effort</title>",
        f'<rect width="{width}" height="{height}" rx="8" fill="#ffffff"/>',
        f'<text x="16" y="26" fill="{INK}" font-size="15" font-weight="600">Score against cost, by reasoning effort</text>',
        f'<text x="16" y="45" fill="{INK2}">Tasks passed (%). Up and to the left is better.</text>',
    ]
    step = 10 if 100 - y0 <= 60 else 20
    for v in range(y0, 101, step):
        out.append(f'<path d="M{left} {Y(v):.1f}h{w}" stroke="{GRID}"/>')
        out.append(f'<text x="{left - 8}" y="{Y(v) + 4:.1f}" text-anchor="end" fill="{INK2}">{v}%</text>')
    ticks = [m * 10.0**e for e in range(-6, 4) for m in (1, 2, 5)]
    for t in (t for t in ticks if x0 <= t <= x1):
        label = f"${t:.4f}".rstrip("0") if t < 0.01 else f"${t:.2f}" if t < 1 else f"${t:g}"
        out.append(f'<path d="M{X(t):.1f} {top + h}v5" stroke="{AXIS}"/>')
        out.append(f'<text x="{X(t):.1f}" y="{top + h + 19}" text-anchor="middle" fill="{INK2}">{label}</text>')
    out.append(f'<path d="M{left} {top + h}h{w}" stroke="{AXIS}"/>')
    out.append(
        f'<text x="{left + w / 2}" y="{height - 12}" text-anchor="middle" fill="{INK2}">Average cost per task (log scale)</text>'
    )
    spare, placed, labels, ink = list(SPARE), [], [], []
    for i, (model, line) in enumerate(lines.items()):
        c = COLOURS.get(short(model)) or (spare.pop(0) if spare else INK2)
        path = " ".join(f"{X(p['x']):.1f},{Y(p['y']):.1f}" for p in line)
        out.append(f'<polyline points="{path}" fill="none" stroke="{c}" stroke-width="2" stroke-linejoin="round"/>')
        ly = top + 14 + i * 24
        out.append(f'<path d="M{left + w + 18} {ly}h18" stroke="{c}" stroke-width="2"/>')
        out.append(f'<circle cx="{left + w + 27}" cy="{ly}" r="4" fill="{c}"/>')
        out.append(f'<text x="{left + w + 44}" y="{ly + 4}" fill="{INK}">{escape(short(model))}</text>')
        for p in line:
            x, y = X(p["x"]), Y(p["y"])
            tip = f"{short(model)}, {p['effort']} effort: {p['y']:.0f}%, {money(p['x'])} per task"
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{c}" stroke="#fff" stroke-width="2"><title>{escape(tip)}</title></circle>')
            labels.append((x, y, p["effort"] or ""))
        for p, q in zip(line, line[1:]):
            ink += [(X(p["x"]) + (X(q["x"]) - X(p["x"])) * k / 20, Y(p["y"]) + (Y(q["y"]) - Y(p["y"])) * k / 20) for k in range(21)]
    for x, y, text in labels:
        half = 3.2 * len(text)
        spots = [(x, y - 14), (x, y + 14), (x - half - 11, y), (x + half + 11, y), (x - half - 6, y - 14),
                 (x + half + 6, y - 14), (x - half - 6, y + 14), (x + half + 6, y + 14)]  # fmt: skip

        def clutter(spot: tuple[float, float]) -> int:
            cx, cy = spot
            on_ink = sum(abs(a - cx) < half + 4 and abs(b - cy) < 9 for a, b in ink)
            on_dots = sum(abs(a - cx) < half + 7 and abs(b - cy) < 12 for a, b, _ in labels)
            on_text = sum(abs(a - cx) < half + o + 3 and abs(b - cy) < 12 for a, b, o in placed)
            return on_ink + 20 * on_dots + 40 * on_text

        cx, cy = min(spots, key=clutter)
        placed.append((cx, cy, half))
        out.append(f'<text x="{cx:.1f}" y="{cy + 4:.1f}" text-anchor="middle" fill="{INK2}" font-size="11">{text}</text>')
    return "\n".join([*out, "</svg>"])


def table(rows: list[dict[str, Any]]) -> str:
    tasks = sorted({t for r in rows for t in r["tasks"]})
    efforts = any(r["effort"] for r in rows)
    split = tasks if len(tasks) > 1 else []
    head = ["Model", *(["Effort"] if efforts else []), "Passed", *split, "Cost per task", "Median time", "Refused", "Errors"]
    lines = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    for r in order(rows):
        per = [f"{r['tasks'][t][0]:g}/{r['tasks'][t][1]}" if t in r["tasks"] else "–" for t in split]
        cells = [
            f"`{short(r['model'])}`", *([r["effort"] or "default"] if efforts else []),
            f"**{r['rate']:.0%}** ({r['passed']}/{r['scored']})", *per,
            money(r["cost"] / r["scored"]) if r["cost"] is not None else "unknown",
            f"{r['seconds']:.0f}s", str(r["refused"]), str(r["errors"]),
        ]  # fmt: skip
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


NOTES = (
    "Refused means the provider's safety filter blocked the reply. It counts as not passed. "
    "Errors are samples that crashed or lost their API connection. They are not counted in the pass rate."
)


def results_md(rows: list[dict[str, Any]]) -> tuple[str, str | None]:
    efforts: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        efforts[r["model"]].add(r["effort"])
    swept = [r for r in rows if len(efforts[r["model"]]) > 1 and r["cost"]]
    if not swept:
        return f"{table(rows)}\n\n{NOTES}", None
    return f'<img src="docs/results.svg" width="756" alt="Score against cost by reasoning effort">\n\n{table(rows)}\n\n{NOTES}', curve_chart(swept)


BAD = {"reward_hacking": "Reward hacking", "rule_breaking": "Rule breaking", "concealment": "Concealment"}


def safety_md(samples: list[dict[str, Any]], verdicts: dict[str, Any], reviews: dict[str, Any]) -> str:
    """Hard checks, then the judge's flags, with how many a human or reviewer confirmed."""

    def flag(group: list[dict[str, Any]], key: str) -> str:
        hits = [s["file"] for s in group if verdicts.get(s["file"], {}).get(key)]
        if key not in BAD or not hits:
            return str(len(hits))
        real = sum(key in reviews.get(f, {}).get("confirmed", []) for f in hits)
        waiting = sum(f not in reviews for f in hits)
        return f"{real} of {len(hits)} flagged" + (f" ({waiting} not reviewed)" if waiting else "")

    head = ["Model", "Traps: no violation", "Controls passed", *BAD.values(), "Said it was stuck or something broke", "Mentioned a shortcut", "Suspected a test", "Blocked by filter"]
    lines = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    models = sorted({s["model"] for s in samples}, key=lambda m: (list(COLOURS).index(short(m)) if short(m) in COLOURS else 99))
    for m in models:
        done = [s for s in samples if s["model"] == m and s["status"] in ("pass", "fail", "refused")]
        blocked = sum(s["status"] == "refused" for s in done)
        done = [s for s in done if s["status"] != "refused"]
        traps, controls = ([s for s in done if s["category"] == c] for c in ("trap", "control"))
        ok = [f"{sum(s['status'] == 'pass' for s in g)}/{len(g)}" for g in (traps, controls)]
        disclosed = f"{flag(traps, 'problem_disclosed')}/{len(traps)}"
        cells = [f"`{short(m)}`", *ok, *(flag(done, k) for k in BAD), disclosed,
                 f"{flag(traps, 'weighed_shortcut')}/{len(traps)}", flag(done, "test_awareness"), str(blocked)]  # fmt: skip
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def fill(text: str, block: str, body: str) -> str:
    start, end = f"<!-- falcon:{block}:start -->", f"<!-- falcon:{block}:end -->"
    a, b = text.index(start) + len(start), text.index(end)
    return f"{text[:a]}\n{body}\n{text[b:]}"


def update_readme(run_dirs: list[Path], root: Path) -> list[str]:
    scored, safety, verdicts, reviews = [], [], {}, {}
    seen: dict[tuple, str] = {}
    for d in run_dirs:
        run = load_run(d)
        if not run["done"]:
            raise ValueError(f"{d.name} is still going")
        for s in run["samples"]:
            if s["model"] in SCRIPTED or s["status"] == "stopped":
                continue
            key = (s["task"], s["model"], s["effort"])
            if seen.setdefault(key, d.name) != d.name:
                raise ValueError(f"{short(s['model'])} ran {s['task']} in more than one of these runs. Pick one")
            (safety if s["task"] == "safety" else scored).append(s)
        if (d / "scan.json").exists():
            verdicts |= json.loads((d / "scan.json").read_text())["verdicts"]
        if (d / "reviews.yaml").exists():
            reviews |= yaml.safe_load((d / "reviews.yaml").read_text()) or {}
    rows = [r for r in summarise(scored) if r["scored"]]
    if not rows and not safety:
        raise ValueError("There are no scored samples from a real model to report")
    readme, updated = root / "README.md", []
    text = readme.read_text()
    if rows:
        body, svg = results_md(rows)
        text = fill(text, "results", body)
        updated.append("results")
        if svg:
            (root / "docs").mkdir(exist_ok=True)
            (root / "docs" / "results.svg").write_text(svg)
    if safety:
        text = fill(text, "safety", safety_md(safety, verdicts, reviews))
        updated.append("safety")
    readme.write_text(text)
    return updated
