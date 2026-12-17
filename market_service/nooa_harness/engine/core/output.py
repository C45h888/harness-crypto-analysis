"""OUTPUT stage (FINALIZE seam) — composition, answer, and placement."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Any, Literal

from market_service.runtime.contracts import CanonicalOutput, normalize_confidence, validate_adjudication
from . import context
from ..config import LOOP_PASS_BUDGET, SUMMARY_MIN_CHARS
from ..controller import ScenarioEvalStatus
from ..evidence import comparison_horizon, comparison_status, evidence_rows
from ..fsm import GovernanceEventKind
from ..kb import build_task_workflow, chain_status
from ..json_wire import bounded_prompt_json
from ..schemas import TurnKind
from ..ledger import LedgerKind, ledger_rows, record_entry, record_finding
from ..loop_states import LoopStep, LoopTag, NestedLoop, SubLoop
from .. import gates

log = logging.getLogger(__name__)


_DeliveryStatus = Literal["no_answer", "render_failed", "host_handoff", "sink_acknowledged", "sink_failed"]


def delivery_receipt(status: _DeliveryStatus, *, error: str | None = None) -> dict[str, Any]:
    """Report the answer carried in the cycle return, not what the host does with it.

    A configured sink acknowledges by returning (or completing its awaitable)
    without raising. The compatibility field ``delivered`` means that same
    acknowledgment; no sink, persistence, or CLI stdout can imply it.
    """
    available = status in ("host_handoff", "sink_acknowledged", "sink_failed")
    acknowledged = status == "sink_acknowledged"
    return {
        "status": status,
        "available": available,
        "host_handoff": available,
        "sink_acknowledged": acknowledged,
        "delivered": acknowledged,
        "error": error,
    }


async def _publish_answer(
    engine: Any, pending: CanonicalOutput, *, authored: bool,
) -> tuple[CanonicalOutput, dict[str, Any]]:
    """Freeze once; offer those exact bytes to a sink only if one was injected."""
    if not authored:
        return pending, delivery_receipt("no_answer")

    answer_struct = None
    try:
        from .answer import answer_inputs_from_record, compose_answer_structured, render_answer

        answer_struct = compose_answer_structured(*answer_inputs_from_record(pending.to_dict()))
        answer_text = render_answer(answer_struct)
        if not isinstance(answer_text, str) or not answer_text.strip():
            raise ValueError("renderer returned no answer text")
    except Exception as exc:
        log.exception("answer render failed")
        return replace(pending, answer=answer_struct), delivery_receipt(
            "render_failed", error=f"{type(exc).__name__}: {exc}")

    frozen = replace(pending, answer_text=answer_text, answer=answer_struct)
    if engine.answer_sink is None:
        return frozen, delivery_receipt("host_handoff")
    try:
        await engine._deliver_answer(answer_text)
    except Exception as exc:
        log.exception("answer sink failed")
        return frozen, delivery_receipt("sink_failed", error=f"{type(exc).__name__}: {exc}")
    return frozen, delivery_receipt("sink_acknowledged")


def build_output_frame(
    *, accumulated: dict[str, Any], deterministic_state: dict[str, Any],
    verdict_choice: str | None, delta_required: bool,
    verdict_probabilities: dict[str, Any] | None = None,
    refusals: dict[str, str] | None = None, horizon_ms: int | None = None,
) -> dict[str, Any]:
    """Base-level instantiation of the deterministic frame (pure, zero-LLM).

    The fact surface the agent authors its output ON (the relaxed loop's
    determinism layer): every citable home of THIS run (tool heads actually
    dispatched — memory.* excluded, memory is never evidence — plus exact
    deterministic_state scalars), the collapse vectors the material carries,
    the known-null fields (null
    discipline), the adjudicated choice carried from the validation gate,
    and whether the ΔP citation is compulsory (CONDITIONAL — only when the
    directive bears targets/invalidations).
    """
    heads = {k for k in (accumulated or {}) if not str(k).startswith("memory.")}
    if "calc.derived_diagnostic" in heads:
        heads.add("calc.price.delta")
    citable = sorted(heads)
    state_keys = sorted((deterministic_state or {}).keys())
    vectors = ["verdict", "base", "chain", "proof", "frame", "directive", "gate"]
    if (deterministic_state or {}).get("forecast_result") is not None:
        vectors.append("forecast")
    known_nulls = sorted(
        f"deterministic_state.{k}"
        for k, v in (deterministic_state or {}).items() if v is None)
    return {
        "citable_heads": citable,
        "primary_evidence": evidence_rows(accumulated, refusals=refusals, horizon_ms=horizon_ms),
        "state_keys": state_keys,
        "vectors": vectors,
        "known_nulls": known_nulls,
        "verdict_choice": verdict_choice,
        "verdict_probabilities": verdict_probabilities,
        "delta_required": bool(delta_required),
        "summary_floor": 80,
        "summary_target": SUMMARY_MIN_CHARS,
    }


def _assemble_authored(
    composed: dict[str, Any], frame: dict[str, Any],
    accumulated: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Deterministic ASSEMBLE over the AUTHORED object (pure).

    Fact-check, never author words: evidence entries that are unshippable
    per the shared ``classify_evidence`` authority are dropped with a
    record — the one doctrine that lets the engine remove content is
    "narration carries zero numbers the ledger cannot back". Unshippable
    means: no path, unbacked head (unknown tool / ``memory.*``), or a null
    value on a non-refusal path (a path-only claim names no number the
    ledger can back). Empty ``interpretation`` is a quality finding, never
    a drop. With ``accumulated`` store truth, the completion half applies
    first (``synthesize.complete_evidence``): null values on resolving
    paths are FILLED, mismatched values CORRECTED, each with a
    ``filled:``/``corrected:`` marker on the trail; wording untouched.
    Everything else is the agent's AUTHENTIC output: no substitution, no
    backfill, no silent relabeling — choice/verdict conflicts surface via
    ``check_authored_output``, never a rewrite here. Returns
    (final, dropped_paths).
    """
    from .synthesize import (
        classify_evidence, complete_evidence, EVIDENCE_DROP_CODES,
    )
    try:
        final = dict(composed)
        dropped: list[str] = []
        markers: list[str] = []
        ev = final.get("evidence")
        if isinstance(ev, list):
            work = list(ev)
            if accumulated is not None:
                work, filled, corrected, comp_dropped = complete_evidence(
                    work, accumulated, frame)
                markers = list(filled) + list(corrected) + list(comp_dropped)
            kept = []
            for entry in work:
                if not isinstance(entry, dict):
                    dropped.append("<non-object>")
                    continue
                if classify_evidence(entry, frame) in EVIDENCE_DROP_CODES:
                    dropped.append(str(entry.get("path") or "<empty>"))
                    continue
                kept.append(entry)
            dropped = list(dropped) + list(markers)
            final["evidence"] = kept
        return final, dropped
    except Exception:
        log.exception("authored assembly failed; withholding unchecked evidence")
        return {**composed, "evidence": []}, ["<evidence assembly failed>"]


