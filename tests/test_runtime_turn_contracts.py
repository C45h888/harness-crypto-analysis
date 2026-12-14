"""Adversarial offline checks for model wire parsing and bounded prompt blocks."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from market_service.nooa_harness.engine import kb
from market_service.nooa_harness.engine.json_wire import (
    MAX_TURN_CANDIDATE_CHARS,
    MAX_TURN_JSON_DEPTH,
    MAX_TURN_JSON_ROOTS,
    MAX_TURN_RESPONSE_CHARS,
)
from market_service.nooa_harness.engine.schemas import (
    EVIDENCE_PER_TURN_CAP,
    TurnKind,
    coerce_turn,
    extract_turn_candidate,
    parse_turn,
    project_turn,
)


_TOOL = {"phase": "P5", "tool_calls": [{"name": "calc.forward.join", "args": {}}]}
_WIRE = json.dumps(_TOOL)


@pytest.mark.parametrize("source", ["whole", "fenced", "embedded"])
def test_quoted_braces_backticks_and_escapes_are_not_boundaries(source):
    text = 'A literal { [ and } ] next to ```json, a quoted "brace {", and a slash \\.'
    expected = {**_TOOL, "summary": text}
    wire = json.dumps(expected)
    raw = {
        "whole": " \n" + wire + "\t",
        "fenced": f"Model result:\n  ```JSON\r\n{wire}\r\n  ```\r\n",
        "embedded": f"I didn't choose {{}}. The turn is: {wire} (done).",
    }[source]
    assert parse_turn(raw, TurnKind.REASONING) == (expected, source)


def test_shaped_decoys_inside_arrays_objects_quotes_code_and_scratch_do_not_escape():
    wrapped = json.dumps({"example": _TOOL})
    nested_array = json.dumps([_TOOL])
    quoted = json.dumps(_WIRE)
    raw = (
        f" <think>{_WIRE}<think>{_WIRE}</think></think>\n"
        f"Examples: {wrapped}, {nested_array}, {quoted}, '{_WIRE}', `{_WIRE}`.\n"
        f"```python\n{_WIRE}\n```\n"
        f"Actual answer:\n~~~~json\n{_WIRE}\n~~~~"
    )
    assert parse_turn(raw, TurnKind.EVIDENCE) == (_TOOL, "fenced")
    assert parse_turn(wrapped, TurnKind.EVIDENCE) == (None, "not_turn")
    assert parse_turn(nested_array, TurnKind.EVIDENCE) == (None, "not_turn")
    assert parse_turn(f"<think>{_WIRE}", TurnKind.EVIDENCE) == (None, "malformed")
    scratch = json.dumps({"example": "literal </think> and <think> tags"})
    assert parse_turn(f"<think>{scratch}{_WIRE}</think>{_WIRE}", TurnKind.EVIDENCE) == (_TOOL, "whole")
    tagged_text = {"summary": "Literal <think>not scratch</think>"}
    assert parse_turn(json.dumps(tagged_text), TurnKind.DERIVE) == (tagged_text, "whole")


@pytest.mark.parametrize("raw", [
    '{"example": ' + _WIRE + ',}',
    "{'example': 'quoted } around " + _WIRE + "'}",
    '[' + _WIRE + ',]',
    '{"example": [' + _WIRE + "}",
    '{"example": ' + _WIRE,
    _WIRE + " ]",
    "```json\n" + _WIRE,
])
def test_malformed_containers_do_not_yield_nested_or_phantom_turns(raw):
    assert parse_turn(raw, TurnKind.REASONING) == (None, "malformed")


def test_balanced_malformed_example_does_not_mask_a_separate_root():
    raw = '{"example": ' + _WIRE + ',}\nResult: ' + _WIRE
    assert parse_turn(raw, TurnKind.REASONING) == (_TOOL, "embedded")


@pytest.mark.parametrize(("raw", "status"), [
    (_WIRE + "\n" + _WIRE, "ambiguous"),
    (_WIRE + "\n```json\n" + _WIRE + "\n```", "ambiguous"),
    ("```json\n" + _WIRE + "\n```\n" + _WIRE, "ambiguous"),
    ("```json\n" + _WIRE + "\n```\n```\n" + _WIRE + "\n```", "ambiguous_fences"),
    ("```json\n" + _WIRE + "\n" + _WIRE + "\n```", "ambiguous_fences"),
])
def test_multiple_turn_candidates_are_ambiguous_even_with_an_explicit_fence(raw, status):
    assert parse_turn(raw, TurnKind.REPAIR) == (None, status)


@pytest.mark.parametrize(("raw", "status"), [
    (" " * MAX_TURN_RESPONSE_CHARS + _WIRE, "response_limit"),
    (json.dumps({"summary": "x" * MAX_TURN_CANDIDATE_CHARS}), "candidate_limit"),
    ('{"evidence":' + "[" * MAX_TURN_JSON_DEPTH + "0" + "]" * MAX_TURN_JSON_DEPTH + "}", "depth_limit"),
    (_WIRE + "{}" * MAX_TURN_JSON_ROOTS, "scan_limit"),
    ('{"tool_calls": [{"name": "ns.read", "args": {"x": NaN}}]}', "nonfinite"),
    ('{"summary": 1e999}', "nonfinite"),
    ('{"summary": -Infinity}', "nonfinite"),
    ('{"summary": ' + "1" * 300 + "}", "number_limit"),
    (r'{"phase":"P5","ph\u0061se":"P6"}', "duplicate_keys"),
    ('{"tool_calls": [{"name":"ns.read","args":{"x":1,"x":2}}]}', "duplicate_keys"),
    (r'{"summary":"\ud800"}', "invalid_unicode"),
])
def test_wire_bounds_and_non_interoperable_json_fail_closed(raw, status):
    assert parse_turn(raw, TurnKind.REASONING) == (None, status)


def test_finite_values_quoted_numeric_values_and_valid_unicode_remain_intact():
    payload = {"summary": "🧪 literal NaN", "evidence": [{"value": "NaN"}, {"value": 1.25}]}
    assert parse_turn(json.dumps(payload), TurnKind.DERIVE) == (payload, "whole")
    payload = {"summary": "x" * (MAX_TURN_CANDIDATE_CHARS - len(json.dumps({"summary": ""})))}
    assert parse_turn(json.dumps(payload), TurnKind.DERIVE) == (payload, "whole")


def test_turn_kind_decides_which_roots_are_candidates():
    raw = f'Former tool turn: {_WIRE}\nActual assessment: {{"proposed_horizon":"5s"}}'
    assert parse_turn(raw, TurnKind.ASSESSMENT) == ({"proposed_horizon": "5s"}, "embedded")
    assert parse_turn(raw, TurnKind.REASONING) == (_TOOL, "embedded")
    for kind in (TurnKind.ANSWER, TurnKind.DERIVE, TurnKind.CORRECTION,
                 TurnKind.AUTHORING, TurnKind.FORCED_FINAL):
        assert parse_turn(_WIRE, kind) == (None, "not_turn")


def test_assessment_collapse_composition_and_answer_only_receive_their_own_fields():
    mixed = {
        **_TOOL, "proposed_targets": [104.8], "hypothesis_seed": {"H0": "a", "H1": "b", "chosen": "H1"},
        "summary": "rewording", "summary_claims": ["tape"], "confidence": "medium", "limitations": ["fee"],
        "scenario": {"verdict": "inconclusive"}, "scenario_rationale": "unchanged rationale",
        "readings": [{"vector": "flow", "path": "example", "value": 0, "meaning": "zero", "arbitrary": "extra"}],
        "direction": "unchanged", "scenario_intent": {"mode": "refuse"},
        "forward_scenario": {"horizon_ms": 5000}, "hypothesis_evidence": {"n": 30},
        "engine_verdict": "model cannot set this",
    }
    assert project_turn(mixed, TurnKind.ASSESSMENT) == {
        "proposed_targets": [104.8], "hypothesis_seed": {"H0": "a", "H1": "b"}, "confidence": "medium",
    }
    assert project_turn(mixed, TurnKind.COLLAPSE) == {
        "readings": [{"vector": "flow", "path": "example", "value": 0, "meaning": "zero"}],
        "direction": "unchanged", "tool_calls": _TOOL["tool_calls"],
    }
    assert project_turn({"tool_calls": [{"tool": "memory.recall"}]}, TurnKind.COLLAPSE) == {
        "tool_calls": [{"name": "memory.recall", "args": {}}],
    }
    malformed_waiver = {"readings": mixed["readings"], "not_applicable": 42}
    assert "not_applicable" not in project_turn(malformed_waiver, TurnKind.COLLAPSE)
    for kind in (TurnKind.DERIVE, TurnKind.CORRECTION):
        assert set(project_turn(mixed, kind)) == {"summary", "confidence", "limitations", "scenario"}
    assert project_turn(mixed, TurnKind.ANSWER) == {
        "summary_claims": ["tape"], "summary": "rewording", "limitations": ["fee"],
        "scenario_rationale": "unchanged rationale",
    }
    for kind in (TurnKind.EVIDENCE, TurnKind.REASONING, TurnKind.REPAIR):
        assert set(project_turn(mixed, kind)) == {
            "phase", "tool_calls", "summary", "confidence", "limitations", "scenario",
            "scenario_intent", "forward_scenario", "hypothesis_evidence",
        }
    for kind in (TurnKind.AUTHORING, TurnKind.FORCED_FINAL):
        authored = project_turn(mixed, kind)
        assert "scenario_intent" not in authored and authored["tool_calls"] == []
        assert authored["hypothesis_evidence"] == mixed["hypothesis_evidence"]
    assert mixed["hypothesis_seed"]["chosen"] == "H1"


@pytest.mark.parametrize("bad_args", [None, [], False, "invalid", [["window_minutes", 30]]])
def test_aliases_defaults_and_bad_args_preserve_the_dispatch_boundary(bad_args):
    body = {
        "phase": "P5", "hypothesis": "draft", "scenario_intent": {"mode": " Revise ", "target_price": "101"},
        "tool_calls": [
            {"tool": " calc.forward.join ", "args": bad_args},
            {"name": "ns.read", "tool": "memory.forget"},
            {"args": {"namespace": "unknown"}}, "not an object",
        ],
    }
    candidate, status = extract_turn_candidate(json.dumps(body), TurnKind.REASONING)
    assert (candidate, status) == (body, "whole")
    result = project_turn(candidate, TurnKind.REASONING)
    assert result["tool_calls"] == [
        {"name": "calc.forward.join", "args": bad_args}, {"name": "ns.read", "args": {}},
    ]
    assert result["scenario_intent"] == {"mode": "revise", "target_price": "101"}
    assert result["hypothesis"] == {"raw": "draft"}
    assert candidate == body  # raw diagnostics retain alias, invalid args and rejected entries
    assert coerce_turn(candidate)["tool_calls"][0]["args"] == {}  # unrelated legacy API


def test_projection_keeps_shape_errors_for_validators_and_caps_evidence_without_calls():
    malformed = {"summary": ["not prose"], "confidence": {}, "evidence": "not a citation list"}
    assert parse_turn(json.dumps(malformed), TurnKind.CORRECTION) == (malformed, "whole")
    body = {"evidence": [{"value": i} for i in range(EVIDENCE_PER_TURN_CAP + 1)]}
    for kind in (TurnKind.EVIDENCE, TurnKind.REPAIR, TurnKind.AUTHORING,
                 TurnKind.FORCED_FINAL, TurnKind.DERIVE):
        warnings_safe, _ = parse_turn(json.dumps(body), kind)
        assert warnings_safe["evidence"] == body["evidence"][:EVIDENCE_PER_TURN_CAP]


def _bounded_value(text, cap):
    assert len(text.encode("utf-8")) <= cap
    return json.loads(text, parse_constant=lambda number: pytest.fail(f"nonfinite JSON: {number}"))


def test_bounded_json_retains_authority_and_complete_nested_scalars():
    payload = {
        "bulk": "🧪" * 400,
        "unrenderable": {"oversized": "x" * 500, "valid": True, "nan": float("nan")},
        "gate": {"status": "provisional", "exact": Decimal("10.5000")},
        "scenario": {"asked_target": "101.50", "horizon": "5s"},
    }
    cap = 210
    result = _bounded_value(kb.bounded_prompt_json(payload, cap, priority=("gate", "scenario")), cap)
    assert result == {
        "__truncated__": True, "gate": {"status": "provisional", "exact": "10.5000"},
        "scenario": {"asked_target": "101.50", "horizon": "5s"},
        "unrenderable": {"__truncated__": True, "valid": True},
    }
    assert _bounded_value(kb.bounded_prompt_json({"x": "big"}, 2), 2) == {}
    assert _bounded_value(kb.bounded_prompt_json(["big"], 2), 2) == []


def test_bounded_array_preserves_tool_path_indices_and_signals_omissions():
    rows = [{"id": 0}, {"id": 1, "bulk": "\\\"" * 100}, {"id": 2}]
    assert _bounded_value(kb.bounded_prompt_json(rows, 80), 80) == [
        {"id": 0}, {"__truncated__": True},
    ]
    assert _bounded_value(kb.bounded_prompt_json({"rows": rows}, 80), 80) == {
        "__truncated__": True, "rows": [{"id": 0}],
    }


class _Controller:
    observation = None
    phase_coverage = {"P5": {"calc.price.delta"}}

    def loop_coverage(self):
        return {}

    def congruence(self):
        return {}


def _fragment(prompt, title, cap):
    return _bounded_value(prompt.split(title, 1)[1].splitlines()[0], cap)


def test_capped_followup_and_repair_prompt_fields_are_complete_json():
    bulk = {"route_a_direct": {"delta_ticks": "1.20", "raw": "x" * 40_000}}
    prompt = kb.compose_followup_prompt(
        controller=_Controller(), loop="reasoning", sub_loop="analysis", passes_spent=1,
        pass_budget=5, dispatches_left=2, chain=[], accumulated={"micro.status": bulk},
        round_results={"calc.price.delta": bulk}, task_reminder="", scenario_reminder="",
        phase_guidance={"P5": "P5"}, next_phase="P5", round_cap=310, history_cap=310,
    )
    past = _fragment(prompt, "PRIOR PASSES (earlier results, for citation):\n", 310)
    current_line = prompt.split("PASS RESULTS (", 1)[1].splitlines()[1]
    current = _bounded_value(current_line, 310)
    assert past["__truncated__"] and current["__truncated__"]
    assert current["calc.price.delta"]["data"]["route_a_direct"]["delta_ticks"] == "1.20"

    repair = kb.compose_repair_prompt(
        controller=_Controller(), loop="validation", sub_loop="recovery", passes_spent=1,
        pass_budget=2, dispatches_left=1, accumulated={"calc.price.delta": bulk},
        missing=["a citation"], task_reminder="", scenario_reminder="", scenario_steer="",
        phase_guidance={"P5": "call calc.forward.forecast"}, next_phase="P5",
    )
    retained = _fragment(repair, "ACCUMULATED TOOL RESULTS (ToolResult envelopes):\n", 24_000)
    assert retained["__truncated__"]
    assert "calc.forward.forecast" not in repair  # phase coverage is not dispatch permission


def test_capped_digest_and_authoring_fragments_preserve_gate_fields():
    scene = {"large": "a" * 12_000, "target_price": "101.5", "horizon": "5s"}
    digest = kb.envelope_digest({"gate": {"status": "provisional"}, "scenario_contract": scene}, cap=350)
    state = _bounded_value(digest, 350)
    assert state["__truncated__"] and state["gate"]["status"] == "provisional"
    assert state["scenario_contract"]["target_price"] == "101.5"
    final = kb.compose_forced_final_prompt(task="reach?", missing=[], evidence_digest="{}", scenario=scene)
    assert _fragment(final, 'and cite the refusal — never invent numbers):\n', 1_000)["horizon"] == "5s"
    correction = kb.compose_correction_prompt(
        task="reach?", misses=["target changed"],
        authored={"summary": "x" * 20_000, "scenario": {"target_price": "99"}},
        validated_fields={"large": "y" * 20_000, "scenario": {"target_price": "101.5"}},
    )
    assert _fragment(correction, "copy these exact JSON values; do not paraphrase:\n", 12_000) == {
        "__truncated__": True, "scenario": {"target_price": "101.5"},
    }
    assert _fragment(correction, "already satisfies the misses; never start from scratch):\n", 8_000) == {
        "__truncated__": True, "scenario": {"target_price": "99"},
    }
    composition = kb.compose_output_prompt(
        directive_block="", synthesis_material={"scenario": scene, "hypothesis": {"H0": "A"}},
        accumulated_keys=["a", "b" * 4_001, "c"], traversal={"validation": True, "bulk": "z" * 2_001},
        chain_line="",
    )
    assert _fragment(composition, "DISPATCHED TOOL PATHS:\n", 4_000) == ["a", {"__truncated__": True}]
    assert _fragment(composition, "ground the composition in it):\n", 2_000) == {
        "__truncated__": True, "validation": True,
    }


def test_kb_tool_windows_do_not_advertise_unauthorized_work():
    validation = kb.tool_window_for("validation")
    assert "calc.discipline.audit" in validation and "calc.scenario.evaluate" in validation
    assert "ns.read" in validation and "missing P3 correlation read" in validation
    assert "calc.forward.forecast" not in validation and "horizon_ms domain" not in validation
    reasoning = kb.tool_window_for("reasoning")
    assert "ns.read" in reasoning and "calc.events.absorption" in reasoning
    assert "calc.discipline.audit:" not in reasoning  # the name in prose is deferred to validation
    output = kb.tool_window_for("output")
    assert "memory.recall" in output and "memory.remember" not in output
    assert "no tools are available" in output
