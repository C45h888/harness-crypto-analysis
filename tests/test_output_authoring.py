"""Relaxed OUTPUT loop — authored output over the deterministic frame.

Pins the §5 integration: the frame (base-level instantiation), the relaxed
collapse schema (honest nulls, frame-conformant paths), the authored-output
gate tiers (hard compulsion / quality findings / carried conflicts), the
ASSEMBLE fact-check (no rewriting), the memory-is-never-evidence guard, the
correction turn (the agent fixes its own output), and honest reporting
(``final_validation`` describes the object that SHIPS).
"""

from __future__ import annotations

import json
import unittest

from market_service.nooa_harness.engine.core.output import (
    _assemble_authored,
    build_output_frame,
)
from market_service.nooa_harness.engine.core.synthesize import (
    check_authored_output,
    path_resolves,
    validate_collapse,
)
from tests.test_engine import (
    _collapse_turn,
    _engine,
    _staged_narration,
    _track_tools,
    _TRACK_ASSEMBLE,
    _TRACK_DISCIPLINE,
    _TRACK_FORECAST,
    _TRACK_HYPOTHESIZE,
    _TRACK_INTERPRET,
    _wake,
)
from tests.test_track_characterization import _evidence_prefix


def _frame(**kw):
    base = {
        "citable_heads": ["calc.ofi.intervals", "calc.price.delta"],
        "state_keys": ["gate"],
        "vectors": ["verdict", "base", "chain", "proof", "frame",
                    "directive", "gate"],
        "known_nulls": ["deterministic_state.microstructure_evidence"],
        "verdict_choice": "H0",
        "delta_required": False,
        "summary_floor": 80,
        "summary_target": 200,
    }
    base.update(kw)
    return base


def _authored(**kw):
    base = {
        "summary": "x" * 250,
        "hypothesis": {"H0": "h", "H1": "n", "evidence_refs": []},
        "hypothesis_probabilities": {
            "H0": {"probability": "medium", "p": None,
                   "basis_path": "calc.ofi.intervals → ofi"},
            "H1": {"probability": "low", "p": None,
                   "basis_path": "calc.ofi.intervals → ofi"},
            "chosen": "H0", "tiebreak": None,
        },
        "evidence": [{"path": "calc.ofi.intervals → ofi", "value": "12.5",
                      "interpretation": "sustained flow"}],
        "confidence": "medium",
    }
    base.update(kw)
    return base


class PathResolutionTests(unittest.TestCase):
    def test_memory_heads_never_resolve(self):
        self.assertFalse(path_resolves(_frame(), "memory.recall → rows"))
        self.assertFalse(path_resolves(_frame(), "memory.remember"))

    def test_namespaces_and_citable_heads_resolve(self):
        self.assertTrue(path_resolves(_frame(), "deterministic_state.gate"))
        self.assertTrue(path_resolves(_frame(), "ledger.observation.verdict-chosen"))
        self.assertTrue(path_resolves(_frame(), "calc.ofi.intervals → ofi"))

    def test_unknown_head_does_not_resolve(self):
        self.assertFalse(path_resolves(_frame(), "bogus.tool → x"))

    def test_refusal_findings_resolve_under_null_discipline(self):
        self.assertTrue(
            path_resolves(_frame(), "calc.scenario.evaluate → refusal"))


class FrameBuilderTests(unittest.TestCase):
    def test_memory_tools_are_not_citable_homes(self):
        frame = build_output_frame(
            accumulated={"calc.ofi.intervals": {}, "memory.recall": {}},
            deterministic_state={"gate": {}, "microstructure_evidence": None},
            verdict_choice="H0", delta_required=True)
        self.assertEqual(frame["citable_heads"], ["calc.ofi.intervals"])
        self.assertIn("deterministic_state.microstructure_evidence",
                      frame["known_nulls"])
        self.assertTrue(frame["delta_required"])
        self.assertEqual(frame["verdict_choice"], "H0")


