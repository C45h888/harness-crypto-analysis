"""Loop shared context — state carriers, clock/session helpers, governed moves."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Mapping

from market_service.nooa_harness.inference import execute_tool  # noqa: F401  (re-export: mock point)
from market_service.nooa_harness.inference.tooling.registry import tool_homes
from ..accounting import CycleAccounting, ModelTurn, RuntimeBudgetExceeded, cycle_accounting, turn_attempt_scope
from ..controller import CycleController
from ..fsm import GovernanceEvent, GovernanceEventKind, MembraneVerdict
from ..llm import last_tier as _last_tier
from ..ledger import record_finding
from ..schemas import TurnKind, extract_turn_candidate, project_turn
from ..loop_states import NestedLoop, REGISTRY_HOME_LOOPS, SubLoop, TaskIntent
from .chain import (
    POSITION_ORDER,
    chain_completion,
    position_status,
)

log = logging.getLogger(__name__)

# Phase-name -> intent for the GOVERNED OBSERVATION only. Phase coverage
# credit stays exactly as-is (TOOL_PHASE, untouched); this binding merely
# moves the membrane's observation intent to follow the phase the agent is
# serving, so the governance surface sees intent, not P-ordinals.
_PHASE_INTENT: dict[str, TaskIntent] = {
    "P1": TaskIntent.INFER_ORDER_FLOW,
    "P2": TaskIntent.INFER_DEPTH,
    "P3": TaskIntent.CORRELATE_EVIDENCE,
    "P4": TaskIntent.EXPLAIN_FINDINGS,
    "P5": TaskIntent.DERIVE_HYPOTHESIS,
    "P6": TaskIntent.SYNTHESIZE_OUTPUT,
}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _stable_session_id(symbol: str, venue: str) -> str:
    """Deterministic per-(symbol, venue) UUID session id (thin re-export).

    The derivation is owned by ``nooa_harness.memory.session_id_for`` — the
    same function the operator CLI uses — so the engine and the CLI can never
    disagree about which session a memory row belongs to. Kept here as the
    engine-side name existing call sites import.
    """
    from ...memory import session_id_for

    return session_id_for(symbol, venue)


class GovernanceDenied(RuntimeError):
    """A required runtime transition was denied by the canonical FSM.

    ``controller`` carries the immutable successor containing the denial
    record, so the failure path cannot erase the attempted illegal move.
    """

    def __init__(self, message: str, controller: CycleController | None = None):
        super().__init__(message)
        self.controller = controller



def _govern(
    controller: CycleController,
    kind: GovernanceEventKind,
    target: Any = None,
    cadence_verdict: Mapping[str, Any] | None = None,
) -> tuple[CycleController, MembraneVerdict]:
    """Authorize exactly one move through the membrane.

    Denials are deliberately side-effect free.  This helper never closes a
    sub-loop, retries a different event, or mutates the observation on behalf
    of the caller.  Callers that require progress use ``_must_govern`` and
    receive an explicit failure instead of silently drifting.

    ``cadence_verdict`` carries the ADOPT_CADENCE payload (Phase G2); it is
    ignored for every other event kind.
    """
    event = GovernanceEvent(kind, target, cadence_verdict=cadence_verdict)
    # Keep one transition seam: the immutable controller asks the FSM for
    # legality, applies the successor only when allowed, and records denials
    # without changing the observation.
    return controller.transition(event)


def _must_govern(
    controller: CycleController,
    kind: GovernanceEventKind,
    target: Any = None,
    cadence_verdict: Mapping[str, Any] | None = None,
) -> tuple[CycleController, MembraneVerdict]:
    """Apply one transition or fail closed at the governance boundary."""
    successor, verdict = _govern(
        controller, kind, target, cadence_verdict=cadence_verdict)
    if not verdict.allowed:
        raise GovernanceDenied(
            f"{kind.value} denied"
            + (f" target={getattr(target, 'value', target)!r}" if target is not None else "")
            + f": {verdict.reason}",
            controller=successor,
        )
    return successor, verdict


def _authorize_work(
    controller: CycleController,
    *,
    nested_loop: NestedLoop,
    sub_loop: SubLoop | None = None,
) -> MembraneVerdict:
    """Ask the FSM whether work may execute at the current observation.

    Phase R4: the bootstrap flag is gone with the fetch semantic.
    """
    return controller.authorize_work(
        nested_loop=nested_loop, sub_loop=sub_loop,
    )


def authorize_tool_home(
    controller: CycleController, canonical: str, *, plan_bound: bool = False,
) -> MembraneVerdict:
    """Require the tool's declared home AND a matching live observation."""
    homes = tool_homes(canonical, plan_bound=plan_bound)
    if not homes:
        return MembraneVerdict(False, reason="no registered home for this invocation")
    if controller.membrane is None or controller.observation is None:
        return MembraneVerdict(False, reason="no governed tool observation")
    for home_loop, home_sub_loop in homes:
        nested = REGISTRY_HOME_LOOPS.get(home_loop)
        if nested is None:
            nested = NestedLoop(home_loop)
        verdict = _authorize_work(controller, nested_loop=nested, sub_loop=SubLoop(home_sub_loop))
        if verdict.allowed:
            return verdict
    active = controller.observation
    position = f"{active.nested_loop.value}/{active.sub_loop.value if active.sub_loop else 'none'}"
    allowed = ", ".join(f"{loop}/{sub}" for loop, sub in homes)
    return MembraneVerdict(False, reason=f"{position} is not a tool home ({allowed})")




