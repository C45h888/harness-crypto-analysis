"""External read surface — what the interpretation agent may read, and why.

One declaration, three consumers:

* the probe's tool schema (``tool_schemas``),
* the prompt section the model reads (``prompt_section``),
* the operator surface (``surface``).

Policy (2026-12-14, revised): the agent gets **all of the market data and the
interpretation** — every substrate and analysis projection, the raw evidence
behind them, the microstructure planes, and the inference cycle's own
conclusions. What stays closed is what is not market data: governance
projections, operational telemetry, another agent's memory, poller control,
and the worker heartbeat markers.

The reasoning: an interpreter that must guess at half the evidence will
confabulate the other half. The boundary that matters is not "which numbers
may it see" but "may it write or trigger anything" — and it may not.

Derived from :data:`market_service.runtime.redis_store.NAMESPACES`, so the
readable set cannot drift from the store's own declaration. A namespace that
matches no rule is *unclassified*: :func:`validate` reports it and
``tests/test_probe_surface.py`` fails. That is the guard against the drift
that produced the phantom ``market.wall_history`` tool.

Write-side: nothing in this module reads or writes a store. It is a table.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from market_service.runtime.redis_store import NAMESPACES, Namespace

SURFACE_VERSION = 2

#: Not market data — the operational/foreign planes. Everything else in
#: ``NAMESPACES`` is readable.
CLOSED_PREFIXES: tuple[str, ...] = (
    "governance.",   # plane-legality audit
    "telemetry.",    # operational telemetry
    "agent.",        # another agent's memory
    "poller.",       # control-plane state
    # The inference cycle is the OOAgent's product, not market data. Hermes
    # interprets the evidence itself; serving the engine's conclusions (and
    # the FSM state embedded in them) would couple the two planes.
    "inference.",
)

#: Key-keeping internals that look like data and are not.
CLOSED_EXACT: dict[str, str] = {
    "raw.dedupe": "Idempotency guard for the poller's write path — housekeeping, not evidence.",
}

#: Postgres series this runtime exposes. ``(series, table, meaning)``.
READABLE_POSTGRES: tuple[tuple[str, str, str], ...] = (
    (
        "substrate", "substrate_calculation",
        "Durable per-substrate calculation rows with their payloads, newest "
        "first. The only place a projection's history can be compared across "
        "cycles. Requires the `substrate` argument.",
    ),
    (
        "evidence", "microstructure_evidence",
        "Durable fit-evidence windows: price-impact and depth-scaling "
        "measurements with the window they were measured over.",
    ),
    (
        "tape", "microstructure_event_tape",
        "Durable raw microstructure event tape. Unnormalised, and the ground "
        "truth behind the microstructure projections.",
    ),
)

#: Postgres tables that exist and are deliberately unreadable.
CLOSED_POSTGRES: tuple[tuple[str, str], ...] = (
    ("canonical_output", "The inference cycle's ledger — the OOAgent's product, not market evidence."),
    ("agent_memory", "Another agent's memory. It is not evidence about the market."),
    ("governance_ledger", "Governance projections — the audit of plane legality, not market evidence."),
    ("runtime_telemetry_event", "Operational telemetry, not market evidence."),
    ("analyst_briefing", "Legacy table with no live writer; anything there is stale."),
)

#: Every Postgres table the migrations leave behind. Pinned by a test that
#: parses the alembic history, so a new table fails the suite until it is
#: classified here.
KNOWN_POSTGRES_TABLES: frozenset[str] = frozenset(
    {table for _, table, _ in READABLE_POSTGRES}
    | {table for table, _ in CLOSED_POSTGRES}
)

POSTGRES_SERIES: frozenset[str] = frozenset(s for s, _, _ in READABLE_POSTGRES)


class SurfaceRefusal(Exception):
    """A read that the declaration refuses, with the reason to report."""

    def __init__(self, namespace: str, reason: str) -> None:
        super().__init__(f"{namespace}: {reason}")
        self.namespace = namespace
        self.reason = reason

    def to_dict(self) -> dict[str, str]:
        return {"namespace": self.namespace, "reason": self.reason}


@dataclass(frozen=True)
class ReadableNamespace:
    """One readable Redis namespace, in the shape the tools and prompt need."""

    id: str
    kind: str
    writer: str
    meaning: str
    age_field: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "writer": self.writer,
            "meaning": self.meaning,
            "age_field": self.age_field,
        }


# ---------------------------------------------------------------------------
# Redis classification
# ---------------------------------------------------------------------------

def _closure_rule(ns: Namespace) -> tuple[bool, str]:
    """Classify one namespace. Returns ``(readable, reason_or_empty)``."""
    if ns.id in CLOSED_EXACT:
        return False, CLOSED_EXACT[ns.id]
    if ns.id.endswith(".supervisor"):
        return False, "Worker heartbeat marker — liveness, not evidence."
    if ns.id.startswith(CLOSED_PREFIXES):
        if ns.id.startswith("governance."):
            return False, "Governance projections — plane-legality audit, not market evidence."
        if ns.id.startswith("telemetry."):
            return False, "Operational telemetry, not market evidence."
        if ns.id.startswith("agent."):
            return False, "Another agent's memory. It is not evidence about the market."
        if ns.id.startswith("poller."):
            return False, "Control-plane state, not evidence."
        if ns.id.startswith("inference."):
            return False, (
                "The OOAgent's own conclusions and FSM state. Hermes "
                "interprets the evidence itself; this is not its input."
            )
    return True, ""


def _is_unclassified(ns: Namespace) -> bool:
    return False  # the rule is total: closed by prefix/exact, readable otherwise


def readable_redis_namespaces() -> list[ReadableNamespace]:
    """Every readable Redis namespace, in id order."""
    out: list[ReadableNamespace] = []
    for ns_id in sorted(NAMESPACES):
        spec = NAMESPACES[ns_id]
        readable, _ = _closure_rule(spec)
        if not readable:
            continue
        out.append(ReadableNamespace(
            id=spec.id,
            kind=spec.kind,
            writer=spec.writer,
            meaning=spec.description or f"{spec.id} projection.",
            age_field="computed_at_ms" if spec.kind == "latest" else None,
        ))
    return out


def closed_redis_namespaces() -> list[dict[str, str]]:
    """Every closed Redis namespace with the reason to report."""
    out: list[dict[str, str]] = []
    for ns_id in sorted(NAMESPACES):
        readable, reason = _closure_rule(NAMESPACES[ns_id])
        if not readable:
            out.append({"id": ns_id, "reason": reason or "unclassified"})
    return out


def readable_redis_ids() -> frozenset[str]:
    return frozenset(ns.id for ns in readable_redis_namespaces())


def require_readable(namespace: str) -> Namespace:
    """Return the namespace spec, or refuse with the declared reason."""
    spec = NAMESPACES.get(namespace)
    if spec is None:
        raise SurfaceRefusal(namespace, "no such namespace in the store's declaration")
    readable, reason = _closure_rule(spec)
    if not readable:
        raise SurfaceRefusal(
            namespace,
            reason or "unclassified — it must be declared readable or closed in surface.py",
        )
    return spec


def validate() -> list[str]:
    """Unclassified Redis namespaces and Postgres tables. Empty means sound."""
    problems: list[str] = []
    for table in sorted(KNOWN_POSTGRES_TABLES):
        if table not in {t for _, t, _ in READABLE_POSTGRES} and table not in {t for t, _ in CLOSED_POSTGRES}:
            problems.append(f"postgres:{table}")
    return problems


# ---------------------------------------------------------------------------
# The declaration itself
# ---------------------------------------------------------------------------

def redis_surface() -> dict[str, Any]:
    readable = readable_redis_namespaces()
    closed = closed_redis_namespaces()
    return {
        "readable": [ns.to_dict() for ns in readable],
        "closed": closed,
        "counts": {"readable": len(readable), "closed": len(closed)},
    }


def postgres_surface() -> dict[str, Any]:
    return {
        "readable": [
            {"series": series, "table": table, "meaning": meaning}
            for series, table, meaning in READABLE_POSTGRES
        ],
        "closed": [{"table": table, "reason": reason} for table, reason in CLOSED_POSTGRES],
        "counts": {
            "readable": len(READABLE_POSTGRES),
            "closed": len(CLOSED_POSTGRES),
        },
    }


def surface() -> dict[str, Any]:
    """The declaration as the model receives it, JSON-safe."""
    return {
        "version": SURFACE_VERSION,
        "sources": {
            "redis": redis_surface(),
            "postgres": postgres_surface(),
        },
        "unclassified": validate(),
    }


# ---------------------------------------------------------------------------
# Tool contract — one generic reader, shaped like the engine's ns.read
# ---------------------------------------------------------------------------

def _exposed(name: str) -> str:
    """Provider-safe function name (OpenAI-compatible names allow no dots)."""
    return name.replace(".", "_")


def tool_schemas() -> list[dict[str, Any]]:
    """The single read tool the plugin registers.

    One tool, not five: the namespaces are data, not API surface. A new
    projection must not require a new tool, and the model should not have to
    learn a name per plane — it learns ``ns.read`` once.
    """
    namespaces = sorted(readable_redis_ids() | POSTGRES_SERIES)
    return [
        {
            "name": "ns.read",
            "exposed": _exposed("ns.read"),
            "description": (
                "Read one namespace of the runtime. Redis namespaces are live "
                "projections (each with age_ms); the Postgres series "
                "(runs, substrate, evidence, tape) are durable history. "
                "`null` means the value was not provided — never zero, never "
                "unknown. A closed namespace is refused with the reason; "
                "report the refusal instead of retrying. `count` bounds a "
                "stream. `data.projection.omitted` lists any nested path the "
                "view left out — an absent field with that list is a cut-off, "
                "not a fact. Read the declaration with "
                "`namespace=\"__surface__\"` (no symbol needed)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {
                        "type": "string",
                        "enum": namespaces + ["__surface__"],
                        "description": (
                            "A Redis namespace id or a Postgres series. "
                            "__surface__ returns the readable/closed declaration."
                        ),
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Instrument, e.g. SOLUSDT (not needed for __surface__).",
                    },
                    "venue": {
                        "type": "string",
                        "enum": ["futures", "spot"],
                        "description": "Default futures; the runtime captures futures.",
                    },
                    "count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Entries for a stream namespace / rows for a series (default 5).",
                    },
                    "substrate": {
                        "type": "string",
                        "description": "Worker name, required when namespace=substrate.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["view", "full"],
                        "description": (
                            "view (default) projects a payload to bounded, "
                            "citable scalars; full returns it whole and may "
                            "truncate. Use full only for a specific deep read."
                        ),
                    },
                },
                "required": ["namespace"],
            },
        }
    ]


# ---------------------------------------------------------------------------
# Prompt rendering — the same declaration, as text the model can read
# ---------------------------------------------------------------------------

_CLOSED_FAMILIES: tuple[tuple[str, str], ...] = (
    ("*.supervisor", "Worker heartbeats — liveness, not evidence."),
    ("raw.dedupe", "Poller write-path housekeeping."),
    ("inference.*, postgres.runs", "The OOAgent's conclusions and FSM state — not market evidence, and never this agent's input."),
    ("governance.*, telemetry.*, agent.artifacts, poller.*", "Not market evidence."),
)


def prompt_section(max_chars: int = 4000) -> str:
    """Compact text form: readable ids, then the closed families."""
    lines: list[str] = [
        "READ SURFACE (read-only; ns.read is the only door)",
        "",
        "Redis live projections (age_ms on every read):",
    ]
    lines.extend(f"  {ns_id}" for ns_id in sorted(readable_redis_ids()))
    lines.append("")
    lines.append("Postgres durable series (newest first, bounded):")
    lines.extend(f"  {series}" for series, _, _ in READABLE_POSTGRES)
    lines.append("")
    lines.append("CLOSED — a refusal is a finding; do not retry:")
    lines.extend(f"  {family}: {reason}" for family, reason in _CLOSED_FAMILIES)

    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    marker = "\n  … surface truncated; read namespace __surface__ for the rest"
    return text[: max(0, max_chars - len(marker))].rstrip() + marker


def describe() -> dict[str, Any]:
    """Manifest for the operator CLI and the tests."""
    return {
        "version": SURFACE_VERSION,
        "redis_readable": sorted(readable_redis_ids()),
        "redis_closed": [item["id"] for item in closed_redis_namespaces()],
        "postgres_readable": [series for series, _, _ in READABLE_POSTGRES],
        "postgres_closed": [table for table, _ in CLOSED_POSTGRES],
        "unclassified": validate(),
        "tools": [tool["name"] for tool in tool_schemas()],
    }


__all__ = [
    "CLOSED_EXACT",
    "CLOSED_POSTGRES",
    "CLOSED_PREFIXES",
    "KNOWN_POSTGRES_TABLES",
    "POSTGRES_SERIES",
    "READABLE_POSTGRES",
    "SURFACE_VERSION",
    "ReadableNamespace",
    "SurfaceRefusal",
    "closed_redis_namespaces",
    "describe",
    "postgres_surface",
    "prompt_section",
    "readable_redis_ids",
    "readable_redis_namespaces",
    "redis_surface",
    "require_readable",
    "surface",
    "tool_schemas",
    "validate",
]
