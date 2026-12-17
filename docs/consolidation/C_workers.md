# SCOPE C — workers + analysis: consolidation debt

Scope: `market_service/substrate_worker/**`, `market_service/analysis_worker/**`, `market_service/analysis/**`, plus the governance FSM pair and the compose/healthcheck seams they touch. Report only; no source edited. Static evidence is `path:line` + grep/AST/difflib; anything needing a live Redis/compose run is listed under "Open questions". Path note: the task named `docs/consolidation/C_workers.md`; per run instructions this report is written only to the authoritative path given in the system prompt.

## 1. Verdict summary

- **The debt is one clone, not 40 dead modules.** All 12 substrate workers that override `decide()` carry a 1,261-LOC copy of `SubstrateBase.decide` (`substrate_worker/core/base.py:324-461`). Pairwise difflib mean similarity is 0.85 over 66 pairs; `anchors`, `ladders`, `tiers` `decide()` are byte-identical apart from the docstring. The 9 analysis workers and 2 substrate workers (`absorption`, `ofi_windows`) already inherit `base.decide`. Deleting the 12 overrides and adding a `screen` hook removes about 1,150 LOC (medium-high risk, needs characterization tests for the 3 ws-aware and 4 horizon-aware workers).
- **Two in-process invoke paths construct a second, un-governed worker instance** on the same consumer group and supervisor key as the live worker (`substrate_worker/tools.py:66-70`, `analysis_worker/tools.py:66`). They skip the governor (`base.py:858-859`), ignore the compose cooldown/staleness env (`docker-compose.yml:236-237, 298-299`), and call `_tick`, which SETEX-overwrites the live key (`tools.py:74`, `analysis tools.py:71`). This is the highest-risk coupling. The fix is to reuse the live instances already held by `CalcHttpApp.workers` / `AnalysisHttpApp.workers`, but only after R-1 is fixed.
- **Plane scaffolds are duplicated and the calc side is the superset.** `dain_container.py` vs `analysis_container.py`: 143/249 non-blank lines identical. `runner.py` pair: 94/139 identical. `tools.py` pair: `_project` is a 14-line identical copy. Four copies of the supervisor-key liveness loop. Two governance FSMs: 26/65 identical. Host the shared scaffold under `substrate_worker/core/` (the only substrate_worker package analysis may import, per `tests/test_substrate_graph.py` and `analysis_worker/__init__.py:1-20`). Realistic removal is about 400 LOC plus about 160 LOC of orphan entrypoints.
- **Advertised-but-unwired surfaces:** `substrate_worker/tools.py:29-35` `invoke_tool_names()` is a catalogue used only by one test; the analysis control plane (`:8042`) has no in-repo client beyond deploy smoke on `/health` and `/dispatch-ticket` (`scripts/deploy-vps.sh:46-57`); `dispatch_intra_parallel()` (4 and 2) is asserted only by a test (`tests/test_governance_dispatch.py:119-120`), while the real width is env-driven (1 to 2).
- **Legacy pull-path analyzer, live only by side effect:** `analysis/market.py` (399) + `analysis/macro.py` (93) + `clients/coingecko.py` (29) + `commands/snapshot.py` + `snapshot.py` (90) are superseded by worker projections. They stay loaded because `analysis/__init__.py:3` eagerly imports `.market`. Verified: importing one analysis worker loads `market_service.analysis.market`, `analysis.macro`, and `clients.binance` (`.venv/bin/python` import probe). Removing them is about 680 LOC but is a product/doc decision (`README.md:16,224` documents the CLI).
- **Correctness risks found while auditing (verify at runtime before any consolidation touches the invoke or dedupe path):** (R-1) the heartbeat and dedupe state share one Redis key, and `_tick` overwrites it every cycle, so the dedupe Lua cannot suppress repeats in the live loop; (R-2) `substrate_worker/runner.py:213` discards one XREADGROUP batch with `noack=True`; (R-4) the analysis control plane binds `0.0.0.0` on the compose default network.

## 2. Findings table

Risk: L=low, M=med, H=high. LOC is removable lines estimated from the cited ranges, not measured. Categories follow the task: 1 coexisting generation, 2 duplicated scaffold/helper, 3 advertised-nonexistent, 4 dead code in live module, 5 test-shaped survivor.

