"""Pass-B3 inference-engine tests.

Covers the full engine cycle with fakes (no Redis, no Postgres, no litellm):

- Staged cycle: wake → gather → gate → narrate#1 → P1→P5 tool rounds
  (phase coverage credited from executed tool families) → validated final
  or repair-then-final → artifact persisted (PG-first, Redis after).
  Memory is the AGENT's: the engine no longer disposes proposals. Thin
  finals are rejected for repair while LLM budget remains.
- Hard gate: insufficient inputs → NULL interpretation, ONE fetch turn,
  gate observation remembered deterministically.
- Final validation: P1/P2/P3/P5 tool coverage + H0 + ≥200-char P4
  explanation + dual-root evidence required; failures recorded honestly.
- Narration parse failure → degraded artifact with NULL interpretation
  and preserved deterministic state.
- Memory proposal resolution: fact-kind rejected, budget enforced, tags
  appended, importance clamped.
- Runner: no-wake path returns status no_wake without fabricating a cycle.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any
from unittest.mock import patch

from market_service.nooa_harness.engine import (
    InferenceEngine,
    _extract_json_object,
)


class _FakeRedis:
    async def xlen(self, key):
        return 5_000

    async def get(self, key):
        # No collated runs exist in the fake tape world (null = absent).
        return None


class _FakeStore:

    async def read(self, namespace, *, ids=None, count=None, newest_first=True, start="-", end="+"):
        from tests._singular_compat import fake_read
        return await fake_read(self, namespace, ids=ids, count=count, newest_first=newest_first, start=start, end=end)

    async def publish(self, namespace, payload, *, ids=None, **kw):
        from tests._singular_compat import fake_publish
        return await fake_publish(self, namespace, payload, ids=ids, **kw)


    def ns(self, namespace):
        from tests._singular_compat import fake_ns
        return fake_ns(namespace)

    def key(self, namespace, **ids):
        try:
            inner = ":".join(f"{k}={v}" for k, v in sorted(ids.items()))
        except Exception:
            inner = ""
        return f"fake:{namespace}:{inner}"
    def __init__(self, *, capture_state: str = "running", event_len: int = 5_000):
        self.redis = _FakeRedis()
        self._capture_state = capture_state
        self._event_len = event_len
        self.published: list[Any] = []

    async def read_microstructure_intervals(self, venue, symbol, *, start="-", end="+", count=None):
        return []

    async def read_microstructure_evidence(self, venue, symbol):
        return None

    async def read_microstructure_status(self, venue, symbol):
        return {"state": self._capture_state, "sequence_gaps": 0, "reconnects": 0}

    async def read_derivative_evidence(self, symbol):
        # Synthetic (possibly empty) derivatives cache — mirrors the
        # production null-payload shape so market.derivatives dispatches ok.
        return {"funding": None, "open_interest": None}

    def microstructure_event_stream(self, venue, symbol):
        return f"test:events:{symbol}"

    def collated_latest_key(self, symbol):
        return f"test:collated:{symbol}"

    async def read_microstructure_events(self, venue, symbol, *, start="-", end="+", count=None):
        payloads = []
        ts = 1_700_000_000_000
        for k in range(40):
            quote = {
                "schema_version": 1, "symbol": "BTCUSDT", "venue": "spot",
                "update_id": k + 1, "exchange_ts_ms": ts + k * 10_000,
                "received_ts_ms": ts + k * 10_000,
                "bid_price": "100", "bid_qty": "10",
                "ask_price": "101", "ask_qty": "20",
            }
            payloads.append({
                "schema_version": 1, "event_type": "best_quote_transition",
                "source_quality": "exact_feed",
                "contribution": "5" if k % 2 == 0 else "-3",
                "previous": quote, "current": quote,
            })
        return payloads

    async def read_latest_inference_artifact(self, symbol, venue):
        return None

    async def read_latest_canonical_output(self, symbol, venue):
        return None

    async def publish_inference_artifact(self, artifact):
        self.published.append(artifact)
        return "stream-id"

    async def publish_canonical_output(self, output):
        self.published.append(output)
        return "stream-id"


class _FakePostgres:
    def __init__(self):
        self.inserted: list[Any] = []
        self.updated: list[Any] = []

    async def read_inference_artifact(self, symbol, artifact_id=None):
        return None

    async def insert_inference_artifact(self, artifact):
        self.inserted.append(artifact)
        return True

    async def read_canonical_output(self, symbol=None, run_id=None,
                                    venue=None):
        return None

    async def read_recent_canonical_outputs(self, symbol, *, venue=None, limit=8):
        return []

    async def insert_canonical_output(self, output):
        self.inserted.append(output)
        return True

    async def update_canonical_output(self, output):
        self.updated.append(output)
        return True

    async def close(self):
        return None


class _FakeMemory:
    def __init__(self):
        self.recalled_content = "prior conclusions block"
        self.remembered: list[tuple] = []
        self.postgres_close_called = False

    async def recall(self, session_id, *, query=None, limit=8, **kwargs):
        return []

    @staticmethod
    def render_context_block(memories, *, budget=3000):
        return "## Recalled session memory\n- [observation#abc] prior conclusion"

    async def remember(self, session_id, kind, content, **kwargs):
        self.remembered.append((kind, content, kwargs))
        return type("M", (), {"memory_id": "mem-1", "kind": kind})()

    async def close(self):
        self.postgres_close_called = True


class _FakeLLM:
    """Scripted narration LLM: returns queued responses, counts calls.

    Mirrors the NOOA unified-LLM surface the engine calls: an async
    ``.acall(...)`` returning a response whose ``.raw_response.choices[0].message.content``
    is the scripted text.
    """

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def acall(self, messages, max_tokens=None):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        if self.responses:
            content = self.responses.pop(0)
        else:
            raise AssertionError("LLM called more times than scripted")
        return type("R", (), {"raw_response": type(
            "Raw", (), {"choices": [type(
                "C", (), {"message": type(
                    "Msg", (), {"content": content})()})()]})()})()


def _good_narration(with_tools: bool = False) -> str:
    payload: dict[str, Any] = {
        "summary": "Beta is positive with adequate fit quality.",
        "evidence": [{"path": "deterministic_state.microstructure_evidence."
                               "price_impact_fit.beta",
                      "value": "0.001", "interpretation": "positive impact",
                      "metric_name": "beta"}],
        "confidence": "medium",
        "limitations": ["provisional status"],
        "model_separation": "nu*OFI is heteroskedastic; never merged.",
    }
    if with_tools:
        payload["tool_calls"] = [
            {"name": "ns.read",
             "args": {"symbol": "BTCUSDT", "venue": "spot", "namespace": "micro.status"}},
        ]
    return json.dumps(payload)


def _track_tools(*names, hypothesis_id=None):
    """Hard-track turn payloads: reasoning-position tool calls.

    Assembly / interpretation / hypothesis tools walk the three forced
    reasoning positions in order; the hypothesis test carries a
    pre-registered id (testable H0 is formed in position 3 only).
    """
    calls = []
    for name in names:
        args: dict[str, Any] = {"symbol": "BTCUSDT", "venue": "spot"}
        if name.startswith("ns.read:"):
            tool, namespace = name.split(":", 1)
            args["namespace"] = namespace
            name = tool
        if name == "calc.hypothesis.test":
            args.update({"hypothesis_id": hypothesis_id or "H-track",
                         "horizon_ms": 5000, "m_tests": 1})
        if name == "calc.forward.scenario":
            args.update({"horizon_ms": 5000,
                         "targets": ["101.50"], "invalidations": ["99.50"]})
        calls.append({"name": name, "args": args})
    return _staged_narration("P5", tools=calls)


_TRACK_ASSEMBLE = ("calc.ofi.intervals", "calc.depth.average",
                   "calc.forward.join")
_TRACK_INTERPRET = ("calc.forward.fit", "calc.forward.distribution",
                    "calc.decay.report")
# 2b proof turn (pass-ceiling split): the multivariate primary truth is
# earned on its own interpret pass — never packed early, never seeded.
_TRACK_FORECAST = ("calc.forward.forecast",)
_TRACK_HYPOTHESIZE = ("calc.hypothesis.test",)
_TRACK_DISCIPLINE = ("calc.discipline.audit",)


def _collapse_turn() -> str:
    """Valid COLLAPSE object turn for the synthesis stage (output entry)."""
    return json.dumps({
        "readings": [
            {"vector": "verdict", "path": "ledger.observation.verdict-basis",
             "value": "H0", "meaning": "weighed choice is H0"},
            {"vector": "base", "path": "calc.ofi.intervals → ofi",
             "value": "12.5", "meaning": "sustained one-sided flow"},
            {"vector": "chain", "path": "calc.forward.fit → data.status",
             "value": "validated", "meaning": "fit usable"},
            {"vector": "proof", "path": "calc.forward.distribution → data.expected_delta",
             "value": "0.5", "meaning": "positive drift"},
            {"vector": "frame", "path": "deterministic_state.task_directive",
             "value": "general", "meaning": "autonomous read"},
            {"vector": "directive", "path": "deterministic_state.task_directive",
             "value": "general", "meaning": "no targets bound"},
            {"vector": "gate", "path": "deterministic_state.gate",
             "value": "provisional", "meaning": "held diagnostic"},
        ],
        "contradictions": [],
        "direction": "flow-backed drift with unmanaged tape risk",
    })


_STAGED_SUMMARY = (
    "OFI tape is usable with 40 exact_feed intervals and no sequence gaps, so the "
    "P1 verdict holds. Average depth is stable across the window, giving a clean P2 "
    "observation set with beta positive and moderate explanatory power. Market correlation "
    "confirms taker flow aligns with the OFI sign, which is why this regime persists now: "
    "steady passive depth plus one-sided initiation."
)


def _staged_narration(phase: str, tools: list[dict] | None = None, *, final: bool = False) -> str:
    """One staged-protocol turn: declared phase, substantive summary, H0, triple-root evidence."""
    evidence = [
        {"path": "deterministic_state.microstructure_evidence.price_impact_fit.beta",
         "value": "0.001", "interpretation": "positive impact", "metric_name": "beta"},
        {"path": "calc.ofi.intervals → ofi",
         "value": "12.5", "interpretation": "sustained one-sided flow", "metric_name": "ofi"},
        {"path": "calc.price.delta → route_a_direct.delta_ticks",
         "value": "+0.53", "interpretation": "derived move with band", "metric_name": "delta_ticks"},
    ] if final else []
    payload: dict[str, Any] = {
        "phase": "P6" if final else phase,
        "summary": _STAGED_SUMMARY if final else f"Advancing {phase}: requesting validation tools.",
        "evidence": evidence,
        "confidence": "medium" if final else None,
        "limitations": ["synthetic window"] if final else None,
        "model_separation": "nu*OFI is heteroskedastic; never merged." if final else None,
        "hypothesis": {
            "H0": "beta > 0 per OFI block (derived empirical model)",
            "H1": "beta <= 0 (flow no longer moves price)",
            "evidence_refs": ["calc.ofi.intervals", "calc.depth.average"],
        } if final else None,
        # Adjudication vector (validation GATE): weighed on the fit truth,
        # chosen = argmax (H0 medium outranks H1 low), values echoed live
        # by the agent — fixtures cite paths only, values stay null.
        "hypothesis_probabilities": {
            "H0": {"probability": "medium", "p": None,
                   "basis_path": "calc.forward.fit → data.status"},
            "H1": {"probability": "low", "p": None,
                   "basis_path": "calc.forward.fit → data.status"},
            "chosen": "H0", "tiebreak": None,
        } if final else None,
        "tool_calls": tools if tools is not None else [],
    }
    return json.dumps(payload)


def _engine(*, llm_responses: list[str], capture_state: str = "running") -> tuple[
    InferenceEngine, _FakeStore, _FakePostgres, _FakeMemory,
]:
    store = _FakeStore(capture_state=capture_state)
    postgres = _FakePostgres()
    memory = _FakeMemory()
    engine = InferenceEngine(
        store, postgres, memory, _FakeLLM(llm_responses),
        symbol="BTCUSDT", venue="spot",
    )
    return engine, store, postgres, memory


def _wake():
    from market_service.runtime.contracts import WakeEnvelope

    return WakeEnvelope.create(
        symbol="BTCUSDT", venue="spot", trigger_source="watcher",
        predicates_fired={"cold_start": {}},
        counter_snapshot={}, high_water={},
    )


# Agent-first fetch turn shared by cycle-driving tests: the agent pulls
# the two gate reads itself; the floor has nothing left to fill.
_FETCH_TURN = _staged_narration("P1", tools=[
    {"name": "ns.read", "args": {"namespace": "micro.status"}},
    {"name": "micro.fit_beta", "args": {}},
])


class EngineCycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_staged_cycle_covers_phases_and_finalizes(self):
        engine, store, postgres, memory = _engine(llm_responses=[
            _FETCH_TURN,
            _staged_narration("P1", tools=[
                {"name": "calc.ofi.intervals", "args": {"symbol": "BTCUSDT", "venue": "spot"}},
                {"name": "ns.read", "args": {"symbol": "BTCUSDT", "venue": "spot", "namespace": "micro.ofi"}},
            ]),
            _staged_narration("P2", tools=[
                {"name": "calc.depth.average", "args": {"symbol": "BTCUSDT", "venue": "spot"}},
                {"name": "ns.read", "args": {"symbol": "BTCUSDT", "venue": "spot", "namespace": "derivatives.latest"}},
            ]),
            _staged_narration("P5", tools=[
                {"name": "calc.price.delta", "args": {"symbol": "BTCUSDT", "venue": "spot", "ofi": "10"}},
            ]),
            _staged_narration("P6", final=True),
            # Hard track: three forced reasoning positions, then close.
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            _staged_narration("P6", final=True),
            # Validation rejects on the missing discipline audit; the
            # bounded repair pulls it, then the final passes.
            _track_tools(*_TRACK_DISCIPLINE),

            _staged_narration("P6", final=True),
        ])
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["llm_calls"], 12)
        self.assertTrue(meta["tool_round"])
        self.assertEqual(meta["repairs"], 1)
        self.assertTrue(meta["final_validation"]["passed"], meta["final_validation"])
        for phase in ("P1", "P2", "P3", "P5", "P6"):
            self.assertTrue(meta["phase_coverage"][phase], phase)
        self.assertEqual(artifact.status, "provisional")
        self.assertIsNotNone(artifact.interpretation)
        self.assertIn("forward fit", artifact.interpretation["summary"])
        self.assertIn("engine verdict is inconclusive", artifact.interpretation["summary"])
        # capability_log: wake + capture + fit + tool round
        capabilities = [entry["capability"] for entry in artifact.run_record["capability_log"]]
        self.assertIn("engine.wake", capabilities)
        self.assertIn("ns.read", capabilities)
        self.assertIn("fitting.assemble_evidence", capabilities)
        # Canonical placement: durable insert + live projection, then the
        # post-SETTLE row refresh + its projection; Redis is never published
        # before the durable insert.
        self.assertEqual(len(postgres.inserted), 1)
        self.assertEqual(len(store.published), 2)
        assert store.published[0].run_record["deterministic_state"]["terminal"] == "pending_settlement"
        # Memory proposal accepted and written
        # Retirement: the ENGINE no longer disposes memory. An observation
        # only lands if the agent called the memory.remember tool — which this
        # scripted walk never does, so nothing is written by the engine.
        self.assertEqual(memory.remembered, [])

    async def test_thin_tape_no_early_exit(self):
        # Phase R7 (DATA gate removed): thin tape no longer refuses the
        # cycle pre-receipt. The cycle runs its full staged path —
        # comprehension (1 assessment-less pass), plan-bound acquisition
        # (forecast at the plan cadence), then evidence narration. The
        # single LLM response is consumed by narrate#1; the artifact is
        # provisional, not a gate terminal.
        engine, store, postgres, memory = _engine(
            llm_responses=[_FETCH_TURN], capture_state="starting",
        )
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["llm_calls"], 1)
        self.assertEqual(meta["terminal"], "narration_failed")
        self.assertEqual(artifact.status, "provisional")
        self.assertIsNone(artifact.interpretation)
        # The gate key stays but carries no refusal — the deterministic
        # plane owns tape quality via per-tool refusals now.
        self.assertEqual((artifact.run_record["deterministic_state"].get("gate") or {}).get("status"),
                         "provisional")

    async def test_task_directive_persists_on_narration_failed_cycle(self):
        # Phase R7 (gate removed): there is no gate-refused early exit — the
        # directive persists on EVERY cycle shape. On a transport-failed
        # narration the degraded artifact still carries the task, and the
        # wake capability detail names it (zero LLM successes).
        engine, _s, _p, _m = _engine(llm_responses=[])
        task = "is short-term sell pressure exhausting on BTCUSDT?"
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task=task)
        self.assertEqual(meta["llm_calls"], 0)
        self.assertEqual(meta["terminal"], "narration_failed")
        self.assertEqual(artifact.run_record["deterministic_state"].get("task"), task)
        wake_detail = artifact.run_record["capability_log"][0]["detail"]
        self.assertEqual(wake_detail["task"], task[:200])
        # Manual wake carries the task preview on its predicates.
        wake, _ = await engine.acquire_manual_wake(task=task)
        self.assertEqual(
            wake.predicates_fired["manual"], {"task_preview": task[:200]})

    async def test_scenario_directive_persists_on_narration_failed_cycle(self):
        # Phase R7: scenario echoes into state/detail with zero LLM
        # successes; absent scenario leaves no keys behind (parity).
        engine, _s, _p, _m = _engine(llm_responses=[])
        scenario = {"target_price": "245.30", "horizon": "1h"}
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="can price hit 245.30?",
            scenario=scenario)
        self.assertEqual(meta["llm_calls"], 0)
        self.assertEqual(meta["scenario"], scenario)
        self.assertEqual(artifact.run_record["deterministic_state"].get("scenario"), scenario)
        self.assertEqual(
            artifact.run_record["capability_log"][0]["detail"]["scenario"], scenario)
        plain_engine, _s2, _p2, _m2 = _engine(llm_responses=[])
        plain, _ = await plain_engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertIsNone(plain.run_record["deterministic_state"].get("scenario"))

    async def test_thin_final_triggers_repair_then_finalizes(self):
        # narrate#1 finalizes with zero validation → the hard track still
        # forces three reasoning positions, then the bounded repair path
        # (VALIDATION_RETRY_PASSES = 2): the thin final (no H0) cannot pass
        # either gate and every repair budget turn is spent before terminal.
        engine, _s, _p, _m = _engine(llm_responses=[
            _FETCH_TURN,
            _good_narration(),  # thin, no tools → evidence breaks at once
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            _good_narration(),  # thin close, still no H0
            _track_tools(*_TRACK_DISCIPLINE),  # repair #1 pulls the audit
            _good_narration(),  # repair #1 followup close
            _good_narration(),  # repair #2 close (budget 2 since 2026-09-27)
        ])
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["llm_calls"], 10)
        self.assertEqual(meta["repairs"], 2)
        self.assertFalse(meta["final_validation"]["passed"])
        self.assertEqual(meta["terminal"], "validation_failed")
        self.assertIsNone(artifact.interpretation)

    async def test_scenario_verdict_without_agent_hypothesis(self):
        # Live-proven shape: budget spent, agent formed no H0/H1, scenario
        # given. The verdict must still come from the deterministic tool
        # payload (here: never evaluated) — never the generic fallback.
        final = {
            "phase": "P6", "tool_calls": [],
            "summary": "x" * 250,
            "evidence": [
                {"path": "calc.price.delta → route_a_direct.delta_ticks",
                 "value": "0.02", "interpretation": "derived ΔP"},
                {"path": "calc.scenario.evaluate → exceedance",
                 "value": "none", "interpretation": "tool never called"},
            ],
            "confidence": "low", "limitations": ["thin tape"],
            "model_separation": "beta and c/lambda read separately",
            "hypothesis": None,
            "scenario": {
                "target_price": "100.50", "horizon": "15m", "direction": "up",
                "required_ofi": "50000", "exceedance": "0",
                "fit_status": "provisional", "n_windows_usable": 61,
                "probability": "low", "verdict": "not_reachable",
                "rationale": ("required flow far outside the observed regime on a "
                                "provisional fit over 61 usable windows; r2 0.04"),
            },
        }
        engine, _s, _p, _m = _engine(llm_responses=[
            _staged_narration("P1", tools=[
                {"name": "calc.ofi.intervals", "args": {}},
            ]),
            _staged_narration("P2", tools=[
                {"name": "calc.depth.average", "args": {}},
                {"name": "ns.read", "args": {"namespace": "derivatives.latest"}},
            ]),
            _staged_narration("P5", tools=[
                {"name": "calc.price.delta", "args": {"ofi": "10"}},
            ]),
            # Hard track walks its three positions before the finals below.
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            json.dumps(final),
            json.dumps(final),
            json.dumps(final),
            json.dumps(final),
            json.dumps(final),
            json.dumps(final),
            json.dumps(final),  # spare: forecast proof pass added one reasoning turn
        ])
        scenario = {"target_price": "100.50", "horizon": "15m"}
        artifact, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, scenario=scenario)
        # The forward-scenario link was never executed in its legal home.
        # Validation reports the structural miss without futile prose turns.
        self.assertEqual(meta["llm_calls"], 11)
        self.assertEqual(meta["repairs"], 0)
        self.assertFalse(meta["final_validation"]["passed"])
        self.assertEqual(meta["terminal"], "validation_failed")
        self.assertIsNone(artifact.interpretation)
        self.assertIsNone(artifact.hypothesis_verdict)

    async def test_narration_failure_produces_degraded_artifact(self):
        # LLM raises on the first call → degraded artifact, NULL interpretation,
        # deterministic state preserved (comprehension plane: directive,
        # plan, receipt), PG+Redis persisted.
        engine, store, postgres, _m = _engine(llm_responses=[])

        async def _boom(messages, max_tokens=None):
            raise RuntimeError("gateway down")

        engine.llm.acall = _boom  # type: ignore[union-attr]
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["llm_calls"], 0)
        self.assertIsNone(artifact.interpretation)
        self.assertTrue(any(
            e.get("source") == "narration" for e in artifact.run_record["errors"]
        ))
        # Phase R7: the comprehension plane owns the deterministic state —
        # the receipt survives the narration failure.
        self.assertIsNotNone(artifact.run_record["deterministic_state"].get("understanding_receipt"))
        self.assertIsNotNone(artifact.run_record["deterministic_state"].get("task_directive"))
        self.assertEqual(len(postgres.inserted), 1)

    async def test_unparseable_narration_is_degraded_not_fatal(self):
        engine, _s, postgres, _m = _engine(llm_responses=["no json here at all",
                                                          "no json here at all"])
        artifact, _meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertIsNone(artifact.interpretation)
        self.assertTrue(any(
            "narration_parse_failed" in (e.get("error") or "")
            for e in artifact.run_record["errors"]
        ))
        self.assertEqual(len(postgres.inserted), 1)

    async def test_tool_call_budget_capped_at_three(self):
        narration = json.dumps({
            "summary": "s",
            "evidence": [],
            "confidence": "low",
            "limitations": [],
            "model_separation": "m",
            "tool_calls": [
                {"name": "ns.read", "args": {"namespace": "micro.status"}},
                {"name": "ns.read", "args": {"namespace": "micro.ofi"}},
                {"name": "ns.read", "args": {"namespace": "micro.evidence"}},
                {"name": "ns.read", "args": {"namespace": "micro.events"}},  # 4th → must be ignored
            ],
        })
        engine, _s, _p, _m = _engine(llm_responses=[
            _FETCH_TURN,
            narration,
            _staged_narration("P3", tools=[
                {"name": "ns.read", "args": {"namespace": "derivatives.latest"}},
                {"name": "calc.price.delta", "args": {"ofi": "5"}},
            ]),
            # Hard track walks its three positions before closing.
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            _staged_narration("P6", final=True),
            _track_tools(*_TRACK_DISCIPLINE),

            _staged_narration("P6", final=True),
        ])
        _artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        # GATHER phase contributes exactly one ns.read dispatch; the
        # tool round contributes status + ofi + evidence (the
        # 4th requested call, micro.events, must be dropped by the cap).
        tool_round_entries = [
            e for e in _artifact.run_record["capability_log"]
            if e["capability"] == "ns.read"
        ]
        self.assertEqual(len(tool_round_entries), 5)  # 1 gather + 3 capped round + 1 P3
        # The capped-out 4th call never dispatched: no micro.events read.
        self.assertFalse(any(
            e.get("scope", {}).get("namespace") == "micro.events"
            for e in tool_round_entries
        ))
        self.assertTrue(meta["final_validation"]["passed"], meta["final_validation"])

    async def test_budget_limited_narrate2_even_when_tool_called(self):
        # narrate#1 requests tools, narrate#2 output is unparseable.  The
        # runtime preserves the failure terminal and intentionally does not
        # claim a composed interpretation.
        engine, _s, _p, _m = _engine(llm_responses=[
            _FETCH_TURN,
            _good_narration(with_tools=True),
            "unparseable",
        ])
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["llm_calls"], 3)
        self.assertIsNone(artifact.interpretation)
        self.assertEqual(meta["terminal"], "parse_failed")
        self.assertFalse(meta["final_validation"]["passed"])
        self.assertEqual(meta["repairs"], 0)


class SessionIdTests(unittest.TestCase):
    """The engine's session id must be a real UUID (durable stores cast it)
    and stable per (symbol, venue) so the memory plane stays coherent."""

    def test_stable_uuid_for_same_scope(self):
        import uuid as _uuid

        e1 = InferenceEngine(_FakeStore(), _FakePostgres(), None, None,
                             symbol="BTCUSDT", venue="spot")
        e2 = InferenceEngine(_FakeStore(), _FakePostgres(), None, None,
                             symbol="BTCUSDT", venue="spot")
        self.assertEqual(e1.session_id, e2.session_id)
        _uuid.UUID(e1.session_id)  # must be a real UUID (Pg casts it)

    def test_explicit_session_id_wins(self):
        engine = InferenceEngine(_FakeStore(), _FakePostgres(), None, None,
                                 symbol="BTCUSDT", venue="spot",
                                 session_id="00000000-0000-0000-0000-000000000001")
        self.assertEqual(engine.session_id, "00000000-0000-0000-0000-000000000001")


class NarrationCallTests(unittest.IsolatedAsyncioTestCase):
    """Reasoning-aware narration: parsed content first, reasoning fallback,
    and a reasoning-sized token budget."""

    async def test_call_llm_uses_parsed_content_first(self):
        class _Plain:
            async def acall(self, messages, max_tokens=None):
                class R:
                    content = '{"summary": "ok"}'
                    reasoning = None
                    raw_response = None
                return R()

        engine = InferenceEngine(_FakeStore(), _FakePostgres(), None, _Plain(),
                                 symbol="BTCUSDT", venue="spot")
        raw = await engine._call_llm("prompt")
        self.assertIn('"summary": "ok"', raw)

    async def test_call_llm_falls_back_to_reasoning_when_content_empty(self):
        class _Reasoning:
            async def acall(self, messages, max_tokens=None):
                class R:
                    content = ""
                    reasoning = '{"summary": "from reasoning"}'
                    raw_response = None
                return R()

        engine = InferenceEngine(_FakeStore(), _FakePostgres(), None, _Reasoning(),
                                 symbol="BTCUSDT", venue="spot")
        raw = await engine._call_llm("prompt")
        self.assertIn("from reasoning", raw)

    async def test_narration_budget_is_reasoning_sized(self):
        from market_service.nooa_harness.engine import _narration_max_tokens

        self.assertGreaterEqual(_narration_max_tokens(), 8_000)
        with patch.dict(os.environ, {"NOOA_MODEL_MAX_TOKENS": "6000"}):
            self.assertEqual(_narration_max_tokens(), 6000)


class ExtractJsonTests(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(_extract_json_object('{"a": 1}'), {"a": 1})

    def test_fenced_json(self):
        self.assertEqual(_extract_json_object('```json\n{"a": 1}\n```'), {"a": 1})

    def test_embedded_json(self):
        self.assertEqual(
            _extract_json_object('Reasoning here {"a": {"b": 2}} trailing'),
            {"a": {"b": 2}},
        )

    def test_none_when_no_json(self):
        self.assertIsNone(_extract_json_object("no objects"))


class RunnerOnceTests(unittest.IsolatedAsyncioTestCase):
    """run_inference_once: direct envelope path, manual force + task,
    and the no-wake (nothing fabricated) path."""

    async def test_event_driven_envelope_runs_cycle_directly(self):
        from market_service.nooa_harness.inference_runner import run_inference_once
        from market_service.runtime.contracts import WakeEnvelope

        envelope = WakeEnvelope.create(
            symbol="BTCUSDT", venue="spot", trigger_source="manual",
            predicates_fired={"manual": {}},
            counter_snapshot={"event_stream_len": 3_000},
            high_water={"events_total": 1_000},
        )
        # Inject the envelope -> run_cycle directly; no worker, no stream.
        async def _fake_dispatch(_env):
            return {"dispatched": True, "wake_id": _env.wake_id}

        # run_inference_once builds a real engine from Settings (may fail in
        # test env w/o REDIS). Instead assert the runner's branching logic:
        # envelope path never touches acquire_manual_wake.
        import market_service.nooa_harness.inference_runner as runner

        # run_inference_once(envelope=...) dispatches straight to run_cycle;
        # verify the runner carries no wake-plane machinery.
        import inspect
        src = inspect.getsource(runner.run_inference_once)
        self.assertIn("envelope", src)
        self.assertNotIn("acquire_wake", src)
        self.assertNotIn("read_pending_wakes", src)
        self.assertNotIn("coalesce_wakes", src)
        self.assertNotIn("evaluate_triggers", src)
        self.assertNotIn("wake_worker", src)
        runner_src = inspect.getsource(runner)
        self.assertNotIn("run_inference_loop", runner_src)
        self.assertNotIn("WakeSupervisor", runner_src)

    async def test_manual_force_path_uses_acquire_manual_wake(self):
        import inspect
        import market_service.nooa_harness.inference_runner as runner

        src = inspect.getsource(runner.run_inference_once)
        self.assertIn("acquire_manual_wake", src)
        self.assertNotIn("read_pending_wakes", src)


class FinalValidationTests(unittest.TestCase):
    def _ev(self, path: str) -> dict:
        return {"path": path, "value": "1", "interpretation": f"{path} shows the fitted state"}
    def test_empty_coverage_fails_with_all_phases_missing(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"summary": "x", "evidence": [], "hypothesis": None},
            {p: set() for p in ("P1", "P2", "P3", "P4", "P5")},
        )
        self.assertFalse(passed)
        self.assertGreaterEqual(len(missing), 4)

    def test_complete_turn_passes(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"phase": "P6",
             "summary": _STAGED_SUMMARY,
             "confidence": "medium",
             "evidence": [
                 self._ev("deterministic_state.microstructure_evidence.price_impact_fit.beta"),
                 self._ev("calc.ofi.intervals → ofi"),
                 self._ev("calc.price.delta → route_a_direct.delta_ticks"),
             ],
             "hypothesis": {"H0": "beta > 0"},
             "hypothesis_probabilities": {
                 "H0": {"probability": "medium", "p": None,
                        "basis_path": "calc.forward.fit → data.status"},
                 "H1": {"probability": "low", "p": None,
                        "basis_path": "calc.forward.fit → data.status"},
                 "chosen": "H0", "tiebreak": None}},
            {"P1": {"calc.ofi.intervals"}, "P2": {"calc.depth.average"},
             "P3": {"market.derivatives"}, "P4": set(),
             "P5": {"calc.price.delta"}, "P6": {"declared"}},
            accumulated={"calc.forward.fit": {"status": "validated", "r2": "0.31"}}
        )
        self.assertTrue(passed, missing)

    def test_missing_p6_and_delta_citation_fail(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"summary": _STAGED_SUMMARY,
             "confidence": "medium",
             "evidence": [
                 self._ev("deterministic_state.a"),
                 self._ev("market.read → last_price"),
             ],
             "hypothesis": {"H0": "beta > 0"}},
            {"P1": {"x"}, "P2": {"x"}, "P3": {"x"}, "P4": set(),
             "P5": {"x"}, "P6": set()},
        )
        self.assertFalse(passed)
        self.assertTrue(any("P6" in m for m in missing))
        self.assertTrue(any("calc.price.delta" in m for m in missing))

    def test_deterministic_only_evidence_fails(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"summary": _STAGED_SUMMARY,
             "confidence": "medium",
             "evidence": [
                 self._ev("deterministic_state.a"),
                 self._ev("deterministic_state.b"),
             ],
             "hypothesis": {"H0": "beta > 0"}},
            {"P1": {"x"}, "P2": {"x"}, "P3": {"x"}, "P4": set(),
             "P5": {"x"}, "P6": {"declared"}},
        )
        self.assertFalse(passed)
        self.assertTrue(any("fresh tool result" in m for m in missing))

    def test_confidence_blend_coerces_conservatively(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"phase": "P6",
             "summary": _STAGED_SUMMARY,
             "confidence": "low-medium",
             "evidence": [
                 self._ev("deterministic_state.microstructure_evidence.price_impact_fit.beta"),
                 self._ev("calc.ofi.intervals → ofi"),
                 self._ev("calc.price.delta → route_a_direct.delta_ticks"),
             ],
             "hypothesis": {"H0": "beta > 0"},
             "hypothesis_probabilities": {
                 "H0": {"probability": "medium", "p": None,
                        "basis_path": "calc.forward.fit → data.status"},
                 "H1": {"probability": "low", "p": None,
                        "basis_path": "calc.forward.fit → data.status"},
                 "chosen": "H0", "tiebreak": None}},
            {"P1": {"calc.ofi.intervals"}, "P2": {"calc.depth.average"},
             "P3": {"market.derivatives"}, "P4": set(),
             "P5": {"calc.price.delta"}, "P6": {"declared"}},
            accumulated={"calc.forward.fit": {"status": "validated", "r2": "0.31"}}
        )
        # low-medium normalizes conservatively to low, so it PASSES validation
        # but the persisted artifact must store the coerced enum, never the blend.
        # Here we assert the validator accepts via coercion path...
        # Actually strict gate: blends are accepted (coerced), garbage is rejected.
        self.assertTrue(passed, missing)
        from market_service.runtime.contracts import normalize_confidence
        self.assertEqual(normalize_confidence("low-medium"), "low")
        self.assertEqual(normalize_confidence("moderate"), "medium")
        self.assertIsNone(normalize_confidence("ultra"))

    def test_confidence_garbage_fails(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"phase": "P6",
             "summary": _STAGED_SUMMARY,
             "confidence": "ultra-high",
             "evidence": [
                 self._ev("deterministic_state.microstructure_evidence.price_impact_fit.beta"),
                 self._ev("calc.ofi.intervals → ofi"),
                 self._ev("calc.price.delta → route_a_direct.delta_ticks"),
             ],
             "hypothesis": {"H0": "beta > 0"}},
            {"P1": {"calc.ofi.intervals"}, "P2": {"calc.depth.average"},
             "P3": {"market.derivatives"}, "P4": set(),
             "P5": {"calc.price.delta"}, "P6": {"declared"}},
        )
        self.assertFalse(passed)
        self.assertTrue(any("confidence" in m for m in missing))

    def test_missing_interpretation_fails(self):
        from market_service.nooa_harness.engine import _validate_final_turn

        passed, missing = _validate_final_turn(
            {"phase": "P6",
             "summary": _STAGED_SUMMARY,
             "confidence": "medium",
             "evidence": [
                 {"path": "deterministic_state.a", "value": "1", "interpretation": ""},
                 self._ev("calc.price.delta → route_a_direct.delta_ticks"),
                 self._ev("calc.ofi.intervals → ofi"),
             ],
             "hypothesis": {"H0": "beta > 0"}},
            {"P1": {"calc.ofi.intervals"}, "P2": {"calc.depth.average"},
             "P3": {"market.derivatives"}, "P4": set(),
             "P5": {"calc.price.delta"}, "P6": {"declared"}},
        )
        self.assertFalse(passed)
        self.assertTrue(any("interpretation" in m for m in missing))


class ToolErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_error_never_kills_cycle(self):
        # derivatives.latest has its cache knocked out → error payload,
        # cycle continues; coverage still completes via the other tools
        # and final passes.
        engine, store, _p, _m = _engine(llm_responses=[
            _FETCH_TURN,
            _staged_narration("P1", tools=[
                {"name": "ns.read", "args": {"namespace": "substrate.tape"}},
                {"name": "calc.ofi.intervals", "args": {}},
            ]),
            _staged_narration("P2", tools=[
                {"name": "calc.depth.average", "args": {}},
                {"name": "calc.price.delta", "args": {"ofi": "5"}},
                {"name": "ns.read", "args": {"namespace": "derivatives.latest"}},
            ]),
            # Hard track walks its three positions before closing.
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            _staged_narration("P6", final=True),
            _track_tools(*_TRACK_DISCIPLINE),

            _staged_narration("P6", final=True),
        ])

        async def _outage(symbol):
            raise RuntimeError("derivatives cache down")

        store.read_derivative_evidence = _outage  # type: ignore[method-assign]
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertTrue(meta["final_validation"]["passed"], meta["final_validation"])
        # The outage surfaces as a structured ns.read error finding (never
        # an exception): the agent sees WHICH namespace read failed and why.
        self.assertTrue(any(
            e.get("capability") == "ns.read" and e.get("result") == "error"
            for e in artifact.run_record["capability_log"]
        ))
        self.assertIsNotNone(artifact.interpretation)


class StructuredCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_output_model_content_serialized(self):
        from market_service.nooa_harness.engine import NarrationTurn

        class _Structured:
            async def acall(self, messages, output_model=None, max_tokens=None):
                class R:
                    content = NarrationTurn(phase="P5", summary="structured ok")
                    reasoning = None
                    raw_response = None
                return R()

        engine = InferenceEngine(_FakeStore(), _FakePostgres(), None, _Structured(),
                                 symbol="BTCUSDT", venue="spot")
        raw = await engine._call_llm("prompt")
        self.assertIn('"phase": "P5"', raw)


class CoerceTurnKeyTests(unittest.TestCase):
    """Raw-JSON fallbacks emit key 'tool' — accept it, 'name' wins."""
    def test_tool_key_coerced(self):
        from market_service.nooa_harness.engine import _coerce_turn
        out = _coerce_turn({"phase": "P1", "tool_calls": [
            {"tool": "calc.ofi.intervals", "args": {}}]})
        self.assertEqual(out["tool_calls"], [
            {"name": "calc.ofi.intervals", "args": {}}])

    def test_name_wins_on_conflict(self):
        from market_service.nooa_harness.engine import _coerce_turn
        out = _coerce_turn({"phase": "P1", "tool_calls": [
            {"name": "micro.events", "tool": "calc.ofi.intervals", "args": {}}]})
        self.assertEqual(out["tool_calls"][0]["name"], "micro.events")

    def test_neither_key_dropped(self):
        from market_service.nooa_harness.engine import _coerce_turn
        out = _coerce_turn({"phase": "P1", "tool_calls": [
            {"args": {}}, "nope"]})
        self.assertEqual(out["tool_calls"], [])


class ToolKeyEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_keyed_calls_cover_phases(self):
        # Regression for the live 8-turn burn: every model call keyed 'tool'.
        def _toolkey(phase, tools=None, *, final=False):
            import json as _json
            payload = _json.loads(_staged_narration(phase, tools=[], final=final))
            payload["tool_calls"] = [{"tool": c["name"], "args": c.get("args", {})}
                                      for c in (tools or [])]
            return _json.dumps(payload)

        def _trackkey(*names, hypothesis_id=None):
            import json as _json
            payload = _json.loads(
                _track_tools(*names, hypothesis_id=hypothesis_id))
            payload["tool_calls"] = [{"tool": c["name"],
                                        "args": c.get("args", {})}
                                      for c in payload["tool_calls"]]
            return _json.dumps(payload)
        engine, _s, _p, _m = _engine(llm_responses=[
            _toolkey("P1", tools=[
                {"name": "calc.ofi.intervals", "args": {}},
            ]),
            _toolkey("P2", tools=[
                {"name": "calc.depth.average", "args": {}},
                {"name": "ns.read", "args": {"namespace": "derivatives.latest"}},
            ]),
            _toolkey("P5", tools=[
                {"name": "calc.price.delta", "args": {"ofi": "5"}},
            ]),
            # Hard track walks its three positions before closing
            # (keyed calls coerce identically inside positions).
            _trackkey(*_TRACK_ASSEMBLE),
            _trackkey(*_TRACK_INTERPRET),
            _trackkey(*_TRACK_FORECAST),
            _trackkey(*_TRACK_HYPOTHESIZE),
            _toolkey("P6", final=True),
            _trackkey(*_TRACK_DISCIPLINE),
            _toolkey("P6", final=True),
        ])
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertTrue(meta["final_validation"]["passed"],
                        meta["final_validation"])
        self.assertNotIn("tool.unknown",
                         [str(e.get("capability")) for e in artifact.run_record["capability_log"]])


class P3PromptContractTests(unittest.TestCase):
    """Pin the tooling-base prompt contract: ns.read is the P3 evidence,
    workers are never invoked by the agent, freshness/dormant findings discipline.

    The agent is a consumer of worker state: it reads namespaces, never
    fires workers. An empty or unreachable read is a finding, and age_ms is
    judged against each read's own cadence.
    """
    def test_p3_guidance_teaches_ns_read(self):
        from market_service.nooa_harness.engine import _PHASE_GUIDANCE
        p3 = _PHASE_GUIDANCE["P3"]
        self.assertIn("ns.read", p3)
        self.assertIn("one namespace per call", p3)
        self.assertIn("never invokes", p3)
        self.assertIn("age_ms", p3)
        self.assertIn("FINDING", p3)

    def test_p3_guidance_teaches_cadence_relative_freshness(self):
        """One global staleness threshold mislabels the slow workers."""
        from market_service.nooa_harness.engine import _PHASE_GUIDANCE
        p3 = _PHASE_GUIDANCE["P3"]
        self.assertIn("cadence", p3.lower())
        # Constraint without the rotting per-worker table: cadence is read
        # off each projection, never one global threshold.
        self.assertIn("global threshold", p3)
        self.assertNotIn("migration", p3)
        self.assertNotIn("900s", p3)

    def test_p3_guidance_makes_an_unreachable_plane_a_finding(self):
        from market_service.nooa_harness.engine import _PHASE_GUIDANCE
        p3 = _PHASE_GUIDANCE["P3"]
        self.assertIn("unreachable", p3.lower())

    def test_system_prompt_frames_reads_as_consumer_only(self):
        """Worker state is read, never invoked, by the agent."""
        from market_service.nooa_harness.engine.kb import tool_window_for
        self.assertIn("never invoked", tool_window_for("context").lower())
        self.assertIn("age_ms", tool_window_for("context").lower())

    def test_output_format_names_ns_read(self):
        from market_service.nooa_harness.engine import InferenceEngine
        fmt = InferenceEngine._output_format()
        self.assertIn("ns.read", fmt)
        self.assertNotIn("TWO-BEAT", fmt)
        self.assertNotIn("substrate.invoke", fmt)
        self.assertIn("age_ms", fmt)

    def test_loop_windows_name_no_phantom_memory_surface(self):
        """Loop prompts must name only memory surfaces that exist.

        Two real, distinct surfaces: the central engine ledger
        (engine/ledger.py — agent reads, engine writes) and the agent's own
        memory node (memory.* tools — agent writes and reads). The reasoning
        window once said a base observation "is stored to task memory", a
        surface that has never existed; the write actually lands on the
        ledger (core/reasoning.py::record_inter_stage). A prompt that names
        a third surface sends the agent looking for memory it cannot reach.
        """
        from market_service.nooa_harness.engine.kb import (
            TOOL_WINDOWS, tool_window_for,
        )
        windows = {loop: text for loop, text in TOOL_WINDOWS.items()
                   if isinstance(text, str)}
        for loop in ("context", "reasoning", "validation", "output"):
            windows.setdefault(loop, tool_window_for(loop))
        for loop, text in windows.items():
            lowered = text.lower()
            self.assertNotIn("task memory", lowered,
                             f"{loop} window names a phantom memory surface")
            self.assertNotIn("episodic memory node", lowered,
                             f"{loop} window names the store, not the agent "
                             "surface the agent actually calls")

    def test_agent_memory_is_the_only_agent_writable_surface(self):
        """memory.* is the sole persistence write in the tool registry."""
        from market_service.nooa_harness.inference.tooling.registry import (
            TOOL_NAMES, tool_homes,
        )
        from market_service.nooa_harness.engine import gates, ledger
        # Every loop names the agent's own memory as reachable in flight.
        for tool in ("memory.remember", "memory.recall",
                     "memory.forget", "memory.stats"):
            self.assertIn(tool, TOOL_NAMES)
            homes = tool_homes(tool)
            self.assertTrue(homes, f"{tool} has no authorized home")
            self.assertGreater(
                len(homes), 1,
                f"{tool} must be reachable from more than one loop")
        # The engine's own memory is not the agent's memory: the ledger is
        # engine-authored and the agent never writes it.
        self.assertIn("the agent never writes it", ledger.__doc__)
        # A loop close is a gate verdict, never a second record type.
        self.assertIn("A loop close is a gate too", gates.__doc__)


class ControllerAuthorityTests(unittest.IsolatedAsyncioTestCase):
    """Spec docs/agentic-authority-spec.md §6 — the controller is the sole
    authority over outcome classification, scenario tri-state, refusal
    terminality, and repair steering. These tests pin the Vector-3 fix."""

    def _refusal_log(self, reason: str = "insufficient_windows: 0 usable windows") -> dict:
        from market_service.nooa_harness.inference import capability_log_entry
        return capability_log_entry(
            "calc.scenario.evaluate",
            {"symbol": "BTCUSDT", "venue": "spot"},
            "ok",
            detail={"status": "refused", "reason": reason},
        )

    def _refused_final_turn(self, *, good_citation: bool = True) -> dict:
        """A P6 final that (optionally) cites the refusal as a finding."""
        evidence = [
            {"path": "calc.price.delta → route_a_direct.delta_ticks",
             "value": "0.02", "interpretation": "derived ΔP with band"},
            {"path": "calc.ofi.intervals → ofi",
             "value": "12.5", "interpretation": "tape flow"},
        ]
        if good_citation:
            evidence.append({
                "path": "calc.scenario.evaluate → refusal",
                "value": None,
                "interpretation": "tool refused deterministically: "
                                  "insufficient windows on this tape",
            })
        return {
            "phase": "P6", "tool_calls": [],
            "summary": "x" * 250,
            "evidence": evidence,
            "confidence": "low",
            "limitations": ["thin tape"],
            "model_separation": "beta and c/lambda read separately",
            "hypothesis": {
                "H0": "target NOT reachable per deterministic refusal",
                "H1": "target reachable would require flow outside regime",
            },
            "scenario": {
                "target_price": "100.50", "horizon": "15m",
                "probability": "low", "verdict": "unevaluable",
                "rationale": "the scenario tool refused deterministically: "
                             "insufficient windows — reachability undecided "
                             "on this tape; H0 held by default",
            },
        }

    def _coverage_all(self) -> dict[str, set[str]]:
        return {
            "P1": {"calc.ofi.intervals"}, "P2": {"calc.depth.average"},
            "P3": {"market.derivatives"}, "P4": set(),
            "P5": {"calc.price.delta"}, "P6": {"declared"},
        }

    # --- validator: refusal-citation acceptance (spec test 1) ---

    def test_refused_scenario_cited_as_finding_passes(self):
        from market_service.nooa_harness.engine import (
            ScenarioEvalStatus, validate_final_turn,
        )
        passed, missing = validate_final_turn(
            self._refused_final_turn(), self._coverage_all(),
            scenario={"target_price": "100.50", "horizon": "15m"},
            scenario_status=ScenarioEvalStatus.REFUSED,
            scenario_refusal_reason="insufficient_windows: 0 usable windows",
        )
        self.assertTrue(passed, missing)

    def test_refused_scenario_with_reachable_verdict_fails(self):
        # The LLM cannot declare reachable/not_reachable without tool data.
        from market_service.nooa_harness.engine import (
            ScenarioEvalStatus, validate_final_turn,
        )
        turn = self._refused_final_turn()
        turn["scenario"]["verdict"] = "not_reachable"
        passed, missing = validate_final_turn(
            turn, self._coverage_all(),
            scenario={"target_price": "100.50", "horizon": "15m"},
            scenario_status=ScenarioEvalStatus.REFUSED,
            scenario_refusal_reason="insufficient_windows",
        )
        self.assertFalse(passed)
        self.assertTrue(any("unevaluable" in m for m in missing))

    def test_refused_scenario_without_refusal_citation_fails(self):
        from market_service.nooa_harness.engine import (
            ScenarioEvalStatus, validate_final_turn,
        )
        turn = self._refused_final_turn(good_citation=False)
        passed, missing = validate_final_turn(
            turn, self._coverage_all(),
            scenario={"target_price": "100.50", "horizon": "15m"},
            scenario_status=ScenarioEvalStatus.REFUSED,
            scenario_refusal_reason="insufficient_windows",
        )
        self.assertFalse(passed)
        self.assertTrue(any("refusal" in m for m in missing))

    def test_legacy_call_path_unchanged(self):
        # scenario_status=None → legacy behavior (evaluated/unknown branch).
        from market_service.nooa_harness.engine import validate_final_turn
        turn = self._refused_final_turn()
        turn["scenario"]["verdict"] = "not_reachable"
        turn["scenario"]["required_ofi"] = "50000"
        turn["scenario"]["exceedance"] = "0"
        turn["scenario"]["fit_status"] = "provisional"
        turn["scenario"]["n_windows_usable"] = 61
        # Legacy callers can omit the enum, not pass off a refusal as data.
        turn["evidence"][2]["path"] = "calc.scenario.evaluate → exceedance"
        turn["evidence"][2]["value"] = "0"
        turn["hypothesis_probabilities"] = {
            "H0": {"probability": "medium", "p": None,
                   "basis_path": "calc.forward.fit → data.status"},
            "H1": {"probability": "low", "p": None,
                   "basis_path": "calc.forward.fit → data.status"},
            "chosen": "H0", "tiebreak": None}
        passed, missing = validate_final_turn(
            turn, self._coverage_all(),
            scenario={"target_price": "100.50", "horizon": "15m"},
            accumulated={"calc.forward.fit": {"status": "provisional"},
                         "calc.scenario.evaluate": {"exceedance": "0"}})
        self.assertTrue(passed, missing)

    # --- controller: classification + tri-state ---

    def test_controller_classifies_refusal_and_state(self):
        from market_service.nooa_harness.engine import (
            CycleController, ScenarioEvalStatus,
        )
        controller = CycleController({"target_price": "100.50", "horizon": "15m"})
        self.assertEqual(controller.scenario_state(), ScenarioEvalStatus.NOT_CALLED)
        # record_outcome is ATOMIC: classification + credit in one step,
        # returning the successor controller (immutable value semantics).
        controller = controller.record_outcome(
            "calc.scenario.evaluate", self._refusal_log(), None)
        self.assertTrue(controller.outcomes[-1].refused)
        self.assertEqual(controller.scenario_state(), ScenarioEvalStatus.REFUSED)
        self.assertEqual(
            controller.scenario_refusal_reason(),
            "insufficient_windows: 0 usable windows")
        # Refusal never credits coverage (atomic with classification).
        self.assertEqual(controller.phase_coverage.get("P5"), frozenset())
        self.assertTrue(controller.is_redundant("calc.scenario.evaluate"))

    def test_controller_data_outcome_credits_and_evaluates(self):
        from market_service.nooa_harness.engine import (
            CycleController, ScenarioEvalStatus,
        )
        from market_service.nooa_harness.inference import capability_log_entry
        controller = CycleController({"target_price": "100.50", "horizon": "15m"})
        payload = {"exceedance": "0.4", "n_windows_usable": 61}
        log_row = capability_log_entry(
            "calc.scenario.evaluate", {}, "ok", detail={"status": "evaluated_ok"})
        controller = controller.record_outcome(
            "calc.scenario.evaluate", log_row, payload)
        self.assertEqual(controller.scenario_state(), ScenarioEvalStatus.EVALUATED)
        self.assertEqual(
            controller.phase_coverage.get("P5"),
            frozenset({"calc.scenario.evaluate"}))
        self.assertFalse(controller.is_redundant("calc.scenario.evaluate"))

    # --- steer synthesis (spec tests 3 + 4) ---

    def test_not_called_steer_fires(self):
        from market_service.nooa_harness.engine import CycleController
        controller = CycleController({"target_price": "100.50", "horizon": "15m"})
        steer = controller.scenario_steer()
        self.assertIn("call calc.scenario.evaluate", steer)
        self.assertIn("100.50", steer)

    def test_refused_steers_citation_not_recall(self):
        from market_service.nooa_harness.engine import CycleController
        controller = CycleController({"target_price": "100.50", "horizon": "15m"})
        # record_outcome returns the successor — rebind so the steer sees
        # the refusal in the ledger (immutable value semantics).
        controller = controller.record_outcome(
            "calc.scenario.evaluate", self._refusal_log(), None)
        steer = controller.scenario_steer()
        self.assertIn("Do NOT re-call", steer)
        self.assertIn("insufficient_windows", steer)
        self.assertIn("→ refusal", steer)
        self.assertIn("unevaluable", steer)

    def test_no_scenario_no_steer(self):
        from market_service.nooa_harness.engine import CycleController
        self.assertEqual(CycleController(None).scenario_steer(), "")

    # --- end-to-end: refused cycle converges without re-dispatch ---

    async def test_e2e_refused_scenario_no_redispatch(self):
        # Live-proven shape made correct: tool refuses → model's final cites
        # the refusal → PASS after the discipline repair. No re-call.
        from market_service.nooa_harness.engine import InferenceEngine

        refusal = {
            "capability": "calc.scenario.evaluate",
            "scope": {}, "result": "ok",
            "detail": {"status": "refused",
                       "reason": "insufficient_windows: 0 usable windows"},
        }
        engine, _s, _p, _m = _engine(llm_responses=[
            _staged_narration("P1", tools=[
                {"name": "calc.ofi.intervals", "args": {}}]),
            _staged_narration("P2", tools=[
                {"name": "calc.depth.average", "args": {}}]),
            _staged_narration("P3", tools=[
                {"name": "ns.read", "args": {"namespace": "derivatives.latest"}}]),
            _staged_narration("P5", tools=[
                {"name": "calc.price.delta", "args": {"ofi": "10"}},
                {"name": "calc.scenario.evaluate",
                 "args": {"target_price": "100.50", "horizon": "15m"}},
            ]),
            # Hard track positions (forward scenario refuses cleanly
            # against the fake tape world — an attempted finding).
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE, "calc.forward.scenario"),
            json.dumps(self._refused_final_turn()),
            _track_tools(*_TRACK_DISCIPLINE),

            json.dumps(self._refused_final_turn()),
        ])
        engine_run = engine
        # The FakeStore dispatches scenario.evaluate generically (unknown →
        # error); we need a deterministic refusal. Intercept execute_tool.
        import market_service.nooa_harness.engine.core as core_mod

        real_execute = core_mod.context.execute_tool

        async def refusing_execute(store, name, args, **kwargs):
            if name == "calc.scenario.evaluate":
                return None, dict(refusal)
            return await real_execute(store, name, args, **kwargs)

        core_mod.context.execute_tool = refusing_execute
        try:
            artifact, meta = await engine_run.narrate_cycle(
                _wake(), {"decision": "fire"},
                scenario={"target_price": "100.50", "horizon": "15m"})
        finally:
            core_mod.context.execute_tool = real_execute
        self.assertTrue(meta["final_validation"]["passed"],
                        meta["final_validation"])
        # Discipline is a later loop, so one bounded repair rides along.
        self.assertEqual(meta["repairs"], 1)
        # Exactly ONE scenario.evaluate dispatch; no suppression needed.
        scen_entries = [
            e for e in artifact.run_record["capability_log"]
            if e.get("capability") == "calc.scenario.evaluate"
        ]
        self.assertEqual(len(scen_entries), 1)
        self.assertEqual(artifact.hypothesis_verdict, "inconclusive")
        self.assertIn("unevaluated", artifact.verdict_reason)
        # Contract plane: the frozen question + the evaluated (refused)
        # dispatch are on the artifact — not reconstructed from a log scan.
        contract = artifact.run_record["deterministic_state"]["scenario_contract"]
        self.assertEqual(contract["asked_target"], "100.50")
        self.assertEqual(contract["asked_horizon"], "15m")
        self.assertEqual(contract["divergence"], "forbidden")
        evaluation = artifact.run_record["deterministic_state"]["scenario_evaluation"]
        self.assertEqual(evaluation["state"], "refused")
        self.assertEqual(evaluation["target_price"], "100.50")
        self.assertEqual(evaluation["horizon"], "15m")
        self.assertTrue(evaluation["refused"])

    async def test_e2e_redundant_redispatch_suppressed(self):
        # Model re-calls the refused tool: controller suppresses structurally.
        from market_service.nooa_harness.engine import InferenceEngine
        import market_service.nooa_harness.engine.core as core_mod

        refusal = {
            "capability": "calc.scenario.evaluate",
            "scope": {}, "result": "ok",
            "detail": {"status": "refused", "reason": "thin tape"},
        }
        bad_final = self._refused_final_turn(good_citation=False)
        good_final = self._refused_final_turn()
        re_call = dict(good_final)
        re_call["tool_calls"] = [
            {"name": "calc.scenario.evaluate",
             "args": {"target_price": "100.50", "horizon": "15m"}}]
        # Repair also pulls the discipline audit (later loop, same repair).
        re_call_discipline = dict(good_final)
        re_call_discipline["tool_calls"] = list(re_call["tool_calls"]) + [
            {"name": "calc.discipline.audit",
             "args": {"symbol": "BTCUSDT", "venue": "spot"}}]
        engine, _s, _p, _m = _engine(llm_responses=[
            _staged_narration("P1", tools=[
                {"name": "calc.ofi.intervals", "args": {}}]),
            _staged_narration("P2", tools=[
                {"name": "calc.depth.average", "args": {}}]),
            _staged_narration("P3", tools=[
                {"name": "ns.read", "args": {"namespace": "derivatives.latest"}}]),
            _staged_narration("P5", tools=[
                {"name": "calc.price.delta", "args": {"ofi": "10"}},
                {"name": "calc.scenario.evaluate",
                 "args": {"target_price": "100.50", "horizon": "15m"}},
            ]),
            # Hard track positions before the close.
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE, "calc.forward.scenario"),
            json.dumps(bad_final),    # final without refusal citation → repair
            json.dumps(re_call_discipline),  # re-call suppressed + audit pulled
            json.dumps(good_final),   # repair followup close → pass
        ])
        real_execute = core_mod.context.execute_tool

        async def refusing_execute(store, name, args, **kwargs):
            if name == "calc.scenario.evaluate":
                return None, dict(refusal)
            return await real_execute(store, name, args, **kwargs)

        core_mod.context.execute_tool = refusing_execute
        try:
            artifact, meta = await engine.narrate_cycle(
                _wake(), {"decision": "fire"},
                scenario={"target_price": "100.50", "horizon": "15m"})
        finally:
            core_mod.context.execute_tool = real_execute
        self.assertTrue(meta["final_validation"]["passed"],
                        meta["final_validation"])
        self.assertEqual(meta["repairs"], 1)
        # ONE real dispatch + ONE suppressed entry — never two dispatches.
        real = [e for e in artifact.run_record["capability_log"]
                if e.get("capability") == "calc.scenario.evaluate"]
        suppressed = [e for e in artifact.run_record["capability_log"]
                      if str(e.get("capability", "")).startswith("tool.suppressed")]
        self.assertEqual(len(real), 1)
        self.assertEqual(len(suppressed), 1)

    def test_next_action_semantics(self):
        from market_service.nooa_harness.engine import CycleController
        controller = CycleController(None)
        self.assertEqual(
            controller.next_action({"tool_calls": [{"name": "x", "args": {}}]}),
            "dispatch")
        self.assertEqual(controller.next_action({"tool_calls": []}), "validate")
        self.assertEqual(controller.next_action({}), "validate")


if __name__ == "__main__":
    unittest.main()
