"""C2 answer composer (engine/core/answer.py) — the pure render layer.

Pins the format contract of ``docs/CLI_ANSWER_SURFACE_PLAN.md`` §2:

  - ANSWER prose blocks are the agent's words VERBATIM (the renderer never
    authors, never fills an emptied block);
  - the GATE DATA blocks carry the full compulsion list — every hard-tier
    item of ``check_authored_output`` appears as a block or as an explicit
    missing/refusal line;
  - the OUTPUT CONFORMANCE footer is never inline and is honest
    (hard_misses / conflicts / quality_findings / correction_used / terminal);
  - the ΔP block renders ONLY over a target-bearing directive;
  - re-rendering from the same run record is exact (parity by construction).
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from market_service.nooa_harness.engine.core.answer import (
    MISSING,
    NOT_APPLICABLE,
    answer_from_record,
    answer_inputs_from_record,
    answer_material_from_skeleton,
    compose_answer,
    compose_answer_structured,
)


def _authored(**over):
    base = {
        "summary": "Flow is one-sided and depth is stable, so the move persists now.",
        "evidence": [
            {"path": "calc.ofi.intervals → ofi", "value": "12.5",
             "interpretation": "sustained one-sided flow"},
            {"path": "calc.depth.average → mean_ad", "value": "10.5",
             "interpretation": "passive depth holds"},
        ],
        "scenario_rationale": "The target sits inside the forward band at this horizon.",
        "model_separation": "nu*OFI is heteroskedastic; never merged.",
        "limitations": ["synthetic window"],
    }
    base.update(over)
    return base


def _gate(**over):
    base = {
        "hypothesis": {"H0": "beta > 0 (flow moves price)",
                       "H1": "beta <= 0 (flow no longer moves price)"},
        "adjudication": {
            "H0": {"probability": "medium", "p": None,
                   "basis_path": "calc.forward.fit → data.status"},
            "H1": {"probability": "low", "p": None,
                   "basis_path": "calc.forward.fit → data.status"},
            "chosen": "H0", "tiebreak": None,
        },
        "verdict": {"engine": "validated",
                    "reason": "Deterministic fits validated; hypothesis confirmed"},
        "scenario": {"applicable": True, "verdict": "reachable",
                     "target": "245.30", "horizon": "1h",
                     "cited": [{"path": "calc.scenario.evaluate → verdict",
                                "value": "reachable",
                                "interpretation": "inside the forward band"}],
                     "rationale": None},
        "directive": {"kind": "price_target", "horizon": "1h",
                      "horizon_regime": "long", "targets": ["245.30"],
                      "invalidations": [], "parse_note": "targets=[245.30]",
                      "answer": [{"path": "calc.scenario.evaluate → verdict",
                                  "value": "reachable",
                                  "interpretation": "band says reachable"}]},
        "delta": {"required": True,
                  "cited": [{"path": "calc.price.delta → route_a.delta_ticks",
                             "value": "+0.53",
                             "interpretation": "derived move with band"}]},
        "refusals": [{"source": "directive.horizon='5m'",
                      "reason": "unsupported horizon (between native and long)"}],
        "confidence": "medium",
    }
    base.update(over)
    return base


def _conformance(**over):
    base = {"hard_misses": [], "conflicts": [], "quality_findings": [],
            "correction_used": False}
    base.update(over)
    return base


def _meta(**over):
    base = {"symbol": "BTCUSDT", "venue": "spot",
            "run_id": "00000000-0000-0000-0000-000000000001",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "session_id": "sess", "task": "Explain the evidence", "gate": "provisional"}
    base.update(over)
    return base


def _render(**kw):
    return compose_answer(
        kw.pop("authored", _authored()), kw.pop("gate", _gate()),
        kw.pop("conformance", _conformance()), kw.pop("meta", _meta()))


class VerbatimProseTests(unittest.TestCase):
    def test_agent_words_render_verbatim(self):
        out = _render()
        self.assertIn(_authored()["summary"], out)
        self.assertIn("sustained one-sided flow", out)
        self.assertIn("The target sits inside the forward band at this horizon.", out)
        self.assertIn("nu*OFI is heteroskedastic; never merged.", out)
        self.assertIn("synthetic window", out)
        self.assertIn("beta > 0 (flow moves price)", out)

    def test_renderer_authors_no_prose(self):
        """Remove every input string; only structural labels may remain."""
        authored, gate, conf, meta = _authored(), _gate(), _conformance(), _meta()
        out = compose_answer(authored, gate, conf, meta)
        payload_texts = []
        for blob in (authored, gate, conf, meta):
            payload_texts.extend(_flatten_strings(blob))
        residue = out
        for text in sorted((t for t in payload_texts if t), key=len, reverse=True):
            residue = residue.replace(text, "")
        leaked = sorted({word for word in _words(residue)
                         if word not in _LABEL_WORDS})
        self.assertEqual(leaked, [],
                         f"engine-authored words leaked into the answer: {leaked}")

    def test_golden_format(self):
        """The rendered format is pinned (reviewed line-by-line)."""
        golden = (Path(__file__).with_name("fixtures")
                  / "answer_surface_golden.txt").read_text()
        out = compose_answer(_authored(), _gate(), _conformance(), _meta())
        self.assertEqual(out, golden)

    def test_emptied_blocks_render_missing_never_filled(self):
        out = _render(authored=_authored(summary=None, evidence=[],
                                         scenario_rationale=None,
                                         model_separation=None, limitations=[]))
        self.assertGreaterEqual(out.count(MISSING), 5)
        # no invented prose in place of the missing blocks
        self.assertNotIn("Flow is one-sided", out)

    def test_null_discipline_null_never_zero(self):
        out = _render(authored=_authored(evidence=[
            {"path": "calc.ofi.intervals → ofi", "value": None,
             "interpretation": "null field, not provided"}]))
        self.assertIn("calc.ofi.intervals → ofi = null", out)
        self.assertNotIn("ofi = 0", out)


class CompulsionCompletenessTests(unittest.TestCase):
    """The composer's contract IS the check_authored_output hard tier."""

    def _assert_flagged(self, out, structured, block):
        self.assertIn(MISSING, out)
        self.assertIn(block, structured["conformance"]["missing_blocks"])

    def test_summary_compulsion(self):
        structured = compose_answer_structured(
            _authored(summary=None), _gate(), _conformance(), _meta())
        out = _render(authored=_authored(summary=None))
        self._assert_flagged(out, structured, "summary")

    def test_evidence_compulsion(self):
        structured = compose_answer_structured(
            _authored(evidence=[]), _gate(), _conformance(), _meta())
        self._assert_flagged(
            _render(authored=_authored(evidence=[])), structured, "evidence")

    def test_hypothesis_compulsion(self):
        structured = compose_answer_structured(
            _authored(), _gate(hypothesis={"H0": None, "H1": None}),
            _conformance(), _meta())
        out = _render(gate=_gate(hypothesis={"H0": None, "H1": None}))
        self._assert_flagged(out, structured, "hypothesis.H0")
        self._assert_flagged(out, structured, "hypothesis.H1")

    def test_adjudication_compulsion(self):
        structured = compose_answer_structured(
            _authored(), _gate(adjudication=None), _conformance(), _meta())
        out = _render(gate=_gate(adjudication=None))
        self._assert_flagged(out, structured, "adjudication")

    def test_scenario_compulsion_when_scenario_given(self):
        structured = compose_answer_structured(
            _authored(scenario_rationale=None),
            _gate(scenario={"applicable": True, "verdict": None, "target": None,
                            "horizon": None, "cited": []}),
            _conformance(), _meta())
        out = _render(
            authored=_authored(scenario_rationale=None),
            gate=_gate(scenario={"applicable": True, "verdict": None,
                                 "target": None, "horizon": None, "cited": []}))
        for block in ("scenario.verdict", "scenario.target", "scenario.horizon",
                      "scenario.cited", "scenario_rationale"):
            self.assertIn(block, structured["conformance"]["missing_blocks"])
        self.assertIn(MISSING, out)

    def test_delta_compulsion_when_required(self):
        structured = compose_answer_structured(
            _authored(), _gate(delta={"required": True, "cited": []}),
            _conformance(), _meta())
        out = _render(gate=_gate(delta={"required": True, "cited": []}))
        self._assert_flagged(out, structured, "delta")

    def test_missing_blocks_flag_the_ship(self):
        structured = compose_answer_structured(
            _authored(summary=None), _gate(), _conformance(), _meta())
        self.assertEqual(structured["conformance"]["terminal"], "flagged")