| ID | Cat | Path(s):lines | Evidence (callers / refs) | Consolidation action | Risk | LOC |
|---|---|---|---|---|---|---|
| W-01 | 1,2 | `substrate_worker/{anchors 77-176, delta 114-221, density 146-269, ladders 72-171, large_print 82-170, migration 86-198, oi 127-230, signals 83-186, tape 131-243, technicals 83-199, tiers 88-187, volume_profile 44-132}_worker.py` `decide()` vs `core/base.py:324-461` | 12 overrides = 1,261 LOC; `ast`-normalised: anchors==ladders==tiers identical (non-doc); base has inert hooks for substrates: `_attach_derivatives` returns None when `DERIVATIVE_INPUTS` empty (`base.py:935-941`), `_attach_dependencies` when `DEPENDENCIES` empty (`base.py:960-966`). Workers `absorption`, `ofi_windows` have no override and run base. | Delete 12 overrides. Add per-worker `screen` gate hook to base (`base.py:301-311` default True). | M-H (ws arrival: delta/large_print/tape; horizons: density/migration/tape/technicals; screen ordering) | ~1,150 |
| W-02 | 2 | `_pairs`: `substrate_worker/anchors_worker.py:30`, `delta_worker.py:37`, `density_worker.py:53`, `ladders_worker.py:36`, `tape_worker.py:54`(depth), `oi_worker.py:41`(depth, list); `analysis_worker/floor_ledger_worker.py:28`, `wall_migration_worker.py:260`, `path_absorption_worker.py:39`. `_mid`: anchors:40, delta:47, density:63, ladders:46, oi:51, path_absorption:49 | ast-normalised byte-identical: `_pairs` ×7 (8L), `_mid` ×6 (8L) | Move to new `substrate_worker/core/book.py` (pure; analysis may import core). Unify depth variants with a param. | L | ~100 |
| W-03 | 2 | `substrate_worker/dain_container.py`: `_settings` 94-99, `health` 120-129, `build_workers` 102-117, `_governance` 148-171, `_dispatch_ticket` 202-235, `_invoke` 237-275, `_invoke_guarded` 277-313, provenance 341-351, `main` 393-403. `analysis_worker/analysis_container.py`: `_settings` 32-37, `health` 60-69, `build_workers` 40-57, `_governance` 120-137, `_dispatch_ticket` 85-118, `_invoke` 167-223, provenance 240-251, `main` 267-275 | 143/249 non-blank identical (57%). `_settings` 6L identical; `health` 10L identical; `_telemetry_status` 3L identical; `_health` ratio .86; `_governance` .76 (differs only by plane string and missing dedupe). | Single `PlaneHttpApp(spec)` in `substrate_worker/core/plane.py`. Two entrypoints become about 30-line wrappers. Keep calc superset (starvation, PG threading). | M (analysis response shapes change, see W-25) | ~150 |
| W-04 | 2,risk | `analysis_worker/analysis_container.py:238` `TCPSite(runner,"0.0.0.0",port)` vs `dain_container.py:63-91, 322-340` `_resolve_bind_address` / `_listener_addresses` | Calc resolves a single unicast IP; analysis binds every interface. `analysis` compose service has no `networks:` block (`docker-compose.yml:280-300`), so it sits on the default network that also carries `ooagent` and `poller`. | Adopt calc bind logic in shared `PlaneHttpApp` | M (security) | ~0 |
| W-05 | 2 | `substrate_worker/runner.py` 49-51 `_split_env`, 54-58 `_symbols`, 61-110 `build_workers`, 141-152 `governance_from_env`. `analysis_worker/runner.py` 34-36, 39-43, 46-84, 87-99 | 94/139 non-blank identical (68%). Analysis `build_workers` drops `window_minutes`, `depth`, `supervisor_ms` (`runner.py:73-83` vs `substrate runner.py:96-109`). | One `build_workers(spec, …)`; plane-specific knobs in spec | L-M | ~90 |
| W-06 | 4 | `analysis_worker/runner.py:102-148` `run_forever`, `:151-159` `main` | No caller. Only `analysis_container.py:41-45` and `healthcheck.py:24` import from this module (`_symbols`, `build_workers`, `governance_from_env`). Not in compose or pyproject. `ANALYSIS_WORKER_SPEC.md:142` cites `build_workers` only. | Delete | L | ~56 |
| W-07 | 2,4 | `substrate_worker/runner.py:155-197` `run_forever`, `:229-249` `main`, `:113-133` `_pg_store`/`_pg_strict` wrappers (used only by run_forever at `:165`), `:181` unused `fired` | Compose uses `dain_container` (`docker-compose.yml:220`). `python -m market_service.substrate_worker.runner` is documented (`SUBSTRATE_WORKER_SPEC.md:238`) but not used by compose. Running it next to the calc container is the collision `dain_container.py:26-35` forbids. | Delete, or make `main` refuse and point to `dain_container`. Update spec. | M (doc-driven) | ~85 |
| W-08 | 1,2 | `substrate_worker/runner.py:200-221` `run_once`; caller `dain_container.py:386-390` (`--once`) | Line 213 discards its `_read_once` result; line 214 reads again. Reader uses `noack=True` (`core/reader.py:100, 198`), so the first batch is dropped permanently. Duplicates `tools.invoke` (`tools.py:42-94`). | Replace `--once` with `tools.invoke_many`; delete `run_once`. | L (fixes a real loss) | ~22 |
| W-09 | 2 | `substrate_worker/tools.py`: `invoke` 42-94, `_drain` 97-102, `invoke_many` 105-132, `read_state` 135-163, `_project` 166-179, `_now_ms` 38-39. `analysis_worker/tools.py`: `invoke_one` 56-77, `invoke_many` 85-113, `read_state` 32-53, `_project` 16-29, `_now_ms_safe` 80-82 | `_project` 14L byte-identical. `read_state` ratio .55. `invoke_many` ratio .38 (same API names). `_now_ms` defined 6× across substrate_worker (`base.py:61`, `contracts.py:357`, `supervisor.py:37`, `tools.py:38`, `runner.py:224`, analysis `tools.py:80`). | One tools module parameterised by plane registry/keyspace/prefix. Use `core/base._now_ms` everywhere. | M | ~55 |
| W-10 | 1,risk | `substrate_worker/tools.py:66-70` (`worker_cls(store, symbol, window_minutes, depth, pg_store, pg_strict, telemetry)`) and `:74` `_tick`; `analysis_worker/tools.py:66` and `:71` | New instance in the live process: same group `<prefix>:<name>:<sym>` (`base.py:~190`), same supervisor key. No governor → `_govern` returns True (`base.py:858-859`); `_compute_slot` yields unbounded (`base.py:551-568`); PG breaker inert (`base.py:524-545`). Cooldown env not applied (only `runner.py:87-103` applies `SUBSTRATE_COOLDOWN_S`), and fresh instance has `_last_fire_ms=None` (`base.py:220, 455-457`), so cooldown never gates invoke-driven probe fires. Declared out of bounds: `PLANE_GOVERNANCE_SPEC.md:262-264`. Covered by `tests/test_inner_cli_invoke.py:39-40`, `tests/test_container_buses.py:145`. | Reuse live instances from `CalcHttpApp.workers` / `AnalysisHttpApp.workers` (governed, single-flight `_fire_lock`). Delete the second constructor. Requires R-1 fix first. | H | ~45 |
| W-11 | 3 | `substrate_worker/tools.py:29-35` `READ_TOOL`, `INVOKE_TOOL_PREFIX`, `invoke_tool_names()` | Only consumer: `tests/test_substrate_tools.py:28, 31, 39`. `nooa_harness/inference/tooling/registry.py:44` says the legacy `substrate.read` composite was removed. No agent registry lists a `substrate.<name>` invoke tool. `hermes/plugins/market/schemas.json:54-81` lists `substrate.<name>` only as ns.read namespaces. | Delete, or wire into the agent registry if product wants `substrate.<name>` invoke tools. | L | ~8 |
| W-12 | 3 | `analysis_worker/analysis_container.py:81-83` routes `/status`, `/invoke`, `/governance`, `/telemetry` (`:73-83`), handlers 120-223 | No in-repo client: `substrate_worker/control_client.py` is calc-only (`DEFAULT_BASE_URL` :34), used only by `commands/nooa_cli_ext.py:362`. `scripts/deploy-vps.sh:46-57` hits only `/health` and `/dispatch-ticket`. `hermes/profile/HERMES.md:58` says agents cannot see control planes. Compose publishes `127.0.0.1:8042` (`:288`). | Decide: keep `/health` + `/dispatch-ticket`; prune or add a client for the rest. | L-M | ~70 if pruned |
| W-13 | 3,4 | `governance/fsm.py:341-343` (base), `calculation_fsm.py:54-55`, `analysis_fsm.py:52-53` `dispatch_intra_parallel()` | Only consumer: `tests/test_governance_dispatch.py:119-120` (asserts 2 and 4). Real invoke width is env: `substrate_worker/tools.py:120` (`SUBSTRATE_INVOKE_CONCURRENCY`, default 2) and `analysis_worker/tools.py:102` (`ANALYSIS_INVOKE_CONCURRENCY`, default 1). Docs disagree: `substrate tools.py:115` says "calc = 4", `analysis tools.py:94` says "analysis = 2". | Delete the FSM method (or make tools read it). Fix docs. | L | ~12 |
| W-14 | 4 | `governance/analysis_fsm.py:37-40` `ANALYSIS_HEAVY` | Never read: `dispatch_group_rank` (`:46-50`) checks only LIGHT. Names `macro`, `market`, `liquidations`, `oi` match no analysis worker (registry: regime, wall_migration, oi_analysis, liquidation, demand, stage, path_absorption, auction, floor_ledger). | Delete tuple. | L | ~4 |
| W-15 | 2 | `governance/calculation_fsm.py:28-77` vs `analysis_fsm.py:30-78` | 26 of 65 non-blank lines identical; same 3 hooks, same `_plane_rules` shape. | One `PlaneGovernanceFSM` driven by a plane spec (LIGHT/HEAVY tuples, rule, intra width, concurrency). | L | ~40 |
| W-16 | 4 | `governance/__init__.py:93-~110` `governor_for_plane` | Grep: definition + `__all__` only. Zero callers. | Delete. | L | ~18 |
| W-17 | 4 | `substrate_worker/healthcheck.py:74-99` `run_check`, `main` | No compose/pyproject/caller. Module docstring (`:6-7`) says it is the compose `substrate-workers` healthcheck; that service no longer exists (compose uses `calc_healthcheck`, `docker-compose.yml:264`; `SUBSTRATE_WORKER_SPEC.md:240, 288` stale). `check_workers` (`:25-36`) and `check_starvation` (`:39-71`) are live. | Delete `run_check`/`main`. Keep the two live helpers. | L | ~28 |
| W-18 | 2 | `dain_container.py:120-129` `health`; `analysis_container.py:60-69` `health`; `substrate_worker/healthcheck.py:25-36` `check_workers`; `analysis_worker/healthcheck.py:27-35` inline loop | Four copies of `await redis.get(w._supervisor_key) is None`. | One `check_supervisors(store, workers)` in `core/`. | L | ~30 |
| W-19 | 2 | `substrate_worker/calc_healthcheck.py:18-32` vs `analysis_worker/healthcheck.py:17-37` | 21/29 non-blank identical. Both are live compose entrypoints (`docker-compose.yml:264, 313`). | Keep both entrypoints. Share the body (see W-18). | L | ~20 |
| W-20 | 4 | `analysis_worker/runner.py:64` `depth` (never passed, `:73-83`); `substrate_worker/runner.py:181` `fired`; `analysis_worker/tools.py:67` unused `_now_ms` import; `substrate_worker/evidence.py:33` `EVIDENCE_CACHE_TTL_S` alias (0 refs; test uses `_EVIDENCE_CACHE_TTL_S`, `tests/test_evidence_cache.py:92`); `analysis_container.py:269` `--once` "reserved (not used)" | Grep and AST confirm each is unused. | Delete. | L | ~6 |
| W-21 | 5 | `analysis/wall_migration.py:61-80` `fuel_ratio` | Only consumer: `tests/test_analysis_m3.py:15, 38` (alias `wall_fuel`). Same name as live `analysis/path_absorption.py:37`, used by `analysis_worker/path_absorption_worker.py:20-24`. Different signature and semantics. | Retire or rename the test-only copy. Do not merge. | L | ~20 |
| W-22 | 1,5 | `analysis/market.py` (399), `analysis/macro.py` (93), `clients/coingecko.py` (29; sole consumer `macro.py:88-93` `analyze_global_market`, zero callers), `commands/snapshot.py` (45), `snapshot.py` (45), `tests/test_contract.py` (66), `manifest.py:42-50` CLEAN_MODULES; `analysis/__init__.py:3` eager `from .market import analyze, render` | Loaded only via side effect. Verified with `.venv/bin/python`: after `import market_service.analysis_worker.auction_worker`, `sys.modules` contains `analysis.market`, `analysis.macro`, `clients.binance`. No runtime caller of `analyze`/`render`. `README.md:16, 224` documents the CLI. `commands/run_all.py` imports `manifest` strings only. | Step 1: drop the eager re-export in `analysis/__init__.py` (1 line). Step 2: retire the chain after product decision. `idiosyncratic` has no worker consumer. | M (doc/CLI and test_contract) | ~680 |
| W-23 | 2 | `_funding_rate`: `analysis/demand.py:53-62`, `analysis_worker/demand_worker.py:49-56`, `analysis_worker/regime_worker.py:40-49`; inline copies `auction_worker.py:51`, `stage_worker.py:87` | Not identical. Precedence: demand.py `funding`-first; demand_worker `last_funding_rate`-first; regime has no `funding` key; demand.py returns on bad value via `continue`, regime returns None. | One `funding_rate(snapshot, keys=…)` with per-caller precedence and characterization tests. | M (behavioural) | ~30 |
| W-24 | 2 | `_float`: `analysis_worker/stage_worker.py:36-43` ≡ `demand_worker.py:40-47`. `_num`: `calculations/substrates/ofi_windows.py:19-27` ≡ `analysis/floor_ledger.py:23-31` | Byte-identical bodies. | Move into `substrate_worker/core/numeric.py`. Analysis may import core; calc substrates may not import analysis. | L | ~18 |
| W-25 | 2 | `/invoke` shape: `dain_container.py:298-301` deferred `{symbol,invoked,fired,reports,dispatch_ticket}` and `tools.py:127-132`, vs `analysis_container.py:209-212, 222` `{symbol,results,dispatch_ticket}` and `analysis tools.py:114`. `read_state(mode="full")`: snapshot path returns `{payload,age_ms}` wrappers (`tools.py:156-157`); named-list and analysis return bare payload (`tools.py:153`, `analysis tools.py:45-53`). | Consumer of the substrate shape: `interaction_plane/reads.py:29, 84` (`read_warm`). | Pick one contract, then consolidate. | M | ~0 |
| W-26 | 2 | `governance/__init__.py:49-68` `build_calculation_governor` vs `:71-90` `build_analysis_governor` | Identical except FSM class and manifest function. | One builder parameterised by plane spec. | L | ~18 |
| W-27 | 2 | `analysis_worker/runner.py:64` `DEPTH_LEVELS or 500` vs `config.py:22-29` `default_depth_levels()`; `runner.py:73-83` omits `supervisor_ms` (so `SUBSTRATE_SUPERVISOR_MS` never applies to analysis) | Config drift. | Use shared config resolver. | L | 0 |
| W-28 | 4 | `governance/calculation_fsm.py:35-52` `CALC_LIGHT`/`CALC_HEAVY` | `absorption` and `ofi_windows` are in neither tuple, so they silently rank 2 (`:52`). Docstring `:41-43` says "12 calculation workers"; registry has 14 (`substrate_worker/__init__.py:37-52`). | Make tiering explicit for all 14. Fix docstring. | L | 0 |

