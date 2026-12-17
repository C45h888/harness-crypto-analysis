# Consolidation Pass 1 — execution log

Scope requested: phantom tools, the broken shipped tool, generation shims, retired types,
test-only survivors, symbol-level dead code, and the duplicated worker `decide()` overrides.
Out of scope (deferred by request): failure-level substrate (`failure_fsm.py`,
`failure_substrate/**`, `context.recover_tool_failure`).

Verification: `.venv/bin/python -m pytest -q` → **1945 passed, 0 failed, 93 subtests**.
(One pre-existing failure, `tests/test_substrate_resume.py::…test_restart_converges_to_same_output`,
was present in the baseline run before any edit and no longer fails.)

---

## 1. Phantom tools removed

| file | change |
|---|---|
| `market_service/runtime/read_paths.py` | Deleted the hand-maintained `READ_SURFACE_TOOLS` dict (9 names: 5 implemented nowhere, 1 stale). New `read_surface_tools()` derives the map from `surface.tool_schemas()` — one source of truth, cannot drift. `read_surface_inventory()` now calls it. |
| `market_service/interaction_plane/segments.py` | `micro.tools`: `("micro.status","micro.events","micro.ofi","micro.evidence","micro.fit_beta")` → `("ns.read","micro.fit_beta")`; `inference.tools`: `("inference.trigger",)` → `()`; `control.tools`: `("poller-symbols","poller-status")` → `()` (all were namespaces or removed names, printed into every CLI prompt header). |
| `market_service/interaction_plane/budgets.py` | `INTERACTION_PROMPT_VERSION`: `interaction-prompt-v1` → `v2` (the rendered prompt text changed). |
| `market_service/nooa_harness/inference/tooling/registry.py` | removed unused `SEGMENTS as INTERACTION_SEGMENTS` import. |
| `tests/test_probe_surface.py` | + `AdvertisedToolTests` (3 tests): read tools == declared tools; phantom names never return; inventory read_tools derived. |
| `tests/test_interaction_plane.py` | + `SegmentToolTruthTests` (2 tests): every segment tool exists; phantom names absent. |

## 2. Broken shipped tool fixed

`market_service/nooa_harness/inference/tooling/tools_legacy.py` → `dispatch_calc_fit_depth_scaling`:
- Old: called `fit_price_impact`, then fed **1** fit into `fit_depth_scaling` (needs ≥3 blocks) → always `insufficient`.
- New: `fit_price_impact` over the current window **+** `_load_prior_block_fits()` from the durable ledger
  (same source `micro.fit_beta` uses) → `fit_depth_scaling([*prior, fit])`.
- Also accepts `interval_seconds` / `window_minutes`; removed 4 imports left unused.

## 3. Generation shims retired (deleted, 9 files / 242 LOC)

`market_service/calculations/{flow,orderbook,technical,volume_profile,delta,signals}.py`,
`market_service/nooa_harness/pipeline.py`, `market_service/runtime/horizon_spans.py`,
`market_service/signals.py`.

Tests repointed to `calculations.substrates.*` / `calculations.composition` / `runtime.derivatives` /
`runtime.raw_window`: `test_calculations_m1`, `test_delta`, `test_keystone_history`,
`test_legacy_signal_ports`, `test_pipeline_formatting`, `test_signals`, `test_state_charter`,
`test_wall_migration_extras`, `test_wall_phase12`, `test_calculation_groups`,
`test_substrate_graph` (3 seam-identity tests removed), `test_worker_conformance` (banned list).
`market_service/manifest.py`: `CLEAN_MODULES` legacy keys → `"substrates"`, `MIGRATIONS` paths updated.
`test_state_charter`: removed `horizon_spans` import + 2 tests + `span_fit` family.

## 4. Retired types

`market_service/nooa_harness/contracts.py`: removed `GroupEnvelope`, `GroupEnvelopeError`,
`GROUP_KINDS`, `GROUP_ENVELOPE_SCHEMA_VERSION` (test-only contract; 122 lines) + `require_key`
(0 refs) + now-unused imports. `tests/test_substrate_graph.py`: removed `GroupEnvelopeProvenanceTests`.

**Not deleted:** `SpecialistReport` — the audit called it dead, but it is **live**: used by the
`market microstructure interpret` CLI (`commands/nooa_cli_ext.py:813-848`). `AnalystBriefing` /
`MarketRunEnvelope` classes no longer existed (docstring mentions only).

## 5. Test-only survivors retired (~762 prod LOC + 1 test file)

- `market_service/analysis/__init__.py` no longer eagerly imports `.market` (this single line was
  why the retired pull-path analyzer loaded on every analysis-worker import).
- Deleted: `analysis/market.py` (399), `analysis/macro.py` (93), `clients/cryptoquant.py` (151),
  `clients/coingecko.py` (29), `snapshot.py` (45), `commands/snapshot.py` (45), `tests/test_contract.py`.
- `tests/test_analysis_folds.py`: dropped `MacroFoldsTests` + `idiosyncratic` import.
- `manifest.py` `CLEAN_MODULES`: dropped `market`, `macro`.
- `README.md`: tree, module table and "Live JSON contract" section updated (snapshot CLI is gone).

## 6. Symbol-level dead code

| symbol | file |
|---|---|
`_taker_buy_share`, `_oi_pct_change`, `_net_buy_share` | `calculations/composition.py`
`_is_unclassified` | `runtime/surface.py`
`status_main`, `read_main`, `_print`, `__main__` block | `commands/telemetry.py`
`require_key` | `nooa_harness/contracts.py`
`_fit_for_horizon` | `inference/tooling/tools_forward.py`
`TOOL_LOOP_DEFAULT`, `TOOL_LOOP_OVERRIDES`, `tool_loop`, `_PHASE_ORDER` (+ re-exports) | `inference/tooling/registry.py`, `tooling/__init__.py`
`_CALIBRATION_LIMIT`, `forward_replay_inputs` alias (+ re-export) | `inference/tooling/replay_adapter.py`, `tooling/__init__.py`
`dispatch_assemble_evidence` (dead twin of `_tool_fit_beta`) + 3 re-export layers + its test | `tools_market.py`, `tooling/__init__.py`, `inference/__init__.py`, `dispatch.py`, `tests/test_inference_engine.py`
unused imports `_forward_replay_inputs`, `dispatch_assemble_evidence` | `inference/tooling/executor.py`

## 7. Worker `decide()` overrides deleted

- `substrate_worker/core/base.py`: added two hooks to the shared cascade —
  (a) **screen stage**: reads `raw.latest` and calls `self.screen(...)` only when the subclass
  overrides base `screen` (no extra read for workers that don't); dormant reason preserved;
  (b) **`_prepare_decision_inputs(window, last_state, now_ms) → (probe_seed, ArtifactBundle|None)`**:
  base passes `seed=` to `probe` when not None and threads `artifacts=` into `_fire`.
- `substrate_worker/delta_worker.py`: implements `_prepare_decision_inputs` (computes `_delta_of`
  once → seed + `ArtifactBundle` with the nonce binding).
- Deleted `decide()` from **12 workers** (anchors, delta, density, ladders, large_print, migration,
  oi, signals, tape, technicals, tiers, volume_profile): **1,261 lines**; trimmed now-unused
  `SUBSTRATE_STATE_SCHEMA_VERSION` imports.
- Behaviour differences that are not preserved (documented): base logs a `log.info` on
  schema-version mismatch (overrides silently reset); base's cold-start predicate counts
  `len(rows) + len(ws_rows)` where ws-workers counted `len(rows or ws_rows)` (identical when only
  one is non-empty; ws workers can have both).