@dataclass(frozen=True)
class _GatheredEvidence:
    evidence: dict[str, Any] | None
    gate_status: str
    gate_reasons: list[str]
    deterministic_state: dict[str, Any]
    accumulated_tool_results: dict[str, Any]
    tool_results: dict[str, Any]


@dataclass(frozen=True)
class _ReasonedCycle:
    parsed_first: dict[str, Any]
    parsed_final: dict[str, Any]
    llm_calls: int
    tool_rounds_used: int
    repairs_sent: int
    finalize_now: bool
    final_validation: dict[str, Any]
    unexecuted: list[str]
    tool_results: dict[str, Any]
    comprehension: dict[str, Any] | None = None
    passes_per_loop: dict[str, int] | None = None
    # Per-turn extraction-tier history (llm.py ladder observability): one
    # entry per narration call, in order. The process-global LAST_TIER only
    # keeps the latest — this preserves the whole cycle for the artifact.
    llm_tiers: list[str] = field(default_factory=list)


@dataclass
class _CycleContext:
    """Per-invocation handoffs, never an alternative governance authority."""

    wake: WakeEnvelope
    task: str | None
    scenario: dict[str, Any] | None
    generated_at: str
    controller: CycleController
    capability_log: list[dict[str, Any]]
    # ONE frozen scenario authority (engine.scenario_contract) — the asked
    # target/horizon + prompt-authored divergence permission. ctx.scenario is
    # its backward-compatible projection. Optional so legacy/direct
    # construction (tests) keeps working.
    scenario_contract: Any | None = None
    gathered: _GatheredEvidence | None = None
    # Agent fetch receipt (Option-2 bootstrap): the agent's own gate-read
    # pull plus the deterministic floor fill, produced by run_agent_fetch
    # before the DATA gate runs. Comprehension seeds its carrier from this.
    fetched: Any | None = None
    reasoned: _ReasonedCycle | None = None
    # Canonical prompt variable (owner: core.wake.PromptVariable). Normalized
    # once in run_wake; loops read fields off it instead of re-slicing raw
    # task. Compat passthroughs task/scenario retained until Phase-3 cleanup.
    prompt: Any | None = None
    # Task-scoped segment (state redistribution): a deterministic id derived
    # from the normalized prompt, threaded to every CENTRAL-LEDGER entry AND to
    # the agent's own memory writes/reads so neither bleeds across tasks.
    task_id: str | None = None


# --------------------------------------------------------------------------
# Reason-stage runtime carrier + helpers
# --------------------------------------------------------------------------
# CycleRuntimeState is the mutable carrier threading one reason-stage run
# through comprehension/evidence/reasoning/validation. It owns its own
# counters, the live controller reference, and the FSM-side mutations the
# pass-loop helpers perform. The carrier is bound here (rather than in a
# per-loop module) because every loop reads and writes the same fields
# through the same helpers — colocating it with the FSM helpers keeps the
# runtime-plumbing layer in one place.