Registry sanity (all pass): substrate registry 14 keys = 14 `SUBSTRATE_NAME`s = 14 `*_worker.py` files; analysis registry 9 keys = 9 `SUBSTRATE_NAME`s = 9 files; every analysis `INPUT_STREAMS`/`DEPENDENCIES` name resolves to a substrate in the registry. Default `SUBSTRATE_WORKERS`/`ANALYSIS_WORKERS` = `all` (`docker-compose.yml:233, 296`), so every registered worker is constructed by `build_workers`. No orphan registry entries.

### Substrate and analysis worker inventory

| Worker | File | Side | ws | horizons | cooldown/staleness (profile) | own decide (LOC) | screen | Consumed in plane |
|---|---|---|---|---|---|---|---|---|
| anchors | anchors_worker.py | calc | no | — | 30/120 | 100 (identical to ladders, tiers) | yes | no (ns.read only) |
| density | density_worker.py | calc | no | 4h | 30/120 | 124 | yes | wall_migration, path_absorption, floor_ledger |
| delta | delta_worker.py | calc | WS | — | 60/180 | 108 | no | wall_migration, demand |
| ladders | ladders_worker.py | calc | no | — | 30/120 | 100 | yes | no |
| large_print | large_print_worker.py | calc | WS | — | 5/60 | 89 | no | no |
| migration | migration_worker.py | calc | no | 1h,4h | 300/900 | 113 | no | stage |
| oi | oi_worker.py | calc | no | — | 60/300 | 104 | yes | oi_analysis, liquidation, regime, auction, demand, path_absorption, wall_migration, stage |
| signals | signals_worker.py | calc | no | — | 15/120 | 104 | yes (16L) | no |
| tape | tape_worker.py | calc | WS | 1h,4h | 60/180 | 113 | no | demand, regime, auction, wall_migration, path_absorption, floor_ledger |
| technicals | technicals_worker.py | calc | no | 1h,4h | 60/300 | 117 | no | stage, oi_analysis, liquidation |
| tiers | tiers_worker.py | calc | no | — | 30/120 | 100 (identical to anchors, ladders) | yes | no |
| volume_profile | volume_profile_worker.py | calc | no | — | 60/300 | 89 | no | no |
| absorption | absorption_worker.py | calc | no | — | 60/600 | inherits base | no | no (overrides `_cached_evidence` to read micro.events) |
| ofi_windows | ofi_windows_worker.py | calc | no | — | 30/300 | inherits base | no | no |
| regime | analysis_worker/regime_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |
| wall_migration | wall_migration_worker.py | analysis | — | — | 30/600 | inherits base | — | ns.read |
| oi_analysis | oi_analysis_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |
| liquidation | liquidation_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |
| demand | demand_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |
| stage | stage_worker.py | analysis | — | — | 300/600 | inherits base | — | ns.read |
| path_absorption | path_absorption_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |
| auction | auction_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |
| floor_ledger | floor_ledger_worker.py | analysis | — | — | 60/600 | inherits base | — | ns.read |

