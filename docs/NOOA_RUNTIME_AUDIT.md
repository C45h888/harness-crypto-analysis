# NOOA runtime audit: hard track and answer delivery

This describes the Python runtime behind the `ooagent` process and the `nooa market inference` command. It is not the older analyst-suite design or a CodeAct implementation.

## What runs today

1. **Host:** `market_service/commands/nooa_cli.py` mounts the project's commands into the NOOA CLI. `market inference run` enters `nooa_harness/inference_runner.py`, resolves captured symbol/venue, opens stores and an LLM client, and invokes one wake/cycle. It is not an autonomous worker that wakes itself.
2. **Outer loop:** `engine/core/runner.py::OUTER_SEQUENCE` runs wake → comprehension → plan-bound acquisition → evidence → reasoning → validation → output. Comprehension freezes a task plan (with one optional assessment); acquisition builds a deterministic digest. The model then asks for registered tools in JSON. `engine/core/driver.py`, `engine/controller.py`, the registry, and the FSM decide which calls run and record outcomes. The LLM cannot execute arbitrary Python in this runtime.
3. **Hard track:** under REASONING/ANALYSIS, the controller walks **assemble** (OFI, depth, join) → **interpret** (fit, distribution, decay, forecast proof) → **hypothesize** (H0 test and conditional forward scenario). A position requires an in-position execution and the required outcomes; merely naming a phase or a tool is not proof. A deterministic foundation refusal halts the track and offers one reformulation. Interpret/hypothesize refusals may count as attempted work and carry forward as findings. Validation also needs the discipline audit and checks that scenario results and target-bearing directives answer the bound question.
4. **Output:** the model collapses the evidence, derives a structured response, and gets one correction opportunity. An optional final ANSWER turn may reword prose but cannot change structured gate facts. `engine/core/answer.py` renders the structured answer; the engine freezes the same text plus the structured object on the canonical record. Placement publishes the live Redis projection and uses Postgres for exact historical reads where configured. A record write failure is separate from delivery failure.

## What this pass fixed