# ---------------------------------------------------------------------------
# Phase S-3 (docs/STATE_CHARTER_SPEC.md) — the deterministic_state keyspace
# namespace: every TOP-LEVEL root the engine plane writes or reads. The
# charter test (test_state_charter.TestDeterministicRoots) AST-scans every
# ``deterministic_state[...]`` write site + the gather init dict across
# nooa_harness/engine and pins THIS set — a new root is added by editing
# the writer AND this registry ("context and gather move together"), and an
# undeclared write fails the charter at commit time.
# ---------------------------------------------------------------------------
DETERMINISTIC_STATE_ROOTS: frozenset[str] = frozenset({
    # inputs (single writer, needed mid-cycle)
    "task", "scenario", "plan", "acquisition", "scenario_facts",
    "understanding",
    # identity of the instrument this cycle describes — resolved from the ONE
    # authority (runtime/scope.py: symbol + canonical venue). Every verdict,
    # conformance row and tool scope is attributable to it.
    "scope",
    # lifecycle
    "failure", "terminal", "persistence",
    # chain snapshot (statistical_chain carries chain_halt + base_summary)
    "statistical_chain",
    # engine bedrock: the ONE deterministic home for engine-authored memory
    "ledger",
})


@dataclass
class CycleRuntimeState:
    """Mutable carrier threading one reason-stage run through its loops."""

    controller: Any
    capability_log: list[dict[str, Any]]
    deterministic_state: dict[str, Any]
    accumulated_tool_results: dict[str, Any]
    tool_results: dict[str, Any]
    parsed_current: dict[str, Any]
    parsed_1: dict[str, Any] | None = None
    # Every parsed narration turn of the cycle, in order. The merged view
    # (narration.merge_interpretation) is what final validation judges.
    turn_log: list[dict[str, Any]] = field(default_factory=list)
    llm_calls: int = 0
    # Dispatch rounds remain separately visible from LLM/pass budgets.
    tool_rounds_used: int = 0
    repairs_sent: int = 0
    validation_retries_used: int = 0
    validation_entered: bool = False
    # The FRAMING gate verdict, recorded once at comprehension close.
    framing_verdict: Any | None = None
    opened_subs: set[str] = field(default_factory=set)
    passes_per_loop: dict[str, int] = field(default_factory=lambda: {
        "comprehension": 0, "evidence": 0, "reasoning": 0,
        "validation": 0, "output": 0,
    })
    dispatched_in_pass: int = 0
    loop_tag: str = "evidence"
    runtime: CycleAccounting = field(default_factory=cycle_accounting)
    proposal_turn_id: int | None = None
    dispatch_origin: str = "model"
    pending_handoff: dict[str, Any] | None = None
    task_reminder: str = ""
    scenario_reminder: str = ""
    # Model-visible scenario surface: carry findings + declaration state
    # rendered into follow-up/repair prompts (capability_log stays the
    # operator-plane audit manifest; this is the model-visible counterpart).
    scenario_contract: Any | None = None
    scenario_surface: list[dict[str, Any]] = field(default_factory=list)
    phase_guidance: dict[str, str] = field(default_factory=dict)
    # Prompt-scope blocks (chartered carrier fields — never ad-hoc attrs).
    # Normalized once in run_wake / run_comprehension; loops read these.
    task_block: str = ""
    scenario_block: str = ""
    wake_block: str = ""
    workflow_block: str = ""
    ledger_block: str = ""
    # Prior gate OUTCOMES for this task segment — non-citable relay rendered
    # before the ledger block (prompt isolation keeps VERDICT rows out of it).
    prior_outcomes: str = ""
    # Reasoning-entry partition context (first semantic of REASONING).
    # Recalled at REASONING entry from the task-segment partition writes
    # (understanding + plan + handoff) so the first passes reason over
    # what previous sub-loops/nested loops concluded, never from scratch.
    reasoning_ledger_block: str = ""
    reasoning_ledger_ids: list[str] = field(default_factory=list)
    # Phase 0 (staged ANALYSIS): frozen 2a exit payload + inter-stage ledger
    # carry. base_summary is frozen at assemble close from
    # accumulated_tool_results (chain.base_summary); ledger_stage_ids
    # cites the base/refined LEDGER observations threaded through the
    # task segment so 2b reasons over 2a conclusions, never from scratch.
    base_summary: dict[str, Any] = field(default_factory=dict)
    ledger_stage_ids: list[str] = field(default_factory=list)
    # Digest-fallback bound (failure substrate): the plan-bound forecast
    # digest is revealed to the agent at most ONCE per cycle, and only
    # after an agent forecast call failed in 2b. Guards double-see.
    digest_revealed: bool = False
    # Adjudication recall (validation entry): the verdict-basis ledger rows
    # (reasoning-close frame + truth) rendered for the repair/forced-final
    # turns, so the agent weighs against recalled conclusions, never fresh.
    adjudication_ledger_block: str = ""
    comprehension: dict[str, Any] | None = None
    seed_plan: dict[str, Any] | None = None
    task_workflow: dict[str, Any] | None = None
    # Task directive (plan factor): Phase-A parse + Phase-B disposal result.
    # Phase B refines it at the primitive intake stage; the engine disposes.
    task_directive: dict[str, Any] | None = None
    task_plan: dict[str, Any] | None = None
    finalize_now: bool = False
    final_validation: dict[str, Any] = field(default_factory=lambda: {
        "passed": False, "missing": ["loop_not_run"],
    })
    failure_kind: str | None = None
    failure_detail: str | None = None
    # Hard-track reasoning positions (assemble → interpret → hypothesize).
    # The loop cannot exit before all three are complete: each needs ≥1
    # in-position dispatch and its predicate met, advancing at most one
    # position per pass. A refused required link halts the track into
    # chain_halt for the FSM retry decision (see core/chain.py).
    reason_position: int = 0
    position_hits: dict[str, int] = field(default_factory=dict)
    chain_halt: dict[str, str] | None = None
    # The FORCED FINAL turn (kb.compose_forced_final_prompt) is spent at most
    # once per cycle: after the repair budget is exhausted and before the
    # validation-failed terminal.
    forced_final_sent: bool = False
    # Per-turn extraction-tier history, frozen into _ReasonedCycle at exit.
    llm_tiers: list[str] = field(default_factory=list)

    def to_reasoned(self) -> _ReasonedCycle:
        """Freeze the handoff the OUTPUT loop consumes."""
        return _ReasonedCycle(
            parsed_first=self.parsed_1 or {},
            parsed_final=self.parsed_current,
            llm_calls=self.llm_calls,
            tool_rounds_used=self.tool_rounds_used,
            repairs_sent=self.repairs_sent,
            finalize_now=self.finalize_now,
            final_validation=self.final_validation,
            unexecuted=self.runtime.unexecuted_names(),
            tool_results=self.tool_results,
            comprehension=self.comprehension,
            passes_per_loop=dict(self.passes_per_loop),
            llm_tiers=list(self.llm_tiers),
        )