Boilerplate a base class absorbs: `decide` 1,261 LOC (12 overrides), `screen` 5 identical 6-line bodies (30 LOC), `_pairs`/`_mid` about 100 LOC. Total about 1,390 upper bound, about 1,150 realistic after keeping one hook per worker.

Every substrate and analysis worker is dispatched (see registry sanity). The 8 substrate projections not consumed by any analysis worker (anchors, ladders, large_print, signals, tiers, volume_profile, absorption, ofi_windows) are read only through ns.read. They are not orphans; see section 4.

### Repeated code: duplicated line-level metrics

| Pair | Identical non-blank lines | Note |
|---|---|---|
| dain_container.py vs analysis_container.py | 143 / 249 (57% of smaller) | `_settings`, `health`, provenance block identical |
| substrate runner.py vs analysis runner.py | 94 / 139 (68%) | `build_workers` 0.58, `run_forever` 0.82 |
| substrate tools.py vs analysis tools.py | 17 / 94 (18%) | `_project` 14/14 identical |
| calc_healthcheck.py vs analysis healthcheck.py | 21 / 29 (72%) | |
| calculation_fsm.py vs analysis_fsm.py | 26 / 65 (40%) | |
| anchors/ladders/tiers `decide` | byte-identical (non-doc) | |

## 3. Duplication anatomy

