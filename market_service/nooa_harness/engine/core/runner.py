"""Outer loop — the inference runtime's cycle orchestrator.

The runner is the OUTER loop; the nested loops are derived within it via
``OUTER_SEQUENCE``. It owns the stage order and nothing else:

  - stage order — DERIVED from ``OUTER_SEQUENCE`` (Phase S-1,
    docs/STATE_CHARTER_SPEC.md): the stage table enumerates the real chain
    (wake → comprehension → plan-bound acquisition → evidence → reasoning
    → validation → output) and narrate_cycle iterates the table through
    _STAGE_RUNNERS;
  - the orchestration membrane: ``GovernanceDenied`` → canonical FSM
    failure route (sits between the governance membrane and the stages);
  - canonical-output placement (place / finalize / degraded output) over
    the engine's stores — the answer lands, the record is bookkeeping.

Phase R7 (fetch semantic removed): there are no fetch/data-gate stages —
``run_wake`` is deterministic INTAKE (no tools), ``run_comprehension`` is
the canonical first agentic step (cadence adopted + logged there), and
plan-bound acquisition runs under the frozen receipt.

It owns no transport (``_call_llm`` / dispatch rounds live on the engine
handle), no loop bodies (those live in ``wake`` / ``gather`` /
``reasoning`` / ``output``), and no legality (``engine.fsm`` /
``engine.controller``). ``InferenceEngine`` (``core.driver``) is a handle
bag + transport + pure forwards; every ``engine.narrate_cycle`` /
``engine._place_output`` call forwards here and owns no logic.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from market_service.runtime.contracts import CanonicalOutput

from . import context
from . import gather, output, reasoning, validation
from . import wake as wake_mod
from ..accounting import accounting_scope, cycle_accounting
from ..ledger import LedgerKind, record_entry
from ..loop_states import NestedLoop
from .. import gates

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Phase S-1 (docs/STATE_CHARTER_SPEC.md) — the outer cycle is DERIVED from
# the table. narrate_cycle iterates it, and each entry's runner resolves
# through _STAGE_RUNNERS. Stage spies still patch core.wake / core.gather /
# the reasoning+output owners — every stage wrapper calls through the module
# attribute at call time, so the seams survive.
#
# Stage boundaries are the honest grain: the FSM's CONTEXT loop covers the
# pre-reasoning stages (wake is pre-FSM; the merged CONTEXT loop hosts
# comprehension → plan-bound acquisition → evidence).
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StageReceipt:
    """One stage of the outer cycle: its name (the _STAGE_RUNNERS key),
    the NestedLoop it narrates (None for the pre-FSM wake), and its role."""
    name: str
    loop: NestedLoop | None
    note: str = ""


OUTER_SEQUENCE: tuple[StageReceipt, ...] = (
    StageReceipt("wake", None, "bind the cycle context (pre-FSM)"),
    StageReceipt("comprehension", NestedLoop.CONTEXT,
                 "understanding pass + cadence adoption + receipt gate"),
    StageReceipt("plan_bound_acquisition", NestedLoop.CONTEXT,
                 "acquisition under the frozen receipt at the plan cadence"),
    StageReceipt("evidence", NestedLoop.CONTEXT,
                 "evidence narration"),
    StageReceipt("reasoning", NestedLoop.REASONING,
                 "assemble → interpret → hypothesize"),
    StageReceipt("validation", NestedLoop.VALIDATION,
                 "gate + one bounded retry"),
    StageReceipt("output", NestedLoop.OUTPUT,
                 "finalize + settle + place"),
)


# Stage runners — uniform signature (engine, ctx, st, wake, wake_meta,
# task, scenario) → (st, ctx, completed). Each wrapper calls through its
# module attribute AT CALL TIME so test spies on core.wake / core.gather /
# the reasoning+output owners keep working.
async def _stage_wake(engine, ctx, st, wake, wake_meta, task, scenario):
    return st, wake_mod.run_wake(engine, wake, wake_meta, task, scenario), None


async def _stage_comprehension(engine, ctx, st, wake, wake_meta, task, scenario):
    st, completed = await wake_mod.run_comprehension(engine, ctx)
    if completed is not None:
        return st, ctx, completed
    if st is None:
        raise context.GovernanceDenied(
            "comprehension closed without a runtime state")
    # FRAMING gate: a loop never starts on an un-understood prompt. The
    # refusal is a GATE refusal (route_refusal), not infrastructure.
    framing = getattr(st, "framing_verdict", None) or wake_mod.framing_verdict(st)
    if not framing.passed:
        route = gates.route_refusal(framing) or "gate_refused"
        st.controller = st.controller.advance(context.failure_event(route))
        context.set_terminal(
            st.deterministic_state,
            st.controller.terminal.value if st.controller.terminal else route)
        ctx.controller = st.controller
        return st, ctx, (
            await engine._degraded_output(
                st.deterministic_state, st.capability_log,
                "framing_refused: " + "; ".join(framing.reasons),
                controller=st.controller,
            ),
            {"llm_calls": st.llm_calls, "terminal": st.deterministic_state["terminal"],
             "framing": framing.to_dict()},
        )
    await _place_understanding(engine, ctx, st)
    return st, ctx, None


async def _stage_plan_bound_acquisition(engine, ctx, st, wake, wake_meta, task, scenario):
    await gather.run_plan_bound_acquisition(engine, ctx, st)
    return st, ctx, None


async def _stage_evidence(engine, ctx, st, wake, wake_meta, task, scenario):
    completed = await reasoning.run_evidence(engine, ctx, st)
    return st, ctx, completed


async def _stage_reasoning(engine, ctx, st, wake, wake_meta, task, scenario):
    completed = await reasoning.run_reasoning(engine, ctx, st)
    return st, ctx, completed


async def _stage_validation(engine, ctx, st, wake, wake_meta, task, scenario):
    completed = await validation.run_validation(engine, ctx, st)
    return st, ctx, completed


async def _stage_output(engine, ctx, st, wake, wake_meta, task, scenario):
    artifact = await output.run_output(engine, ctx, st)
    return st, ctx, artifact


_STAGE_RUNNERS: dict[str, Callable[..., Awaitable[tuple[Any, Any, Any]]]] = {
    "wake": _stage_wake,
    "comprehension": _stage_comprehension,
    "plan_bound_acquisition": _stage_plan_bound_acquisition,
    "evidence": _stage_evidence,
    "reasoning": _stage_reasoning,
    "validation": _stage_validation,
    "output": _stage_output,
}

__all__ = [
    "OUTER_SEQUENCE",
    "StageReceipt",
    "narrate_cycle",
    "place_output",
    "finalize_output",
    "run_record_errors_of",
    "degraded_output",
]


async def narrate_cycle(
    engine: Any, wake: Any, wake_meta: dict[str, Any],
    task: str | None = None,
    scenario: dict[str, Any] | None = None,
) -> tuple[CanonicalOutput, dict[str, Any]]:
    """One narration cycle — READ-PLANE, envelope-driven.

    The controller receives the envelope (task, scenario, wake identity)
    and comprehension disposes the prompt into the frozen receipt; the
    agent then reads as it pleases through the tool base — calc.*/substrate.*/market.*/memory.*
    read tools — to complete its task; the controller classifies every
    outcome and the loop persists the artifact.

    Phase R7: there is no agent fetch turn and no DATA gate. The first
    agentic work is comprehension (deterministic parse + bounded
    assessment); acquisition is plan-bound at the adopted cadence; every
    other read is agent-pulled inside the evidence loop.

    ``task`` is the interactive-plane directive: a free-text trade
    hypothesis / question from the harness caller (``harness.py --task``
    or ``nooa market inference run --task``). It steers narration — the
    TASK block opens user_prompt_1 and is repeated on follow-up/repair
    turns so every phase answers it — and is persisted on
    ``deterministic_state["task"]``.
    ``None`` preserves the legacy autonomous behaviour (agent frames its
    own generic H0/H1, as seen in pre-task artifacts).
    ``scenario`` is ``{"target_price": str, "horizon": "15m|1h|4h"}``
    (CLI ``--target/--horizon``): the 'can price hit X?' level, persisted
    on ``deterministic_state["scenario"]`` and echoed in the prompt so
    Phase 3 semantics can evaluate it via ``calc.scenario.evaluate``.
    """
    from ...inference.tooling.replay_adapter import cycle_replay_tape

    # Phase S-1: the stage order IS OUTER_SEQUENCE — the loop below is the
    # only traversal. Stage wrappers call through the module attributes so
    # the core.wake/core.gather spy seams survive. The GovernanceDenied
    # membrane below is unchanged.
    ctx: Any = None
    st: Any = None
    completed: Any = None
    with accounting_scope():
        try:
            async with cycle_replay_tape():
                from ...live_gate import evaluate_freshness, live_gate_enabled
                if live_gate_enabled(getattr(engine, "settings", None)):
                    from ...inference.tooling.replay_adapter import capture_replay_snapshot

                    snapshot = await capture_replay_snapshot(
                        engine.store, engine.symbol, engine.venue, postgres=engine.postgres)
                    refusal = evaluate_freshness(
                        snapshot,
                        now_ms=int(snapshot.get("read_ts_ms") or time.time_ns() // 1_000_000),
                        quote_max_age_ms=int(getattr(engine.settings, "micro_live_quote_max_age_ms", 10_000)),
                        status_max_age_ms=int(getattr(engine.settings, "micro_live_status_max_age_ms", 20_000)),
                    )
                    if refusal is not None:
                        state = {"task": task, "scenario": scenario,
                                 "market_data_gate": refusal, "terminal": "market_data_refused"}
                        artifact = await degraded_output(
                            engine, state, [], f"market_data_refused: {refusal['reason']}",
                            persist=False,
                        )
                        return await _mirror_cycle(engine, None, (artifact, {
                            "task": task[:200] if task else None,
                            "scenario": scenario,
                            "terminal": "market_data_refused",
                            "market_data_gate": refusal,
                        }))
                for receipt in OUTER_SEQUENCE:
                    st, ctx, completed = await _STAGE_RUNNERS[receipt.name](
                        engine, ctx, st, wake, wake_meta, task, scenario,
                    )
                    if completed is not None:
                        return await _mirror_cycle(engine, ctx, completed)
                return await _mirror_cycle(engine, ctx, completed)
        except context.GovernanceDenied as exc:
            # --- ORCHESTRATION MEMBRANE (governance → runner) ---
            # A governance denial is an infrastructure/contract failure, not
            # permission to continue under an invented observation.  Preserve
            # the denial beside the deterministic state and terminate through
            # the canonical FSM failure route.  The exception carries the
            # immutable controller successor so the denial trace survives.
            controller = exc.controller or getattr(ctx, "controller", None)
            if controller is not None:
                controller = controller.advance(context.failure_event("infra_failed"))
            if ctx is not None:
                ctx.controller = controller
            gathered = getattr(ctx, "gathered", None)
            state = (gathered.deterministic_state if gathered is not None
                     else {"task": task, "scenario": scenario})
            terminal = (controller.terminal.value if controller is not None and controller.terminal
                        else "infra_failed")
            state["terminal"] = terminal
            state["governance_denial"] = str(exc)
            # The wake guard may deny before there is a context. Return the
            # diagnostic shape without writing under an unadmitted scope.
            artifact = await degraded_output(
                engine, state, getattr(ctx, "capability_log", []), f"governance_denied: {exc}",
                controller=controller, persist=ctx is not None,
            )
            return await _mirror_cycle(engine, ctx, (artifact, {
                "task": task[:200] if task else None,
                "scenario": scenario,
                "terminal": terminal,
                "governance_denial": str(exc),
            }))


async def _mirror_cycle(engine: Any, ctx: Any, completed: Any) -> Any:
    """Close the host result, then mirror finished cycles to telemetry.

    Early exits do not reach OUTPUT; they still report an explicit answer
    outcome. The record is the text authority. Telemetry is best-effort and
    cannot imply durability or transport acknowledgment.
    """
    if not (isinstance(completed, tuple) and len(completed) == 2):
        return completed
    artifact, cycle_meta = completed
    answer = artifact.answer_text
    runtime = cycle_accounting()
    cycle_meta = {**cycle_meta, "answer": answer,
                  "runtime": artifact.run_record.get("runtime") or runtime.snapshot()}
    cycle_meta.setdefault("unexecuted_tool_calls", runtime.unexecuted_names())
    cycle_meta.setdefault("delivery", output.delivery_receipt(
        "host_handoff" if answer is not None else "no_answer"))
    if ctx is not None:  # No telemetry writes for a pre-context refusal.
        try:
            from ..telemetry import emit_cycle_telemetry

            await emit_cycle_telemetry(engine, ctx, artifact, cycle_meta)
        except Exception:  # noqa: BLE001 — telemetry cannot gate a cycle result
            log.warning("agentic telemetry mirror failed", exc_info=True)
    return artifact, cycle_meta


async def _place_understanding(engine: Any, ctx: Any, st: Any) -> None:
    """Record the comprehension close on the CENTRAL ENGINE LEDGER.

    Runs once at the comprehension→evidence handoff (loop close).
    UNDERSTANDING = what the task is; PLAN = what will be done. The ledger is
    deterministic engine state — never the episodic memory node — and the LLM
    reads it as context. Pure state mutation, so it cannot fail the cycle.
    """
    receipt = (((st.deterministic_state or {}).get("understanding") or {})
               .get("receipt") or {})
    wake_id = getattr(getattr(ctx, "wake", None), "wake_id", "") or ""
    segment = getattr(ctx, "task_id", None)
    record_entry(
        st.deterministic_state, LedgerKind.UNDERSTANDING, receipt,
        evidence_refs=(wake_id,), segment=segment,
    )
    plan = getattr(st, "task_plan", None)
    if plan is not None:
        record_entry(
            st.deterministic_state, LedgerKind.PLAN, plan,
            evidence_refs=(wake_id,), segment=segment,
        )


async def degraded_output(
    engine: Any,
    deterministic_state: dict[str, Any],
    capability_log: list[dict[str, Any]],
    error: str,
    *,
    controller: Any | None = None,
    persist: bool = True,
) -> CanonicalOutput:
    """Narration-failure record: deterministic state preserved, no answer.

    No authored output means NULL ``answer_text`` and ``interpretation``,
    never filler. A refusal before the context was admitted is not persisted.
    """
    from ..projections import build_artifact_state
    deterministic_state = build_artifact_state(deterministic_state, controller)
    output = CanonicalOutput.create(
        symbol=engine.symbol, venue=engine.venue,
        generated_at=context._utc_now_iso(), completed_at=context._utc_now_iso(),
        status="provisional", window_minutes=30, interval_seconds=10,
        input_hash=str(
            (deterministic_state.get("forecast_result") or {}).get("input_hash")
            or ((deterministic_state.get("acquisition") or {})
                .get("microstructure_evidence") or {}).get("input_hash")
            or "narration-failed"
        ),
        model_version=str(
            ((deterministic_state.get("acquisition") or {})
             .get("forecast_result") or {}).get("model_version")
            or "inference-engine-v1"
        ),
        run_record={
            "deterministic_state": dict(deterministic_state),
            "capability_log": list(capability_log),
            "runtime": cycle_accounting().snapshot(),
            "errors": [{"source": "narration", "error": error}],
        },
        task=str(deterministic_state.get("task") or "")[:200] or None,
        terminal=str(deterministic_state.get("terminal") or "") or None,
        session_id=engine.session_id,
    )
    if persist:
        await place_output(engine, output)
    return output


async def place_output(
    engine: Any, output: CanonicalOutput,
) -> dict[str, Any]:
    """Place the record Postgres-first when configured; never gate publication.

    Redis is the live projection, not historical authority or a sink
    acknowledgment. Redis-only mode still projects but reports no durable
    write. Failures ride the receipt surfaced as ``run_record_errors``.
    """
    placement: dict[str, Any] = {
        "postgres": False, "postgres_status": "not_configured",
        "redis": False, "redis_status": "skipped", "projection_error": None,
    }
    if engine.postgres is None:
        placement["skipped"] = "no durable store configured"
    else:
        try:
            placement["postgres"] = bool(await engine.postgres.insert_canonical_output(output))
        except Exception as exc:
            log.exception("canonical output insert failed")
            placement["postgres_error"] = f"{type(exc).__name__}: {exc}"
        placement["postgres_status"] = "written" if placement["postgres"] else "failed"
        if not placement["postgres"]:
            placement["redis_skipped"] = True
            return placement
    try:
        await engine.store.publish("inference.latest", output,
                                   ids={"symbol": output.symbol, "venue": output.venue})
        placement.update(redis=True, redis_status="written")
    except Exception as exc:
        log.exception("canonical output projection failed")
        placement["redis_status"] = "failed"
        placement["projection_error"] = f"{type(exc).__name__}: {exc}"
    return placement


def run_record_errors_of(placement: dict[str, Any]) -> list[dict[str, str]]:
    """The honest run-record error list of one placement receipt (pure).

    Placement never blocks settlement; what it could not land is RECORDED
    here (cycle meta + the row's errors), never hidden.
    """
    errors: list[dict[str, str]] = []
    for source_key in ("postgres_error", "projection_error", "redis_error"):
        if placement.get(source_key):
            errors.append({"source": "run_record",
                           "error": str(placement[source_key])})
    if placement.get("skipped"):
        errors.append({"source": "run_record",
                       "error": str(placement["skipped"])})
    if (not placement.get("postgres") and not placement.get("postgres_error")
            and not placement.get("skipped")):
        errors.append({"source": "run_record",
                       "error": "durable record receipt missing"})
    return errors


async def finalize_output(
    engine: Any, output: CanonicalOutput,
) -> dict[str, Any]:
    """Refresh the canonical row in place (terminal + full FSM trace).

    The insert establishes the record; this pass closes the metadata gap
    SETTLE itself creates. Never raises; best-effort projection refresh.
    """
    result: dict[str, Any] = {
        "postgres": False, "postgres_status": "not_configured",
        "redis": False, "redis_status": "skipped",
    }
    if engine.postgres is None:
        result["skipped"] = "no durable store configured"
    else:
        updater = getattr(engine.postgres, "update_canonical_output", None)
        if updater is None:
            # Legacy injected stores can still project the final trace;
            # their initial durable row has not been refreshed.
            result["postgres_status"] = "unsupported"
            result["skipped"] = "durable store does not support canonical record refresh"
        else:
            try:
                result["postgres"] = bool(await updater(output))
            except Exception as exc:
                log.exception("canonical output finalization failed")
                result["postgres_error"] = f"{type(exc).__name__}: {exc}"
            result["postgres_status"] = "written" if result["postgres"] else "failed"
            if not result["postgres"]:
                result["redis_skipped"] = True
                return result
    try:
        await engine.store.publish("inference.latest", output,
                                   ids={"symbol": output.symbol, "venue": output.venue})
        result.update(redis=True, redis_status="written")
    except Exception as exc:
        log.exception("canonical output projection refresh failed")
        result["redis_status"] = "failed"
        result["redis_error"] = f"{type(exc).__name__}: {exc}"
    return result