def _prepare_authored(turn, frame, accumulated, *, controller, deterministic_state=None):
    """Assemble facts, then omit unpersistable fields without inventing content."""
    from decimal import Decimal, InvalidOperation

    from ..predicates import finite_decimals_equal, refusal_tool, resolve_basis_path

    candidate, trail = _assemble_authored(turn, frame, accumulated)
    shape_misses = []
    if candidate.get("summary") is not None and not isinstance(candidate["summary"], str):
        candidate["summary"] = None
        shape_misses.append("summary must be a string")
    # model_separation is compiled from checked, engine-owned wording at
    # freeze. A model draft cannot contribute to this field, so its shape
    # cannot make the shipped answer nonconforming.
    if candidate.get("confidence") is not None:
        candidate["confidence"] = normalize_confidence(candidate["confidence"])
        if candidate["confidence"] is None:
            shape_misses.append("confidence must be low|medium|high")
    limitations = candidate.get("limitations")
    if limitations is not None and (not isinstance(limitations, list)
                                   or not all(isinstance(item, str) for item in limitations)):
        candidate["limitations"] = ([item for item in limitations if isinstance(item, str)]
                                    if isinstance(limitations, list) else None)
        shape_misses.append("limitations must be a list of strings")
    if candidate.get("hypothesis_probabilities") is not None:
        try:
            validate_adjudication(candidate["hypothesis_probabilities"])
        except ValueError as exc:
            candidate.pop("hypothesis_probabilities")
            shape_misses.append(str(exc))
    evidence = candidate.get("evidence")
    if isinstance(evidence, list):
        candidate["evidence"] = []
        refusals = controller.recorded_tool_refusals()
        state = dict(deterministic_state or {})
        plan_directive = (state.get("plan") or {}).get("directive")
        if plan_directive is not None:
            state["task_directive"] = plan_directive
        for citation in evidence:
            path = str(citation.get("path") or "").strip()
            head, arrow, field = (part.strip() for part in path.partition("→"))
            if refusal_tool(path):
                if head not in refusals:
                    trail.append(path)
                    shape_misses.append(f"{path!r} is not a recorded tool refusal")
                    continue
                # The reason text is controller-owned; the model cannot attach
                # a number or an invented cause to the refusal exception.
                if citation.get("value") != refusals[head]:
                    trail.append(f"corrected:{path}")
                    citation = {**citation, "value": refusals[head]}
            else:
                # A citable namespace is not itself a backed reading. The
                # final surface needs an exact scalar: unbound ledger/digest
                # shorthands can steer composition but cannot assert values.
                if path.startswith("deterministic_state.") and "→" not in path:
                    _, _, truth = resolve_basis_path(
                        "deterministic_state → " + path.removeprefix("deterministic_state."),
                        {"deterministic_state": state},
                    )
                else:
                    _, _, truth = resolve_basis_path(path, accumulated)
                if not isinstance(truth, (str, bool, int, float, Decimal)):
                    trail.append(path)
                    continue
                try:
                    numeric = Decimal(str(truth))
                except InvalidOperation:
                    numeric = None
                if numeric is not None and not numeric.is_finite():
                    trail.append(path)
                    continue
                reported = citation.get("value")
                equivalent = (reported == truth and isinstance(reported, bool) == isinstance(truth, bool))
                if not equivalent and not finite_decimals_equal(reported, truth):
                    trail.append(f"corrected:{path}")
                    citation = {**citation, "value": truth}
            citation = {**citation, "path": f"{head} → {field}" if arrow else path}
            reading = citation.get("interpretation")
            if not isinstance(reading, str) or not reading.strip():
                trail.append(str(citation.get("path") or "<empty>"))
                shape_misses.append("evidence citation requires a non-empty interpretation")
                continue
            candidate["evidence"].append(citation)
    elif evidence is not None:
        candidate["evidence"] = []
        shape_misses.append("evidence must be a list of citations")
    return candidate, trail, list(dict.fromkeys(shape_misses))