class CollapseSchemaTests(unittest.TestCase):
    def test_frame_null_value_is_honest(self):
        ok, reasons = validate_collapse({
            "readings": [{"vector": "base",
                          "path": "deterministic_state.microstructure_evidence",
                          "value": None, "meaning": "not provided this run"}],
            "contradictions": [], "direction": "nowhere"}, _frame())
        self.assertTrue(ok, reasons)

    def test_refusal_value_is_honest(self):
        ok, reasons = validate_collapse({
            "readings": [{"vector": "proof",
                          "path": "calc.scenario.evaluate → refusal",
                          "value": None, "meaning": "deterministic refusal"}],
            "contradictions": [], "direction": "unevaluable"}, _frame())
        self.assertTrue(ok, reasons)

    def test_fake_placeholder_null_is_rejected_without_frame_backing(self):
        ok, reasons = validate_collapse({
            "readings": [{"vector": "base", "path": "calc.ofi.intervals → ofi",
                          "value": None, "meaning": "flow"}],
            "contradictions": [], "direction": "up"}, _frame())
        self.assertFalse(ok)
        self.assertTrue(any("value" in r for r in reasons))

    def test_uncitable_path_rejected_with_frame(self):
        ok, reasons = validate_collapse({
            "readings": [{"vector": "base", "path": "bogus.tool → x",
                          "value": "1", "meaning": "made up"}],
            "contradictions": [], "direction": "up"}, _frame())
        self.assertFalse(ok)
        self.assertTrue(any("not citable" in r for r in reasons))


class AuthoredGateTierTests(unittest.TestCase):
    def test_valid_authored_output_passes(self):
        hard, findings, conflicts = check_authored_output(_authored(), _frame())
        self.assertEqual(hard, [])
        self.assertEqual(conflicts, [])

    def test_stub_summary_is_hard(self):
        hard, _, _ = check_authored_output(
            _authored(summary="tiny"), _frame())
        self.assertTrue(any("summary" in m for m in hard))

    def test_thin_summary_is_finding_not_gate(self):
        hard, findings, _ = check_authored_output(
            _authored(summary="x" * 120), _frame())
        self.assertFalse(any("summary" in m for m in hard))
        self.assertTrue(any("thin" in f for f in findings))

    def test_empty_evidence_is_hard(self):
        hard, _, _ = check_authored_output(_authored(evidence=[]), _frame())
        self.assertTrue(any("evidence" in m for m in hard))

    def test_memory_citation_is_not_evidence(self):
        hard, _, _ = check_authored_output(_authored(evidence=[
            {"path": "memory.recall → rows", "value": "1",
             "interpretation": "my own note"}]), _frame())
        self.assertTrue(any("frame-backed" in m for m in hard))

    def test_missing_choice_is_hard(self):
        hard, _, _ = check_authored_output(_authored(
            hypothesis_probabilities={"H0": {}, "H1": {}}), _frame())
        self.assertTrue(any("chosen=H0|H1" in m for m in hard))

    def test_choice_mismatch_hard_then_conflict(self):
        authored = _authored(hypothesis_probabilities={
            "H0": {"probability": "medium"}, "H1": {"probability": "high"},
            "chosen": "H1", "tiebreak": None})
        hard, _, conflicts = check_authored_output(authored, _frame())
        self.assertTrue(any("adjudicated choice" in m for m in hard))
        self.assertEqual(conflicts, [])
        hard2, _, conflicts2 = check_authored_output(
            authored, _frame(), final_pass=True)
        self.assertFalse(any("adjudicated choice" in m for m in hard2))
        self.assertTrue(any("adjudicated choice" in c for c in conflicts2))

    def test_delta_compulsion_is_conditional(self):
        authored = _authored()
        hard, _, _ = check_authored_output(
            authored, _frame(delta_required=True))
        self.assertTrue(any("ΔP" in m for m in hard))
        with_delta = _authored(evidence=list(authored["evidence"]) + [
            {"path": "calc.price.delta → route_a_direct.delta_ticks",
             "value": "+0.5", "interpretation": "derived move"}])
        hard2, _, _ = check_authored_output(
            with_delta, _frame(delta_required=True))
        self.assertFalse(any("ΔP" in m for m in hard2))

    def test_unrelated_tool_field_cannot_count_as_the_directive_answer(self):
        from market_service.nooa_harness.engine.gates import has_directive_verdict

        authored = _authored(evidence=[
            {"path": "calc.ofi.intervals → data.task_directive", "value": "12.5",
             "interpretation": "OFI says nothing about the target."},
            {"path": "calc.price.delta → route_a_direct.delta_ticks",
             "value": "0.00", "interpretation": "Derived move."},
        ])
        self.assertFalse(has_directive_verdict(authored))
        hard, _, _ = check_authored_output(authored, _frame(delta_required=True))
        self.assertTrue(any("task directive verdict not cited" in miss for miss in hard))

    def test_refused_scenario_demands_unevaluable(self):
        hard, _, _ = check_authored_output(
            _authored(scenario={"verdict": "reachable", "rationale": "x" * 90}),
            _frame(), scenario={"target_price": "1"}, scenario_refused=True)
        self.assertTrue(any("unevaluable" in m for m in hard))


