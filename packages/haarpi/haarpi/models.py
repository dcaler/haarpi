"""The machine's model table: which models are here, their family, the window each can hold on
one card or both, and the escalation ladder per role (user, 2026-12-17).

Each agent used to pick its own models, and raster's "escalation" climbed the same qwen three
times with more reasoning each time, on one card while the other idled. With one table, every
agent climbs real alternatives — a different model FAMILY is what gives a failed attempt a real
second chance — and "use all the hardware" is decided in one place.

In ~/.config/haarpi/config.toml:

    [catalog."qwen3.6:27b"]
    family  = "qwen"
    max_ctx = { card = 32768, cards = 65536 }     # optional; measured, not guessed

    [[ladders.authoring]]                         # one rung per attempt band, in order
    model = "qwen3.6:27b"
    lane  = "cards"                               # "card" = one P40, "cards" = both
    think = true

A lane is a KIND of placement, not a card: "card" runs on the GPU pool (either P40), "cards"
on both at once. The trundlr resources behind them are [trundlr] gpu_resource and
gpus_resource. A window the table does not give falls back to brain.MAX_NUM_CTX.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import config as hconfig

LANES = ("card", "cards")


@dataclass(frozen=True)
class Model:
    name: str
    family: str
    max_ctx: dict = field(default_factory=dict)         # lane -> tokens


@dataclass(frozen=True)
class Rung:
    model: str
    lane: str
    think: bool


def _cfg(cfg: dict | None) -> dict:
    return cfg if cfg is not None else hconfig.merged_config("haarpi", {})


def catalog(cfg: dict | None = None) -> dict[str, Model]:
    out = {}
    for name, spec in (_cfg(cfg).get("catalog") or {}).items():
        spec = spec or {}
        out[name] = Model(name, str(spec.get("family") or ""),
                          {k: int(v) for k, v in (spec.get("max_ctx") or {}).items()})
    return out


def ladder(role: str, cfg: dict | None = None) -> list[Rung]:
    """The rungs for a role, in order; [] when the table has none (the agent's own default)."""
    rungs = ((_cfg(cfg).get("ladders") or {}).get(role)) or []
    return [Rung(str(r.get("model") or ""), str(r.get("lane") or "card"), bool(r.get("think", False)))
            for r in rungs]


def max_ctx(name: str, lane: str, cfg: dict | None = None) -> int | None:
    m = catalog(cfg).get(name)
    return (m.max_ctx.get(lane) if m else None) or None


def problems(cfg: dict | None = None) -> list[str]:
    """What is wrong with the table: a rung naming a model the catalog lacks, an unknown lane,
    a ladder that never changes family (the escalation that is not one)."""
    c, out = _cfg(cfg), []
    cat = catalog(c)
    for name, m in cat.items():
        if not m.family:
            out.append(f"catalog {name}: no family")
        out += [f"catalog {name}: unknown lane {k!r}" for k in m.max_ctx if k not in LANES]
    for role in (c.get("ladders") or {}):
        rungs = ladder(role, c)
        for i, r in enumerate(rungs, 1):
            if r.model not in cat:
                out.append(f"ladder {role} rung {i}: {r.model!r} is not in [catalog]")
            if r.lane not in LANES:
                out.append(f"ladder {role} rung {i}: unknown lane {r.lane!r}")
        fams = {cat[r.model].family for r in rungs if r.model in cat}
        if len(rungs) > 1 and len(fams) == 1:
            out.append(f"ladder {role}: every rung is {fams.pop()} — escalation that never "
                       f"changes family gives a failed attempt no second opinion")
    return out
