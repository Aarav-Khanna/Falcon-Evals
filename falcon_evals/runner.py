"""Run an eval file: every benchmark against every model."""

import os
import re
import signal
import time
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import yaml

from . import benchmark
from .oracle import CHEATER, oracle
from .oracle import NAME as ORACLE
from .recorder import BUDGET, RUN_DIR

KEYS = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY",),
    "grok": ("XAI_API_KEY", "GROK_API_KEY"),
}
KNOWN = {"name", "benchmarks", "samples", "models", "epochs", "sandbox", "limits", "config", "max_tasks", "efforts", "budget"}
SCRIPTED = (ORACLE, CHEATER)
PRICES = Path(__file__).parent / "prices.yaml"


def has_key(model: str) -> bool:
    names = KEYS.get(model.split("/")[0])
    return names is None or any(os.environ.get(n) for n in names)


def load_eval(path: Path) -> dict[str, Any]:
    cfg = yaml.safe_load(path.read_text())
    if unknown := set(cfg) - KNOWN:
        raise ValueError(f"{path}: unknown setting(s) {', '.join(sorted(unknown))}")
    cfg.setdefault("name", path.stem)
    return cfg


def plan(cfg: dict[str, Any]) -> dict[str, Any]:
    specs, external, count = [], [], 0
    wanted = cfg.get("samples")
    for name in cfg["benchmarks"]:
        if path := benchmark.find(name):
            spec = benchmark.load(path)
            spec["path"] = path
            hits = [s for s in spec["samples"] if not wanted or s["id"] in wanted]
            count += len(hits)
            if hits:
                specs.append(spec)
        elif "/" in name or ".py" in name:
            external.append(name)
        else:
            raise ValueError(f"No benchmark called {name!r} in benchmarks/")
    if wanted:
        known = {s["id"] for spec in specs for s in spec["samples"]}
        if missing := set(wanted) - known:
            raise ValueError(f"Unknown sample(s): {', '.join(sorted(missing))}")
    ready = [m for m in cfg["models"] if has_key(m)]
    prices = yaml.safe_load(PRICES.read_text())
    paid = [m for m in ready if m not in SCRIPTED]
    usd = (cfg.get("limits") or {}).get("usd")
    runs = count * cfg.get("epochs", 1) * len(paid) * len(cfg.get("efforts") or [None])
    ceiling = usd * runs if usd else None
    if budget := cfg.get("budget"):
        ceiling = min(ceiling or budget, budget)
    return {
        "specs": specs, "external": external, "ready": ready, "prices": prices,
        "skipped": [m for m in cfg["models"] if m not in ready],
        "unpriced": [m for m in paid if m not in prices],
        "samples": count, "epochs": cfg.get("epochs", 1),
        "ceiling": ceiling, "efforts": cfg.get("efforts") or [None],
        "paid": bool(paid),
    }  # fmt: skip


def run(cfg: dict[str, Any], p: dict[str, Any], runs: Path, display: str = "rich") -> Path:
    from inspect_ai import eval as inspect_eval

    slug = re.sub(r"[^a-z0-9]+", "-", cfg["name"].lower()).strip("-")
    out = runs / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
    out.mkdir(parents=True)
    (out / "eval.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    os.environ[RUN_DIR] = str(out.resolve())
    os.environ[BUDGET] = str(cfg.get("budget") or "")
    if cfg.get("budget"):
        # The spending cap stops the run with an interrupt, which shells tell background jobs to ignore.
        signal.signal(signal.SIGINT, signal.default_int_handler)
    os.environ.setdefault("INSPECT_LOG_LEVEL", "warning")
    from . import registry  # noqa: F401

    limits = cfg.get("limits") or {}
    if p["external"] and find_spec("inspect_evals") is None and any("inspect_evals" in e for e in p["external"]):
        raise ValueError("Run `pip install inspect-evals` to use inspect_evals benchmarks")
    tasks = [benchmark.build_task(s["path"], cfg.get("sandbox", "auto")) for s in p["specs"]]
    usd = None if p["unpriced"] else limits.get("usd")
    register_prices(p["prices"])
    try:
        inspect_eval(
            [*tasks, *p["external"]],
            model=[oracle(p["specs"], m) if m in SCRIPTED else at_effort(m, e) for m in p["ready"] for e in p["efforts"]],
            sample_id=cfg.get("samples"),
            epochs=p["epochs"],
            message_limit=limits.get("messages"),
            time_limit=limits.get("seconds"),
            cost_limit=usd,
            fail_on_error=False,
            max_tasks=cfg.get("max_tasks", 8),
            log_dir=str(out / "logs"),
            display=display,
            **{"timeout": 600, **(cfg.get("config") or {})},
        )
    finally:
        (out / "done").touch()
    return out


def at_effort(model: str, effort: str | None) -> Any:
    from inspect_ai.model import GenerateConfig, get_model

    return get_model(model, config=GenerateConfig(reasoning_effort=effort), memoize=False) if effort else model


def preflight(models: list[str]) -> dict[str, str]:
    """Send each model one tiny request, so a bad key or empty account shows up now."""
    import asyncio

    from inspect_ai.model import GenerateConfig, get_model

    from .recorder import reason

    async def probe(name: str) -> str | None:
        try:
            config = GenerateConfig(max_retries=0, timeout=60, reasoning_effort="low")
            await get_model(name, config=config, memoize=False).generate("Reply with OK.")
        except Exception as e:
            attempt = getattr(e, "last_attempt", None)
            return reason(str(attempt.exception() if attempt else e))[:300]
        return None

    async def go() -> list[str | None]:
        return await asyncio.gather(*(probe(m) for m in models))

    return {m: problem for m, problem in zip(models, asyncio.run(go())) if problem}


def register_prices(prices: dict[str, Any]) -> None:
    from inspect_ai.model import ModelCost, ModelInfo, get_model_info, set_model_cost, set_model_info

    for model, cost in prices.items():
        if get_model_info(model) is None:
            set_model_info(model, ModelInfo())
        set_model_cost(model, ModelCost(**cost))