def _assembly_marker(path: str) -> str:
    """Keep rejected author-controlled paths on one audit line, never in prose."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in path[:300])


def _hypothesis_verdict(
    *, gate_status: str, gate_reasons: list[str], test_result: Any,
) -> tuple[str, str]:
    """Keep data quality and the fixed statistical test apart from user claims.

    The test computes E[ΔP|X] > 0 regardless of the supplied H0/H1 labels;
    neither that statistic nor fit quality decides an arbitrary proposition.
    """
    from ..predicates import unwrap_tool_data

    note = f"Data gate {gate_status}"
    if gate_reasons:
        note += f" ({';'.join(gate_reasons)})"
    payload = unwrap_tool_data(test_result)
    if isinstance(payload, dict) and payload.get("p_value") is not None:
        note += "; the one-sided forward-return test does not test the authored claim"
    else:
        note += "; no result establishes the authored hypothesis"
    return "inconclusive", note


async def run_output(
    engine: Any, ctx: "_CycleContext", st: Any,
) -> tuple[CanonicalOutput, dict[str, Any]]:
    """OUTPUT loop (FINALIZE seam) — synthesize, persist, settle."""
    gathered, reasoned = ctx.gathered, ctx.reasoned
    if gathered is None or reasoned is None:
        raise RuntimeError("output requires gathered evidence and reasoning")
    task, scenario, generated_at = ctx.task, ctx.scenario, ctx.generated_at
    controller, capability_log = ctx.controller, ctx.capability_log
    evidence = gathered.evidence
    gate_status, gate_reasons = gathered.gate_status, gathered.gate_reasons
    deterministic_state = gathered.deterministic_state
    accumulated_tool_results = gathered.accumulated_tool_results
    tool_results = reasoned.tool_results
    parsed_1, parsed_final = reasoned.parsed_first, reasoned.parsed_final
    repairs_sent, finalize_now = reasoned.repairs_sent, reasoned.finalize_now
    final_validation = reasoned.final_validation
    comprehension = reasoned.comprehension

    # --- OUTPUT COMPOSITION (bounded passes, recall-only COLLAPSE) ---
    controller, _ = context._must_govern(
        controller, GovernanceEventKind.ENTER_LOOP, NestedLoop.OUTPUT
    )
    controller, _ = context._must_govern(
        controller, GovernanceEventKind.OPEN_SUBLOOP, SubLoop.COMPOSITION
    )
    # COLLAPSE uses the normal dispatcher, which authorizes against the
    # runtime controller, not this local output-stage snapshot.
    ctx.controller = st.controller = controller
    st.loop_tag = LoopTag.OUTPUT
    staged_final = parsed_final
    plan_state = deterministic_state.get("plan") or {}
    task_directive = plan_state.get("directive")
    if task_directive is None:
        task_directive = deterministic_state.get("task_directive")
    task_workflow = (plan_state.get("workflow") or deterministic_state.get("task_workflow")
                     or build_task_workflow(task, scenario))
    # Re-anchor the composition to the question asked: the task and the
    # bound directive (with its parse refusals) ride the synthesis material
    # so the final pass answers the task, not just summarizes evidence.
    directive_block = ""
    if task:
        directive_block = (
            "TASK (the question this output answers):\n" f"{task[:2_000]}\n\n"
            "TASK DIRECTIVE (the bound deterministic parse):\n"
            f"{bounded_prompt_json(task_directive, 6_000)}\n\n"
        )
    scenario_facts = deterministic_state.get("scenario_facts") or {}
    if scenario_facts:
        directive_block += (
            "SCENARIO CONTRACT + EVALUATION (the exact question and the exact "
            "dispatched answer — echo these; never re-scope in composition):\n"
            f"{bounded_prompt_json(scenario_facts, 6_000)}\n\n"
        )
    # Loop-surface completion (verdict recall): the adjudication decision
    # rows travel with synthesis so composition conforms to the weighed
    # choice. Pure ledger read on this task's segment (never the digest).
    _verdict_rows = [
        row for row in ledger_rows(
            deterministic_state, (LedgerKind.OBSERVATION,),
            segment=getattr(ctx, "task_id", None),
        )
        if (row.get("payload") or {}).get("stage")
        in ("verdict-basis", "verdict-chosen")
    ]
    # --- AGENTIC SYNTHESIS (core/synthesize.py owns COLLAPSE → DERIVE) ---
    # The agent authors the output over the deterministic frame (collapse
    # object, then the final from collapse + full material); failures are
    # FSM-visible and degrade to the staged final. Tiers accrue on st via
    # record_tier.
    from .synthesize import render_frame_block, synthesize_final
    _material = {
        'summary': staged_final.get('summary'),
        'evidence': staged_final.get('evidence'),
        'confidence': staged_final.get('confidence'),
        'limitations': staged_final.get('limitations'),
        'model_separation': staged_final.get('model_separation'),
        'hypothesis': staged_final.get('hypothesis'),
        'scenario': staged_final.get('scenario'),
        'forecast_result': deterministic_state.get('forecast_result'),
        'forward_scenario': deterministic_state.get('forward_scenario'),
        'task_directive': task_directive,
        # Slice E: frozen base + stage ids ride synthesis so the final
        # grounds base numbers from the ledger, never narration text.
        'base_summary': deterministic_state.get('base_summary'),
        # Loop-surface completion (verdict recall): the adjudication
        # decision rows (verdict-basis + verdict-chosen) ride synthesis
        # so composition conforms to the weighed choice.
        'verdict_rows': _verdict_rows,
        # The weighed vector rides synthesis so the choice survives
        # composition (one-home rule: decision lives here + ledger).
        'hypothesis_probabilities': staged_final.get(
            'hypothesis_probabilities'),
        'statistical_chain': deterministic_state.get('statistical_chain'),
    }
    _acq_material = deterministic_state.get('acquisition') or {}
    if isinstance(_acq_material.get('target_hypothesis'), dict):
        _material['target_hypothesis'] = _acq_material['target_hypothesis']
    if isinstance(_acq_material.get('forecast_validity'), dict):
        _material['forecast_validity'] = _acq_material['forecast_validity']
    _chain_line = chain_status(
        task_workflow['chain'], list(accumulated_tool_results))
    # Base-level instantiation (relaxed loop): the deterministic frame the
    # agent authors on top of — citable homes, carried adjudication, and the
    # CONDITIONAL ΔP rule (compulsory only when the directive bears targets).
    verdict_choice = None
    verdict_probabilities = None
    for _row in reversed(_verdict_rows):
        _pl = _row.get("payload") or {}
        if _pl.get("stage") == "verdict-chosen" and _pl.get("chosen") in ("H0", "H1"):
            verdict_choice = _pl.get("chosen")
            verdict_probabilities = _pl.get("probabilities")
            break
    _plan = getattr(st, "task_plan", None) or {}
    refusals = controller.recorded_tool_refusals()
    horizon_ms = _plan.get("forecast_horizon_ms") or controller.cadence_value("horizon_ms")
    frame = build_output_frame(
        accumulated=accumulated_tool_results,
        deterministic_state=deterministic_state,
        verdict_choice=verdict_choice,
        verdict_probabilities=verdict_probabilities,
        delta_required=bool(_plan.get("targets") or _plan.get("invalidations")),
        refusals=refusals, horizon_ms=horizon_ms,
    )
    comparison = comparison_status(task, accumulated_tool_results,
                                   horizon_ms=comparison_horizon(_plan), refusals=refusals)
    if comparison:
        frame["comparison"] = comparison
    frame_block = render_frame_block(frame)
    authored: dict[str, Any] | None = None
    memory_block = ""
    try:
        authored, memory_block = await synthesize_final(
            engine, ctx, st,
            directive_block=directive_block,
            synthesis_material=_material,
            accumulated_keys=frame["citable_heads"],
            traversal=controller.loop_coverage(),
            chain_line=_chain_line,
            frame=frame,
        )
    except Exception:
        log.exception("output synthesis failed; keeping staged final")
    finally:
        # Dispatch returns an immutable successor with the recall outcome.
        # Continue output governance from it rather than losing that outcome.
        controller = ctx.controller = st.controller
    authored_shipped = False
    if authored is not None:
        # ASSEMBLE (deterministic fact-check) + GROUND (relaxed hard gate)
        # on the object that will SHIP — the agent's authentic output.
        from .synthesize import check_authored_output

        def prepare(turn):
            candidate, trail, shape_misses = _prepare_authored(
                turn, frame, accumulated_tool_results, controller=controller,
                deterministic_state=deterministic_state)
            trail = [_assembly_marker(marker) for marker in trail]
            for marker in trail:
                record_finding(
                    deterministic_state, "assembly_dropped", marker,
                    detail={"reason": "evidence assembly/shape"},
                    segment=getattr(ctx, "task_id", None))
            return candidate, trail, shape_misses

        def check(candidate, shape_misses, *, final_pass):
            hard, findings, conflicts = check_authored_output(
                candidate, frame, scenario=scenario,
                scenario_refused=controller.scenario_state() is ScenarioEvalStatus.REFUSED,
                final_pass=final_pass)
            accepted_hypothesis = staged_final.get("hypothesis")
            candidate_hypothesis = candidate.get("hypothesis")
            if isinstance(accepted_hypothesis, dict) and isinstance(candidate_hypothesis, dict):
                for side in ("H0", "H1"):
                    if (accepted_hypothesis.get(side) is not None
                            and candidate_hypothesis.get(side) != accepted_hypothesis[side]):
                        (conflicts if final_pass else hard).append(
                            f"hypothesis.{side} must preserve the validated proposition")
            if scenario is not None:
                mismatches = gates.check_scenario_equality(candidate, st, ctx)
                staged_scenario = staged_final.get("scenario")
                authored_scenario = candidate.get("scenario")
                if isinstance(staged_scenario, dict) and isinstance(authored_scenario, dict):
                    if staged_scenario.get("verdict") != authored_scenario.get("verdict"):
                        mismatches.append("scenario.verdict must preserve the validated verdict")
                (conflicts if final_pass else hard).extend(mismatches)
            return shape_misses + hard, findings, conflicts

        authored, _dropped, shape_misses = prepare(authored)
        hard, _, _ = check(authored, shape_misses, final_pass=False)
        correction_used = False
        if hard and st.passes_per_loop.get("output", 0) < LOOP_PASS_BUDGET["output"]:
            # ONE correction turn (the spare third output pass): the agent
            # fixes ITS OWN output — the engine never rewrites its words.
            from .synthesize import _one_call
            from ..kb import compose_correction_prompt
            fixed, _ = await _one_call(
                engine, st,
                compose_correction_prompt(
                    task=task, misses=list(hard), authored=authored,
                    validated_fields={key: staged_final[key] for key in
                                      ("hypothesis", "hypothesis_probabilities", "scenario")
                                      if staged_final.get(key) is not None},
                    frame_block=directive_block + frame_block, memory_block=memory_block,
                ), TurnKind.CORRECTION,
            )
            if fixed is not None:
                correction_used = True
                authored, _fix_dropped, shape_misses = prepare(fixed)
                _dropped += _fix_dropped
        hard, findings, conflicts = check(authored, shape_misses, final_pass=True)
        parsed_final = authored
        authored_shipped = True
        # Honest reporting: the verdict describes the object that SHIPS.
        final_validation = {
            "passed": not hard and not conflicts,
            "missing": list(hard),
            "quality_findings": list(findings),
            "conflicts": list(conflicts),
            "tier": "authored",
            "correction_used": correction_used,
        }
        _dropped_now = [
            str((row.get("payload") or {}).get("message"))
            for row in (deterministic_state.get("ledger") or [])
            if row.get("kind") == LedgerKind.FINDING.value
            and (row.get("payload") or {}).get("finding_kind") == "assembly_dropped"
        ]
        # The verdict states WHICH instrument it describes. Without this a
        # conformance row is unattributable once more than one (symbol, venue)
        # has ever been analysed — the exact ambiguity that let a BTC/spot
        # cycle report on data captured for SOL/futures.
        _scope = deterministic_state.get("scope") or {}
        record_finding(
            deterministic_state, "conformance", "authored ship conformance",
            detail={
                "symbol": _scope.get("symbol"),
                "venue": _scope.get("venue"),
                "tier": "authored",
                "dropped": _dropped_now[-8:],
                "hard_misses": list(hard)[:8],
                "conflicts": list(conflicts)[:8],
                "quality_findings": list(findings)[:8],
                "correction_used": correction_used,
            })
    # Sync the handoff counters with what synthesis spent (tiers accrued on
    # st via record_tier; narration_tiers freezes the full cycle sequence).
    llm_calls = st.llm_calls
    passes_per_loop = dict(reasoned.passes_per_loop or {})
    passes_per_loop["output"] = st.passes_per_loop.get("output", 0)
    # Composition completed; architecture is a real governed sub-loop.  The
    # placement and memory sub-loops are opened below only when their actual
    # handlers run, so the trace cannot claim work that was merely planned.
    controller, _ = context._must_govern(
        controller, GovernanceEventKind.OPEN_SUBLOOP, SubLoop.ARCHITECTURE
    )

    interpretation = {
        "summary": parsed_final.get("summary"),
        "evidence": parsed_final.get("evidence"),
        "confidence": parsed_final.get("confidence"),
        "limitations": parsed_final.get("limitations"),
        "model_separation": parsed_final.get("model_separation"),
    }
    # One-home rule: forecast payloads live in calculations + deterministic
    # state only — interpretation carries citation paths, never object copies.
    # If still null after forced final (degrade path only — an authored
    # output ships as authored, flagged, never replaced by older turns),
    # fall back to first round's interpretation.
    if (not authored_shipped and interpretation["summary"] is None
            and parsed_1.get("summary") is not None):
        interpretation = {
            "summary": parsed_1.get("summary"),
            "evidence": parsed_1.get("evidence"),
            "confidence": parsed_1.get("confidence"),
            "limitations": parsed_1.get("limitations"),
            "model_separation": parsed_1.get("model_separation"),
        }
        parsed_final = parsed_1
    if not authored_shipped and interpretation.get("evidence") is not None:
        prepared, _, _ = _prepare_authored(
            interpretation, frame, accumulated_tool_results, controller=controller,
            deterministic_state=deterministic_state,
        )
        interpretation["evidence"] = prepared.get("evidence")
    interpretation["confidence"] = normalize_confidence(interpretation.get("confidence"))
    if comparison:
        interpretation["comparison"] = comparison
    # Use the accepted scenario facts; derive and answer may only supply prose.
    staged_scenario = staged_final.get("scenario")
    if scenario is not None and isinstance(staged_scenario, dict):
        interpretation["scenario"] = dict(staged_scenario)
    # C2 run-record retention (plan §8 gate 1 — KEEP): the authored
    # adjudication rides the interpretation so the ``answer`` re-render of a
    # past run is EXACT. The composer renders what ships; this only keeps
    # what the agent already wrote in the run record.
    # The authored candidate can propose a different vector; the gate has
    # already recorded the conflict. Do not publish it as the judged vector.
    _adjudication = staged_final.get("hypothesis_probabilities") if verdict_choice else None
    if isinstance(_adjudication, dict):
        try:
            validate_adjudication(_adjudication)
        except ValueError:
            log.warning("not publishing an invalid adjudication block")
        else:
            interpretation["hypothesis_probabilities"] = _adjudication
    # Judged-but-unrendered persistence (no migration — JSON keys only): the
    # judged forward_scenario / hypothesis_evidence ride the interpretation
    # so the canonical answer turn speaks from the FULL judged view, not the
    # render allowlist. Canonical numeric truth still lives in calculations;
    # these are the agent's judged readings, kept verbatim.
    for _judged_key in ("forward_scenario", "hypothesis_evidence"):
        _judged_val = staged_final.get(_judged_key)
        if _judged_val is not None:
            interpretation[_judged_key] = _judged_val
    # Pass C: hypothesis formed from the track's own evidence + calc.* tools
    # (memory node pruned from the track — transport retained),
    # final DeltaP is derived diagnostic heteroskedastic ν·OFI.
    # Scenario verdicts are judged in validation (checker-enforced equality
    # against the deterministic derivation) — output keeps the agent's block
    # verbatim and computes nothing. The reachability answer lives in
    # interpretation.scenario; hypothesis_verdict below stays evidence-strength.
    hypothesis = staged_final.get("hypothesis")
    if not isinstance(hypothesis, dict) and hypothesis is not None:
        hypothesis = {"raw": hypothesis}
    hypothesis_verdict, verdict_reason = _hypothesis_verdict(
        gate_status=gate_status, gate_reasons=list(gate_reasons),
        test_result=accumulated_tool_results.get("calc.hypothesis.test"),
    )
    _target_hyp = (deterministic_state.get("acquisition") or {}).get("target_hypothesis")
    if isinstance(_target_hyp, dict):
        verdict_reason += (
            "; target-first-passage hypothesis is unvalidated and pre-outcome; "
            "resolve it against later exact midpoints with target replay"
        )
    # Scenario refusal note (not a verdict — validation owns verdicts): when
    # the scenario tool refused, the reachability answer is unevaluated and
    # the reason carries the deterministic cause beside the gate reading.
    if scenario is not None:
        try:
            from ..controller import ScenarioEvalStatus as _SES_out
            if controller.scenario_state() is _SES_out.REFUSED:
                _rr = controller.scenario_refusal_reason() or "refusal"
                verdict_reason += f" ; scenario unevaluated ({_rr})"
        except Exception:
            pass
    # Read-plane state assembly: the artifact's calculations block is the
    # controller-classified calc-family outcomes the agent pulled during
    # the loop — no pre-gather spine exists anymore.
    calculations: dict[str, Any] = {
        k: v for k, v in accumulated_tool_results.items()
        if k.startswith("calc.") or k == "micro.fit_beta"
    }
    if isinstance(_target_hyp, dict):
        calculations["target_hypothesis"] = _target_hyp
    calculations["split_note"] = (
        "AD and OFI read as separate tools by the agent; final DeltaP is "
        "derived hypothesis, not shortcut"
    )
    # --- GOVERNANCE: OUTPUT loop (FINALIZE stage) ---
    # Composition is already open.  Architecture, placement and memory are
    # entered explicitly; no visit is recorded for work that was denied or
    # never opened.
    if not finalize_now:
        controller = controller.advance(
            context.failure_event("budget_exhausted")
        )
        terminal = controller.terminal.value if controller.terminal else "budget_exhausted"
        context.set_terminal(deterministic_state, terminal)
        ctx.controller = controller
        return await engine._degraded_output(
            deterministic_state, capability_log,
            "output reached without a validated final",
        ), {"llm_calls": llm_calls, "terminal": terminal}

    # --- GROUND FINAL PROSE (before canonical freeze) ---
    # First check the fallback itself: a transport failure must not resurrect
    # a claim from DERIVE (or the staged final) that lost its backing at
    # ASSEMBLE. The final author may select/order approved observations and
    # caveats without mutating any of the frozen gate data.
    from .answer import (
        answer_material_from_skeleton, build_prose_catalog, ground_final_prose, primary_evidence_details,
    )

    details = primary_evidence_details(frame["primary_evidence"], horizon_ms=horizon_ms)
    if details:
        interpretation["primary_evidence_details"] = details
    scenario_state = controller.scenario_state()
    accepted_scenario = interpretation.get("scenario") or {}
    catalog, scenario_rationale = build_prose_catalog(
        frame["primary_evidence"], gate_status=gate_status,
        scenario_applicable=scenario is not None,
        scenario_verdict=(accepted_scenario.get("verdict")
                          if scenario_state is not ScenarioEvalStatus.NOT_CALLED else None),
        scenario_refused=scenario_state is ScenarioEvalStatus.REFUSED,
        comparison=comparison, horizon_ms=horizon_ms, engine_verdict=hypothesis_verdict,
    )
    interpretation, foundation_replaced = ground_final_prose(
        interpretation, catalog, scenario_rationale=scenario_rationale)
    answer_fallback: str | None = None
    rewrite_rejected: list[str] = []
    if authored_shipped:
        from .synthesize import _one_call
        from ..kb import compose_answer_prompt
        from ..projections import engine_finding_vectors
        # Engine findings attach before the choice of checked prose. The
        # composer renders the recorded findings independently of that choice.
        _engine_vectors = engine_finding_vectors(deterministic_state or {})
        _dropped_trail = [str(d) for d in list(_dropped)]
        for _d in _dropped_trail:
            if _d not in _engine_vectors["assembly_dropped"]:
                _engine_vectors["assembly_dropped"].append(_d)
        _skeleton = {
            "task": task,
            "gate": {"status": gate_status,
                     "reasons": list(gate_reasons or [])},
            "hypothesis_verdict": hypothesis_verdict,
            "verdict_reason": verdict_reason,
            "interpretation": interpretation,
            "hypothesis": hypothesis,
            "calculations": calculations,
            "prose_catalog": catalog,
            "dropped": list(_dropped),
            "engine_findings": _engine_vectors,
            "conformance": {
                "hard_misses": list(hard)[:8],
                "conflicts": list(conflicts)[:8],
                "quality_findings": list(findings)[:8],
                "correction_used": correction_used,
            },
        }
        if isinstance(_acq_material.get("target_hypothesis"), dict):
            _skeleton["target_hypothesis"] = _acq_material["target_hypothesis"]
        if isinstance(_acq_material.get("forecast_validity"), dict):
            _skeleton["forecast_validity"] = _acq_material["forecast_validity"]
        _material = None
        try:
            _material = answer_material_from_skeleton(_skeleton)
        except Exception:
            log.exception("answer material build failed; checked fallback ships")
        if _material is None:
            answer_fallback = "no answer material (no authored ship)"
        else:
            verbal, answer_turn = await _one_call(
                engine, st,
                compose_answer_prompt(
                    material=_material, frame_block=frame_block,
                    memory_block=memory_block,
                ), TurnKind.ANSWER,
            )
            if verbal is None:
                answer_fallback = ("unparseable answer turn" if answer_turn and answer_turn.status == "rejected"
                                   else "answer turn unrun (pass budget spent or transport failure)")
            else:
                interpretation, rewrite_rejected = ground_final_prose(
                    interpretation, catalog, scenario_rationale=scenario_rationale, rewrite=verbal,
                )
                if rewrite_rejected:
                    answer_fallback = ("answer prose not grounded; kept checked "
                                       + ", ".join(rewrite_rejected))
                elif ("summary" in foundation_replaced and not verbal.get("summary_claims")
                      and not str(verbal.get("summary") or "").strip()):
                    answer_fallback = "authored summary not grounded; kept checked fallback"
    # The verbalization spent the fourth output pass: re-sync the handoff
    # counters so the cycle meta reports what the loop actually spent.
    llm_calls = st.llm_calls
    passes_per_loop["output"] = st.passes_per_loop.get("output", 0)
    record_entry(
        deterministic_state, LedgerKind.OBSERVATION,
        {"stage": "narration_tiers", "tiers": list(st.llm_tiers)},
        segment=getattr(ctx, "task_id", None))
    if authored_shipped:
        # The answer turn (or its fallback) is ledger truth: the artifact
        # projections overlay it onto the conformance view, so every
        # re-projection (settle, final trace) keeps it and the composer
        # renders answer_fallback beside the verdict line.
        record_finding(
            deterministic_state, "answer",
            "verbalized" if answer_fallback is None
            else f"fallback: {answer_fallback}",
            detail={"answer_fallback": answer_fallback,
                    "verbalized": answer_fallback is None,
                    "foundation_prose_replaced": foundation_replaced,
                    "answer_prose_rejected": rewrite_rejected},
            segment=getattr(ctx, "task_id", None))

    # The composition call above opened ARCHITECTURE, inside whose
    # observation the canonical answer turn just ran. Opening the next
    # sibling is the membrane's ordered handoff; do not close first because
    # the current observation carries the sibling cursor.
    controller, _ = context._must_govern(
        controller, GovernanceEventKind.OPEN_SUBLOOP, SubLoop.PLACEMENT
    )

    # --- OUTPUT PLACEMENT (C2 canonical path) ---
    # Freeze the answer once for the host, any configured sink, and the stores.
    # Only the sink can acknowledge transport. Record writes are independent
    # bookkeeping: their failures must neither imply nor veto publication.
    context.set_terminal(deterministic_state, "pending_settlement")
    _acq_state = deterministic_state.get("acquisition")
    if isinstance(_acq_state, dict) and isinstance(_acq_state.get("forecast_validity"), dict):
        _validity = dict(_acq_state["forecast_validity"])
        _checked_ms = time.time_ns() // 1_000_000
        try:
            _expires_ms = int(_validity.get("expires_at_ms"))
        except (TypeError, ValueError):
            _expires_ms = _checked_ms
        _validity["checked_at_ms"] = _checked_ms
        _validity["status"] = "expired" if _checked_ms > _expires_ms else "current"
        _acq_state["forecast_validity"] = _validity
        deterministic_state["acquisition"] = _acq_state
    from ..projections import build_artifact_state as _project
    deterministic_state.update(_project(deterministic_state, controller))
    runtime_receipt = st.runtime.snapshot()
    pending = CanonicalOutput.create(
        symbol=engine.symbol, venue=engine.venue,
        generated_at=generated_at, completed_at=context._utc_now_iso(),
        status=gate_status, window_minutes=30, interval_seconds=10,
        input_hash=str(
            ((deterministic_state.get("acquisition") or {})
             .get("forecast_result") or {}).get("input_hash")
            or (evidence or {}).get("input_hash")
            or "no-evidence"
        ),
        model_version=str(
            ((deterministic_state.get("acquisition") or {})
             .get("forecast_result") or {}).get("model_version")
            or "inference-engine-v1"
        ),
        interpretation=interpretation,
        hypothesis=hypothesis,
        hypothesis_verdict=hypothesis_verdict,
        verdict_reason=verdict_reason,
        calculations=calculations,
        conformance=deterministic_state.get("conformance"),
        run_record={
            "deterministic_state": dict(deterministic_state),
            "capability_log": list(capability_log),
            "runtime": runtime_receipt,
            "errors": [],
        },
        task=str(task or "")[:200] or None,
        terminal="pending_settlement",
        session_id=engine.session_id,
    )

    output, delivery = await _publish_answer(engine, pending, authored=authored_shipped)
    delivery_error = delivery["error"]

    # --- PLACE (the canonical output row: run-record bookkeeping) ---
    from .runner import run_record_errors_of

    placement = await engine._place_output(output)
    run_record_errors = run_record_errors_of(placement)

    # MEMORY is an ordered, passive close (agent memory is written in flight).
    # Headless handoff and diagnostic/no-answer can settle without transport
    # acknowledgment. A render or configured-sink failure still terminates.
    visits = ("composition", "architecture", "placement")
    final_terminal = "delivery_failed" if delivery_error else "settled"
    governance_denial = None
    memory_closed = False
    try:
        controller, _ = context._must_govern(
            controller, GovernanceEventKind.OPEN_SUBLOOP, SubLoop.MEMORY
        )
        visits += ("memory",)
        controller, _ = context._must_govern(controller, GovernanceEventKind.COMPLETE_SUBLOOP)
        memory_closed = True
        if delivery_error:
            controller = controller.advance(context.failure_event("delivery_failed"))
        else:
            controller, _ = context._must_govern(controller, GovernanceEventKind.SETTLE)
    except context.GovernanceDenied as exc:
        # The sink may already have acknowledged. Keep the same run and
        # publication receipt rather than returning a second, answerless row.
        governance_denial = str(exc)
        final_terminal = "infra_failed"
        controller = (exc.controller or controller).advance(context.failure_event(final_terminal))
        record_finding(deterministic_state, "governance_denial", governance_denial,
                       segment=getattr(ctx, "task_id", None))

    terminal = controller.terminal.value if controller.terminal else final_terminal
    if memory_closed:
        gates.close_loop(
            deterministic_state, loop=NestedLoop.OUTPUT, sub_loop=SubLoop.MEMORY,
            disposition=(gates.GateDisposition.REFUSED if terminal != "settled" else
                         gates.GateDisposition.COMPLETED if delivery["available"] else
                         gates.GateDisposition.SKIPPED),
            steps=(LoopStep.ASSEMBLE, LoopStep.GROUND,
                   LoopStep.UNDERSTAND_SURFACE, LoopStep.LOCATE_OUTPUT, LoopStep.PERSIST)
                  + ((LoopStep.CONFIRM,) if delivery["sink_acknowledged"] else ())
                  + (LoopStep.PROPOSE, LoopStep.RESOLVE)
                  + ((LoopStep.SETTLE,) if terminal == "settled" else ()),
            payload={"delivered": delivery["delivered"], "delivery_status": delivery["status"],
                     "run_record": "errors" if run_record_errors else "recorded"},
            refs=(output.run_id,), segment=output.run_id,
        )

    controller = controller.record_loop_visit(
        "output", passes_per_loop.get("output", 0), visits,
        completed=terminal == "settled" and delivery["available"],
    )
    ctx.controller = controller
    context.set_terminal(deterministic_state, terminal)
    deterministic_state["persistence"] = placement
    deterministic_state.update(_project(deterministic_state, controller))
    output = replace(
        output,
        terminal=terminal,
        run_record={
            "deterministic_state": dict(deterministic_state),
            "capability_log": list(capability_log),
            "runtime": runtime_receipt,
            "errors": list(run_record_errors),
        },
    )
    # Refresh the same row and projection. The result of that write is a
    # cycle receipt, not part of the record that was just written.
    final_trace = await engine._finalize_output(output)
    run_record_errors += run_record_errors_of(final_trace)
    if isinstance(final_validation, dict):
        final_validation = dict(final_validation)
        final_validation["delivered"] = delivery["sink_acknowledged"]
        final_validation["prose_grounding"] = {
            "foundation_replaced": foundation_replaced,
            "answer_rejected": rewrite_rejected,
        }
        if authored_shipped:
            final_validation["answer_turn"] = (
                "verbalized" if answer_fallback is None
                else f"fallback: {answer_fallback}")
        if delivery_error:
            final_validation["delivery_error"] = delivery_error
    cycle_meta = {
        "task": task[:200] if task else None,
        "scenario": scenario,
        "terminal": terminal,
        "answer": output.answer_text,
        "delivery": delivery,
        "run_record_errors": run_record_errors,
        "unexecuted_tool_calls": st.runtime.unexecuted_names(),
        "llm_calls": llm_calls,
        "passes_per_loop": passes_per_loop,
        "comprehension_present": comprehension is not None,
        "gate": gate_status,
        "tool_round": bool(tool_results),
        "tool_rounds": st.tool_rounds_used,
        "repairs": repairs_sent,
        "phase_coverage": {p: sorted(s) for p, s in controller.phase_coverage.items()},
        "final_validation": final_validation,
        "persistence": {**placement, "final_trace": final_trace},
    }
    if governance_denial is not None:
        cycle_meta["governance_denial"] = governance_denial
    return output, cycle_meta
