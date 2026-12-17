# HANDOFF — OOagent Runtime-Debt Pass (NOOA_RUNTIME_AUDIT)

> **As of:** 2026-12-14 · **Baseline:** `main...origin/main`, HEAD `2cd4651` (prior `1b15027`, `351b1c3`)
> **Persisted goal:** `goal-98065dc1-e3b3-4730-b00e-73a87cee85ac` (armed)
> **State:** all pass work is **uncommitted** in the working tree.

## 0. TL;DR
You are finishing an **implementation + offline-verification** pass on the OOagent inference runtime. It is **~85–90% complete and functionally coherent**. The core logic is integrated; what remains is **2 observability seams, 3 stale-test reconciliations, 1 snapshot regeneration, 1 doc update, and a final full regression + written breakdown**. No live services, no statistical/CodeAct/Hermes changes. A persisted goal is armed; pick it up and drive it to completion.

---

## 1. Mission & scope
Implement and verify the runtime-debt pass scoped to `docs/NOOA_RUNTIME_AUDIT.md` (the 4 debt items at ~lines 90–95):
1. **Dispatch authority = explicit registry/FSM homes** (no fallback; unknown/wrong-home denied before executor).
2. **Observable, bounded handoffs + budgets** (logical turns, provider attempts, tool invocations, finalization reserve; proposal receipts with true dispositions).
3. **Publication vs host-handoff vs record-persistence** are distinct, truthful states.
4. **Bounded per-turn schemas + valid bounded prompt data** (no unbounded/truncated-JSON prompts; no unbound citation namespaces).

**Preserve:** current statistical evidence/formulas, existing semantic validators, the frozen grounded answer + `--run-id` read parity, and model/capture authority. **Do not** add new ledger/digest citation namespaces. **Out of scope:** CodeAct, Hermes, statistical-model overhaul, held-out quality evaluation.

**Final deliverable:** a *pass-centric breakdown* — per audit item: the vectors touched, the reasons, the net behavior change, and the diff — plus verified offline test results.

---

## 2. Environment & commands
- Working dir: `/Users/kamii/crypto-ai-anal`
- Python: **`.venv/bin/python`** (3.12.13). Always use the venv (equivalent to `source .venv/bin/activate`).
- Tests: `.venv/bin/python -m pytest -q <files>`
- Focused regression suite (the assessment set):
```
.venv/bin/python -m pytest -q tests/test_governance_dispatch.py tests/test_loop_regressions.py \
 tests/test_track_characterization.py tests/test_cycle_characterization.py tests/test_nooa_inference_entry.py \
 tests/test_engine.py tests/test_runtime_turn_contracts.py tests/test_canonical_placement.py \
 tests/test_answer_surface.py tests/test_output_authoring.py tests/test_repair_steering.py \
 tests/test_plane_abe_contracts.py tests/test_statistical_chain.py tests/test_outer_cycle_charter.py \
 tests/test_narration_cadence.py
```
- Check bash exit codes on every run; `git diff --check` before finishing.

---

## 3. Persisted goal & agents
- **Goal id `goal-98065dc1-e3b3-4730-b00e-73a87cee85ac`** — armed. Use `get_goal`/`update_goal`. Mark `complete` **only** when the objective is truly achieved (all items verified + breakdown delivered). If a resume/fork disarms it and the human asks to continue, `update_goal action=resume`.
- Subagents (all **idle**, no running jobs): `publication` (finished its scope successfully), `turn-contracts` (its APIs are in place and importable, but the agent process ended before a final report — treat its work as landed, verify it), `evidence-review` (from an earlier read-only review; irrelevant now). You can finish directly or re-delegate; no need to revive them.

---