_TOOL_TURNS = frozenset({TurnKind.EVIDENCE, TurnKind.REASONING, TurnKind.REPAIR, TurnKind.COLLAPSE})


def parse_model_turn(st: CycleRuntimeState, turn: ModelTurn, raw: str, kind: TurnKind,
                     ) -> tuple[dict[str, Any] | None, str, str]:
    candidate, extraction = extract_turn_candidate(raw, kind)
    parsed = project_turn(candidate, kind)
    calls = candidate.get("tool_calls") if candidate is not None else None
    shape = type(calls).__name__ if candidate is not None and "tool_calls" in candidate else "absent"
    if isinstance(calls, list):
        rejected = []
        for call in calls:
            if kind not in _TOOL_TURNS:
                rejected.append((call, "tool_free_turn"))
            elif not isinstance(call, dict) or not any(
                isinstance(call.get(key), str) and call[key].strip() for key in ("name", "tool")
            ):
                rejected.append((call, "malformed_tool_call"))
        if rejected:
            batch = st.runtime.batch({"tool_calls": [call for call, _ in rejected]},
                                     turn.stage, "model", turn.id)
            for (_, row), (_, reason) in zip(batch, rejected, strict=False):
                row.decide(turn.stage, "denied", reason)
    elif calls is not None:
        for _, row in st.runtime.batch({"tool_calls": [calls]}, turn.stage, "model", turn.id):
            row.decide(turn.stage, "denied", "tool_calls_not_an_array")
    turn.finish(parsed is not None, extraction)
    return parsed, extraction, shape


