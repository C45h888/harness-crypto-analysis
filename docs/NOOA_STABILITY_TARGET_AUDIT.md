# OO runtime stability and target-first-passage audit

Date: 2026-12-16. Scope: the one-shot OO inference runtime and its
microstructure inputs. Hermes, live trading, and execution are unchanged.

## Audit findings

1. Futures depth updates were checked for `pu` continuity only during
   bootstrap; an ordinary skipped frame could be applied as exact flow.
2. `_solve_ols` returned `[I | (X'X)^-1 X'y]` after Gauss-Jordan reduction,
   so `(X'X)^-1` and HC0 standard errors were wrong. A calibrated synthetic
   SOLUSDT futures tape produced a "validated" estimate of roughly -1e22 ticks;
   missing prediction-support checks let it reach approved answer prose.
3. Scenario evaluation and legacy price resolution mixed a moving live mark
   with frozen tape events; the legacy OFI-exceedance rule also ignored the
   fitted coefficient's sign.
4. OFI replay marked flushed, degraded and gap-crossing buckets exact, and
   forward features did not reset their prefix across external outages.
5. Hypothesis testing reported a full-window effect and a p-value from an
   independence-assumed projection of per-coefficient HC0 SEs, even though
   forward labels overlap and long horizons are bridged projections.
6. There was no live freshness veto or answer-time expiry label. Repeated
   deterministic calls also rebuilt the same frozen replay and native fits.
7. Target questions had no first-touch outcome contract or offline
   scorer, so price-target hypotheses could not be resolved independently of
   narration.

## Changes landed

- Futures sequence continuity is enforced pre-mutation (`pu == last u`)
  outside the explicit bootstrap bridge; duplicates remain non-events and
  bootstrap transitions carry `source_quality="bootstrap"`.
- Capture discards partial flow on gaps, refreshes `micro.status` only from
  advancing frames, and treats clean websocket close like a reconnect.
- Interval replay preserves the full time grid and flags `partial`,
  `sequence_gap`, and `insufficient`; exact-only scoring and prefix resets
  are used by forward features and legacy default OFI.
- Forward regression uses centered/scaled, rank-aware QR (`forward-ols-v4`).
  Predictions outside the fitted subspace/leverage support or fitted scale are
  refused. Probabilities and intervals require validation; scenario bands are
  withheld rather than built from independence-assumed SEs; target
  probabilities require a matching threshold calibration report.
- `test_hypothesis` is now descriptive (`hyp-v2`): no SE, CI or p-value on
  overlapping samples, and bridged projections are refused.
- Cycles freeze one event tape and cache its native fits/calibrations.
  `calc.forward.scenario` and `calc.scenario.evaluate` use that frozen
  snapshot's midpoint and timestamp, not a mutable derivatives mark.
- Live cycles require a running, recent capture and recent exact quote
  (`MICRO_LIVE_GATE`, `MICRO_LIVE_QUOTE_MAX_AGE_MS`,
  `MICRO_LIVE_STATUS_MAX_AGE_MS`; defaults 10s / 20s). Outputs record
  `forecast_validity`; answers delivered after expiry carry an explicit
  historical-estimate limitation.
- For live 15m/1h/4h target questions the runtime records an unvalidated
  `target_hypothesis`: exact frozen midpoint anchor, horizon expiry, optional
  opposite invalidation, observed OFI/mid-move/queue imbalance, and a locked
  exploratory rule that abstains without at least four completed comparable
  paths. Offline `score_target_history` resolves first midpoint touch before
  invalidation, tracks gaps/pending/ambiguous/late cases, excludes overlapping
  windows, and compares matched samples with no-move and OFI-sign baselines.
  CLI: `nooa market target build TAPE --target X --horizon 15m` and
  `nooa market target score --hypotheses FILE --tape FILE`. These results are
  explicitly `unvalidated`; they are not calibrated trade odds.

## Verification and limits

The focused offline OO/microstructure suites plus
`tests/test_runtime_stability.py` pass. The repository-wide
suite has one pre-existing retired-fixture failure
(`tests/test_substrate_resume.py::Kill9ResumeTests`, which calls the retired
`publish_raw_evidence` method). No live services were started, no model calls
were made, and no production database/Redis writes were performed. The
statistical validation is synthetic/offline; real-tape multi-session
walk-forward proof remains necessary before treating any target prediction as
reliable.
