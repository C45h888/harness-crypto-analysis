"""Adversarial tests for inference and output authority at SOLUSDT scope."""
import asyncio
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from market_service.nooa_harness.engine import gates, kb
from market_service.nooa_harness.engine.core import output
from tests.test_evidence_completion import ACCUM, COVERAGE, TestSalvagePrefersFillOverDrop, _entry


def test_gate_rejects_fabricated_basis_and_out_of_domain_probabilities():
    judged = TestSalvagePrefersFillOverDrop()._judged([
        _entry("calc.ofi.intervals → data[0].ofi", 12.5),
        _entry("market.read → data.mid", 100.0),
        _entry("calc.price.delta → data.delta_ticks", 0.5),
    ])
    judged["hypothesis_probabilities"]["H0"].update(
        basis_path="calc.forward.fit → unrecorded.status", p="NaN")
    judged["hypothesis_probabilities"]["H1"].update(p="-0.2")
    _, missing = gates.validate_final_turn(judged, COVERAGE, accumulated=ACCUM, findings=[])
    assert any("H0.basis_path must resolve" in item for item in missing)
    assert any("H0.p" in item and "[0, 1]" in item for item in missing)
    assert any("H1.p" in item and "[0, 1]" in item for item in missing)


def test_answer_foundation_keeps_deterministic_findings_when_evidence_is_oversized():
    prompt = kb.compose_answer_prompt(material={
        "evidence": [{"value": "oversize" * 6_000}],
        "engine_findings": {"chain_gaps": ["SOLUSDT gap in capture"]},
        "conformance": {"conflicts": ["Do not publish a reachable verdict"]},
    })
    raw = prompt.split("verbalize from this, never against it):\n", 1)[1].split("\n\n", 1)[0]
    assert len(raw) <= 12_000
    foundation = json.loads(raw)
    assert foundation["engine_findings"]["chain_gaps"] == ["SOLUSDT gap in capture"]
    assert foundation["conformance"]["conflicts"] == ["Do not publish a reachable verdict"]


def test_valid_market_fits_are_not_confirmation_of_a_user_hypothesis():
    verdict, reason = output._hypothesis_verdict(
        gate_status="validated", gate_reasons=[],
        test_result={"p_value": Decimal("0.001"), "status": "validated"})
    assert verdict == "inconclusive"
    assert "does not test the authored claim" in reason


def test_forged_refusal_cannot_survive_publication():
    from market_service.nooa_harness.engine.controller import CycleController

    acc = {"calc.ofi.intervals": [{"ofi": "12.50"}]}
    frame = output.build_output_frame(accumulated=acc, deterministic_state={},
                                      verdict_choice=None, delta_required=False)
    candidate, trail, misses = output._prepare_authored(
        {"evidence": [_entry("calc.ofi.intervals → refusal", 999)]},
        frame, acc, controller=CycleController())
    assert not candidate["evidence"]
    assert trail == ["calc.ofi.intervals → refusal"]
    assert any("not a recorded tool refusal" in miss for miss in misses)


def test_unrecorded_refusal_does_not_override_adjudicated_ranking():
    judged = TestSalvagePrefersFillOverDrop()._judged([
        _entry("calc.ofi.intervals → data[0].ofi", 12.5),
        _entry("market.read → data.mid", 100.0),
        _entry("calc.price.delta → data.delta_ticks", 0.5),
        _entry("invented → refusal", None),
    ])
    probs = judged["hypothesis_probabilities"]
    probs["H0"].update(p="0.7")
    probs["H1"].update(p="0.3")
    probs["chosen"] = "H1"
    _, missing = gates.validate_final_turn(judged, COVERAGE, accumulated=ACCUM, findings=[])
    assert any("unrecorded refusal" in miss for miss in missing)
    assert any("must be the argmax" in miss for miss in missing)


def test_publication_corrects_delta_and_drops_invented_numeric_tool_path():
    from market_service.nooa_harness.engine.controller import CycleController

    acc = {"calc.price.delta": {"route_a_direct": {"delta_ticks": "-0.25"}}}
    frame = output.build_output_frame(accumulated=acc, deterministic_state={},
                                      verdict_choice=None, delta_required=False)
    candidate, trail, misses = output._prepare_authored({"evidence": [
        _entry("calc.price.delta → route_a_direct.delta_ticks", "0.53"),
        _entry("calc.price.delta → made_up.delta_ticks", "0.53"),
    ]}, frame, acc, controller=CycleController())
    assert [row["value"] for row in candidate["evidence"]] == ["-0.25"]
    assert "corrected:calc.price.delta → route_a_direct.delta_ticks" in trail
    assert "calc.price.delta → made_up.delta_ticks" in trail
    assert not misses


def test_solusdt_manual_invocation_does_not_connect_model_without_wake(monkeypatch):
    from market_service.nooa_harness import inference_runner as runner

    monkeypatch.setattr(runner.Settings, "from_env", lambda: SimpleNamespace(
        symbols=("SOLUSDT",), venue="futures", redis_url="test", redis_key_prefix="test",
        redis_stream_maxlen=10))
    monkeypatch.setattr(runner, "RedisRuntimeStore", lambda *_: SimpleNamespace(
        read=AsyncMock(return_value=["SOLUSDT"]), close=AsyncMock()))
    build = AsyncMock()
    monkeypatch.setattr(runner, "_build_engine", build)
    result = asyncio.run(runner.run_inference_once())
    assert (result["status"], result["symbol"], result["venue"]) == ("no_wake", "SOLUSDT", "futures")
    build.assert_not_awaited()