class DeltaConditionalityTests(unittest.TestCase):
    def test_delta_block_only_over_target_bearing_directive(self):
        out = _render()
        self.assertIn("--- delta (required by directive targets/invalidations) ---",
                      out)
        gate = _gate(delta={"required": False, "cited": []})
        out = _render(gate=gate)
        self.assertNotIn("--- delta", out)
        self.assertIsNone(
            compose_answer_structured(_authored(), gate, _conformance(), _meta())
            ["gate_data"]["delta"])


class ScenarioApplicabilityTests(unittest.TestCase):
    def test_no_scenario_is_not_applicable_never_flagged(self):
        gate = _gate(scenario={"applicable": False, "verdict": None, "target": None,
                               "horizon": None, "cited": []})
        structured = compose_answer_structured(
            _authored(scenario_rationale=None), gate, _conformance(), _meta())
        out = _render(authored=_authored(scenario_rationale=None), gate=gate)
        self.assertIn(f"{NOT_APPLICABLE} (no scenario given)", out)
        self.assertNotIn(MISSING, out)
        self.assertEqual(structured["conformance"]["terminal"], "settled")

    def test_general_directive_answer_is_not_applicable(self):
        gate = _gate(delta={"required": False, "cited": []},
                     directive={"kind": "general", "horizon": None,
                                "horizon_regime": "none", "targets": [],
                                "invalidations": [], "parse_note": "no values",
                                "answer": []})
        out = _render(gate=gate)
        self.assertIn(f"{NOT_APPLICABLE} (no targets bound)", out)


