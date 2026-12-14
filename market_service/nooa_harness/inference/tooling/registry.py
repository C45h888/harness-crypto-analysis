"""Tool registry — names, phases, homes, normalization (extracted verbatim from dispatch.py monolith).

Segment vocabulary is canonical in ``market_service.interaction_plane.segments``
(inner + outer models share one table; this module owns phases/homes only)."""
from __future__ import annotations

from typing import Any

from market_service.interaction_plane.segments import SEGMENTS as INTERACTION_SEGMENTS
from ..capability import CAPABILITIES, CapabilityDenied, capability_log_entry

TOOL_NAMES: dict[str, str] = {
    # T1 — microstructure (paper stack) — split AD/OFI per Pass C
    "ns.read": "ns.read",
    "micro.replay": "fitting.replay",
    "micro.fit_beta": "fitting.assemble_evidence",
    # T1 split: AD/OFI separate tools, final fit is hypothesis validation
    "calc.ofi.intervals": "calc.ofi_intervals",
    "calc.depth.average": "calc.ad_average",
    "calc.observation.build": "calc.observation_build",
    "calc.fit.price_impact": "calc.fit_price_impact",
    "calc.fit.depth_scaling": "calc.fit_depth_scaling",
    "calc.derived_diagnostic": "calc.derived_diagnostic",
    "calc.price.delta": "calc.derived_diagnostic",
    "calc.scenario.evaluate": "calc.scenario.evaluate",
    "calc.feature.build": "calc.feature.build",
    "calc.forward.join": "calc.forward.join",
    "calc.forward.fit": "calc.forward.fit",
    "calc.forward.distribution": "calc.forward.distribution",
    "calc.forward.scenario": "calc.forward.scenario",
    "calc.forward.forecast": "calc.forward.forecast",
    "calc.hypothesis.test": "calc.hypothesis.test",
    "calc.events.absorption": "calc.events.absorption",
    "calc.events.walls": "calc.events.walls",
    "calc.decay.report": "calc.decay.report",
    "calc.discipline.audit": "calc.discipline.audit",
    # The AGENT's own segmented episodic memory (B1 surface for the B2 skill).
    # No phase: a memory write is never coverage credit.
    "memory.remember": "memory.remember",
    "memory.recall": "memory.recall",
    "memory.forget": "memory.forget",
    "memory.stats": "memory.stats",
    # T2 — market correlation (canonical pipeline seams)
    # (legacy market.read / substrate.read composite removed: ns.read covers
    #  every namespace with one thin verbatim read)
}


TOOL_PHASE: dict[str, str] = {
    # P1 — OFI / tape quality (ns.read credits dynamically by namespace;
    # its static row is P3, the correlation home)
    "ns.read": "P3",
    "micro.replay": "P1",
    "calc.ofi.intervals": "P1",
    # P2 — AD / observations / fits
    "micro.fit_beta": "P2",
    "calc.depth.average": "P2",
    "calc.observation.build": "P2",
    "calc.fit.price_impact": "P2",
    "calc.fit.depth_scaling": "P2",
    # P3 — market correlation (ns.read covers every live namespace)
    # P5 — derived ΔP + Track D forward stack
    "calc.derived_diagnostic": "P5",
    "calc.price.delta": "P5",
    "calc.scenario.evaluate": "P5",
    "calc.feature.build": "P5",
    "calc.forward.join": "P5",
    "calc.forward.fit": "P5",
    "calc.forward.distribution": "P5",
    "calc.forward.scenario": "P5",
    "calc.forward.forecast": "P5",
    "calc.hypothesis.test": "P5",
    "calc.events.absorption": "P3",
    "calc.events.walls": "P3",
    "calc.decay.report": "P5",
    "calc.discipline.audit": "P5",
}


TOOL_HOME_DEFAULT: tuple[str, str] = ("evidence", "acquisition")

# The agent's segmented notebook is available in flight. Output is not a
# general dispatch surface: only the explicitly read-only composition window.
_MEMORY_HOMES: tuple[tuple[str, str], ...] = (
    ("context", "intake"), ("context", "interpretation"),
    ("context", "framing"), ("context", "sourcing"),
    ("context", "acquisition"), ("context", "verification"),
    ("reasoning", "hypothesis"), ("reasoning", "analysis"),
    ("reasoning", "synthesis"),
    ("validation", "gate"), ("validation", "recovery"),
)

# Plan acquisition is engine-owned FRAMING work, not a model tool turn.
# In particular this does not give the model an early home for forecast proof.
PLAN_TOOL_HOMES: dict[str, tuple[tuple[str, str], ...]] = {
    "calc.forward.forecast": (("context", "framing"),),
    "calc.forward.scenario": (("context", "framing"),),
    "calc.scenario.evaluate": (("context", "framing"),),
}