| Symptom | Change |
| --- | --- |
| A usable join did not dispatch, or a zero-pair join looked usable | Active-position prompts show the actual next calls with an allowed window/horizon. After both bases succeed, an empty follow-up can trigger one attributed engine-owned join through the same gates. A zero-pair join is a refusal. Forecast proof is restricted to the live interpret position; the acquisition digest does not count. |
| Turn extraction masked model actions and late prose could not repair a closed track | Separate MiniMax scratch text from streamed answer content, select a single JSON turn, record positioned dispatch receipts, and stop validation repairs when reasoning closed with required work missing. A complete P6 can replace stale draft citations, and validation can dispatch the required discipline audit once through its registered recovery home. Authoring-only turns use a narrow prompt and [MiniMax-M3 direct response mode](https://platform.minimax.io/docs/api-reference/text-openai-api#thinking-control); reasoning and tool decisions retain normal model deliberation and the same gates. |
| COLLAPSE denied reads or accidentally discarded a good earlier recall | Authorize only `memory.recall` in OUTPUT/COMPOSITION. If the model did not request a read and no earlier successful read exists, make one bounded lookup in the active task segment. A denied or empty refresh cannot erase a successful recall. DERIVE, correction and ANSWER see the same bounded, non-citable historical context. |
| A halted batch could keep running or replay the reformulation | Stop at the foundation refusal; admit at most one changed call of the halted tool on the reformulation turn; do not replay it. The last allowed reasoning turn can still dispatch the batch it already returned. |
| A track could claim SYNTHESIS on exhaustion; validation could drop scenario/directive misses | Close incomplete tracks at ANALYSIS. Include scenario equality and directive requirements in the content verdict, enforce the hard floor separately from advisory earlier-loop gaps, and reject `unevaluable` when a real evaluation supplies a verdict. |
| Model JSON could pass output checks but crash canonical record construction | Check persistence shape before placement, allow the bounded correction, and omit malformed values with explicit conformance findings instead of substituting invented facts or throwing away valid prose. Keep the validated probability bands, numeric values, and basis paths as the comparison authority, not just the chosen H0/H1. |
| Final rewriting could replace a useful answer with a stub, or the optional transport schema could drop fields | Keep the foundation summary if a nonblank rewrite falls below the floor; mark that fallback. Do not apply the generic narration schema to distinct assessment/output turns. |
| A cycle could report delivery without an answer, or answer read-back could read the wrong run | Synthesis degradation can still settle the *diagnostic cycle* by policy, but reports `delivery.delivered: false` and `delivery.status: no_answer`. A real render or sink error remains `delivery_failed`. Redis latest is only a fallback for an explicit run ID if the ID matches. A revised scenario shows both evaluated and originally requested scope. |

### Semantic leakage: what was reproduced and closed

| Boundary | Reproduced failure | New behavior |
| --- | --- | --- |
| Host → model tool dispatch | A SOLUSDT/futures inference accepted an ETHUSDT or spot forecast as the proof of its own forecast. | Dispatch binds both symbol and venue to the host scope. Mismatches are denied before execution and never enter the outcome ledger as proof. Equivalent aliases are normalized. A digest alone is not enough in the cross-market regression. |
| Tool result → citation | The resolver accepted a real field name anywhere in a bogus path and did not resolve the true nested ΔP value. A numerical ΔP could reach the frozen answer with the wrong sign/value. | Read exact fields and explicit list indices, with a small explicit shorthand map. Correct resolvable echoes from the tool result; remove unresolved numeric citations that claim to be tool readings. Record the correction or omission in the evidence assembly trail. |
| Refusal → gate exception | A fabricated `→ refusal` could bypass citation-value checks and excuse a non-argmax adjudication. | The exact refusal syntax must reference a classified refusal in the run. The faked citation cannot authorize a ranking exception. The output carries the tool's reason, not the model's number or explanation as the refusal cause. |
| Validation → output correction | DERIVE could drop the target directive after validation and still publish without the correction pass. | Validation, output gating, and rendering share the directive citation classifier. A missing directive or actual scenario citation can trigger the existing correction; persisting omissions are flagged rather than filled with invented references. |
| Scenario verdict → frozen answer | A model could preserve a verdict but change the exceedance/window count, or give a decisive answer when the tool and data gate were inconclusive. | The bound scenario checks echoed evaluation fields. A run with usable data but inconclusive reachability remains `inconclusive`; a deterministic refusal is `unevaluable`. The answer carries the validated scenario block, not the replacement proposed by DERIVE or ANSWER. |
| Hypothesis → frozen answer | A valid fitting gate or fixed one-sided return test could be presented as confirmation of the user’s H0/H1; DERIVE could swap hypothesis text or probabilities after validation. | Fit quality, the fixed test, and the authored proposition are distinct. Without a claim-specific test the generic hypothesis verdict is `inconclusive`. The accepted proposition and adjudication survive output; incompatible rewrites are flagged. Adjudication rejects fake tool basis paths and non-finite/out-of-range probabilities. |
| Foundation → ANSWER prompt | Cutting a serialized object at a character limit could produce invalid JSON and erase the late findings/conformance fields. | DERIVE and ANSWER receive bounded valid JSON; authority fields are loaded first and omitted material is signaled. ANSWER may reword summary, limitations and model separation, but cannot independently change scenario or confidence. |

`settled` describes the cycle, not the quality of its prose or whether there is an answer. In machine output, check `cycle.delivery` and `record.answer.conformance` separately. `cycle.final_validation` describes the output-stage candidate once one is authored; it can flag that draft even when the earlier validation gate passed and the frozen answer preserves the validated facts. Treat `record.answer.gate_data` as the structured result and `record.answer.answer` as the authored reading. A clean structural result does not certify every free-form claim.

## How to verify

```bash
# Deterministic replay: no live model or market capture required
.venv/bin/python -m pytest -q tests/test_loop_regressions.py tests/test_semantic_authority.py \
  tests/test_track_characterization.py tests/test_cycle_characterization.py \
  tests/test_output_authoring.py tests/test_scenario_contract_surface.py \
  tests/test_answer_surface.py tests/test_canonical_placement.py

# Operator smoke run with Docker Compose and the documented DB/model environment configured.
# Start capture and calculation; allow time for usable SOLUSDT futures windows to accumulate.
docker compose up -d poller microstructure-capture calculation
docker compose run --build --rm ooagent market inference run SOLUSDT --venue futures \
  --task 'Explain the evidence' --json
# Keep record.run_id from the JSON; read that exact record without invoking the model again.
docker compose run --rm ooagent market inference answer SOLUSDT --venue futures --run-id RUN_UUID
docker compose run --rm ooagent market inference read SOLUSDT --venue futures --run-id RUN_UUID
```

SOLUSDT/futures is the default and the primary smoke-test scope. The active Redis poller identity remains authoritative; if the stack is capturing a different market, the runner returns an identity mismatch instead of silently retargeting. The explicit CLI `run` command requests one manual wake; `--force` is a legacy equivalent. Neither bypasses the scope, tool, evidence, or output gates. A direct runner call with no wake or manual request still returns `no_wake` without opening the model client.

`run --json` emits one JSON document. The default human view still prints the prose answer before the diagnostic JSON. `answer` emits just the frozen prose, without re-running the model. Check the run identity, execution of the right-market forecast, `cycle.final_validation`, `cycle.delivery`, and the stored answer/conformance. Compare `answer` stdout to the run's frozen `answer_text` plus the CLI's trailing newline. For the latest run in a scope, the exact `--redis-only` record should match Postgres. The CLI run response can also include the post-write `final_trace`, which is not part of the persisted record.

### Verified live result

Run `298c305b-42b0-4337-8e51-5b9fa6686d4f` used the live SOLUSDT futures feed and MiniMax-M3, with no `--force`. It advanced through all three positions, joined 3,529 pairs, executed the in-position forecast and validation audit, and recalled two notes from the active task segment. No note was a structured evidence citation. Validation and authored conformance passed after correction; the delivered answer remained **inconclusive**, with no calibrated directional probability and a discipline verdict of `no-go`. All six structured answer citations matched their current-run tool payload fields.

Exact-ID Postgres and Redis records matched, and `inference answer --run-id` returned the frozen answer byte-for-byte (accounting for the CLI's trailing newline). This establishes end-to-end behavior for the verified run, not guaranteed settling on every run. Earlier runs timed out before authoring, and the accepted run recorded a COLLAPSE shape failure and took the defined DERIVE-without-collapse path. Free-form prose still is not fully independently fact-checked.

The local suite passed 1,661 tests and 67 subtests; Docker passed 260 targeted tests and 8 subtests. The replay uses a scripted LLM, fake stores, and fixture data. It verifies the machinery, not live-market accuracy. The unrelated Redis worker restart test (`tests/test_substrate_resume.py`) was excluded: its fixture calls the retired `publish_raw_evidence` method on the unmodified baseline too.

## Debt to retire before CodeAct

1. **Make tool authorization match the registry.** The legacy loop-tag fallback can admit work whose registry home does not match the active loop. Enumerate intentional multi-home reads (including validation recovery), then remove the fallback.
2. **Make the handoffs and budgets explicit.** Evidence can leave a pending proposal for reasoning while also listing it as unexecuted. LLM counters and telemetry do not represent all transport attempts, including some retries. Define separate budgets for accepted turns, attempts, tool execution, and finalization; retain distinct, truthful receipts.
3. **Separate authoring from publication.** An injected sink is confirmed by the engine, but the ordinary CLI prints after the host receives the result. Report host handoff separately from actual transport acknowledgment. The remaining citation debt is field-level validation and separate rendering for deterministic-state/ledger paths versus model-derived analysis. Strict numeric checks on current tool payloads do not establish that every namespace is fully grounded.
4. **Finish tightening turn contracts.** Raw JSON extraction has edge cases for braces inside quoted strings, and some prompt fragments outside DERIVE/ANSWER still use text caps. Prefer per-turn schemas and adversarial fixtures for malformed and oversized returns. One known limit: a free-form ANSWER rewrite can still contradict a frozen verdict in prose. The deterministic fields stay intact; the prose is not independently fact-checked.

## CodeAct follow-up, not part of this change

Put a Python execution backend behind a separate agent-facing interface; keep the existing typed evidence, policy, budget and answer contracts outside it. A virtual environment isolates dependencies, not privileges. Use a separately sandboxed process with an approved, read-only market data interface, no inherited secrets or default network access, a per-run scratch workspace, bounded CPU/memory/time/output, and a tool/run trace. Compare NOOA and CodeAct against the same held-out tasks, tape fixtures and answer checks (correctness, evidence grounding, failure behavior, latency and cost) before switching the default.