class FooterHonestyTests(unittest.TestCase):
    def test_footer_carries_conformance_verbatim(self):
        out = _render(conformance=_conformance(
            hard_misses=["summary required (≥80 chars)"],
            conflicts=["hypothesis_probabilities.chosen must equal H0"],
            quality_findings=["summary thin (120/200)"],
            correction_used=True))
        self.assertIn("OUTPUT CONFORMANCE", out)
        self.assertIn("- summary required (≥80 chars)", out)
        self.assertIn("- hypothesis_probabilities.chosen must equal H0", out)
        self.assertIn("- summary thin (120/200)", out)
        self.assertIn("correction_used: true", out)
        self.assertIn("terminal: flagged", out)

    def test_clean_run_settles(self):
        out = _render()
        self.assertIn("correction_used: false", out)
        self.assertIn("terminal: settled", out)

    def test_footer_is_never_inline(self):
        """No conformance vocabulary appears inside the agent's prose blocks."""
        out = _render(conformance=_conformance(
            hard_misses=["summary required (≥80 chars)"]))
        prose = out.split("GATE DATA")[0]
        self.assertNotIn("hard_misses", prose)
        self.assertNotIn("OUTPUT CONFORMANCE", prose)


class RunRecordParityTests(unittest.TestCase):
    def _record(self, **over):
        record = {
            "run_id": "00000000-0000-0000-0000-000000000001",
            "symbol": "BTCUSDT", "venue": "spot",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "session_id": "sess", "status": "provisional",
            "deterministic_state": {
                "task": "can price hit 245.30?",
                "task_directive": {
                    "kind": "price_target",
                    "horizon": {"value": "1h", "regime": "long",
                                "resolved_ms": 3600000},
                    "targets": [{"value": "245.30", "kind": "target",
                                 "provenance": "cli:scenario"}],
                    "invalidations": [],
                    "refusals": [{"field": "horizon", "value": "5m",
                                  "reason": "unsupported horizon"}],
                    "parse_note": "targets=[245.30]",
                },
                "scenario": {"target_price": "245.30", "horizon": "1h"},
                "conformance": {"tier": "authored", "dropped": [],
                                "hard_misses": [], "conflicts": [],
                                "quality_findings": [], "correction_used": False},
            },
            "interpretation": {
                "summary": _authored()["summary"],
                "evidence": [
                    {"path": "calc.price.delta → route_a.delta_ticks",
                     "value": "+0.53", "interpretation": "derived move with band"},
                    {"path": "calc.scenario.evaluate → verdict",
                     "value": "reachable", "interpretation": "band says reachable"},
                ],
                "confidence": "medium",
                "limitations": ["synthetic window"],
                "model_separation": "nu*OFI is heteroskedastic; never merged.",
                "scenario": {"verdict": "reachable",
                             "rationale": "The target sits inside the band."},
                "hypothesis_probabilities": {
                    "H0": {"probability": "medium", "p": None,
                           "basis_path": "calc.forward.fit → data.status"},
                    "H1": {"probability": "low", "p": None,
                           "basis_path": "calc.forward.fit → data.status"},
                    "chosen": "H0", "tiebreak": None},
            },
            "hypothesis": {"H0": "beta > 0", "H1": "beta <= 0"},
            "hypothesis_verdict": "validated",
            "verdict_reason": "Deterministic fits validated; hypothesis confirmed",
        }
        record.update(over)
        return record

    def test_answer_from_record_renders_the_full_compulsion(self):
        out = answer_from_record(self._record())
        self.assertIsNotNone(out)
        for marker in ("--- summary ---", "--- evidence ---", "--- hypothesis ---",
                       "--- adjudication ---", "--- scenario ---",
                       "--- directive ---",
                       "--- delta (required by directive targets/invalidations) ---",
                       "--- refusals ---", "--- confidence ---",
                       "OUTPUT CONFORMANCE"):
            self.assertIn(marker, out)
        self.assertIn("- directive.horizon=5m: unsupported horizon", out)
        self.assertIn("targets: 245.30", out)

    def test_revised_scenario_separates_asked_and_evaluated_scope(self):
        record = self._record()
        record["deterministic_state"]["scenario_facts"] = {
            "contract": {"asked_target": "245.30", "asked_horizon": "1h"},
            "evaluation": {"state": "evaluated", "target_price": "240.0", "horizon": "4h"},
            "divergence": {"mode": "revision", "target_price": "240.00", "horizon": "4h",
                           "reason": "the comparison names that alternative"},
        }
        # An untrusted prose echo must not set either displayed scope.
        record["interpretation"]["scenario"].update(target_price="999", horizon="15m")
        scenario = compose_answer_structured(*answer_inputs_from_record(record))["gate_data"]["scenario"]
        self.assertEqual((scenario["target"], scenario["horizon"]), ("240.0", "4h"))
        self.assertEqual((scenario["asked_target"], scenario["asked_horizon"]), ("245.30", "1h"))
        self.assertEqual(scenario["revision_reason"], "the comparison names that alternative")
        out = answer_from_record(record)
        self.assertIn("verdict: reachable\ntarget: 240.0 · horizon: 4h", out)
        self.assertIn("asked target: 245.30 · asked horizon: 1h", out)
        self.assertIn("revision reason: the comparison names that alternative", out)
        self.assertNotIn("999", out)

    def test_unrevised_contract_uses_asked_keys_without_revision_fields(self):
        record = self._record()
        state = record["deterministic_state"]
        state.pop("scenario")
        state["scenario_facts"] = {
            "contract": {"asked_target": "245.30", "asked_horizon": "1h"},
            "evaluation": {"state": "evaluated", "target_price": "245.3", "horizon": "1h"},
        }
        scenario = compose_answer_structured(*answer_inputs_from_record(record))["gate_data"]["scenario"]
        self.assertEqual((scenario["target"], scenario["horizon"]), ("245.30", "1h"))
        self.assertEqual(set(scenario), {"verdict", "target", "horizon", "cited"})
        self.assertNotIn("revision reason:", answer_from_record(record))

    def test_re_render_is_exact(self):
        record = self._record()
        self.assertEqual(answer_from_record(record), answer_from_record(record))

    def test_inputs_consume_record_directives_and_delta(self):
        _, gate_data, conformance, run_meta, engine_findings = answer_inputs_from_record(self._record())
        self.assertTrue(gate_data["delta"]["required"])
        self.assertEqual(gate_data["directive"]["targets"], ["245.30"])
        self.assertEqual(gate_data["confidence"], "medium")
        self.assertEqual(conformance["correction_used"], False)
        self.assertEqual(run_meta["task"], "can price hit 245.30?")
        # Engine findings ride the record even when the model prose is thin.
        self.assertIsInstance(engine_findings, dict)
        self.assertEqual(
            sorted(engine_findings),
            ["assembly_dropped", "chain_gaps", "evidence_salvaged",
             "principle_findings", "validation_findings"],
        )

    def test_no_authored_ship_renders_no_answer(self):
        record = self._record()
        record["deterministic_state"].pop("conformance")
        self.assertIsNone(answer_from_record(record))
        degraded = self._record()
        degraded["interpretation"] = None
        self.assertIsNone(answer_from_record(degraded))

    def test_memory_paths_never_gain_engine_evidence(self):
        record = self._record()
        record["interpretation"]["evidence"] = [
            {"path": "memory.recall → rows", "value": "1",
             "interpretation": "remembered"}]
        record["deterministic_state"]["conformance"]["hard_misses"] = [
            "evidence must cite ≥1 frame-backed path (memory.* is never evidence)"]
        out = answer_from_record(record)
        # the agent's own words ship; the gate's honest miss rides the footer
        self.assertIn("memory.recall → rows", out)
        self.assertIn("memory.* is never evidence", out)
        self.assertIn("terminal: flagged", out)
        # and the renderer adds no evidence the agent did not write
        structured = compose_answer_structured(*answer_inputs_from_record(record))
        self.assertEqual(len(structured["answer"]["evidence"]), 1)