**A. Worker fire-cascade (`decide`/`screen`).** Concept: WHEN a worker fires (schema check, cold start, recovery, staleness, rollover, arrival gate, screen, min-depth gate, probe, cooldown, `_fire`).
- Implementations: `SubstrateBase.decide` (`core/base.py:324-461`, the generic version), plus 12 worker overrides (W-01).
- Keep: `base.decide`. It is a strict superset: it adds `_fold_rows`, horizon backfill, per-horizon staleness, `_attach_derivatives`, `_attach_dependencies`, and `rows or ws_rows` high-water. The overrides' extra work is inert for substrates. Analysis already uses it.
- Behaviour to preserve: for the 9 raw-only workers, `ws_rows` is always `[]` (`core/reader.py:218-219`), so base's `bool(rows) or bool(ws_rows)` equals the override's `bool(rows)`. The only real per-worker delta is the `screen` gate: `latest = raw.latest` then `self.screen(...)` (ladders `decide` ~`:130-138`). Move that to a base hook.

**B. Book helpers (`_pairs`, `_mid`).** Concept: normalise `[[price, qty], …]` to float tuples and take the mid.
- Implementations: 9 `_pairs` and 6 `_mid` byte-identical copies (W-02), plus `calculations/substrates/delta.py:16` (stricter variant) and `calculations/substrates/density.py:289` (nested).
- Keep: one `core/book.py`. Analysis may import from `substrate_worker.core`; a calc-substrate module may not import a sibling substrate (graph rule), so the helper cannot live in `calculations/substrates`.