class AssembleAuthoredTests(unittest.TestCase):
    def test_fact_check_drops_only_unbacked(self):
        final, dropped = _assemble_authored(_authored(evidence=[
            {"path": "calc.ofi.intervals → ofi", "value": "12.5"},
            {"path": "bogus.tool → x", "value": "1", "interpretation": "made up"},
            {"path": "memory.recall → rows", "value": "1", "interpretation": "mine"},
        ]), _frame())
        self.assertEqual([e["path"] for e in final["evidence"]],
                         ["calc.ofi.intervals → ofi"])
        self.assertEqual(dropped, ["bogus.tool → x", "memory.recall → rows"])

    def test_no_backfill_no_rewrite(self):
        # Authentic output: a thin summary and a null hypothesis are KEPT —
        # the engine never substitutes staged content behind the agent.
        final, _ = _assemble_authored(
            {"summary": "tiny", "hypothesis": None}, _frame())
        self.assertEqual(final["summary"], "tiny")
        self.assertIsNone(final["hypothesis"])


def _walk_tail():
    return [
        _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_INTERPRET),
        _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE),
        _staged_narration("P6", final=True),
        _track_tools(*_TRACK_DISCIPLINE),
        _staged_narration("P6", final=True),
    ]


_THIN_DERIVE = json.dumps({
    "phase": "P6", "summary": "Short derived summary.",
    "evidence": [{"path": "bogus.tool → x", "value": 1,
                  "interpretation": "made up"}],
    "confidence": "low",
    "hypothesis": {"H0": "h", "H1": "n", "evidence_refs": []},
    "hypothesis_probabilities": {
        "H0": {"probability": "medium", "p": None,
               "basis_path": "calc.ofi.intervals → ofi"},
        "H1": {"probability": "low", "p": None,
               "basis_path": "calc.ofi.intervals → ofi"},
        "chosen": "H0", "tiebreak": None},
    "tool_calls": [],
})

_BAD_DERIVE = json.dumps({
    "phase": "P6", "summary": "tiny",
    "evidence": [], "confidence": "low",
    "hypothesis": {"H0": "h", "H1": "n", "evidence_refs": []},
    "hypothesis_probabilities": {
        "H0": {"probability": "medium"}, "H1": {"probability": "low"},
        "chosen": "H0", "tiebreak": None},
    "tool_calls": [],
})


_CHECKED_SUMMARY = (
    "The data gate is provisional. The recorded evidence does not establish "
    "the authored hypothesis; the engine verdict is inconclusive."
)
_EXACT_OFI = {
    "path": "calc.ofi.intervals → [0].ofi", "value": "5",
    "interpretation": "The signed order-flow imbalance for the first interval.",
}


def _exact_derive():
    turn = json.loads(_staged_narration("P6", final=True))
    turn["summary"] = _CHECKED_SUMMARY
    turn["evidence"].append(_EXACT_OFI.copy())
    return json.dumps(turn)