def _flatten_strings(blob) -> list[str]:
    out: list[str] = []
    if isinstance(blob, str):
        out.append(blob)
    elif isinstance(blob, dict):
        for value in blob.values():
            out.extend(_flatten_strings(value))
    elif isinstance(blob, (list, tuple)):
        for value in blob:
            out.extend(_flatten_strings(value))
    return out


def _words(text: str) -> set[str]:
    tokens = re.findall(r"[A-Za-z0-9]+", text)
    return {t for t in tokens if any(c.isalpha() for c in t)}


class EngineVerdictLineTests(unittest.TestCase):
    def test_engine_verdict_renders_beside_the_choice(self):
        out = _render()
        self.assertIn("engine verdict: validated", out)
        self.assertIn("verdict reason: Deterministic fits validated", out)
        # the agent's weighed choice is untouched — the split is visible
        self.assertIn("chosen: H0", out)

    def test_inconclusive_verdict_with_refusal_reason(self):
        gate = _gate(verdict={
            "engine": "inconclusive",
            "reason": ("Gate provisional (adjudication open); hypothesis held "
                         "as derived diagnostic ; scenario unevaluated (refusal)")})
        out = _render(gate=gate)
        self.assertIn("engine verdict: inconclusive", out)
        self.assertIn("scenario unevaluated (refusal)", out)

    def test_absent_verdict_is_missing_never_silent(self):
        gate = _gate()
        gate.pop("verdict")
        structured = compose_answer_structured(
            _authored(), gate, _conformance(), _meta())
        self.assertIn("verdict", structured["conformance"]["missing_blocks"])
        self.assertIn("verdict reason",
                      structured["conformance"]["missing_blocks"])
        self.assertEqual(structured["conformance"]["terminal"], "flagged")
        out = _render(gate=gate)
        self.assertIn("engine verdict: missing (flagged)", out)

    def test_record_verdict_flows_into_gate_data(self):
        record = RunRecordParityTests()._record()
        _, gate_data, _, _, engine_findings = answer_inputs_from_record(record)
        self.assertEqual(gate_data["verdict"]["engine"], "validated")
        self.assertIn("confirmed", gate_data["verdict"]["reason"])