**C. Plane HTTP app (`CalcHttpApp` vs `AnalysisHttpApp`).** Concept: the control plane (health, status, telemetry, governance, invoke, dispatch-ticket).
- Keep: `CalcHttpApp` as the base. It is the superset: `_status` adds starvation (`dain:189-193`), PG threading (`:291, 305`), probe listener and resolved bind (`:322-360`). Analysis contributes only the key name (`analyses` vs `substrates`) and the `plane` string.
- Host: `substrate_worker/core/plane.py`. Analysis may import core, so it stays inside the existing graph rule.

**D. Runners (`build_workers`, `governance_from_env`, `_symbols`, `run_forever`, `main`).**
- Keep: the substrate `build_workers` (it threads window, depth, cooldown/staleness env, supervisor_ms). Analysis is a strict subset.
- Delete: analysis `run_forever`/`main` (W-06) and substrate `run_forever`/`main`/`run_once`/`_pg_*` (W-07, W-08). Containers already own the entrypoints.

**E. Invoke and read tools.**
- Keep: the substrate `invoke` report contract (`trigger_source`, `dormant_reason`, `last_error`, `available`) and `_project`. Fix the `read_state(mode=full)` shape first (W-25).
- Delete: the second constructor (W-10). Reuse the live instances.
- Analysis `invoke_one` is a strict subset (no ws reads, no report contract, raises `ValueError` on unknown name instead of returning a structured report).

**F. Liveness (`health`, `check_workers`, inline loops).**
- Keep: `substrate_worker/healthcheck.check_workers` and `check_starvation`, which already have live callers. Move them to `core/`. Four copies collapse into one (W-18).

**G. Governance FSM pair.**
- Keep: `governance/fsm.PlaneGovernanceFSM` (`fsm.py:61`, hooks `:317-346`). The two subclasses become tables plus one rule function (W-15).
- Delete: `ANALYSIS_HEAVY` (W-14), `dispatch_intra_parallel` (W-13, unless wired). Duplicate governor builders collapse (W-26). `governor_for_plane` is orphan (W-16).

**H. Cross-plane numeric helpers.** `_float`, `_num`, `_funding_rate` (W-23, W-24). `_funding_rate` variants have different precedence, so merge only with explicit precedence and characterization tests. `_float` and `_num` are identical and can merge into `core/numeric.py`.

**I. Legacy pull-path analyzer.** `analysis/market.py` + `macro.py` + `coingecko.py` + `commands/snapshot.py` + `snapshot.py` (W-22). Superseded by worker projections and `runtime/read_paths.py` (`read_analysis_snapshot`, `read_substrate_snapshot`).

**Where shared code should live.** Substrate side (`core/`), because it is already the superset and is the only substrate_worker package analysis may import (`analysis_worker/__init__.py:1-20`, `tests/test_substrate_graph.py:89-100` forbids workers from importing runtime or clients). Neutral `market_service/runtime/` helpers are not reachable from substrate workers.

## 4. "Looks dead but is NOT" (do not consolidate these blindly)