## 4. ⚠️ Parallel workstream — DO NOT TOUCH
The user confirmed these belong to a **separate parallel workstream**; leave them exactly as-is and **exclude them from this pass's breakdown**:
- **Staged deletions:** `market_service/commands/harness.py`, `market_service/interaction_plane/{cli,manifest,trigger}.py`, `tests/test_harness_commands.py`, `tests/test_harness_read_only.py`.
- **Unstaged:** `docs/HERMES_RUNTIME_INTEGRATION.md` (large rewrite), `market_service/commands/nooa_cli.py`, `market_service/interaction_plane/{__init__,segments}.py`, `market_service/manifest.py`, and likely `tests/test_interaction_plane.py`, `tests/test_nooa_cli_mount.py`, `tests/test_poller_symbols.py`, `tests/test_substrate_tools.py`.
- The tree is consistent (no dangling imports to deleted modules). If unsure whether a file is this-pass vs parallel, **read its diff before editing**. Note: `nooa_cli_ext.py` **is** this pass (publication); `nooa_cli.py` is parallel.

---

## 5. Architecture mental model
- Flow: `wake → comprehension → plan_bound_acquisition → evidence → reasoning → validation → output`. FSM live loop/subloop + a positioned hard track `assemble → interpret → hypothesize`.
- **Host plan digest has no proof credit**; only an actual governed interpret forecast earns chain/position/phase credit.
- Registry capability, track position, work home, scenario/cadence predicates, and coverage are enforced **separately**.
- **Homes:** `registry.py` splits `PLAN_TOOL_HOMES` (forecast/forward-scenario/legacy-scenario `context/framing`) from model homes. Forecast model home = `reasoning/analysis` only. Explicit multi-home: `ns.read`, `calc.events.absorption`, `calc.events.walls`. `calc.scenario.evaluate` also has `validation/recovery` (bound-scenario content repair). Output registry permits **only `memory.recall`** in composition.
- **Accounting** (`engine/accounting.py`, NEW): `CycleAccounting`, `ModelTurn`, `ProviderAttempt`, `ToolProposal`, `RuntimeBudgetExceeded`, `StreamingUnavailable`; `accounting_scope()` (contextvar), `cycle_accounting()`, `turn_attempt_scope`, `provider_attempt`. Separate **work/finalization** turn+attempt pools and **dispatch/plan** tool pools. Proposal IDs cached by frame identity for evidence→reasoning handoff. Operator-only; grants no authorization.
- **Publication** (`engine/core/output.py`): `delivery_receipt(status)` with `no_answer / host_handoff / sink_acknowledged / sink_failed / render_failed`; `delivered` = ACK only; frozen answer returned to host even if sink fails; write outcome independent. `runner._mirror_cycle` is the central meta seam on all terminal paths.

---

## 6. Completion status (verified)
Focused suite at assessment: **294 passed / 11 failed / 6 subtests**. Since then the reasoning-fallback failure was **fixed and verified individually** → **10 failures remain, all stale fixtures/assertions or one fixture-placement issue; none are logic breakage.**

| Audit item | Status |
|---|---|
| 1 Registry/FSM homes | ✅ DONE (governance/loop/track/statistical-chain tests green) |
| 2 Handoffs + budgets | 🟡 ~90% — **gather plan receipts + telemetry summary unwired** |
| 3 Publication/persistence | ✅ DONE (90 isolated tests green; integrated placement/answer/entry green) |
| 4 Turn schemas + prompt caps | 🟡 ~90% — **3 test reconciliations pending** |