class AnswerFallbackTests(unittest.TestCase):
    def test_fallback_rides_the_footer_and_flags(self):
        out = _render(conformance=_conformance(
            answer_fallback="answer turn unrun (pass budget spent)"))
        self.assertIn("answer_fallback: answer turn unrun", out)
        self.assertIn("terminal: flagged", out)

    def test_no_fallback_renders_no_line_and_settles(self):
        structured = compose_answer_structured(
            _authored(), _gate(), _conformance(), _meta())
        self.assertIsNone(structured["conformance"]["answer_fallback"])
        out = _render()
        self.assertNotIn("answer_fallback", out)
        self.assertIn("terminal: settled", out)


class AnswerMaterialTests(unittest.TestCase):
    def _skeleton(self, **over):
        base = {
            "task": "can price hit 245.30?",
            "gate": {"status": "provisional", "reasons": ["adjudication open"]},
            "hypothesis_verdict": "inconclusive",
            "verdict_reason": "Gate provisional (adjudication open)",
            "interpretation": dict(_authored()),
            "hypothesis": {"H0": "beta > 0", "H1": "beta <= 0"},
            "calculations": {"calc.ofi.intervals": {"ofi": "12.5"}},
            "dropped": ["bogus.tool → x"],
            "conformance": dict(_conformance()),
        }
        base.update(over)
        return base

    def test_material_carries_the_gated_foundation(self):
        material = answer_material_from_skeleton(self._skeleton())
        self.assertIsNotNone(material)
        self.assertEqual(material["engine_verdict"], "inconclusive")
        self.assertIn("adjudication open", material["verdict_reason"])
        self.assertEqual(material["gate_status"], "provisional")
        self.assertEqual(material["assembly_trail"], ["bogus.tool → x"])
        self.assertTrue(material["evidence"])

    def test_no_ship_means_no_material(self):
        self.assertIsNone(answer_material_from_skeleton(None))
        self.assertIsNone(answer_material_from_skeleton({"interpretation": {}}))
        self.assertIsNone(answer_material_from_skeleton(
            {"interpretation": {"summary": None}}))

    def test_material_is_pure_and_bounded(self):
        skeleton = self._skeleton()
        before = dict(skeleton["interpretation"])
        material = answer_material_from_skeleton(skeleton)
        self.assertEqual(skeleton["interpretation"], before)
        material["evidence"].append({"path": "mutated"})
        fresh = answer_material_from_skeleton(skeleton)
        self.assertNotIn({"path": "mutated"}, fresh["evidence"])