def adopt_turn(st: CycleRuntimeState, parsed: dict[str, Any], turn: ModelTurn) -> None:
    st.parsed_current = parsed
    st.proposal_turn_id = turn.id
    st.turn_log.append(parsed)
    st.controller = _mark_declared(st.controller, parsed)


@contextmanager
def temporary_tools(st: CycleRuntimeState, calls: list[dict[str, Any]], *,
                    origin: str, turn_id: int | None = None):
    """An attributed engine batch never replaces the model's active frame."""
    previous = st.parsed_current, st.proposal_turn_id, st.dispatch_origin
    try:
        st.parsed_current = {"tool_calls": calls}
        st.proposal_turn_id, st.dispatch_origin = turn_id, origin
        yield st.parsed_current
    finally:
        st.parsed_current, st.proposal_turn_id, st.dispatch_origin = previous


async def call_model_turn(engine: Any, st: CycleRuntimeState, turn: ModelTurn,
                          prompt: str, *, recovery: bool = False, **options: Any) -> str:
    """One transport pass of a logical turn; fallback attempts share its ID."""
    with turn_attempt_scope(st.runtime, turn, recovery=recovery):
        try:
            raw = await engine._call_llm(prompt, **options)
        except RuntimeBudgetExceeded:
            turn.status = "budget_exhausted"
            raise
        except Exception:
            turn.status = "transport_failed"
            raise
    turn.status = "received"
    return raw


def record_tier(st: CycleRuntimeState) -> None:
    """Append the last narration extraction tier to the cycle history.

    Call immediately after every ``_call_llm`` so the artifact carries the
    full tier sequence (structured_model vs content_str vs reasoning vs
    fallbacks) instead of only the process-global latest. Never raises.
    """
    try:
        tier = _last_tier()
    except Exception:
        tier = None
    st.llm_tiers.append(tier or "unknown")


def _mark_declared(
    ctrl: CycleController, parsed: dict[str, Any],
) -> CycleController:
    """PURE helper — returns the successor controller; the caller rebinds."""
    return ctrl.mark_declared(parsed)


def _open_once(st: CycleRuntimeState, sub: SubLoop) -> None:
    """Open a sub-loop unless already opened (membrane advances siblings)."""
    if sub.value in st.opened_subs:
        return
    st.controller, _ = _must_govern(
        st.controller, GovernanceEventKind.OPEN_SUBLOOP, sub,
    )
    st.opened_subs.add(sub.value)


def freeze_chain(
    st: CycleRuntimeState, task: str | None, scenario: dict[str, Any] | None,
) -> None:
    """Snapshot the statistical chain into deterministic_state.

    Single shape at every freeze site (followup, reasoning exit/halt,
    validation): whole-track links plus per-position readings, the active
    position index, and the halt record. Readers never need to know which
    site froze it.
    """
    snap = chain_completion(st.controller, task=task, scenario=scenario)
    st.deterministic_state["statistical_chain"] = {
        "links": snap["links"],
        "missing": snap["missing"],
        "refused": snap["refused"],
        "complete": snap["complete"],
        "positions": {
            position: position_status(
                st.controller.outcomes, position,
                task=task, scenario=scenario)
            for position in POSITION_ORDER
        },
        "reason_position": st.reason_position,
        "chain_halt": st.chain_halt,
        # Slice D: base pointer — the halt/retry reader gets base + position
        # in one snapshot instead of joining two roots.
        "base_summary": dict(getattr(st, "base_summary", {}) or {}),
        # Observation stage pointers only: gate verdicts and audit rows share
        # the ledger now, but they are not chain readings.
        "stage_ids": [
            pointer for pointer in (getattr(st, "ledger_stage_ids", []) or [])
            if not str(pointer).startswith(
                ("verdict:", "verdict-chosen#", "evidence-salvage#"))
        ],
    }


def set_terminal(
    deterministic_state: dict[str, Any], terminal: str, *,
    failure: Mapping[str, Any] | None = None,
) -> str:
    """The ONE terminal writer: outcome + optional failure facts together."""
    deterministic_state["terminal"] = terminal
    if failure is not None:
        deterministic_state["failure"] = (
            (deterministic_state.get("failure") or {}) | dict(failure))
    return terminal


def merge_failure(
    deterministic_state: dict[str, Any], **fields: Any,
) -> dict[str, Any]:
    """The ONE failure-field writer (incremental remediation facts)."""
    deterministic_state["failure"] = (
        (deterministic_state.get("failure") or {}) | dict(fields))
    return deterministic_state["failure"]


