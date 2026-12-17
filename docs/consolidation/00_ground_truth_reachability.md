# Ground truth (v3 — CORRECTED, final)

> v3 change: compose healthchecks (analysis_worker.healthcheck, substrate_worker.calc_healthcheck) added as
> entrypoint roots, and alembic/versions/* excluded from the dead set (alembic discovers them by file scan,
> they are NOT import-reachable but ARE live). True hard-dead set is now 14 modules ≈ 1.3k LOC excluding migrations. : reachability + duplication data

> WARNING: v1 of this file was WRONG (relative imports `from ..x import y` were mis-resolved,
> producing ~50 false DEAD modules). This v2 is the corrected analysis. Disregard v1 numbers.

Method: AST import graph over all 379 .py files incl. relative-import resolution and package
`__init__` execution; BFS forward from live entrypoints (docker-compose commands, pyproject
[project.scripts], compose healthchecks, alembic/env.py, hermes plugin manifest + render.py).
Dynamic imports checked exhaustively: the ONLY importlib use in prod is commands/run_all.py.

- prod modules: 254 | import-REACHABLE from entrypoints: 214 | NOT reachable: 40
- unreachable LOC: 2657 of 65735  (only ~4%)

## CONCLUSION THE PARENT DREW (verify, don't assume)
Almost everything is import-reachable. Therefore the consolidation debt in this repo is NOT
'import-unreachable modules'. It is, in priority order:
1. COEXISTING GENERATIONS: two live implementations of one concept, both imported by live code
   (e.g. calculations/composition.py vs calculations/substrates/**; governance/{analysis,calculation}_fsm.py
   vs nooa_harness/engine/fsm.py; nooa_harness/inference/tooling/registry.py TOOL_NAMES (30+ calc.*/memory.*
   tools) vs the live hermes market.read + ns.read surface).
2. DUPLICATED SCAFFOLDS: substrate_worker & analysis_worker containers/runners/tools/workers are
   near-clones (parent Jaccard analysis below). Every *_worker.py shares compute/decide/probe/screen/_mid/_pairs.
3. ADVERTISED-BUT-NONEXISTENT TOOLS: market_service/runtime/read_paths.py READ_SURFACE_TOOLS declares 9
   agent-facing tool names; parent grep proved 6 of them (market.derivatives, market.keystone_history,
   micro.capture_status, micro.ofi_intervals + wall_history outside surface.py) exist ONLY in that dict
   and are implemented NOWHERE. Verify and extend to other surfaces.
4. FUNCTION-LEVEL DEAD CODE inside live modules (never called by any live caller).
5. Test-shaped survivors: code whose only non-import consumer is a dedicated test.

## IMPORT-UNREACHABLE but LIVE (alembic migrations, discovered by file scan — NOT debt)
- `alembic/versions/0001_baseline.py` — 131 LOC
- `alembic/versions/0004_agent_memory.py` — 87 LOC
- `alembic/versions/0005_contract_v2_schema_versions.py` — 79 LOC
- `alembic/versions/0017_canonical_output.py` — 78 LOC
- `alembic/versions/0015_agent_memory_carry_kinds.py` — 70 LOC
- `alembic/versions/0003_analyst_briefing.py` — 69 LOC
- `alembic/versions/0009_inference_artifact.py` — 68 LOC
- `alembic/versions/0006_keystone_history.py` — 65 LOC
- `alembic/versions/0016_substrate_state_schema_v2.py` — 64 LOC
- `alembic/versions/0002_wall_snapshot.py` — 63 LOC
- `alembic/versions/0008_microstructure_evidence.py` — 63 LOC
- `alembic/versions/0011_substrate_calculation.py` — 57 LOC
- `alembic/versions/0010_inference_hypothesis.py` — 56 LOC
- `alembic/versions/0007_envelope_dedupe.py` — 54 LOC
- `alembic/versions/0012_microstructure_event_tape.py` — 52 LOC
- `alembic/versions/0014_governance_ledger.py` — 52 LOC
- `alembic/versions/0018_runtime_telemetry_event.py` — 52 LOC
- `alembic/versions/0013_horizon_spans.py` — 46 LOC
- `alembic/versions/0019_drop_dead_planes.py` — 43 LOC
- `alembic/versions/0020_drop_dead_chains.py` — 34 LOC