class EngineFindingsGuaranteeTests(unittest.TestCase):
    """N1: recorded engine doubt can never silently drop from the answer.

    The model is directed to reword engine findings into limitations, but
    even a model that omits them still ships them: the composer renders
    recorded truth verbatim and appends it to the rendered limitations.
    """

    def test_engine_items_appended_to_limitations_when_model_omits(self):
        from market_service.nooa_harness.engine.core.answer import (
            engine_findings_from_projections,
        )
        authored = _authored(limitations=["synthetic window"])
        gate, conf, meta = _gate(), _conformance(), _meta()
        engine = engine_findings_from_projections({
            "validation_findings": ["fit unvalidated: n=2"],
            "chain_gaps": ["gap at 15m bridge"],
            "evidence_salvaged": [],
            "assembly_dropped": ["calc.depth.average → x"],
            "principle_findings": [],
        })
        structured = compose_answer_structured(
            authored, gate, conf, meta, engine)
        limitations = structured["answer"]["limitations"]
        self.assertIn("synthetic window", limitations)
        self.assertIn(
            "fit unvalidated: n=2 (engine-recorded: validation_findings)",
            limitations,
        )
        self.assertIn(
            "gap at 15m bridge (engine-recorded: chain_gaps)", limitations,
        )
        self.assertIn(
            "calc.depth.average → x (engine-recorded: assembly_dropped)",
            limitations,
        )
        out = compose_answer(authored, gate, conf, meta, engine)
        self.assertIn("--- engine findings (recorded truth, never dropped) ---", out)
        self.assertIn("[validation_findings] fit unvalidated: n=2", out)

    def test_empty_engine_findings_render_honest_none(self):
        structured = compose_answer_structured(
            _authored(), _gate(), _conformance(), _meta(), {})
        self.assertEqual(
            structured["answer"]["engine_findings"],
            {"validation_findings": [], "chain_gaps": [],
             "evidence_salvaged": [], "assembly_dropped": [],
             "principle_findings": []},
        )
        out = compose_answer(_authored(), _gate(), _conformance(), _meta(), {})
        self.assertIn("(none recorded)", out)

    def test_material_carries_engine_findings_for_the_answer_turn(self):
        skeleton = {
            "task": "can price hit 245.30?",
            "gate": {"status": "provisional", "reasons": []},
            "hypothesis_verdict": "inconclusive",
            "verdict_reason": "Gate provisional",
            "interpretation": dict(_authored()),
            "hypothesis": {"H0": "beta > 0", "H1": "beta <= 0"},
            "calculations": {},
            "dropped": ["bogus.tool → x"],
            "conformance": dict(_conformance()),
            "engine_findings": {"chain_gaps": ["gap at 15m bridge"]},
        }
        material = answer_material_from_skeleton(skeleton)
        self.assertEqual(
            material["engine_findings"]["chain_gaps"], ["gap at 15m bridge"])
        # assembly_dropped always resolves from the skeleton trail.
        self.assertEqual(
            material["engine_findings"]["assembly_dropped"], ["bogus.tool → x"])


#: The ONLY words the renderer may contribute beyond the input payloads.
_LABEL_WORDS = {
    "ANSWER", "GATE", "DATA", "OUTPUT", "CONFORMANCE", "H0", "H1",
    "missing", "flagged", "not", "applicable", "no", "scenario", "given",
    "targets", "bound", "none", "null", "true", "false", "settled",
    "required", "by", "directive", "invalidations", "run", "artifact",
    "task", "summary", "evidence", "rationale", "model", "separation",
    "limitations", "hypothesis", "adjudication", "verdict", "target",
    "horizon", "cited", "kind", "answer", "basis", "chosen", "tiebreak",
    "refusals", "confidence", "hard", "misses", "conflicts", "quality",
    "findings", "correction", "used", "terminal", "delta", "p", "of",
    "note", "id", "engine", "reason", "fallback", "recorded", "truth",
    "never", "dropped",
}


if __name__ == "__main__":
    unittest.main(verbosity=2)