def failure_event(kind: str | None) -> GovernanceEvent:
    """The main FSM's ONE failure edge: the CYCLE_FAILED intake.

    The failure KIND rides on the event; the terminal is delegated to the
    primary failure node. This is the only place the runtime builds a
    failure event — every failure site routes through here.
    """
    return GovernanceEvent(GovernanceEventKind.CYCLE_FAILED, failure_kind=kind)


def failure_substrate_for(st: CycleRuntimeState) -> Any:
    """The per-cycle failure substrate (its retry ledger is cycle-scoped)."""
    sub = getattr(st, "_failure_substrate", None)
    if sub is None:
        from ..failure_substrate import FailureSubstrate

        sub = FailureSubstrate()
        st._failure_substrate = sub  # type: ignore[attr-defined]
    return sub


class _EngineTransport:
    """The capability handle a worker OWNS while it handles a task.

    Deliberately thin: it exposes ONLY the acts a bounded worker may take — run
    tool calls through the AUTHORIZED dispatch path, run one tool directly, or
    make one narration LLM call. It never exposes the FSM, the controller, or
    the engine class itself.
    """

    __slots__ = ("_engine", "_ctx", "_st")

    def __init__(self, engine: Any, ctx: Any = None, st: Any = None) -> None:
        self._engine = engine
        self._ctx = ctx
        self._st = st

    async def dispatch_tool(self, calls: list[dict[str, Any]], **kwargs: Any) -> set[str]:
        """Re-dispatch through the AUTHORIZED path (the mirror's seam).

        Re-enters the engine's own per-call gate chain by presenting the calls as
        the turn's ``tool_calls``, so budget / cadence / position / FSM work
        authorization / redundancy suppression / ``record_outcome`` all apply
        exactly once — the FSM stays the law. Returns the names actually
        dispatched (empty when a gate refused).
        """
        st = self._st
        if st is None or getattr(st, "_mirroring", False):
            return set()                       # no recursion into the mirror
        prev = getattr(st, "parsed_current", None)
        st._mirroring = True                    # type: ignore[attr-defined]
        try:
            st.parsed_current = {"tool_calls": list(calls)}
            await self._engine._dispatch_turn(self._ctx, st)
        finally:
            st._mirroring = False               # type: ignore[attr-defined]
            st.parsed_current = prev
        results = getattr(st, "_round_results", {}) or {}
        return {str(c.get("name")) for c in calls} & set(results)

    async def execute_tool(
        self, name: str, args: dict[str, Any], **kwargs: Any,
    ) -> tuple[Any, dict[str, Any]]:
        return await execute_tool(
            self._engine.store, name, args,
            postgres=self._engine.postgres,
            memory=self._engine.memory,
            settings=self._engine.settings,
            session_id=self._engine.session_id,
            # The cycle's venue, never a tool-side default: every
            # venue-scoped read must target the venue capture writes.
            venue=getattr(self._engine, "venue", None),
            # The cycle's task segment, exactly as the dispatch loop passes
            # it. Omitting it here made this seam write/read UNSEGMENTED
            # memory (segment=None reads are wider, not narrower).
            segment=getattr(self._ctx, "task_id", None),
        )

    async def call_llm(self, prompt: str) -> str:
        return await self._engine._call_llm(prompt)