class AuthoredShipWalkTests(unittest.IsolatedAsyncioTestCase):
    async def test_flagged_ship_checks_agent_words_and_keeps_honest_verdict(self):
        engine, _s, _p, _m = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(),
            _collapse_turn(),          # valid collapse
            _THIN_DERIVE,              # authored output fails the hard gate
            # correction turn unscripted → degrades to the flagged ship
        ])
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="flagged ship walk")
        self.assertEqual(meta.get("terminal"), "settled")
        # The ungrounded draft is withheld without swapping in older prose;
        # the fallback uses the real tape even though the citation gate failed.
        self.assertIn("mean depth 15", artifact.interpretation["summary"])
        self.assertNotIn("Short derived summary", artifact.answer_text)
        self.assertEqual(artifact.interpretation.get("evidence"), [])
        # The failed authorship gate and subsequent fallback are both recorded.
        fv = meta.get("final_validation") or {}
        self.assertFalse(fv.get("passed"))
        self.assertTrue(any("summary" in m for m in fv.get("missing") or []))
        self.assertTrue(any("evidence" in m for m in fv.get("missing") or []))
        conf = artifact.run_record["deterministic_state"].get("conformance") or {}
        self.assertEqual(conf.get("tier"), "authored")
        self.assertFalse(conf.get("correction_used"))

    async def test_correction_turn_fixes_the_authored_output(self):
        engine, _s, _p, _m = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(),
            _collapse_turn(),
            _BAD_DERIVE,                    # hard misses → correction turn
            _exact_derive(),                # the agent fixes its output
        ])
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="correction walk")
        self.assertEqual(meta.get("terminal"), "settled")
        fv = meta.get("final_validation") or {}
        self.assertTrue(fv.get("passed"), fv)
        self.assertTrue(fv.get("correction_used"))
        self.assertEqual(artifact.interpretation["summary"], _CHECKED_SUMMARY)
        # The fake tape has multiple intervals. The explicitly indexed OFI
        # survives; neither an ambiguous series nor an absent state leaf does.
        citations = {row["path"]: row["value"] for row in artifact.interpretation["evidence"]}
        self.assertEqual(citations, {_EXACT_OFI["path"]: _EXACT_OFI["value"]})
        conf = artifact.run_record["deterministic_state"].get("conformance") or {}
        self.assertTrue(conf.get("correction_used"))

    async def test_target_directive_citation_survives_output_correction(self):
        derive = json.loads(_staged_narration("P6", final=True))
        # The fixture's early ΔP request precedes a usable fit. Earn it in
        # the proof pass below and cite its real output, not a second miss.
        derive["evidence"][-1].update(
            path="calc.derived_diagnostic → route_a_direct.delta_ticks", value="0.00",
        )
        directive = {
            "path": "deterministic_state.task_directive.kind",
            "value": "price_target",
            "interpretation": "The task binds a price target, not a directional forecast.",
        }
        validated = json.dumps({**derive, "evidence": [*derive["evidence"], directive]})
        engine, *_ = _engine(llm_responses=[
            # Ask for evidence without a premature ΔP echo under its alias.
            *_evidence_prefix()[:-1], _staged_narration("P5"),
            _track_tools(*_TRACK_ASSEMBLE), _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST, "calc.derived_diagnostic"),
            _track_tools(*_TRACK_HYPOTHESIZE, "calc.forward.scenario"),
            validated, _track_tools(*_TRACK_DISCIPLINE), validated,
            _collapse_turn(), json.dumps(derive),  # DERIVE drops only the directive
            validated,  # bounded correction restores the agent-written evidence
            json.dumps({"summary_claims": ["tape"]}),
        ])
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="Can the price hit target 101.50 in 5s?",
        )
        self.assertTrue(meta["final_validation"]["passed"], meta["final_validation"])
        self.assertTrue(meta["final_validation"]["correction_used"])
        citation, = artifact.answer["gate_data"]["directive"]["answer"]
        self.assertEqual((citation["path"], citation["value"]), (directive["path"], directive["value"]))
        self.assertEqual(artifact.answer["conformance"]["terminal"], "settled")


_ANSWER_TURN = json.dumps({
    "phase": "P6",
    "summary_claims": ["tape"],
    "limitation_claims": ["scope"],
    "confidence": "high",
    "tool_calls": [{"name": "calc.ofi.intervals", "args": {}}],
})


