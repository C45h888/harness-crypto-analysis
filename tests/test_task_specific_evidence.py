import asyncio
import json
from decimal import Decimal as D
from types import SimpleNamespace

from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.flow_comparison import compare_flow_responses
from market_service.nooa_harness.engine.core.chain import build_hypothesis_frame, chain_completion
from market_service.nooa_harness.engine.core.validation import final_evidence_digest
from market_service.nooa_harness.engine.evidence import ABSORPTION_TOOL, comparison_status
from market_service.nooa_harness.engine.task_directive import build_plan, parse_task_directive

TASK = "At the native five-second horizon, what supports continuation versus absorption? Not a target-price scenario."


def _quote(t, bid='150', ask='150.10', bid_qty='10', ask_qty='10'):
    return BestQuoteState('SOLUSDT', 'futures', t, t, t, D(bid), D(bid_qty), D(ask), D(ask_qty))


def _impulse(t, pattern, *, sign=1):
    before = _quote(t - 100)
    anchor = _quote(t, ask_qty='2') if sign > 0 else _quote(t, bid_qty='2')
    if pattern == 'continuation':
        following = (_quote(t + 1000, '150.30', '150.40') if sign > 0
                     else _quote(t + 1000, '149.70', '149.80'))
        quotes = [anchor, following, _quote(t + 5000, str(following.bid_price), str(following.ask_price))]
    elif pattern == 'absorption':
        quotes = [anchor, _quote(t + 1000, ask_qty='5' if sign > 0 else '10', bid_qty='5' if sign < 0 else '10'),
                  _quote(t + 5000)]
    else:
        quotes = [anchor, _quote(t + 5000, ask_qty='2' if sign > 0 else '10', bid_qty='2' if sign < 0 else '10')]
    return [OrderBookEvent(pre, post, D(sign * 8 if index == 0 else 0))
            for index, (pre, post) in enumerate(zip([before, *quotes], quotes))]


def test_comparison_measures_both_sides_and_does_not_bridge_gaps():
    events = _impulse(10000, 'continuation') + _impulse(20000, 'absorption', sign=-1)
    events += _impulse(30000, 'continuation', sign=-1) + _impulse(40000, 'absorption')
    events += _impulse(50000, 'neither') + _impulse(60000, 'absorption')
    result = compare_flow_responses(events, horizon_ms=5000, degraded_spans=[
        {'start_ts_ms': 62000, 'end_ts_ms': 63000, 'quality': 'sequence_gap'},
    ])
    assert result['status'] == 'observed'
    assert (result['eligible_impulses'], result['continuation_like'], result['absorption_like'],
            result['mixed_or_neither'], result['excluded_impulses']) == (5, 2, 2, 1, 1)


def test_short_tape_and_wrong_horizons_are_not_tested():
    events = _impulse(10000, 'continuation')[:-1]
    limited = compare_flow_responses(events, horizon_ms=5000)
    assert limited['status'] == 'not_tested' and limited['excluded_impulses'] == 1
    assert compare_flow_responses(events, horizon_ms=900000)['status'] == 'not_tested'
    assert comparison_status(TASK, {ABSORPTION_TOOL: {'comparison': {**limited, 'horizon_ms': 30000}}})['reason'].startswith('no matched')
    assert comparison_status(TASK, {ABSORPTION_TOOL: {'comparison': limited}}) == {
        k: v for k, v in limited.items() if k != 'version'
    }


