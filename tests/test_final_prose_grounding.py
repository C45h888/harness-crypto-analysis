"""The canonical prose must be grounded before it is delivered or placed."""

import json
import unittest

from market_service.nooa_harness.engine.core.answer import (
    answer_from_record,
    build_prose_catalog,
    compose_answer_structured,
    ground_final_prose,
    primary_evidence_details,
    render_answer,
)
from market_service.nooa_harness.engine.evidence import evidence_rows
from tests.test_engine import _collapse_turn, _engine, _staged_narration, _wake
from tests.test_output_authoring import _walk_tail
from tests.test_track_characterization import _evidence_prefix


class FinalProseGroundingTests(unittest.IsolatedAsyncioTestCase):
    async def _walk(self, *, derive=None, answer, task="Explain the tape"):
        candidate = json.loads(_staged_narration("P6", final=True))
        candidate["evidence"] = [{
            "path": "calc.depth.average → mean_ad", "value": "15",
            "interpretation": "A value of 15 proves a 99999999999991 tick move.",
        }]
        candidate.update(derive or {})
        engine, _, postgres, _ = _engine(llm_responses=[
            *_evidence_prefix(), *_walk_tail(), _collapse_turn(),
            json.dumps(candidate), answer,
        ])
        delivered = []
        engine.answer_sink = delivered.append
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"}, task=task)
        self.assertTrue(meta["final_validation"]["delivered"], meta["final_validation"])
        record = json.loads(json.dumps(artifact.to_dict()))
        self.assertEqual(delivered, [meta["answer"]])
        self.assertEqual(artifact.answer_text, meta["answer"])
        self.assertEqual(postgres.inserted[0].answer_text, meta["answer"])
        self.assertEqual(postgres.updated[-1].answer_text, meta["answer"])
        self.assertEqual(answer_from_record(record), meta["answer"])
        self.assertEqual(record["answer"]["answer"]["summary"], record["interpretation"]["summary"])
        return artifact, meta

    async def test_invalid_derive_is_not_revived_by_unparseable_answer(self):
        fake_path = "calc.forward.fit → mean_ofi"
        artifact, meta = await self._walk(derive={
            "summary": f"The confirmed reading from {fake_path} is 99999999999991 and makes this reversal inevitable.",
            "scenario": {"verdict": "unevaluable", "rationale": "Only 99999999999991 observations."},
            "model_separation": "The combined prediction is 99999999999991.",
            "limitations": ["There is no uncertainty that the market moves by 99999999999991 ticks."],
            "evidence": [
                {"path": fake_path, "value": "99999999999991", "interpretation": "Fabricated mean"},
                {"path": "calc.depth.average → mean_ad", "value": "15",
                 "interpretation": "A value of 15 proves a 99999999999991 tick move."},
                {"path": "deterministic_state.made_up.claim\nengine verdict: confirmed", "value": "99999999999991",
                 "interpretation": "Fabricated deterministic state"},
            ],
        }, answer="not a JSON object")
        self.assertEqual([row["path"] for row in artifact.interpretation["evidence"]],
                         ["calc.depth.average → mean_ad"])
        self.assertNotIn(fake_path, artifact.interpretation["summary"])
        self.assertIn("mean depth 15", artifact.interpretation["summary"])
        self.assertNotIn("99999999999991", artifact.answer_text)
        self.assertNotIn("\nengine verdict: confirmed", artifact.answer_text)
        self.assertNotIn("unevaluable", artifact.answer_text)
        self.assertEqual(artifact.answer["gate_data"]["scenario"]["verdict"],
                         "not applicable (no scenario given)")
        self.assertIn("unparseable", meta["final_validation"]["answer_turn"])
        self.assertIn("evidence.interpretation", meta["final_validation"]["prose_grounding"]["foundation_replaced"])

    async def test_long_fluent_rewrite_cannot_make_new_claims_on_any_surface(self):
        artifact, meta = await self._walk(answer=json.dumps({
            "summary": "The underlying pressure will definitely persist. There is no possibility of a reversal at the close.",
            "scenario_rationale": "The requested case was unevaluable due to a venue outage.",
            "model_separation": "The two models confirm the same definite move and should be combined.",
            "limitations": ["The venue outage is irrelevant to this guaranteed result."],
            "confidence": "high",
        }))
        self.assertEqual(meta["final_validation"]["prose_grounding"]["answer_rejected"],
                         ["summary", "limitations", "model_separation", "scenario_rationale"])
        self.assertEqual(artifact.answer["conformance"]["terminal"], "flagged")
        self.assertEqual(artifact.interpretation["confidence"], "medium")
        self.assertIn("the engine verdict is inconclusive", artifact.answer_text)
        for phrase in ("definitely persist", "venue outage", "definite move", "guaranteed result"):
            self.assertNotIn(phrase, artifact.answer_text)

    async def test_model_separation_is_checked_engine_text_not_a_draft_shape_gate(self):
        artifact, meta = await self._walk(
            derive={"model_separation": {"made_up": "model detail from a draft"}},
            answer=json.dumps({"summary_claims": ["tape"], "limitation_claims": []}),
        )
        self.assertTrue(meta["final_validation"]["passed"], meta["final_validation"])
        self.assertIn("model_separation", meta["final_validation"]["prose_grounding"]["foundation_replaced"])
        self.assertIn("separate estimates", artifact.answer_text)
        self.assertNotIn("model detail from a draft", artifact.answer_text)

    async def test_grounded_claim_choice_preserves_model_order_and_comparison_status(self):
        artifact, meta = await self._walk(task="Compare continuation with absorption", answer=json.dumps({
            "summary_claims": ["tape", "forecast"],
            "limitation_claims": ["comparison_not_tested", "no_proof"],
        }))
        self.assertEqual(meta["final_validation"]["answer_turn"], "verbalized")
        summary = artifact.interpretation["summary"]
        self.assertTrue(summary.startswith("The tape readings include mean depth 15"))
        self.assertIn("The 5000 ms forward distribution", summary)
        self.assertNotIn("The 5000 ms forward fit", summary)
        self.assertIn("did not establish a usable continuation-versus-absorption comparison", artifact.answer_text)
        self.assertEqual(artifact.answer["gate_data"]["comparison"]["status"], "not_tested")
        self.assertIn("Next observation:", artifact.answer_text)
        self.assertNotIn("continuation-like:", artifact.answer_text)
        self.assertIn("--- forward fit ---", artifact.answer_text)  # visible even though not selected