class AnswerVerbalizationWalkTests(unittest.IsolatedAsyncioTestCase):
    async def _walk(self, *extra_responses):
        engine, _s, _p, _m = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(),
            _collapse_turn(),
            _exact_derive(),
            *extra_responses,
        ])
        return await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="answer turn walk")

    async def test_answer_turn_speaks_finally_from_the_foundation(self):
        artifact, meta = await self._walk(_ANSWER_TURN)
        self.assertEqual(meta.get("terminal"), "settled")
        # prose verbalized in light of the gate …
        self.assertIn("mean depth 15", artifact.interpretation["summary"])
        self.assertEqual(len(artifact.interpretation["limitations"]), 1)
        self.assertIn("instrument, venue and observed window", artifact.interpretation["limitations"][0])
        self.assertEqual(artifact.interpretation.get("confidence"), "medium")  # rewrite cannot raise it
        # … gate data frozen as founded (choice never re-decided, tool
        # calls from the turn dropped, numbers untouched).
        probs = artifact.interpretation.get("hypothesis_probabilities") or {}
        self.assertEqual(probs.get("chosen"), "H0")
        fv = meta.get("final_validation") or {}
        self.assertEqual(fv.get("answer_turn"), "verbalized")
        conf = artifact.run_record["deterministic_state"].get("conformance") or {}
        self.assertIsNone(conf.get("answer_fallback"))
        self.assertIn("mean depth 15", meta["answer"])
        self.assertIn("engine verdict:", meta.get("answer"))

    async def test_unparseable_answer_turn_falls_back_flagged(self):
        artifact, meta = await self._walk("not json at all {{{")
        # delivery still settles; the ANSWER is honest about the fallback.
        self.assertEqual(meta.get("terminal"), "settled")
        self.assertIn("terminal: flagged", meta.get("answer"))
        # The checked foundation ships; the fallback is on the record + footer.
        self.assertEqual(artifact.interpretation.get("summary"), _CHECKED_SUMMARY)
        fv = meta.get("final_validation") or {}
        self.assertTrue(str(fv.get("answer_turn", "")).startswith("fallback:"))
        conf = artifact.run_record["deterministic_state"].get("conformance") or {}
        self.assertIn("unparseable", conf.get("answer_fallback"))
        self.assertIn("answer_fallback: unparseable", meta.get("answer"))

    async def test_empty_prose_keeps_foundation_words(self):
        keep_turn = json.dumps({
            "phase": "P6", "summary": "  ", "limitations": [],
            "confidence": "bogus", "tool_calls": [],
        })
        artifact, meta = await self._walk(keep_turn)
        # field-level keep: foundation prose survives, turn still counts.
        self.assertEqual(artifact.interpretation.get("summary"), _CHECKED_SUMMARY)
        self.assertNotEqual(artifact.interpretation.get("limitations"), [])
        fv = meta.get("final_validation") or {}
        self.assertEqual(fv.get("answer_turn"), "verbalized")
        conf = artifact.run_record["deterministic_state"].get("conformance") or {}
        self.assertIsNone(conf.get("answer_fallback"))

    async def test_answer_turn_cannot_replace_valid_summary_with_stub(self):
        artifact, meta = await self._walk(json.dumps({"summary": "stub"}))
        self.assertEqual(artifact.interpretation["summary"], _CHECKED_SUMMARY)
        self.assertIn("summary", meta["final_validation"]["answer_turn"])
        self.assertEqual(artifact.answer["conformance"]["terminal"], "flagged")

    async def test_malformed_derive_is_flagged_without_crashing_placement(self):
        derived = json.loads(_exact_derive())
        derived.update(
            confidence={"wrong": "shape"},
            hypothesis_probabilities={"H0": [], "chosen": "H0"},
            evidence=[{"path": "calc.depth.average → refusal", "value": 1}],
        )
        engine, _s, postgres, _m = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(), _collapse_turn(), json.dumps(derived),
            "no correction JSON",
        ])
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="malformed authored output")
        self.assertEqual(artifact.interpretation["summary"], _CHECKED_SUMMARY)
        self.assertIsNone(artifact.interpretation["confidence"])
        self.assertEqual(artifact.interpretation["hypothesis_probabilities"]["chosen"], "H0")
        self.assertEqual(artifact.interpretation["evidence"], [])
        self.assertFalse(meta["final_validation"]["passed"])
        self.assertEqual(meta["delivery"]["status"], "host_handoff")
        self.assertTrue(meta["delivery"]["available"])
        self.assertFalse(meta["delivery"]["delivered"])
        self.assertEqual(len(postgres.inserted), 1)

    async def test_no_authored_answer_is_not_counted_as_delivered(self):
        engine, _s, _p, _m = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(), _collapse_turn(), "no derive JSON",
        ])
        engine.answer_sink = lambda _: self.fail("unexpected answer delivery")
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="synthesis degrade")
        self.assertEqual(meta["terminal"], "settled")  # existing degrade policy
        self.assertIsNone(artifact.answer)
        self.assertIsNone(artifact.answer_text)
        self.assertIsNone(meta["answer"])
        self.assertEqual(meta["delivery"], {
            "status": "no_answer", "available": False, "host_handoff": False,
            "sink_acknowledged": False, "delivered": False, "error": None,
        })
        self.assertFalse(meta["final_validation"]["delivered"])

    async def test_derive_cannot_silently_change_frozen_probability(self):
        derived = json.loads(_staged_narration("P6", final=True))
        derived["hypothesis_probabilities"]["H0"]["p"] = "0.01"
        derived["hypothesis"]["H0"] = "SOL is definitely reaching the next target"
        engine, _s, _p, _m = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(), _collapse_turn(), json.dumps(derived),
            json.dumps(derived), _ANSWER_TURN,
        ])
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="changed authored adjudication")
        self.assertFalse(meta["final_validation"]["passed"])
        self.assertTrue(any("H0.p" in item for item in meta["final_validation"]["conflicts"]))
        self.assertIsNone(artifact.interpretation["hypothesis_probabilities"]["H0"]["p"])
        self.assertIsNone(artifact.answer["gate_data"]["adjudication"]["H0"]["p"])
        self.assertNotEqual(artifact.hypothesis["H0"], derived["hypothesis"]["H0"])
        self.assertTrue(any("hypothesis.H0" in item for item in meta["final_validation"]["conflicts"]))
        self.assertEqual(artifact.answer["conformance"]["terminal"], "flagged")

    async def test_structured_probe_is_not_applied_to_distinct_output_turns(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from market_service.nooa_harness.engine import llm

        turns = iter([*_evidence_prefix(), *_walk_tail(), _collapse_turn(),
                      _exact_derive(), _ANSWER_TURN])
        requested_schemas = []

        async def acall(*, messages, max_tokens, output_model=None):
            requested_schemas.append(output_model)
            payload = next(turns)
            content = output_model.model_validate_json(payload) if output_model else payload
            return SimpleNamespace(content=content)

        engine, _s, _p, _m = _engine(llm_responses=[])
        engine.llm = SimpleNamespace(acall=acall)
        with patch.dict("os.environ", {"NOOA_STRUCTURED_OUTPUT": "1", "NOOA_STREAMING": "0"}), \
                patch.object(llm, "_STRUCTURED_OK", None):
            artifact, meta = await engine.narrate_cycle(
                _wake(), {"decision": "fire"}, task="output schema transport")
        self.assertIn(llm.NarrationTurn, requested_schemas[:-3])
        self.assertEqual(requested_schemas[-3:], [None, None, None])
        self.assertEqual(meta["final_validation"]["answer_turn"], "verbalized")
        self.assertNotIn("synthesis_note", artifact.run_record["deterministic_state"])

    async def test_judged_fields_persist_through_interpretation(self):
        walk = _walk_tail()
        judged = json.loads(walk[-1])
        judged["forward_scenario"] = {"note": "judged forward read"}
        judged["hypothesis_evidence"] = {"note": "judged support"}
        walk[-1] = json.dumps(judged)
        engine, _s, _p, _m = _engine(llm_responses=[
            *_evidence_prefix(), *walk,
            _collapse_turn(), _staged_narration("P6", final=True),
            # answer turn unscripted → foundation render ships
        ])
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="judged persistence walk")
        self.assertEqual(artifact.interpretation.get("forward_scenario"),
                         {"note": "judged forward read"})
        self.assertEqual(artifact.interpretation.get("hypothesis_evidence"),
                         {"note": "judged support"})


if __name__ == "__main__":
    unittest.main()