TOOL_HOME_OVERRIDES: dict[str, tuple[str, str]] = {
    # Preferred homes.  P5 deterministic calculations may be requested on
    # the final evidence pass or during reasoning analysis, so their allowed
    # homes are declared separately below.
    "calc.hypothesis.test": ("reasoning", "analysis"),
    "calc.discipline.audit": ("validation", "gate"),
}


TOOL_HOME_OPTIONS_OVERRIDES: dict[str, tuple[tuple[str, str], ...]] = {
    **{
        tool: _MEMORY_HOMES
        for tool in ("memory.remember", "memory.forget", "memory.stats")
    },
    "memory.recall": (*_MEMORY_HOMES, ("output", "composition")),
    # Context gathers these reads; reasoning can re-pull correlated evidence
    # and run task-specific event comparisons in analysis.
    # Validation may recover a missing P3 correlation read after the hard
    # track closed. The validation gate still refuses an incomplete track, so
    # this home cannot reopen ANALYSIS or manufacture positioned proof.
    "ns.read": (("evidence", "acquisition"), ("reasoning", "analysis"),
                ("validation", "recovery")),
    "calc.events.absorption": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.events.walls": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.ofi.intervals": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.depth.average": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.observation.build": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.fit.price_impact": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.fit.depth_scaling": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.derived_diagnostic": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.price.delta": (("evidence", "acquisition"), ("reasoning", "analysis")),
    # Bound scenario reads may resolve content/citation misses in recovery;
    # this is not permission to reopen the positioned forward track.
    "calc.scenario.evaluate": (("evidence", "acquisition"), ("validation", "recovery"),
                               ("reasoning", "analysis")),
    "calc.feature.build": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.forward.forecast": (("reasoning", "analysis"),),
    "calc.forward.join": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.forward.fit": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.forward.distribution": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.forward.scenario": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.decay.report": (("evidence", "acquisition"), ("reasoning", "analysis")),
    "calc.hypothesis.test": (("reasoning", "analysis"),),
    "calc.discipline.audit": (("validation", "gate"), ("validation", "recovery")),
}


TOOL_LOOP_DEFAULT = TOOL_HOME_DEFAULT[0]


TOOL_LOOP_OVERRIDES: dict[str, str] = {
    tool: home[0] for tool, home in TOOL_HOME_OVERRIDES.items()
}
TOOL_LOOP_OVERRIDES.update({
    "micro.fit_beta": "evidence",
})


def tool_homes(tool: str, *, plan_bound: bool = False) -> tuple[tuple[str, str], ...]:
    """Return declared homes for a known tool and one invocation authority."""
    if tool not in TOOL_NAMES:
        return ()
    if plan_bound:
        return PLAN_TOOL_HOMES.get(tool, ())
    return TOOL_HOME_OPTIONS_OVERRIDES.get(
        tool, (TOOL_HOME_OVERRIDES.get(tool, TOOL_HOME_DEFAULT),)
    )


def tool_home(tool: str) -> tuple[str, str]:
    """Return the preferred dispatch home, raising for an unknown name."""
    homes = tool_homes(tool)
    if not homes:
        raise KeyError(tool)
    return TOOL_HOME_OVERRIDES.get(tool, homes[-1])


def tool_loop(tool: str) -> str:
    """The parent loop a tool call executes inside (compatibility view)."""
    return tool_home(tool)[0]


_PHASE_ORDER = ("P1", "P2", "P3", "P4", "P5")


_REQUIRED_PHASES = ("P1", "P2", "P3", "P5")


def _bounded(values: list[Any], cap: int) -> list[Any]:
    """Hard output bound for tool payloads (context-budget discipline)."""
    return values[:cap]


def _norm_tool_key(value: str) -> str:
    return value.replace("_", ".")


_TOOL_ALIASES: dict[str, str] = {
    _norm_tool_key(_alias_key): _alias_key for _alias_key in TOOL_NAMES
}
_TOOL_ALIASES.update({
    "micro.fit": "micro.fit_beta",
    "calc.ofi": "calc.ofi.intervals",
    "calc.ad": "calc.depth.average",
    "calc.depth": "calc.depth.average",
    "calc.observations": "calc.observation.build",
    "calc.observation": "calc.observation.build",
    "calc.derived": "calc.derived_diagnostic",
})


def _normalize_tool_name(name: Any) -> str | None:
    """Resolve an LLM-supplied tool name to its canonical registry key.

    Accepts the exact key plus separator variants (``calc.ofi_intervals`` /
    ``calc.ofi.intervals``) and a small explicit alias map for truncated
    names. Returns None when nothing matches — the caller denies with the
    attempted payload attached for debuggability.
    """
    if not isinstance(name, str):
        return None
    cleaned = name.strip().lower()
    normalized = _norm_tool_key(cleaned)
    if normalized in _TOOL_ALIASES:
        return _TOOL_ALIASES[normalized]
    return None