## THE TRUE HARD-DEAD SET: 18 modules, 1289 LOC
`P<n>` prod importers outside this set, `T<n>` test importers. P0/T0 = nothing references it at all.
- `.monitor/orderflow_monitor.py` — 315 LOC — P0 T0
- `docker-redis/redis_prune_local.py` — 250 LOC — P0 T0
- `docker-redis/telemetry_hygiene_local.py` — 168 LOC — P0 T0
- `market_service/commands/probe_cli.py` — 98 LOC — P0 T1  [tests only]
- `market_service/commands/probe_schema.py` — 67 LOC — P0 T1  [tests only]
- `market_service/nooa_harness/pipeline.py` — 64 LOC — P0 T4  [tests only]
- `market_service/runtime/horizon_spans.py` — 56 LOC — P0 T1  [tests only]
- `market_service/snapshot.py` — 45 LOC — P0 T0
- `market_service/commands/snapshot.py` — 45 LOC — P0 T0
- `market_service/calculations/orderbook.py` — 33 LOC — P0 T5  [tests only]
- `market_service/commands/health.py` — 32 LOC — P0 T0
- `market_service/runtime/telemetry_hygiene.py` — 26 LOC — P0 T0
- `market_service/calculations/technical.py` — 23 LOC — P0 T3  [tests only]
- `market_service/calculations/flow.py` — 19 LOC — P0 T2  [tests only]
- `market_service/calculations/delta.py` — 19 LOC — P0 T1  [tests only]
- `market_service/calculations/volume_profile.py` — 15 LOC — P0 T1  [tests only]
- `market_service/calculations/signals.py` — 12 LOC — P1 T1
- `market_service/signals.py` — 2 LOC — P0 T0
## WHERE THE LIVE MASS IS (LOC by area, reachable only)
- market_service/nooa_harness: 62 files, 25318 LOC
- market_service/runtime: 13 files, 7092 LOC
- market_service/substrate_worker: 26 files, 6894 LOC
- market_service/microstructure: 19 files, 6155 LOC
- market_service/calculations: 17 files, 4351 LOC
- market_service/governance: 9 files, 2235 LOC
- market_service/analysis: 12 files, 2169 LOC
- market_service/analysis_worker: 14 files, 2031 LOC
- market_service/commands: 7 files, 1824 LOC
- market_service/clients: 5 files, 1101 LOC
- market_service/telemetry_kernel: 5 files, 892 LOC
- market_service/interaction_plane: 8 files, 860 LOC
- market_service/poller.py: 1 files, 609 LOC
- hermes: 6 files, 512 LOC
- market_service/rate_limit: 4 files, 511 LOC
- market_service/config.py: 1 files, 245 LOC
- market_service/manifest.py: 1 files, 78 LOC
- alembic: 1 files, 72 LOC
- market_service/ingest.py: 1 files, 65 LOC
- scripts: 1 files, 63 LOC
- market_service/__init__.py: 1 files, 1 LOC

## NEAR-DUPLICATE CLUSTERS (parent Jaccard on function/class names)
- analysis_worker/analysis_container.py <-> substrate_worker/dain_container.py  J=0.67 (12 shared: _dispatch_ticket,_governance,_health,_invoke,_settings,_status,_telemetry_status,...)
- analysis_worker/runner.py <-> substrate_worker/runner.py  J=0.50 (build_workers, run_forever, governance_from_env, _split_env, _symbols, main)
- analysis_worker/tools.py <-> substrate_worker/tools.py  J=0.40 (read_state, invoke_many, _project, _one)
- governance/analysis_fsm.py <-> governance/calculation_fsm.py  J=0.67 (_plane_rules, compute_concurrency, dispatch_group_rank, dispatch_intra_parallel)
- substrate_worker/{anchors,ladders,density,oi,delta,tiers,signals,tape}_worker.py — identical skeleton (compute/decide/probe/screen/_mid/_pairs), J 0.29-0.67 pairwise
- analysis_worker/{floor_ledger,path_absorption,wall_migration,demand,regime,stage}_worker.py — same skeleton
- nooa_harness/engine/core/__init__.py re-exports ~120 names incl. its own compat shims (_extract_json_object etc.)
## PARENT FUNCTION-LEVEL ANALYSIS (symbols in the 216 live modules, n=1355)
- LIVE_EXTERNAL (referenced by another live module): 796 (58.7%)
- SELF_ONLY (referenced only inside its own module): 405 (29.9%)
- SELF+TESTS (own module + tests only): 117 (8.6%)
- TEST_ONLY (only a test references it): 2 — runtime/contracts.py normalize_adjudication, substrate_worker/tools.py invoke_tool_names
- NOWHERE (referenced nowhere at all): 35 — of which 27 are nooa_cli_ext click commands registered by
  decorator (LIVE via CLI string, false positive) → true nowhere-symbols: 8
  (calculations/composition.py _taker_buy_share/_oi_pct_change/_net_buy_share, runtime/surface.py _is_unclassified,
   commands/telemetry.py read_main, nooa_harness/contracts.py require_key,
   inference/tooling/tools_forward.py _fit_for_horizon, engine/core/context.py recover_tool_failure)
=> CONCLUSION: the repo has almost NO orphaned modules and very little symbol-level dead code.
   THE REAL DEBT IS DUPLICATION OF LIVE CODE (parallel generations + cloned scaffolds), NOT dead code.

## PARENT MEASURED DUPLICATION (identical non-blank lines, difflib on live files)
- substrate_worker/dain_container.py vs analysis_worker/analysis_container.py: 141/249 identical (57% of smaller)
- substrate_worker/runner.py vs analysis_worker/runner.py: 94/139 identical (68%)
- substrate_worker/tools.py vs analysis_worker/tools.py: 17/94 identical (18%, but same API names)
- governance/analysis_fsm.py vs governance/calculation_fsm.py: 26/60 identical (43%)
- analysis_worker/healthcheck.py vs substrate_worker/calc_healthcheck.py: 21/29 identical (72%)
- substrate_worker/healthcheck.py vs calc_healthcheck.py: 17/29 (59%)
- ALL substrate_worker/*_worker.py + analysis_worker/*_worker.py share compute/decide/probe/screen (+_mid/_pairs)