def test_synthesis_receives_exact_points_intervals_ids_and_refusals():
    payloads = {
        'calc.forward.join': {'n_pairs': 20, 'exclusion_log': {'excluded_5000': 2, 'excluded_total': 10}},
        'calc.forward.fit': {'fit_id': 'fwd-x', 'oos_r2': '-0.03', 'baseline_oos_r2': '0.03'},
        'calc.forward.distribution': {'fit_id': 'fwd-x', 'expected_ticks': '-0.1', 'interval_lo_95': '-2',
                                      'interval_hi_95': '1', 'p_positive': None,
                                      'probability_reason': 'reliability_gate_failed'},
        'calc.forward.forecast': {'multivariate': {'fit_id': 'fwd-x', 'expected_ticks': '0',
                                                   'interval_lo_95': '-1', 'interval_hi_95': '1'}},
    }
    st = SimpleNamespace(accumulated_tool_results=payloads, deterministic_state={'task': TASK}, task_plan={},
                         controller=SimpleNamespace(recorded_tool_refusals=lambda: {'calc.price.delta': 'insufficient fit'}))
    digest = json.loads(final_evidence_digest(st))
    resolved = {row['path']: row['value'] for row in digest['citations']}
    assert resolved['calc.forward.forecast → multivariate.expected_ticks'] == '0'
    assert resolved['calc.forward.distribution → expected_ticks'] == '-0.1'
    assert resolved['calc.forward.distribution → interval_lo_95'] == '-2'
    assert resolved['calc.forward.distribution → fit_id'] == 'fwd-x'
    assert resolved['calc.forward.distribution → probability_reason'] == 'reliability_gate_failed'
    assert 'calc.forward.distribution → p_positive' not in resolved
    assert resolved['calc.forward.fit → baseline_oos_r2'] == '0.03'
    assert resolved['calc.forward.join → exclusion_log.excluded_5000'] == 2
    assert resolved['calc.price.delta → refusal'] == 'insufficient fit'
    assert digest['comparison']['status'] == 'not_tested'
    frame = build_hypothesis_frame(TASK, None, payloads)
    assert frame['basis'] == 'quote_response_comparison'
    assert frame['truth']['forecast_expected_ticks'] == '0'
    assert frame['truth']['distribution_expected_ticks'] == '-0.1'
    assert 'flat' not in build_hypothesis_frame(None, None, {})['H0']


def test_horizon_only_comparison_never_requires_a_target_scenario():
    plan = build_plan(parse_task_directive(TASK, None))
    assert plan['forecast_horizon_ms'] == 5000
    assert 'calc.forward.scenario' not in plan['pre_acquire']
    assert 'calc.forward.scenario' not in chain_completion(SimpleNamespace(), task=TASK)['missing']


def test_hard_track_probes_comparison_even_when_the_model_only_reads_generic_p3():
    from tests.test_engine import (
        _TRACK_ASSEMBLE, _TRACK_DISCIPLINE, _TRACK_FORECAST, _TRACK_HYPOTHESIZE,
        _TRACK_INTERPRET, _engine, _good_narration, _staged_narration, _track_tools, _wake,
    )
    engine, *_ = _engine(llm_responses=[
        _staged_narration('P1', tools=[{'name': 'calc.ofi.intervals', 'args': {}},
            {'name': 'ns.read', 'args': {'namespace': 'micro.evidence'}}]),
        _good_narration(), _track_tools(*_TRACK_ASSEMBLE), _track_tools(*_TRACK_INTERPRET),
        _track_tools(*_TRACK_FORECAST), _track_tools(*_TRACK_HYPOTHESIZE),
        _staged_narration('P6', final=True), _track_tools(*_TRACK_DISCIPLINE),
        *[_staged_narration('P6', final=True)] * 4,
    ])
    record, _ = asyncio.run(engine.narrate_cycle(_wake(), {'decision': 'fire'}, task=TASK))
    receipts = record.run_record['capability_log']
    probe = next(r for r in receipts if r['capability'] == 'engine.comparison.probe')
    dispatch = next(r for r in receipts if r['capability'] == ABSORPTION_TOOL)
    assert probe['detail']['horizon_ms'] == 5000
    assert dispatch['result'] == 'ok', dispatch
    comparison = comparison_status(TASK, record.calculations)
    # Synthetic tape is deep enough that its small OFI changes miss the
    # impulse threshold. A dispatch receipt is therefore not a result.
    assert comparison['status'] == 'not_tested'
    assert comparison['eligible_impulses'] == 0