### The 10 remaining failures, exactly:
- **7 × `tests/test_cycle_characterization.py`** (`success/repair/authored/gate/parse/transport/budget`) — stale snapshot `tests/fixtures/cycle_characterization.json` (2.4 MB, dated Dec 12, pre-pass). **Regenerate intentionally after integration; verify diffs are the new additive `runtime`/`delivery` fields, not behavioral drift.**
- **`tests/test_repair_steering.py:58` `test_full_dump_preserved`** — asserts `len(dump) > 24_000`; new bounded prompt is valid JSON ~22,986 chars with `"__truncated__": true`. **Update assertion** to parse bounded JSON, `<= 24_000`, valid, with `__truncated__` marker.
- **`tests/test_plane_abe_contracts.py:381`** — `assertIn("memory.remember", window)`; output window is now recall-only. **Change to `assertNotIn`** (keep `assertIn("memory.recall")`).
- **`tests/test_output_authoring.py:528` `test_judged_fields_persist_through_interpretation`** — fixture scripts `forward_scenario`/`hypothesis_evidence` into the **DERIVE** turn; new authority (`output.py` ~line 597) reads them from **`staged_final`** (validated staged view), not `parsed_final`. **Move the scripted fields into the judged/staged turn that becomes `staged_final`** (trace `staged_final`'s origin in `output.py`), or consciously preserve accepted matching values.

---

## 7. Locked decisions (user sign-off — do not re-litigate)
1. **Proceed** with remaining integration + verification.
2. **Reasoning recovery RESTORED** (already applied + verified): the buffered path again extracts a model's final JSON from `.reasoning` when `.content` is empty; truthful-turn enforcement lives in the **parser** (`parse_turn`/`project_turn`), not by disabling extraction. The `allow_reasoning_fallback` knob was removed; `test_engine.py::...falls_back_to_reasoning...` passes.
3. **Parallel workstream kept as-is** (see §4), excluded from the breakdown.

---

## 8. Remaining work — ordered recipe
**A. Wire gather plan-bound receipts** — `engine/core/gather.py`, local `acquire()` (~line 56). It enforces `authorize_tool_home(..., plan_bound=True)` then calls `context.execute_tool` directly, but does **not** create a `ToolProposal` or charge the plan pool. For each digest acquisition (`calc.forward.forecast`, `calc.forward.scenario`, `calc.scenario.evaluate`): create a proposal, `st.runtime.start_tool(proposal, stage, plan_bound=True)` immediately before transport, set `executor_result`, append `proposal_id` to the capability log. **Watch:** `PLAN_TOOL_INVOCATION_LIMIT=2` but up to 3 conditional digest calls — reconcile (forecast always; scenario digests conditional). Also the long-horizon optional-digest `except Exception` (~line 210) must **re-raise `GovernanceDenied`**, not swallow it as a backend failure. Confirm plan observation home is `context/framing`.

**B. Telemetry runtime summary** — `engine/telemetry.py` (~151–246 mirrors `cycle_meta`). Add **additive** runtime counts (from `cycle_meta["runtime"]`), delivery status, persistence fields. Keep the names path stable; non-breaking.

**C. Reconcile the 3 stale tests** — see §6 for exact edits.

**D. Regenerate snapshot** — find the regen mechanism in `tests/test_cycle_characterization.py` (env flag/helper). Regenerate **after** A–C land; inspect the diff to confirm only intended additive fields changed.

**E. Update `docs/NOOA_RUNTIME_AUDIT.md`** — mark the 4 debt items addressed; describe new homes/budgets/delivery/turn-contracts. **Do not touch the HERMES doc.**

**F. Investigate (minimal, within audited scope):**
- `_EngineTransport.execute_tool` (`engine/core/context.py` ~584) is a direct-worker seam; production `ToolMirrorWorker` uses `dispatch_tool`. It's pinned by `test_plane_abe_contracts.py:350`. Decide: route through authorization or preserve as a compat seam — **don't break the focused fake test**.
- `inference_runner.py` admission scope drift: `poller.active` vs `Settings.symbols` (wake.py) vs executor live set. Plan was one capture-backed scope or a clean early refusal on disagreement. Publication left it unchanged. Optional; keep minimal; **do not make poller the capture authority automatically**.

**G. Final verification + deliverable** — run the focused suite + broader tests to green (snapshot regenerated), `git diff --check`, review the full diff, then write the **pass-centric breakdown** (per item: vectors, reasons, net behavior, diff) with verified results. Mark the goal complete only then.

---

## 9. Critical invariants / gotchas
- **Legacy metrics stay compatible:** `llm_calls` / `passes_per_loop` are pinned by `test_engine.py` (exact counts incl. malformed receive). New accounting **adds** differentiated receipts; don't silently redefine the legacy metric.
- `test_outer_cycle_charter.py` asserts literal `LOOP_TAG_CROSSWALK[st.loop_tag]` and `"unknown loop_tag"` in driver — preserved.
- `test_loop_regressions.py` tests the **old extractor fence priority** — legacy API kept; runtime callers migrated to `parse_turn`.
- Wrong-home denials must **not** record controller outcomes or overwrite accumulated results.
- Evidence→reasoning: only the **pending final frame** is forwarded (`st.pending_handoff`); reasoning consumes it or starts empty; **never re-dispatch a completed frame**.
- Forced-final normalizes `tool_calls=[]`; authoring turns carry no calls except COLLAPSE recall (policy-checked). DERIVE/CORRECTION carry no `forward_scenario`/`hypothesis_evidence`; output pulls those from `staged_final`.
- `accounting_scope()` is entered in `runner.narrate_cycle`; runtime snapshot reaches meta via `_mirror_cycle`; `run_record` carries a bounded operator snapshot (non-citable) on final/degraded writes.
- **Budgets** (`engine/config.py`): `FORCED_FINAL_TURN_LIMIT=2`, `FINALIZATION_TURN_RESERVE=6`, `MAX_PROVIDER_ATTEMPTS=60`, `FINALIZATION_ATTEMPT_RESERVE=12`, `MAX_TOOL_INVOCATIONS=33`, `PLAN_TOOL_INVOCATION_LIMIT=2`, `MAX_PROPOSALS_PER_TURN=32`. Tool rounds 11, dispatch batch 3, loop passes `comprehension/evidence/reasoning/validation/output = 1/3/8/1/4`, validation repair cap 2.
- **Hidden retries disabled:** `backends.py` `RetryConfig(max_retries=0, rate_limit_extra_retries=0)` + `num_retries=0`; `narration_stream.py` `num_retries=0`.
- `StreamingUnavailable` (RuntimeError subclass) = pre-submission adapter failure → buffered fallback. **`RuntimeBudgetExceeded` must never be swallowed by `except RuntimeError`.**
- **Caps** (`engine/json_wire.py`): `MAX_TURN_RESPONSE_CHARS=262144`, candidate 65536, depth 48, 256 top-level containers, finite/unique-key JSON; `bounded_prompt_json(value, cap=600, *, priority=())` emits valid JSON + `__truncated__` omissions. (Import name is `MAX_TURN_RESPONSE_CHARS`, not `MAX_RESPONSE_CHARS`.)
- All verification is **offline/scripted** — no live Redis/Postgres/LLM needed.

---

## 10. File map (this pass)
- **New:** `engine/accounting.py`, `engine/json_wire.py`, `tests/test_runtime_turn_contracts.py`.
- **Engine:** `config.py`, `schemas.py`, `kb.py`, `llm.py`, `narration_stream.py`, `fsm.py`, `loop_states.py`, `backends.py`, `inference/tooling/registry.py`, `inference_runner.py`, and `core/{context,driver,gather,reasoning,validation,synthesize,output,runner,wake,chain}.py`.
- **Tests (this pass):** `test_runtime_turn_contracts.py` (new), `test_statistical_chain.py`, `test_answer_surface.py`, `test_canonical_placement.py`, `test_nooa_inference_entry.py`, `test_output_authoring.py`; **to update:** `test_repair_steering.py`, `test_plane_abe_contracts.py`, `test_cycle_characterization.py` + `fixtures/cycle_characterization.json`.
- **Doc:** `docs/NOOA_RUNTIME_AUDIT.md` (to update).

**Definition of done:** all 4 audit items implemented + verified offline, snapshot regenerated intentionally, audit doc updated, full regression green, pass-centric breakdown delivered, goal marked complete.

> The hard integration is already landed; the incoming agent is closing out observability, test reconciliation, and proof.