async def dispatch_failure(
    engine: Any, ctx: Any, st: CycleRuntimeState,
    *, kind: str | None = None, intent: dict[str, Any] | None = None,
) -> Any:
    """Classify the signalled failure and DISPATCH it through the failure node.

    The substrate ASSESSES and DISPATCHES; the worker owns the transport and
    returns a status the substrate consumes. This records the verdict + worker
    status on the state and returns the ``FailureOutcome`` — it does NOT write a
    terminal (that is the caller's decision, exactly once, via
    ``signal_and_route_failure`` or the caller's own terminal route).
    """
    from ..failure_fsm import FAILURE_FSM
    from ..failure_substrate import FailureTask

    kind = kind or st.failure_kind or "infra_failed"
    detail = st.failure_detail
    verdict = FAILURE_FSM.classify(kind)
    task = FailureTask.from_verdict(
        verdict, detail=detail, loop_tag=st.loop_tag,
        intent=intent if intent is not None else getattr(st, "tool_intent", None),
    )
    transport = _EngineTransport(engine, ctx, st)
    outcome = await failure_substrate_for(st).dispatch(
        verdict, task=task, transport=transport,
    )
    record_finding(
        st.deterministic_state, "failure_report",
        "failure remediated: " + str(kind),
        detail=outcome.failure_report.to_dict(),
        segment=getattr(ctx, "task_id", None),
    )
    st.deterministic_state["failure"] = st.deterministic_state.get("failure", {}) | {
        "kind": kind,
        "detail": detail,
        "class": verdict.failure_class.value,
        "severity": verdict.severity.value,
        "remediation": outcome.remediation.value,
        "worker": outcome.worker_name,
        "terminal": verdict.terminal.value,
        "continuing": outcome.continue_cycle,
    }
    status = outcome.status
    if status is not None:
        _extra: dict[str, Any] = {"worker_outcome": status.outcome}
        if status.mirrored:
            _extra["mirrored"] = list(status.mirrored)
        if status.findings:
            _extra["findings"] = list(status.findings)
        merge_failure(st.deterministic_state, **_extra)
    return outcome


async def signal_and_route_failure(
    engine: Any, ctx: Any, st: CycleRuntimeState,
) -> tuple[Any, dict[str, Any]] | None:
    """Dispatch the signalled failure; on escalation write the terminal once.

    Returns the terminal ``(artifact, meta)`` when the failure escalates, or
    ``None`` when the substrate says the cycle continues (resolved / retrying).

    Usage in the runtime:

        result = await signal_and_route_failure(engine, ctx, st)
        if result is not None:
            return result          # escalated → terminal
        # else: the failure is handled — resume the loop
    """
    outcome = await dispatch_failure(engine, ctx, st)
    if outcome.continue_cycle:
        st.failure_kind = None
        st.failure_detail = None
        merge_failure(st.deterministic_state, resolved=outcome.resolved)
        return None
    return await run_runtime_failure(engine, ctx, st)


async def recover_narration_call(
    engine: Any, ctx: Any, st: CycleRuntimeState, prompt: str, *,
    authoring: bool = False, turn: ModelTurn | None = None,
) -> str | None:
    """Bounded re-attempt of a failed LLM narration call (the RETRY remediation).

    While the failure substrate says CONTINUE, dispatch the failure and
    re-attempt the narration (bounded by the worker's retry budget). Returns the
    raw narration on success with the failure state cleared, or ``None``.
    On escalation the failure kind is LEFT SET so the caller's existing
    ``if st.failure_kind: return run_runtime_failure(...)`` writes the terminal
    exactly once — no double advance.
    """
    while st.failure_kind:
        outcome = await dispatch_failure(engine, ctx, st)
        if outcome.terminate_now:
            return None                     # caller routes to the terminal
        st.failure_kind = None
        st.failure_detail = None
        if not outcome.continue_cycle:
            return None
        try:
            if turn is None:
                turn = st.runtime.start_turn(st.loop_tag, "narration_recovery")
            options = {"authoring": True} if authoring else {}
            return await call_model_turn(engine, st, turn, prompt, recovery=True, **options)
        except RuntimeBudgetExceeded as exc:
            st.failure_kind = "budget_exhausted"
            st.failure_detail = str(exc)
            return None
        except Exception as exc:
            st.failure_kind = "narration_failed"
            st.failure_detail = f"{type(exc).__name__}: {exc}"
            continue
    return None


async def recover_tool_failure(
    engine: Any, ctx: Any, st: CycleRuntimeState, *,
    kind: str = "tool_parse_failed",
    intent: dict[str, Any] | None = None,
) -> Any:
    """Dispatch a TOOL failure through the failure node (the mirror's caller).

    The substrate dispatches the TOOL worker (the deterministic output mirror),
    which re-dispatches the salvaged calls through the authorized path — so the
    mirrored results land in the cycle's outcome ledger exactly once. Returns
    ``None`` when the failure is resolved (the caller resumes the loop with the
    mirrored results present), or the escalated ``FailureOutcome`` when the
    failure terminates (the caller leaves ``st.failure_kind`` set and writes the
    terminal once).
    """
    intent = intent if intent is not None else getattr(st, "tool_intent", None)
    if not intent or not intent.get("tool_calls"):
        # Nothing salvageable — fall back to the canonical terminal route.
        return await run_runtime_failure(engine, ctx, st)
    outcome = await dispatch_failure(
        engine, ctx, st, kind=kind, intent=intent,
    )
    if outcome.continue_cycle:
        st.failure_kind = None
        st.failure_detail = None
        st.tool_intent = None                  # type: ignore[attr-defined]
        merge_failure(st.deterministic_state, resolved=outcome.resolved)
        return None
    return outcome


