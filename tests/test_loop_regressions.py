"""Edge cases where the hard track and final gate must agree with their receipts."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from market_service.nooa_harness.engine import InferenceEngine
from market_service.nooa_harness.engine.core import context, reasoning
from tests.test_engine import (
    _FakeLLM,
    _FakeMemory,
    _FakePostgres,
    _FakeStore,
    _TRACK_ASSEMBLE,
    _TRACK_DISCIPLINE,
    _TRACK_FORECAST,
    _TRACK_HYPOTHESIZE,
    _TRACK_INTERPRET,
    _engine,
    _track_tools,
    _wake,
)
from tests.test_track_characterization import _close, _evidence_prefix, _scenario_close


def _run(turns, **kwargs):
    engine, *_ = _engine(llm_responses=turns)
    return asyncio.run(engine.narrate_cycle(_wake(), {"decision": "fire"}, **kwargs))


def test_halt_reform_executes_only_one_changed_call_and_does_not_replay(monkeypatch):
    execute = context.execute_tool
    calls = []

    async def spy(store, name, args, **kwargs):
        calls.append((name, args.get("window_minutes")))
        if name == "calc.ofi.intervals" and args.get("window_minutes", 30) == 30:
            return None, {"result": "ok", "capability": name,
                          "detail": {"status": "refused", "reason": "tape gap"}}
        return await execute(store, name, args, **kwargs)

    monkeypatch.setattr(context, "execute_tool", spy)
    reform = json.loads(_track_tools("calc.depth.average", "calc.ofi.intervals",
                                    "calc.ofi.intervals"))
    reform["tool_calls"][1]["args"]["window_minutes"] = 60
    reform["tool_calls"][2]["args"]["window_minutes"] = 90
    artifact, meta = _run([
        *_evidence_prefix(),
        _track_tools(*_TRACK_ASSEMBLE),
        json.dumps(reform),
        _track_tools("calc.depth.average", "calc.forward.join"),
        _track_tools(*_TRACK_INTERPRET),
        _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE),
        _close(),
        _track_tools(*_TRACK_DISCIPLINE),
        *[_close()] * 4,
    ])
    initial = calls.index(("calc.ofi.intervals", None))
    assert calls[initial:initial + 4] == [
        ("calc.ofi.intervals", None), ("calc.ofi.intervals", 60),
        ("calc.depth.average", None), ("calc.forward.join", None),
    ]
    assert calls.count(("calc.ofi.intervals", 60)) == 1
    assert ("calc.ofi.intervals", 90) not in calls
    assert meta["terminal"] == "settled"
    assert artifact.run_record["deterministic_state"]["statistical_chain"]["reason_position"] == 3


@pytest.mark.parametrize("empty_turn", [
    '{"phase":"P5","tool_calls":[]}',
    '{"phase":"P5","tool_calls":{"name":"calc.forward.join"}}',
])
def test_missing_join_recovers_once_at_the_active_position(empty_turn):
    base = json.loads(_track_tools(*_TRACK_ASSEMBLE[:2]))
    for call in base["tool_calls"]:
        call["args"]["window_minutes"] = 60
    artifact, meta = _run([
        *_evidence_prefix(), json.dumps(base), empty_turn,
        _track_tools(*_TRACK_INTERPRET), _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE), _close(),
        _track_tools(*_TRACK_DISCIPLINE), *[_close()] * 5,
    ])
    record = artifact.run_record
    receipt, = [x for x in record["capability_log"]
                if x["capability"] == "engine.track.required_dispatch"]
    join, = [x for x in record["capability_log"] if x["capability"] == "calc.forward.join"]
    assert receipt["detail"] == {"origin": "engine_recovery", "position": "assemble",
                                 "tool": "calc.forward.join", "args": {"window_minutes": 60}}
    assert join["detail"]["n_pairs"] > 0
    assert record["deterministic_state"]["statistical_chain"]["reason_position"] == 3
    assert meta["terminal"] == "settled"


def test_validation_recovers_missing_audit_only_in_its_legal_home():
    artifact, meta = _run([
        *_evidence_prefix(), _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_INTERPRET), _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE), *[_close()] * 5,
    ])
    caps = artifact.run_record["capability_log"]
    audit, = [e for e in caps if e["capability"] == "calc.discipline.audit"]
    recovery, = [e for e in caps if e["capability"] == "engine.track.required_dispatch"]
    assert audit["result"] == "ok"
    assert recovery["detail"]["position"] == "validation/recovery"
    assert recovery["detail"]["tool"] == "calc.discipline.audit"
    assert meta["terminal"] == "settled"


def test_embedded_join_is_not_masked_by_unrelated_json():
    from market_service.nooa_harness.engine.schemas import extract_narration_turn

    join = _track_tools("calc.forward.join")
    parsed, kind = extract_narration_turn('Draft: {}\nActual response: ' + join)
    assert kind == "embedded"
    assert parsed["tool_calls"][0]["name"] == "calc.forward.join"
    parsed, kind = extract_narration_turn('Only result: {"phase":"P6","summary":"literal {"}')
    assert kind == "embedded" and parsed["summary"] == "literal {"
    assert extract_narration_turn(join + "\n" + join) == (None, "ambiguous")
    assert extract_narration_turn(join + "\n```json\n" + join + "\n```")[1] == "fenced"
    assert extract_narration_turn(f"<think>{join}</think>\n" + '{"phase":"P5","tool_calls":[]}')[0]["tool_calls"] == []


def test_complete_p6_replaces_stale_draft_citations():
    from market_service.nooa_harness.engine.core.validation import _candidate_for_validation

    final = json.loads(_close())
    draft = {"evidence": [{"path": "derivatives.latest → futures.oi_history", "value": "present"}]}
    judged = _candidate_for_validation([draft, final, {"phase": "P6", "tool_calls": []}])
    assert judged["evidence"] == final["evidence"]


def test_real_forward_join_refuses_zero_pairs(monkeypatch):
    from market_service.nooa_harness.inference.tooling import tools_forward

    async def empty_pairs(*args, **kwargs):
        return [object()], [], [], [], {"excluded_total": 1}

    monkeypatch.setattr(tools_forward, "_forward_replay_inputs", empty_pairs)
    data, receipt = asyncio.run(tools_forward.dispatch_calc_forward_join(
        _FakeStore(), "SOLUSDT", "futures"))
    assert data is None
    assert receipt["detail"]["status"] == "refused"
    assert receipt["detail"]["n_pairs"] == 0


def test_reasoning_budget_close_does_not_claim_synthesis(monkeypatch):
    monkeypatch.setattr(reasoning, "LOOP_PASS_BUDGET", {
        **reasoning.LOOP_PASS_BUDGET, "reasoning": 1,
    })
    artifact, meta = _run([
        *_evidence_prefix(), _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_DISCIPLINE), *[_close()] * 4,
    ])
    assert meta["terminal"] == "validation_failed"
    ds = artifact.run_record["deterministic_state"]
    reasoning_visit = ds["loop_traversal"]["reasoning"]
    assert reasoning_visit["completed"] is False
    assert reasoning_visit["sub_loops"] == ["hypothesis", "analysis"]
    receipt, = (r for r in ds["loop_receipts"] if r["loop"] == "reasoning")
    assert receipt["sub_loop"] == "analysis"
    assert receipt["disposition"] == "refused"
    assert any("reasoning track incomplete" in m for m in meta["final_validation"]["missing"])


def test_last_allowed_reasoning_turn_can_dispatch_its_tool_batch(monkeypatch):
    monkeypatch.setattr(reasoning, "LOOP_PASS_BUDGET", {
        **reasoning.LOOP_PASS_BUDGET, "reasoning": 5,
    })
    artifact, meta = _run([
        *_evidence_prefix(), _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_INTERPRET), _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE),
        _track_tools(*_TRACK_DISCIPLINE), *[_close()] * 4,
    ])
    ds = artifact.run_record["deterministic_state"]
    assert ds["statistical_chain"]["reason_position"] == 3
    assert ds["loop_traversal"]["reasoning"]["completed"] is True
    assert ds["loop_traversal"]["reasoning"]["passes_spent"] == 5
    assert meta["terminal"] == "settled"


@pytest.mark.parametrize(("forecast_scope", "has_proof"), [
    ({"symbol": "ETHUSDT"}, False),
    ({"venue": "spot"}, False),
    ({"symbol": " solusdt ", "venue": " Perps "}, True),
], ids=("wrong-symbol", "wrong-venue", "canonical-alias"))
def test_forecast_proof_must_match_cycle_scope(forecast_scope, has_proof):
    # Use the normal replay, but let the host supply identity outside the
    # forecast under test. The plan-bound forecast is only a receipt digest.
    turns = []
    for raw in [
        *_evidence_prefix(), _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_INTERPRET), _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE), _close(),
        _track_tools(*_TRACK_DISCIPLINE), *[_close()] * 8,
    ]:
        turn = json.loads(raw)
        for call in turn["tool_calls"]:
            call["args"].pop("symbol", None)
            call["args"].pop("venue", None)
            if call["name"] == "calc.forward.forecast":
                call["args"].update(forecast_scope)
        turns.append(json.dumps(turn))
    scope = {"symbol": "SOLUSDT", "venue": "futures"}
    engine = InferenceEngine(_FakeStore(), _FakePostgres(), _FakeMemory(),
                             _FakeLLM(turns), **scope)
    artifact, meta = asyncio.run(engine.narrate_cycle(
        replace(_wake(), **scope), {"decision": "fire"}))
    record = artifact.run_record
    assert record["deterministic_state"]["scope"] == scope
    forecasts = [row for row in record["capability_log"]
                 if row["capability"] == "calc.forward.forecast"]
    if has_proof:
        assert record["deterministic_state"]["statistical_chain"]["reason_position"] == 3
        assert len(forecasts) == 2  # digest plus the admitted in-position call
        assert all(row["result"] == "ok" for row in forecasts)
    else:
        assert meta["terminal"] == "validation_failed"
        assert any("reasoning track incomplete at interpret" in miss
                   for miss in meta["final_validation"]["missing"])
        assert len(forecasts) == 1  # digest only; the proposed call never ran
        denial, = (row for row in record["capability_log"]
                   if row["capability"] == "tool.denied-scope:calc.forward.forecast")
        assert denial["result"] == "denied"
    assert all({key: row["scope"][key] for key in scope} == scope for row in forecasts)


def test_valid_content_cannot_settle_wrong_target_refusal():
    calls = [
        {"name": "calc.hypothesis.test", "args": {"hypothesis_id": "H-track"}},
        {"name": "calc.forward.scenario", "args": {"horizon_ms": 5000, "targets": ["101.50"]}},
        {"name": "calc.scenario.evaluate", "args": {"target_price": "101.50", "horizon": "15m"}},
    ]
    hypothesize = json.loads(_track_tools(*_TRACK_HYPOTHESIZE))
    hypothesize["tool_calls"] = calls
    _, meta = _run([
        *_evidence_prefix(), _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_INTERPRET), _track_tools(*_TRACK_FORECAST),
        json.dumps(hypothesize), _scenario_close(),
        _track_tools(*_TRACK_DISCIPLINE), *[_scenario_close()] * 6,
    ], scenario={"target_price": "100.50", "horizon": "15m"})
    assert meta["terminal"] == "validation_failed"
    assert any("scenario refused" in miss and "bound target" in miss
               for miss in meta["final_validation"]["missing"])


def test_valid_content_cannot_settle_target_directive_without_verdict_citation():
    _, meta = _run([
        *_evidence_prefix(), _track_tools(*_TRACK_ASSEMBLE),
        _track_tools(*_TRACK_INTERPRET), _track_tools(*_TRACK_FORECAST),
        _track_tools(*_TRACK_HYPOTHESIZE), _close(),
        _track_tools(*_TRACK_DISCIPLINE), *[_close()] * 6,
    ], task="Can the price hit target 101.50 in 5s?")
    assert meta["terminal"] == "validation_failed"
    assert any("task directive verdict not cited" in miss for miss in meta["final_validation"]["missing"])
