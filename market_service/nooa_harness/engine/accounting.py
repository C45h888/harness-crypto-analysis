"""Bounded, operator-only receipts for one governed cycle.

A model turn, a provider request, a proposed tool call and an invocation of
its handler boundary are different events. These receipts do not confer any
FSM authorization, coverage, citation authority or answer conformance.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any

from . import config


class RuntimeBudgetExceeded(RuntimeError):
    """No further work of this kind is admitted; a retry cannot cure it."""


class StreamingUnavailable(RuntimeError):
    """The streaming adapter cannot start; buffered transport is permitted."""


@dataclass(slots=True)
class ModelTurn:
    id: int
    stage: str
    kind: str
    pool: str
    status: str = "started"
    extraction: str | None = None

    def finish(self, accepted: bool, extraction: str) -> None:
        self.status = "accepted" if accepted else "rejected"
        self.extraction = extraction


@dataclass(slots=True)
class ProviderAttempt:
    id: int
    turn_id: int
    transport: str
    origin: str
    outcome: str = "started"
    error_kind: str | None = None


@dataclass(slots=True)
class ToolProposal:
    id: int
    name: str | None
    origin: str
    proposed_in: str
    turn_id: int | None
    handed_to: str | None = None
    decided_in: str | None = None
    status: str = "pending"
    reason: str | None = None
    executor_result: str | None = None

    def decide(self, stage: str, status: str, reason: str | None = None) -> None:
        self.decided_in, self.status, self.reason = stage, status, reason


@dataclass
class CycleAccounting:
    turn_limits: dict[str, int] = field(default_factory=lambda: {
        "work": config.AGENTIC_MAX_LLM_TURNS - config.FINALIZATION_TURN_RESERVE,
        "finalization": config.FINALIZATION_TURN_RESERVE,
    })
    attempt_limits: dict[str, int] = field(default_factory=lambda: {
        "work": config.MAX_PROVIDER_ATTEMPTS - config.FINALIZATION_ATTEMPT_RESERVE,
        "finalization": config.FINALIZATION_ATTEMPT_RESERVE,
    })
    tool_limits: dict[str, int] = field(default_factory=lambda: {
        "dispatch": config.MAX_TOOL_INVOCATIONS,
        "plan": config.PLAN_TOOL_INVOCATION_LIMIT,
    })
    turns: list[ModelTurn] = field(default_factory=list, init=False)
    attempts: list[ProviderAttempt] = field(default_factory=list, init=False)
    proposals: list[ToolProposal] = field(default_factory=list, init=False)
    blocked: Counter[str] = field(default_factory=Counter, init=False)
    _turn_counts: Counter[str] = field(default_factory=Counter, init=False)
    _attempt_counts: Counter[str] = field(default_factory=Counter, init=False)
    _tool_counts: Counter[str] = field(default_factory=Counter, init=False)
    # Preserve proposal identity when the exact same accepted turn crosses a
    # stage boundary. Retain the frame so Python cannot recycle its identity.
    _batches: dict[int, tuple[dict, list[tuple[Any, ToolProposal]]]] = field(
        default_factory=dict, init=False, repr=False,
    )

    def can_start(self, *, finalization: bool = False) -> bool:
        pool = "finalization" if finalization else "work"
        return (self._turn_counts[pool] < self.turn_limits[pool]
                and self._attempt_counts[pool] < self.attempt_limits[pool])

    def start_turn(self, stage: str, kind: str, *, finalization: bool = False) -> ModelTurn:
        pool = "finalization" if finalization else "work"
        if not self.can_start(finalization=finalization):
            self.blocked[f"{pool}_turn"] += 1
            raise RuntimeBudgetExceeded(f"{pool} model turn or provider-attempt budget exhausted")
        row = ModelTurn(len(self.turns) + 1, stage, kind, pool)
        self.turns.append(row)
        self._turn_counts[pool] += 1
        return row

    def start_attempt(self, turn: ModelTurn, transport: str, origin: str) -> ProviderAttempt:
        if self._attempt_counts[turn.pool] >= self.attempt_limits[turn.pool]:
            self.blocked[f"{turn.pool}_attempt"] += 1
            raise RuntimeBudgetExceeded(f"{turn.pool} provider-attempt budget exhausted")
        row = ProviderAttempt(len(self.attempts) + 1, turn.id, transport, origin)
        self.attempts.append(row)
        self._attempt_counts[turn.pool] += 1
        return row

    def batch(self, frame: dict, stage: str, origin: str, turn_id: int | None = None,
              ) -> list[tuple[Any, ToolProposal]]:
        cached = self._batches.get(id(frame))
        if cached is not None:
            return cached[1]
        calls = frame.get("tool_calls")
        items: list[tuple[Any, ToolProposal]] = []
        if not isinstance(calls, list) or not calls:
            return items
        limit = config.MAX_PROPOSALS_PER_TURN
        if len(calls) > limit:
            self.blocked["proposal_receipt_limit"] += len(calls) - limit
        for call in calls[:limit]:
            name = (call.get("name") or call.get("tool")) if isinstance(call, dict) else None
            proposal = ToolProposal(
                len(self.proposals) + 1, name.strip()[:128] if isinstance(name, str) else None,
                origin, stage, turn_id,
            )
            self.proposals.append(proposal)
            items.append((call, proposal))
        self._batches[id(frame)] = (frame, items)
        return items

    def handoff(self, frame: dict, stage: str, target: str, turn_id: int | None,
                ) -> list[dict[str, Any]]:
        forwarded = []
        for _, proposal in self.batch(frame, stage, "model", turn_id):
            if proposal.status == "pending":
                proposal.handed_to = target
                forwarded.append({"proposal_id": proposal.id, "name": proposal.name})
        return forwarded

    def start_tool(self, proposal: ToolProposal, stage: str, *, plan_bound: bool = False) -> bool:
        pool = "plan" if plan_bound else "dispatch"
        if self._tool_counts[pool] >= self.tool_limits[pool]:
            self.blocked[f"{pool}_tool_invocation"] += 1
            proposal.decide(stage, "skipped", "tool_invocation_budget")
            return False
        self._tool_counts[pool] += 1
        proposal.decide(stage, "dispatched")
        return True

    def skip_pending(self, frame: dict, stage: str, origin: str, turn_id: int | None,
                     reason: str) -> None:
        for _, proposal in self.batch(frame, stage, origin, turn_id):
            if proposal.status == "pending":
                proposal.decide(stage, "skipped", reason)

    def unexecuted_names(self) -> list[str]:
        return list(dict.fromkeys(
            p.name for p in self.proposals if p.name and p.status != "dispatched"
        ))

    def summary(self) -> dict[str, Any]:
        return {
            "logical_turns": dict(self._turn_counts),
            "accepted_turns": dict(Counter(t.pool for t in self.turns if t.status == "accepted")),
            "provider_attempts": dict(self._attempt_counts),
            "tool_invocations": dict(self._tool_counts),
            "tool_proposals": len(self.proposals),
            "blocked": dict(self.blocked),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "limits": {"logical_turns": dict(self.turn_limits),
                       "provider_attempts": dict(self.attempt_limits),
                       "tool_invocations": dict(self.tool_limits)},
            "counts": self.summary(),
            "turns": [asdict(row) for row in self.turns],
            "provider_attempts": [asdict(row) for row in self.attempts],
            "tool_proposals": [
                asdict(row) if row.status != "pending" else
                (asdict(row) | {"status": "skipped", "reason": "cycle_closed"})
                for row in self.proposals
            ],
        }


_CYCLE: ContextVar[CycleAccounting | None] = ContextVar("ooagent_cycle_accounting", default=None)
_TURN: ContextVar[tuple[CycleAccounting, ModelTurn, str] | None] = ContextVar(
    "ooagent_provider_turn", default=None,
)


def cycle_accounting() -> CycleAccounting:
    """The active invocation's accounting, or a detached instance for a direct caller."""
    return _CYCLE.get() or CycleAccounting()


@contextmanager
def accounting_scope() -> Iterator[CycleAccounting]:
    accounting = CycleAccounting()
    token = _CYCLE.set(accounting)
    try:
        yield accounting
    finally:
        _CYCLE.reset(token)


@contextmanager
def turn_attempt_scope(accounting: CycleAccounting, turn: ModelTurn, *, recovery: bool = False,
                       ) -> Iterator[None]:
    token = _TURN.set((accounting, turn, "recovery" if recovery else "primary"))
    try:
        yield
    finally:
        _TURN.reset(token)


@contextmanager
def provider_attempt(transport: str) -> Iterator[None]:
    """Charge a real provider-adapter submission, not a parse or turn."""
    active = _TURN.get()
    if active is None:
        yield
        return
    runtime, turn, origin = active
    row = runtime.start_attempt(turn, transport, origin)
    try:
        yield
    except BaseException as exc:
        row.error_kind = str(getattr(exc, "verdict", type(exc).__name__))
        row.outcome = "failed"
        raise
    else:
        row.outcome = "returned"