1. **`substrate_worker/calc_healthcheck.py` and `analysis_worker/healthcheck.py`.** They have no importers, so the parent's 40-file unreachable list includes them. They are compose roots: `docker-compose.yml:264` and `:313`. Keep both entrypoints; share the body only.
2. **`substrate_worker/healthcheck.check_workers` and `check_starvation`.** Live: `calc_healthcheck.py:25`, `dain_container.py:189-193` (`_status` starved field). Only `run_check`/`main` (W-17) are orphan.
3. **`substrate_worker/tools.invoke` and `analysis_worker/tools.invoke_one`.** Live via `dain_container.py:288, 303` and `analysis_container.py:200, 214`. They are declared out of governance bounds (`PLANE_GOVERNANCE_SPEC.md:262-264`) but are reachable by `POST /invoke`. Consolidating them changes real behaviour (W-10).
4. **`analysis/__init__.py`'s `from .market import …`.** Looks like dead re-export; it is load-bearing. Deleting `market.py` without editing `__init__` breaks every analysis worker import (`analysis_worker/*_worker.py:18-28` import `market_service.analysis.<x>`).
5. **`analysis/macro.py` `idiosyncratic`.** Looks dead; tested by `tests/test_analysis_folds.py:3, 46-50` and reachable only through `analyze_macro`, which is reached only through `market.py`. Retire with the chain (W-22), not separately.
6. **`calculations/composition.py` `run_calculations`/`run_analysis`.** Zero production callers (grep: tests and the `pipeline.py` re-export only), but `SUBSTRATE_GRAPH` is live: `governance/manifest.py:112-114` imports it, and `calculation_fsm.py:74` checks against it. Extract `SUBSTRATE_GRAPH` before deleting anything around it. This is cross-scope (calc) and is flagged for the calc scout.
7. **`substrate_worker/runner.run_once`.** Looks like a smoke leftover, but `dain_container.py:386-390` (`--once`) and `SUBSTRATE_WORKER_SPEC.md:252` (acceptance step) use it. It has the R-2 bug; replace, do not silently delete.
8. **`substrate_worker/runner.run_forever`/`main`.** Documented as `python -m market_service.substrate_worker.runner` (`SUBSTRATE_WORKER_SPEC.md:238`). Not compose-wired. Decide with docs owner before removal (W-07).
9. **`substrate_worker/tools.invoke_tool_names`.** Looks like dead code, but it is the only tool catalogue for `substrate.<name>` (W-11). Deleting it is a product decision about agent-invokable substrates.
10. **`dispatch_intra_parallel` (4 and 2).** Looks dead, and it is test-only. Do not wire it blindly: the real width is `SUBSTRATE_INVOKE_CONCURRENCY` (default 2) and `ANALYSIS_INVOKE_CONCURRENCY` (default 1). Pick one source before touching either.
11. **The 8 substrate projections with no analysis consumer.** anchors, ladders, large_print, signals, tiers, volume_profile, absorption, ofi_windows. Not orphans: `hermes/plugins/market/schemas.json:54-81` exposes them as ns.read namespaces, and `read_paths.read_substrate_snapshot` iterates the whole registry (`read_paths.py:~248-257`).
12. **`analysis/oi.py` and `analysis/wall_migration.py` bottom re-export blocks** (`oi.py:114-120`, `wall_migration.py:361-366`). They look like duplicates of `calculations/substrates/{positioning,anchors,tiers}`. They are identity seams asserted by `tests/test_substrate_graph.py:257-300` (`LegacySeamIdentityTests`, `assertIs`). Do not delete without updating that test.
13. **`analysis/wall_migration.fuel_ratio` vs `analysis/path_absorption.fuel_ratio`.** Same name, different math. Not duplicates; the wall variant is test-only (W-21), the path variant is live.
14. **`_funding_rate` copies.** Not identical: different key precedence and error semantics (W-23). Merging without characterization changes numbers.
15. **`substrate_worker/evidence.py` `_EVIDENCE_CACHE_TTL_S` vs `EVIDENCE_CACHE_TTL_S`.** The underscore name is live (`evidence.py:63, 86`) and is the one tests use. The public alias is dead (W-20).
16. **`absorption` and `ofi_windows` substrates have no `decide` override.** Looks special, but they simply inherit base. They prove base is safe as the default for raw-only workers.
17. **`dain_container._listener_addresses` and the probe listener.** Looks like test scaffolding; live via compose `PROBE_*` env (`docker-compose.yml:244-245, 262-264`) and `dain_container.py:354-361`.
18. **`dain_container /dispatch-ticket` and analysis `/health`.** Look like operator-only routes. Live: `scripts/deploy-vps.sh:46-57` smoke test. Keep them even if other analysis routes are pruned (W-12).

## 5. Runtime-check, risk, and open questions

Static findings above that need a live run before action:

- **R-1 heartbeat/dedupe key collision (HIGH correctness, verify first).** `supervisor.run_forever` runs `_handle_rows` then `_tick` each cycle (`supervisor.py:64-65`). `_tick` SETEX-writes heartbeat JSON to `_supervisor_key` (`:103-105`). `DEDUPE_LUA` GETs and SETs the same key (`governance/dedupe.py:28, 39`) and compares `high_water`/`trigger_source` from the stored JSON. The heartbeat payload has neither field (`supervisor.py:83-96`), so the next dedupe compares against `""`. Static reading: the dedupe cannot return "0" in the live loop. `CoreDedupeTests` (`tests/test_substrate_worker_core.py:393-405`) calls `_dedupe` in isolation and never interleaves `_tick`. The docstring at `tests/test_worker_construction_boundary.py:1-15` says dedupe state "lives under that same key" but does not address the per-cycle overwrite. Check: GET the supervisor key right before and after a fire in a running calc container.
- **R-2 `run_once` drops a batch (L).** `runner.py:213` result discarded, reader is `noack=True` (`core/reader.py:100, 198`). Check: XLEN and consumer PEL before and after `dain_container --once`.
- **R-3 invoke resets live observability.** `tools.py:74` and `analysis tools.py:71` `_tick` overwrite `fired`, `last_error`, `dormant_reason` on the live key. `check_starvation` (`healthcheck.py:39-71`) reads the same key. Check: call `POST /invoke`, then GET `/status` and `/health`, compare `fired` before and after.
- **R-4 analysis control plane on `0.0.0.0` (M).** `analysis_container.py:238`. The analysis service has no `networks:` block (`docker-compose.yml:280-300`), so it is on the default network with `ooagent` and `poller`. Check: from `ooagent`, `curl analysis:8042/invoke` with a valid symbol.
- **R-5 dispatch guard fails open (M).** `dain_container.py:286-296` and `:228-234`; `analysis_container.py:198-207` and `:111-117`. Governor build exception turns into an ungated invoke. Dedupe, by contrast, is fail-closed (`governance/dedupe.py` module docstring). Check: force `build_calculation_governor` to raise and POST `/invoke`.

