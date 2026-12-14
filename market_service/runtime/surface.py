"""External read surface — what an interpretation agent may read, and why.

One declaration, three consumers:

* the probe's tool schemas (``tool_schemas``),
* the prompt section the model reads (``prompt_section``),
* the operator surface (``surface``).

Derived from :data:`market_service.runtime.redis_store.NAMESPACES`, so the
readable set cannot drift from the store's own declaration. Everything that
is not readable is closed **with a reason**, because a refusal the model can
explain is worth more than a missing key it re-reads in a loop.

A namespace that matches no rule is *unclassified*: :func:`validate` reports
it and ``tests/test_probe_surface.py`` fails. That is the guard against the
drift that produced the phantom ``market.wall_history`` tool — a name
advertised to the model with no plane behind it.

Write-side: nothing in this module reads or writes a store. It is a table.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from market_service.runtime.redis_store import NAMESPACES, Namespace

SURFACE_VERSION = 1

#: Redis namespaces that are readable even though they are not worker
#: projections. ``derivatives.latest`` is TTL-bounded point-in-time evidence;
#: ``micro.evidence`` / ``micro.status`` are the fit and capture states;
#: ``micro.ofi`` is a bounded interval series.
READABLE_REDIS_EXTRAS: frozenset[str] = frozenset({
    "derivatives.latest",
    "micro.evidence",
    "micro.status",
    "micro.ofi",
})

#: Worker families whose LATEST projection is readable. Their ``.events`` and
#: ``.supervisor`` siblings are not (see ``_closure_rule``).
_READABLE_WORKER_PREFIXES: tuple[str, ...] = ("substrate.", "analysis.")

#: Postgres series this runtime exposes. ``(series, table, meaning)``.
READABLE_POSTGRES: tuple[tuple[str, str, str], ...] = (
    (
        "runs", "canonical_output",
        "Durable record of each inference cycle: status, terminal, window, "
        "input hash, model version. The audit trail behind any claim about "
        "what the system concluded, and when.",
    ),
    (
        "substrate", "substrate_calculation",
        "Durable per-substrate calculation rows with their payloads, newest "
        "first. The only place a projection's history can be compared "
        "across cycles.",
    ),
    (
        "evidence", "microstructure_evidence",
        "Durable fit-evidence windows: price-impact and depth-scaling "
        "measurements with the window they were measured over.",
    ),
)

#: Postgres tables that exist and are deliberately unreadable.
CLOSED_POSTGRES: tuple[tuple[str, str], ...] = (
    ("microstructure_event_tape", "Raw event tape. Unnormalised capture, not evidence."),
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
    if ns.id in READABLE_REDIS_EXTRAS:
        return True, ""
    if ns.id.endswith(".events"):
        return False, (
            "Per-tick state history. The latest projection carries the same "
            "state without the wall of entries."
        )
    if ns.id.endswith(".supervisor"):
        return False, "Worker heartbeat marker — liveness, not evidence."
    if ns.id.startswith("raw."):
        return False, "Unnormalised poller evidence. The normalisations are the contract."
    if ns.id == "derivatives.stream":
        return False, "Fetch history. derivatives.latest carries the current state."
    if ns.id.startswith("micro.raw") or ns.id.startswith("micro.events"):
        return False, "Raw capture tape. Unnormalised."
    if ns.id == "micro.status.events":
        return False, "Raw capture-state tape; micro.status carries the current state."
    if ns.id == "micro.book":
        return False, (
            "A 1 000-level book snapshot. The ladders and density projections "
            "already normalise it."
        )
    if ns.id.startswith("inference."):
        return False, (
            "The inference cycle's own conclusions. Reading them invites "
            "treating a past answer as present evidence."
        )
    if ns.id.startswith("governance."):
        return False, "Governance projections — plane-legality audit, not market evidence."
    if ns.id.startswith("telemetry."):
        return False, "Operational telemetry, not market evidence."
    if ns.id.startswith("agent."):
        return False, "Another agent's memory. It is not evidence about the market."
    if ns.id.startswith("poller."):
        return False, "Control-plane state, not evidence."
    if ns.id.startswith(_READABLE_WORKER_PREFIXES):
        return True, ""
    return False, ""


def _is_unclassified(ns: Namespace) -> bool:
    readable, reason = _closure_rule(ns)
    return not readable and not reason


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
    problems = [f"redis:{ns_id}" for ns_id in sorted(NAMESPACES)
                if _is_unclassified(NAMESPACES[ns_id])]
    problems.extend(
        f"postgres:{table}" for table in sorted(KNOWN_POSTGRES_TABLES)
        if table not in {t for _, t, _ in READABLE_POSTGRES}
        and table not in {t for t, _ in CLOSED_POSTGRES}
    )
    return problems


# ---------------------------------------------------------------------------
# The declaration itself
# ---------------------------------------------------------------------------

def redis_surface() -> dict[str, Any]:
    readable = readable_redis_namespaces()
    return {
        "readable": [ns.to_dict() for ns in readable],
        "closed": closed_redis_namespaces(),
        "counts": {
            "readable": len(readable),
            "closed": len(closed_redis_namespaces()),
        },
    }


def postgres_surface() -> dict[str, Any]:
    return {
        "readable": [
            {"series": series, "table": table, "meaning": meaning}
            for series, table, meaning in READABLE_POSTGRES
        ],
        "closed": [
            {"table": table, "reason": reason}
            for table, reason in CLOSED_POSTGRES
        ],
        "counts": {
            "readable": len(READABLE_POSTGRES),
            "closed": len(CLOSED_POSTGRES),
        },
    }


def surface() -> dict[str, Any]:
    """The declaration as the model receives it, JSON-safe.

    The readable side is enumerated (the model needs the ids it may call);
    the closed side is grouped by family. Enumerating 58 closed keys costs
    more of the turn budget than it buys — the exact reason for a specific
    namespace is returned by ``market.read`` when it is refused.
    """
    full = redis_surface()
    return {
        "version": SURFACE_VERSION,
        "sources": {
            "redis": {
                "readable": full["readable"],
                "closed_families": [
                    {"family": family, "reason": reason}
                    for family, reason in _CLOSED_FAMILIES
                ],
                "closed_count": full["counts"]["closed"],
            },
            "postgres": postgres_surface(),
        },
        "unclassified": validate(),
    }


# ---------------------------------------------------------------------------
# Tool contracts — generated from the declaration, not hand-maintained
# ---------------------------------------------------------------------------

_SYMBOL = {"type": "string", "description": "Instrument, e.g. SOLUSDT."}
_SERIES = {
    "type": "string",
    "enum": [series for series, _, _ in READABLE_POSTGRES],
    "description": "Which durable series to read.",
}


def _exposed(name: str) -> str:
    """Provider-safe function name.

    OpenAI-compatible APIs accept ``[A-Za-z0-9_-]`` only, so ``market.read``
    is exposed as ``market_read``. The canonical dotted id stays the probe's
    contract; the plugin maps one to the other in one place.
    """
    return name.replace(".", "_")


def tool_schemas() -> list[dict[str, Any]]:
    """The five tool contracts the plugin registers (chart is deferred).

    ``name`` is the canonical id the probe dispatches on; ``exposed`` is what
    the model calls.
    """
    return [
        {
            "name": "market.surface",
            "exposed": _exposed("market.surface"),
            "description": (
                "The read declaration: every readable namespace and durable "
                "series, and every closed one with the reason it is closed. "
                "Call this first when a read is refused or before asking for "
                "something you have not read yet."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "market.availability",
            "exposed": _exposed("market.availability"),
            "description": (
                "What is present and how stale, right now, per readable "
                "namespace and per durable series. Use it to choose a read "
                "instead of re-reading a wall."
            ),
            "parameters": {
                "type": "object",
                "properties": {"symbol": _SYMBOL},
                "required": [],
            },
        },
        {
            "name": "market.snapshot",
            "exposed": _exposed("market.snapshot"),
            "description": (
                "The current picture for one symbol: a bounded scalar "
                "projection of every readable Redis namespace with age_ms, "
                "plus the live price and its source. An index, not a dump — "
                "follow up with market.read for one namespace."
            ),
            "parameters": {
                "type": "object",
                "properties": {"symbol": _SYMBOL},
                "required": ["symbol"],
            },
        },
        {
            "name": "market.read",
            "exposed": _exposed("market.read"),
            "description": (
                "One declared Redis namespace, whole, bounded by the "
                "response budget. Refuses an undeclared or closed namespace "
                "and reports why."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {
                        "type": "string",
                        "enum": sorted(readable_redis_ids()),
                        "description": "A namespace id from market.surface.",
                    },
                    "symbol": _SYMBOL,
                    "venue": {
                        "type": "string",
                        "enum": ["futures", "spot"],
                        "description": "Default futures; the runtime captures futures.",
                    },
                    "count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Entries for a stream namespace (default 3).",
                    },
                },
                "required": ["namespace", "symbol"],
            },
        },
        {
            "name": "market.history",
            "exposed": _exposed("market.history"),
            "description": (
                "One durable Postgres series, newest first, bounded. The only "
                "way to see what the system concluded or computed before now."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "series": _SERIES,
                    "symbol": _SYMBOL,
                    "substrate": {
                        "type": "string",
                        "description": "Required for series=substrate.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Rows, default 10.",
                    },
                },
                "required": ["series", "symbol"],
            },
        },
    ]


# ---------------------------------------------------------------------------
# Prompt rendering — the same declaration, as text the model can read
# ---------------------------------------------------------------------------

_CLOSED_FAMILIES: tuple[tuple[str, str], ...] = (
    ("raw.*", "Unnormalised poller evidence. The normalisations are the contract."),
    ("micro.raw, micro.events", "Raw capture tape."),
    ("micro.book", "A 1 000-level book; ladders and density already normalise it."),
    ("derivatives.stream", "Fetch history; derivatives.latest is the current state."),
    ("*.events", "Per-tick state history. The latest projection has the same state."),
    ("*.supervisor", "Worker heartbeats — liveness, not evidence."),
    ("inference.*", "The cycle's own past conclusions; they are not present evidence."),
    ("governance.*, telemetry.*, agent.artifacts, poller.*", "Not market evidence."),
)


def prompt_section(max_chars: int = 4000) -> str:
    """Compact text form: readable ids, then closed families with reasons.

    The closed side is grouped by family rather than enumerated per key —
    forty near-identical refusal lines are noise the model has to carry on
    every turn, and the family rule is what it actually needs.
    """
    readable = [ns.id for ns in readable_redis_namespaces()]
    lines: list[str] = [
        "READ SURFACE (read-only; there is no other way to reach the data)",
        "",
        "Redis live projections (each read carries age_ms):",
    ]
    lines.extend(f"  {ns_id}" for ns_id in readable)
    lines.append("")
    lines.append("Postgres durable series (market.history):")
    lines.extend(f"  {series}" for series, _, _ in READABLE_POSTGRES)
    lines.append("")
    lines.append("CLOSED — a refusal is a finding; do not retry:")
    lines.extend(f"  {family}: {reason}" for family, reason in _CLOSED_FAMILIES)
    lines.extend(f"  postgres.{table}: {reason}" for table, reason in CLOSED_POSTGRES)

    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    marker = "\n  … surface truncated; call market.surface for the rest"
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
    "CLOSED_POSTGRES",
    "KNOWN_POSTGRES_TABLES",
    "READABLE_POSTGRES",
    "READABLE_REDIS_EXTRAS",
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