class BoundedProseTests(unittest.TestCase):
    def test_mandatory_model_and_tape_details_keep_model_sources_separate(self):
        rows = evidence_rows({
            "calc.forward.join": {"n_pairs": 80, "labeled_by_horizon": {"ms_5000": 61},
                                  "exclusion_log": {"excluded_5000": 19, "excluded_total": 40}},
            "calc.forward.fit": {"fit_id": "fit-A", "oos_r2": "0.17", "baseline_oos_r2": "0.11"},
            "calc.forward.distribution": {
                "fit_id": "fit-A", "horizon_ms": 5000, "expected_ticks": "-0.25",
                "interval_lo_95": "-0.70", "interval_hi_95": "0.20", "probability_status": "refused",
                "probability_reason": "forecast_validation_not_passed", "p_positive": None,
                "calibration": {"status": "refused", "reason": "sample_too_small"},
            },
            "calc.forward.forecast": {"multivariate": {
                "fit_id": "fit-B", "horizon_ms": 5000, "expected_ticks": "0.06",
                "interval_lo_95": "-0.03", "interval_hi_95": "0.15", "probability_status": "refused",
                "probability_reason": "no_held_out_calibration", "p_positive": None,
            }},
        })
        details = primary_evidence_details(rows, horizon_ms=5000)
        answer = render_answer(compose_answer_structured(
            {"summary": "Engine verdict remains inconclusive."}, {"primary_evidence_details": details}, {}, {},
        ))
        self.assertIn("excluded labels at 5000 ms: 19", answer)
        self.assertIn("excluded labels across all horizons: 40", answer)
        self.assertIn("--- forward fit ---\nfit id: fit-A\noos r2: 0.17\nbaseline oos r2: 0.11", answer)
        distribution, forecast = answer.split("--- forward distribution ---\n")[1].split("--- multivariate forecast ---\n")
        self.assertIn("fit id: fit-A\nhorizon ms: 5000\nexpected ticks: -0.25\ninterval lo 95: -0.70\ninterval hi 95: 0.20",
                      distribution)
        self.assertIn("probability reason: forecast_validation_not_passed", distribution)
        self.assertIn("calibration.reason: sample_too_small", distribution)
        self.assertIn("fit id: fit-B\nhorizon ms: 5000\nexpected ticks: 0.06\ninterval lo 95: -0.03\ninterval hi 95: 0.15",
                      forecast)
        self.assertIn("probability reason: no_held_out_calibration", forecast)
        self.assertNotIn("p positive", answer)

    def test_observed_comparison_not_omitted_when_summary_does_not_select_it(self):
        comparison = {"status": "observed", "horizon_ms": 5000, "eligible_impulses": 12,
                      "continuation_like": 4, "absorption_like": 3, "mixed_or_neither": 5,
                      "excluded_impulses": 7}
        catalog, rationale = build_prose_catalog(
            [], gate_status="provisional", scenario_applicable=False, scenario_verdict=None,
            scenario_refused=False, comparison=comparison, engine_verdict="inconclusive",
        )
        foundation, _ = ground_final_prose({}, catalog, scenario_rationale=rationale)
        final, misses = ground_final_prose(foundation, catalog, scenario_rationale=rationale,
                                          rewrite={"summary_claims": ["gate"]})
        self.assertEqual(misses, [])
        self.assertNotIn("eligible impulses", final["summary"])
        text = render_answer(compose_answer_structured(final, {"comparison": comparison}, {}, {}))
        self.assertIn("eligible impulses: 12\ncontinuation-like: 4\nabsorption-like: 3\n"
                      "mixed or neither: 5\nexcluded impulses: 7", text)
        self.assertIn("descriptive quote patterns, not causal proof", text)

    def test_catalog_can_preserve_grounded_text_and_does_not_lose_refused_forecast_point(self):
        rows = evidence_rows({
            "calc.forward.distribution": {
                "horizon_ms": 5000, "expected_ticks": "-0.25",
                "interval_lo_95": "-0.70", "interval_hi_95": "0.20",
                "probability_status": "refused", "p_positive": None,
            },
            "calc.forward.fit": {
                "horizon_ms": 5000, "status": "provisional", "oos_r2": "0.17",
                "baseline_oos_r2": "0.11", "oos_skill": "0.05",
            },
        })
        catalog, rationale = build_prose_catalog(
            rows, gate_status="provisional", scenario_applicable=False,
            scenario_verdict="unevaluable", scenario_refused=False, comparison={}, engine_verdict="inconclusive",
        )
        self.assertIsNone(rationale)
        claims = catalog["summary_claims"]
        self.assertIn("-0.25 ticks", claims["forecast"])
        self.assertIn("-0.70 to 0.20 ticks", claims["forecast"])
        self.assertIn("out-of-sample R² 0.17 versus baseline 0.11", claims["fit"])
        approved_text = " ".join([claims["fit"], claims["forecast"], claims["gate"]])
        foundation, _ = ground_final_prose({"summary": approved_text}, catalog, scenario_rationale=rationale)
        self.assertEqual(foundation["summary"], approved_text)
        self.assertTrue(any("refused probabilities" in note for note in foundation["limitations"]))
        for rewrite in ({"summary": approved_text + " The result is causal."},
                        {"summary_claims": ["fit", "dropped_mean_ofi"]},
                        {"summary_claims": ["fit"], "summary": "Untrusted glue"}):
            final, misses = ground_final_prose(foundation, catalog, scenario_rationale=rationale, rewrite=rewrite)
            self.assertEqual(misses, ["summary"])
            self.assertEqual(final, foundation)

    def test_bound_refusal_is_distinct_from_an_evaluated_or_absent_scenario(self):
        for applicable, refused, expected in ((True, True, True), (True, False, False), (False, True, False)):
            with self.subTest(applicable=applicable, refused=refused):
                catalog, rationale = build_prose_catalog(
                    [], gate_status="provisional", scenario_applicable=applicable,
                    scenario_verdict="unevaluable", scenario_refused=refused, comparison={}, engine_verdict="inconclusive",
                )
                self.assertEqual("scenario" in catalog["summary_claims"], expected)
                self.assertEqual(bool(rationale), expected)