async def run_runtime_failure(
    engine: Any, ctx: Any, st: CycleRuntimeState,
) -> tuple[Any, dict[str, Any]]:
    """Route a transport/parse failure through the failure node's terminal.

    The terminal is decided by the Failure FSM and delegated through the
    main FSM's ``CYCLE_FAILED`` intake edge — the main membrane holds no
    failure semantics of its own.
    """
    kind = st.failure_kind or "infra_failed"
    st.controller = st.controller.advance(failure_event(kind))
    terminal = st.controller.terminal.value if st.controller.terminal else kind
    set_terminal(st.deterministic_state, terminal,
                 failure={"kind": kind, "detail": st.failure_detail})
    return await engine._degraded_output(
        st.deterministic_state, st.capability_log,
        f"{kind}: {st.failure_detail or 'runtime failure'}",
        controller=st.controller,
    ), {
        "llm_calls": st.llm_calls,
        "terminal": terminal,
        "failure": st.deterministic_state["failure"],
        "final_validation": st.final_validation,
        "repairs": st.repairs_sent,
        "tool_round": bool(st.tool_results),
        "tool_rounds": st.tool_rounds_used,
        "phase_coverage": {
            phase: sorted(tools)
            for phase, tools in st.controller.phase_coverage.items()
        },
    }


async def run_validation_terminal(
    engine: Any, ctx: Any, st: CycleRuntimeState, missing: list[str],
) -> tuple[Any, dict[str, Any]]:
    """Shared terminal path: structured issue → FSM → degraded artifact."""
    validation_issue = {
        "loop": "validation",
        "missing": list(missing),
        "congruence": st.controller.congruence(),
        "loop_traversal": st.controller.loop_coverage(),
        "passes_per_loop": dict(st.passes_per_loop),
    }
    _covered = set(st.controller.loop_coverage())
    if (st.passes_per_loop.get("evidence", 0) > 0
            and "context" not in _covered):
        st.controller = st.controller.record_loop_visit(
            "context",
            st.passes_per_loop.get(0)
            + st.passes_per_loop.get("evidence", 0),
            ("intake", "interpretation", "framing", "sourcing",
             "acquisition", "verification"),
            completed=False,
        )
    if st.passes_per_loop.get("reasoning", 0) > 0 and "reasoning" not in _covered:
        st.controller = st.controller.record_loop_visit(
            "reasoning", st.passes_per_loop["reasoning"],
            ("hypothesis", "analysis", "synthesis"),
            completed=False,
        )
    st.controller = st.controller.record_loop_visit(
        "validation", st.passes_per_loop.get("validation", 0),
        ("recovery"), completed=False,
    )
    st.controller = st.controller.advance(
        failure_event("validation_failed")
    )
    terminal = (
        st.controller.terminal.value if st.controller.terminal
        else "validation_failed"
    )
    ctx.controller = st.controller
    set_terminal(st.deterministic_state, terminal)
    record_finding(
        st.deterministic_state, "validation_issue",
        "validation terminal: " + "; ".join(str(m) for m in missing[:3]),
        detail=validation_issue,
        segment=getattr(ctx, "task_id", None),
    )
    return await engine._degraded_output(
        st.deterministic_state, st.capability_log,
        f"validation_failed: {'; '.join(missing)[:500]}",
        controller=st.controller,
    ), {
        "llm_calls": st.llm_calls,
        "terminal": terminal,
        "validation_issue": validation_issue,
        "final_validation": {"passed": False, "missing": list(missing)},
        "repairs": st.repairs_sent,
        "tool_round": bool(st.tool_results),
        "tool_rounds": st.tool_rounds_used,
        "phase_coverage": {
            phase: sorted(tools)
            for phase, tools in st.controller.phase_coverage.items()
        },
    }