Open questions:

1. Is the invoke path's missing governor (W-10) an accepted design, or a gap that the declared-bounds table in `PLANE_GOVERNANCE_SPEC.md:262-264` is waiting to close? Affects whether reusing live instances is allowed.
2. Does any operator or runbook outside this repo run `python -m market_service.substrate_worker.runner`, `…substrate_worker.healthcheck`, or `…commands.snapshot`? Static search finds only README and spec references.
3. Has anything ever hit analysis `:8042` other than the deploy smoke test? Check container logs for `/invoke`, `/status`, `/governance`.
4. Do the 8 non-analysis-consumed substrate projections get read by any agent prompt or skill? Check `hermes/profile/skills/market-doctrine/SKILL.md` and ns.read logs.
5. For the decide cascade (W-01): do the 3 ws-aware workers (delta, large_print, tape) need the ws high-water tweak `(rows or ws_rows)` in their cold-start path, or does base already produce the same `high_water`? Needs characterization tests per worker (cold start, staleness, recovery, screen-quiet, horizon staleness, ws arrival).
6. Does `analysis/__init__.py`'s eager import matter for the hermes image or any `market_service.analysis.analyze` consumer outside `market_service/`? Static grep: none. Confirm in the built image.
7. Substrate `read_state(mode="full")` shape (W-25): does `interaction_plane/reads.py:29` (`read_warm`) pass `mode="full"` from any CLI flag? If so, the snapshot-vs-named shape difference is user-visible.
8. Per `test_substrate_phase3.py:186-207` and `test_substrate_worker_core.py:275-297`, which tests will break when `check_workers`/`check_starvation` move to `core/`?

## Acceptance report

```acceptance-report
{
  "criteriaSatisfied": [
    {
      "id": "criterion-1",
      "status": "satisfied",
      "evidence": "Concise result in sections 1-5: 28 consolidation findings (W-01..W-28) with path:line and grep/AST/difflib evidence, 5 correctness risks (R-1..R-5), worker inventory for 14 substrate + 9 analysis workers, 18 looks-dead-but-live items, and 8 runtime open questions. Residual risks listed below."
    }
  ],
  "changedFiles": [],
  "testsAddedOrUpdated": [],
  "commandsRun": [
    {
      "command": "rg -n across market_service/ hermes/ tests/ docs/ docker-compose.yml scripts/ (callers for run_once, run_forever, invoke_one, invoke_tool_names, dispatch_intra_parallel, _funding_rate, fuel_ratio, ANALYSIS_HEAVY, governor_for_plane, EVIDENCE_CACHE_TTL_S, 8042, analysis import sites)",
      "result": "passed",
      "summary": "Each target's live/test/dead consumers recorded in the findings table."
    },
    {
      "command": "python3 ast/difflib scripts over substrate_worker/*_worker.py, analysis_worker/*, containers, runners, tools, healthchecks, governance FSMs (read-only)",
      "result": "passed",
      "summary": "decide pairwise mean 0.85 over 66 pairs; _pairs x7 and _mid x6 byte-identical; container 143/249; runner 94/139; FSM 26/65."
    },
    {
      "command": ".venv/bin/python -c 'import market_service.analysis_worker.auction_worker' then sys.modules check",
      "result": "passed",
      "summary": "clients.binance, analysis.market, analysis.macro, calculations.substrates.signals all loaded: confirms eager-import liveness of analysis/market.py."
    }
  ],
  "validationOutput": [
    "No source files edited; no tests run; no compose or Redis runtime exercised.",
    "Static line numbers verified by re-reading the cited ranges; LOC figures are estimates from those ranges."
  ],
  "residualRisks": [
    "R-1 (heartbeat overwrites dedupe state every cycle) is a static inference, not reproduced in Redis. If false, W-10 can proceed sooner.",
    "R-2 and R-3 are static inferences from code paths; not exercised against a live stream.",
    "LOC estimates are not measured after edit; W-01 realistic removal depends on characterization tests not yet written.",
    "Cross-scope items (composition.py run_* test-only, clients/coingecko.py, calculations/orderbook.py and flow.py test-shaped) are flagged but belong to the calc scout."
  ],
  "noStagedFiles": true,
  "diffSummary": "No repo changes. Report written only to the authoritative output path.",
  "reviewFindings": [
    "blocker: none for repo edits; the invoke-path governance bypass (W-10) and heartbeat/dedupe collision (R-1) must be resolved before consolidating the invoke path.",
    "high: W-10 invoke path builds second worker instance on live group and supervisor key (substrate_worker/tools.py:66-74; analysis_worker/tools.py:66-71).",
    "medium: R-4 analysis control plane binds 0.0.0.0 (analysis_worker/analysis_container.py:238)."
  ],
  "manualNotes": "Task asked for docs/consolidation/C_workers.md; per run instructions the only written artifact is the authoritative C.md path. Parallel-scope items (composition.py, clients/coingecko.py, calc test-shaped seams) are noted, not audited in depth. The SUBSTRATE_WORKER_SPEC and ANALYSIS_WORKER_SPEC docs are stale on service names and entrypoints (W-07, W-17)."
}
```
