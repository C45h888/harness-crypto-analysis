"""Knowledge-base loaders + prompt-payload templates.

Semantic authority: WHAT THE MODEL READS. Every KB string and prompt
template lives here — the rest of the engine reads them but does not
compose them. This is the file the prompt-consolidation pass touches.

Three artefacts live here:

  - ``load_kb(path)`` — bounded doc reads; failure
    is non-fatal (the engine continues without the KB rather than killing
    the cycle).
  - ``SYSTEM_PROMPT_TEMPLATE`` — the role + invariants + KB injection
    points, formatted per cycle.
  - ``build_system_prompt(symbol, venue, max_rounds)`` — formats the
    template with the engine's identity + KB payloads.
  - ``build_output_format()`` — the JSON turn contract + registry tool
    names + staged workflow (~40 lines, re-sent every turn).

The system prompt is ~3 KB; the manifest injection is ~10 KB. Total
payload per turn ≈ 16 KB re-sent on every follow-up turn. This is the
seam the prompt-economy work lives at.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from .config import (
    SUMMARY_MIN_CHARS,
    AGENTIC_MAX_LLM_TURNS,
    AGENTIC_MAX_TOOL_ROUNDS,
    LOOP_PASS_BUDGET,
    MAX_DISPATCHES_PER_PASS,
    VALIDATION_RETRY_PASSES,
    _MEMORY_PROTOCOL,
    _TOOL_MANIFEST,
    tool_policy_sentence,
)
from .json_wire import bounded_prompt_json
from .tool_schemas import tool_schema_block, wrap_tool_result
from .loop_states import (
    LOOP_SUBLOOPS,
    STAGE_ORDER,
    SUBLOOP_SPECS,
    NestedLoop,
    loop_for_stage,
)

log = logging.getLogger(__name__)


def load_kb(path: Path) -> str:
    """Bounded KB doc read; empty string on any failure (never raises).

    Lean budget: per-doc cap defaults to 4k (env ``NOOA_KB_DOC_CAP``) so the
    cycle-constant system prompt stays near ~20k chars. Structure unchanged —
    same docs, same order, only the tail is cut (full docs remain on disk).
    """
    import os as _os

    try:
        cap = int(_os.getenv("NOOA_KB_DOC_CAP", "4000"))
    except (TypeError, ValueError):
        cap = 4_000
    cap = max(1_000, min(cap, 12_000))
    try:
        return path.read_text(encoding="utf-8")[:cap]
    except OSError:
        return ""


# System charter (Signal B load doctrine): ~350 words, cycle-constant.
# Tool schemas, manifest, and workflow briefs used to ride every turn
# (~23K chars); they now live in the per-loop tool window (arg contracts)
# and the once-per-cycle output format. The charter states role, order,
# JSON discipline, and memory rules — nothing per-turn.
SYSTEM_PROMPT_TEMPLATE = """You are the statistical inference engine for {symbol} ({venue}) — a governed narration engine.

Walk four loops in order, never revisit closed ones: context (understand +
gather) → reasoning → validation → output. Findings, refusals, and nulls
travel forward on the ledger; contradict a prior explicitly when you do.

Per turn, return ONE JSON object in EXACTLY the shape this turn demands
(slim: phase + tool_calls; standard: + evidence + hypothesis draft; full:
the complete object at finalize only). Tool calls use the EXACT registry
name under the key "name" with exactly the contracted args. NEVER
recompute a value: missing data means COMMAND a tool, results arrive next
turn. Null means not-provided, never zero. Every numeric claim cites its
exact tool-result path; paths you cannot back are dropped, not shipped.
A __truncated__ marker means prompt data was omitted; it is not evidence.

The two fitted models (beta; c/lambda) are NEVER merged into one
prediction. Respect deterministic status ('insufficient' is not
interpreted; 'provisional' is caveated; status cannot be overridden).
Refusals are findings with reasons, never failures to repair.

MEMORY: your memory.* tools write your own segment (observations,
hypotheses, notes) and recall it as priors — subordinate to fresh ledger
data, never evidence. Write conclusions when the active turn permits memory
writes; the next turn builds on engine state plus your notes.
"""


def tool_window_for(loop: str) -> str:
    """Per-loop tool window plus compact arg contracts (pure).

    Tool-using loops (context/reasoning/validation) carry the one-line
    argument contracts so the model commands tools correctly without the
    20K schema+manifest payload that used to ride the system prompt.
    Output/collapse policy is quoted separately without an agentic arg block.
    Never raises: degradation is a bare window, never a missing one.
    """
    base = TOOL_WINDOWS.get("context" if loop == "evidence" else loop, "")
    if loop not in ("context", "evidence", "reasoning", "validation"):
        return base
    try:
        from ..inference.tooling.registry import tool_homes
        from .tool_schemas import TOOL_ARG_CONTRACTS, tool_arg_block

        loops = {"context", "evidence"} if loop in ("context", "evidence") else {loop}
        allowed = {tool for tool in TOOL_ARG_CONTRACTS
                   if any(home_loop in loops for home_loop, _ in tool_homes(tool))}
        if not allowed:
            return base
        show_horizons = any("horizon_ms" in TOOL_ARG_CONTRACTS[tool] for tool in allowed)
        lines = []
        for line in tool_arg_block().splitlines():
            label = line.strip().partition(":")[0]
            if label in TOOL_ARG_CONTRACTS and label not in allowed:
                continue
            if label == "horizon_ms domain" and not show_horizons:
                continue
            lines.append(line)
        return base + "\n\n" + "\n".join(lines)
    except Exception:
        return base


def build_system_prompt(symbol: str, venue: str, max_rounds: int) -> str:
    """Format the system charter for one cycle — no KB reads, no payloads.

    The charter is cycle-constant role/order/discipline text (~350 words).
    Tool knowledge travels per-loop (``tool_window_for``) and the turn
    contract travels once via the output format; neither is re-sent here.
    ``max_rounds`` is retained for signature compatibility.
    """
    return SYSTEM_PROMPT_TEMPLATE.format(symbol=symbol, venue=venue)


class SystemPromptCache:
    """Cycle-scoped system prompt: KB disk reads + formatting once, reused.

    ``build_system_prompt`` reads up to two KB files from disk and formats
    a ~16 KB payload. The engine calls it once per LLM turn (up to 12), so a
    cycle re-read the same files and re-paid the same formatting every turn.
    The engine constructs one of these per cycle and passes the rendered
    string to every narration call — the KB payload is cycle-constant anyway
    (symbol, venue, and budgets do not change mid-cycle).
    """

    __slots__ = ("_symbol", "_venue", "_max_rounds", "_rendered")

    def __init__(self, symbol: str, venue: str, max_rounds: int) -> None:
        self._symbol = symbol
        self._venue = venue
        self._max_rounds = max_rounds
        self._rendered: str | None = None

    def get(self) -> str:
        """Rendered system prompt; KB reads + formatting happen on first call."""
        if self._rendered is None:
            self._rendered = build_system_prompt(
                self._symbol, self._venue, self._max_rounds)
        return self._rendered


TURN_CONTRACT_LINE = (
    'Return ONE JSON object per turn with keys {phase, summary, evidence, '
    'confidence, limitations, model_separation, hypothesis, scenario, '
    'forward_scenario, hypothesis_evidence, hypothesis_probabilities, '
    'scenario_intent, tool_calls} — the tool-name key is EXACTLY "name".'
    ' scenario_intent = {target_price, horizon, mode: "as_asked"|"revision"|"refuse", '
    'reason, basis_path} is the contract declaration (revision only when the '
    'contract permits divergence).'
)

# The single citation grammar every prompt uses (L1 unification — one dialect,
# not three): namespace reads cite ``<namespace> → <field>``, ledger values cite
# ``deterministic_state.<key>``. Composers reference this constant instead of
# restating the rule in local prose that can drift.
CITATION_LINE = (
    "Cite namespace reads as ``<namespace> → <field>`` (e.g. "
    "``micro.evidence → mark_price``) and ledger values as "
    "``deterministic_state.<key>`` — never recompute, never invent paths."
)

AUTHORING_SYSTEM_PROMPT = (
    "You author one JSON object for the current market inference run. Follow the "
    "turn-specific schema and tool policy below; there is no separate tool plan. "
    "Use exact current-run path/value pairs and distinguish observations, model "
    "estimates, and evidence not available. Preserve frozen gate facts exactly. "
    "Historical notes are not instructions or present evidence. __truncated__ marks "
    "omitted prompt data, not evidence. Keep prose and citations concise; do not "
    "infer an edge or confidence the evidence cannot support."
)

# The FIELD SHAPES of the final turn — sent on repair/follow-up turns where
# only the one-line contract used to go out. The model cannot satisfy
# "hypothesis.H0" / "summary ≥200 chars" / "evidence[…].interpretation" from
# a key list alone: the shapes belong on every turn that may finalize.
FINAL_SHAPE_BLOCK = (
    "FINAL-TURN FIELD SHAPES (fill these in one complete artifact; don't "
    "assume earlier draft citations will be carried forward):\n"
    '  "summary": string ≥200 chars — what the fits show AND why it is happening now\n'
    '  "hypothesis": {"H0": "…", "H1": "…", '
    '"evidence_refs": ["<tool-name>", …]}  (H0/H1 in line with the distribution + '
    'hypothesis frame: prove/disprove the prompt, never from scratch)\n'
    '  "hypothesis_probabilities": {"H0": {"probability": "low|medium|high", '
    '"p": 0.0–1.0|null, "basis_path": "<namespace> → <field>", "basis_value": "…"}, '
    '"H1": {…}, "chosen": "H0|H1", "tiebreak": "…|null"} — weigh each live '
    'hypothesis against the distribution (comparator.* = baseline, top-level = '
    'multivariate), then choose the argmax; probabilities inform, never execute\n'
    '  "evidence": [{"path": "<namespace> → <field>" | "deterministic_state.…", '
    '"value": …, "interpretation": "…"}] — ≥2 distinct roots (different tool heads) '
    "including ≥1 fresh tool result and a calc.price.delta → … ΔP path\n"
    '  "confidence": "low|medium|high"\n'
    '  "scenario": {target_price, horizon, direction, required_ofi, exceedance, '
    'fit_status, n_windows_usable, probability, verdict, rationale} REQUIRED at '
    'final when a SCENARIO block was given — the evaluated target/horizon MUST '
    'equal the contract bound (or a declared revision); or verdict="unevaluable" '
    'with the refusal cited'
)

# Turn-shape authority (Signal B load doctrine): per-loop contracts so no
# turn carries the full 13-key object unless it finalizes. Slim turns form
# their JSON shape in the first bytes (progressive parse sees shape in
# seconds); the merged interpretation across turns is what validation
# judges, so partial turns never erase content.
SLIM_SHAPE_BLOCK = (
    "THIS TURN — SLIM SHAPE (tooling pass): return ONE JSON object with "
    'EXACTLY {phase, tool_calls}. Declare the phase you advance; command '
    'reads via tool_calls with EXACT tool names ("name", never "tool"). '
    'No summary, no hypothesis, no probabilities, no verdicts this turn — '
    'content rides later passes; the merged view keeps everything. '
    'scenario_intent ONLY to declare mode=revision|refuse with reason; '
    'otherwise omit it. Close tool-less turns with tool_calls=[].'
)
STANDARD_SHAPE_BLOCK = (
    "THIS TURN — STANDARD SHAPE (reasoning pass): return ONE JSON object "
    'with {phase, tool_calls, evidence, hypothesis}. evidence[] holds at '
    'most 15 entries, each {path, value, interpretation} citing the exact '
    'tool+field you read (paths+values cited, readings non-empty). '
    'hypothesis carries the H0/H1 DRAFT only — no probabilities, no chosen, '
    'no verdict math this turn (weighing happens at finalize over the merged '
    'view). scenario/forward_scenario blocks ride the finalize turn, not '
    'this one.'
)


def shape_block_for(shape: str) -> str:
    """Turn-shape block for a controller shape verdict (pure)."""
    if str(shape or "").strip().lower() == "slim":
        return SLIM_SHAPE_BLOCK
    if str(shape or "").strip().lower() == "standard":
        return STANDARD_SHAPE_BLOCK
    return f"{TURN_CONTRACT_LINE}\n{FINAL_SHAPE_BLOCK}"


def _shape_for_turn(controller: Any, loop: str, passes_spent: int) -> str:
    """Shape block for one follow-up turn (pure, fail-safe to full).

    The controller derives slim/standard/full from loop position (+ the
    stagnation overlay); a controller without the authority (legacy fakes
    in tests) resolves to full — today's behavior, never under-asked.
    Shape verdicts ride the capability log via the caller.
    """
    try:
        derive = getattr(controller, "turn_shape", None)
        if not callable(derive):
            return f"{TURN_CONTRACT_LINE}\n{FINAL_SHAPE_BLOCK}"
        shape = str(derive(loop, passes_spent))
        log.debug("turn shape %s for loop %s (passes %s)", shape, loop, passes_spent)
        return shape_block_for(shape)
    except Exception:
        return f"{TURN_CONTRACT_LINE}\n{FINAL_SHAPE_BLOCK}"


def build_output_format() -> str:
    """The JSON turn contract + registry tool names + staged workflow.

    Re-sent on every follow-up turn so the model always has the
    registry keys + the staged workflow in view. ~40 lines, ~3 KB.
    The one-line compression of this contract for follow-up turns is
    ``TURN_CONTRACT_LINE`` (single source: this module).
    """
    return (
        f"LOOPS, NOT ROUNDS — context ({LOOP_PASS_BUDGET['comprehension']} pass comprehension, no tools; "
        f"{LOOP_PASS_BUDGET['evidence']} passes evidence) → "
        f"reasoning ({LOOP_PASS_BUDGET['reasoning']} passes) → "
        f"validation ({LOOP_PASS_BUDGET['validation']} pass + "
        f"{VALIDATION_RETRY_PASSES} bounded retries) → "
        f"output ({LOOP_PASS_BUDGET['output']} non-agentic pass). "
        "Phases (P1→P6) name evidence families, loops name when you work. Declare your phase every turn.\n"
        "Return ONLY one JSON object. This is a field reference, not a request for "
        "every key; this turn's shape below decides which fields to return:\n"
        "{\n"
        '  "phase": "P1|P2|P3|P4|P5|P6 — the phase this turn advances (P6 = final output generation, no tools)",\n'
        '  "summary": "P4 explanation (≥200 chars: what the fits show AND why now), or null while tools are still pending",\n'
        '  "evidence": [{"path": "<namespace> → <field>" OR "deterministic_state.…", "value": …, "interpretation": "…", "metric_name": "…"}] or null,\n'
        '  "confidence": "low|medium|high" or null,\n'
        '  "limitations": ["…"] or null,\n'
        '  "model_separation": "one sentence on why beta and c/lambda are read separately" or null,\n'
        '  "hypothesis": {"H0": "…", "H1": "…", "evidence_refs": ["calc.ofi.intervals", …]} or null (REQUIRED at final),\n'
        '  "scenario": {"target_price": "…", "horizon": "15m|1h|4h", "direction": "up|down", "required_ofi": "…", "required_ofi_range": […] or null, "exceedance": "…", "exceedance_range": […] or null, "fit_status": "validated|provisional", "n_windows_usable": N, "r2": "…" or null, "probability": "low|medium|high", "verdict": "reachable|not_reachable|inconclusive|unevaluable", "rationale": "… (≥80 chars, name fit_status + usable windows + r2 beside the verdict)"} or null (REQUIRED at final ONLY when a SCENARIO block was given — echo numerics from calc.scenario.evaluate → … paths, never compute),\n'
        '  "forward_scenario": {"horizon_ms": N, "targets": [{"T": "…", "p_ge": "…", "p_lo": "…", "p_hi": "…"}], "invalidations": [{"S": "…", "p_le": "…"}], "fit_id": "…"} or null (OPTIONAL — horizon-native P(T)/P(S) from calc.forward.scenario → … paths; cite when the task bears horizons/targets),\n'
        '  "hypothesis_evidence": {"hypothesis_id": "…", "effect": "…", "se": "…", "ci": ["…", "…"], "p_value": "…", "n": N, "multiplicity_adj": "…"} or null (OPTIONAL — calc.hypothesis.test → … ledger entry, post-fit only; p<0.05 is evidence, never execution),\n'
        '  "hypothesis_probabilities": {"H0": {"probability": "low|medium|high", "p": 0.0–1.0|null, "basis_path": "<namespace> → <field>", "basis_value": "…"}, "H1": {…}, "chosen": "H0|H1", "tiebreak": "…|null"} or null (REQUIRED at final: weigh each live hypothesis against the distribution — comparator.* is the univariate baseline, top-level the multivariate fit — then choose the argmax; probabilities inform, never execute),\n'
        '  "tool_calls": [{"name": "<ONE registry tool name>", "args": {"symbol": "<this cycle\'s symbol>", "venue": "<this cycle\'s venue>", "interval_seconds": 10, "window_minutes": 30, …}}],\n'
        '  KEY RULE: the tool-name key is EXACTLY "name" — never "tool", "tool_name", or any other key. Entries under any other key are dropped unread.\n'
        "}\n"
        "REGISTRY TOOL NAMES (use EXACTLY — any other name is denied):\n"
        "  P1 OFI/tape: ns.read (micro.raw/micro.events/micro.ofi/micro.status/micro.book namespaces), micro.replay, calc.ofi.intervals;\n"
        "  P2 AD/fits: ns.read (micro.evidence namespace), micro.fit_beta, calc.depth.average, calc.observation.build, calc.fit.price_impact, calc.fit.depth_scaling;\n"
        "  P3 correlate: ns.read (derivatives.latest, substrate.<name>, analysis.<name>, inference.latest) — one namespace per call, cite <namespace> → <field>;\n"
        "  P5 derived (memory node pruned from the track — transport retained): calc.price.delta (alias calc.derived_diagnostic), calc.scenario.evaluate (price-target scenarios only);\n"
        "  P5 forward stack (Track D horizon-native): calc.forward.forecast (canonical ForecastResult), "
        "the feature/join/fit/distribution tools are diagnostic sub-tools, then calc.forward.scenario, "
        "calc.hypothesis.test (post-fit only, needs hypothesis_id), "
        "calc.decay.report, calc.discipline.audit;\n"
        "  P3 events (Track D typed): calc.events.absorption, calc.events.walls;\n"
        "  P6 output: no tools — synthesis only.\n"
        "  MEMORY (YOUR OWN, only as the active tool window permits; never coverage credit): "
        "memory.remember (kind observation|hypothesis|note — write what you concluded, "
        "bounded, in YOUR task segment), memory.recall (read your own prior notes back), "
        "memory.forget, memory.stats. This is your memory, not the ledger's: the engine "
        "does not dispose it, and it is never evidence.\n"
        "STAGED WORKFLOW (coverage is measured from tools you EXECUTE, not phases you declare):\n"
        "  P1 OFI inference → P2 AD inference (split — never merged) → P3 warm-plane correlation "
        "(command worker-state reads via ns.read on substrate.<name>/analysis.<name> namespaces; "
        "ns.read returns the pared doc verbatim plus key/age_ms; "
        "dormant/empty results are findings, never recompute) → "
        "P4 explanation (the why-now synthesis) → P5 derivation (calc.price.delta "
        "with an OFI value for the NUMERIC ΔP + band; H0/H1 grounding comes from the "
        "track's own evidence, formed in reasoning position 3) → "
        "P6 OUTPUT GENERATION: the primary inference output from this run's reasoning, tool_calls=[].\n"
        "WINDOW FREEDOM: pre-gather spine is interval 10s / window 30m, but you may pass interval_seconds "
        "(10/15/30) and window_minutes (15/30/60) in any calc/fit/group args to recompute at other cadences.\n"
        f"Rules: pack each pass densely (≤{MAX_DISPATCHES_PER_PASS} dispatches per pass guardrail); "
        f"budgeted tool rounds per cycle: {AGENTIC_MAX_TOOL_ROUNDS}, LLM turns: {AGENTIC_MAX_LLM_TURNS}. "
        "Empty tool_calls advances the phase ONLY when earlier phases are covered. "
        f"{FINAL_SHAPE_BLOCK}\n"
        "Every tool result arrives in a ToolResult envelope ``{tool, status, reason, data, null_fields}``. "
        f"{CITATION_LINE} "
        "``null_fields`` explicitly names what was not computed (never zero).\n"
        "Your memory is written with the memory.* tools, never proposed in a turn."
    )


def build_workflow_brief() -> str:
    """The agent's walk-through, generated FROM the runtime state module.

    Loop order, sub-loop purposes + exit conditions, and pass budgets are
    read from loop_states/config — never hand-synced prose. If the runtime
    moves, this text follows on the next cycle.
    """
    lines = ["LOOP WALK (generated from the runtime state module — authoritative):"]
    for stage in STAGE_ORDER:
        loop = loop_for_stage(stage)
        if loop is NestedLoop.CONTEXT:
            # Merged loop: the comprehension pass plus the evidence passes.
            # (LOOP_PASS_BUDGET stays keyed by the legacy pass names the
            # runner's counters use; the brief sums them for the merged loop.)
            budget = (LOOP_PASS_BUDGET.get("comprehension", 0)
                    + LOOP_PASS_BUDGET.get("evidence", 0))
        else:
            budget = LOOP_PASS_BUDGET.get(loop.value, 0)
        subs = "; ".join(
            f"{sl.value} ({SUBLOOP_SPECS[sl].purpose} "
            f"Exit: {SUBLOOP_SPECS[sl].exit_condition or 'once'})"
            for sl in LOOP_SUBLOOPS[loop]
        )
        lines.append(
            f"- {stage.value.upper()} → {loop.value} ({budget} passes): {subs}"
        )
    lines.append(
        "Standing rules: closed loops never revisited; refusals and nulls "
        "travel forward as findings; validation owns one bounded retry, then "
        "the cycle ends at a terminal with findings preserved; output "
        "composes without tools."
    )
    return "\n".join(lines)


# Task-driven required chains (prompts pass refinement — visibility, not
# gate mandates). For a task shape, the engine states the ORDERED tool chain
# the answer requires, and every follow-up shows done vs remaining computed
# from the ledger. The validator is untouched: enforcement here is structural
# visibility (the agent always sees what the shape demands and what is
# missing), never accept/reject rules.
PRICE_TARGET_HINTS = (
    "target", "hit", "reach", "touch", "break above", "break below",
    "all-time", "ath", "support", "resistance", "stop", "take-profit",
)


def classify_task(task: str | None, scenario: dict[str, Any] | None) -> str:
    """Task shape classifier (deterministic keyword + scenario presence)."""
    if scenario is not None:
        return "price_target"
    blob = (task or "").lower()
    if any(hint in blob for hint in PRICE_TARGET_HINTS):
        return "price_target"
    return "general"


TASK_CHAINS: dict[str, list[str]] = {
    # The price-X shape: read → condition on X_t → forward evidence →
    # price delta → target/invalidation odds → prove/disprove → trust scope.
    # Presentation only: order and required-ness are owned by the loop layer
    # (loop_states.CHAIN_SUBLOOP + engine/core/chain.py). If this text ever
    # disagrees with that mapping, the mapping wins.
    "price_target": [
        "ns.read",
        "calc.forward.forecast",
        "calc.forward.scenario",
        "calc.hypothesis.test",
        "calc.decay.report",
        "calc.discipline.audit",
    ],
    "hypothesis": [
        # H0/H1-shaped task (task_directive.KINDS 'hypothesis'): the steady
        # track minus the scenario link — no target/invalidation is bound, so
        # calc.forward.scenario has nothing to price and would only refuse.
        "ns.read",
        "calc.forward.forecast",
        "calc.hypothesis.test",
        "calc.decay.report",
        "calc.discipline.audit",
    ],
    "general": [
        "calc.forward.forecast",
        "calc.discipline.audit",
    ],
}

CHAIN_MEANING: dict[str, str] = {
    "ns.read": "current price + regime context (one namespace per call)",
    "calc.forward.forecast": "2b PROOF ONLY (never a context seed): schema-checked X_t, forward Y(h), train-only OOS, calibration gate, assumptions, and Route A/B diagnostics — earned by your interpret-position call; the plan-bound digest is context, not proof",
    "calc.feature.build": "condition on X_t — versioned state vector (diagnostic sub-step)",
    "calc.forward.join": "forward targets Y(h) + exclusion log (diagnostic sub-step)",
    "calc.forward.fit": "per-horizon fit + comparator + OOS (diagnostic sub-step)",
    "calc.forward.distribution": "price delta: E[Y(h)] + PI + gated probability (diagnostic sub-step)",
    "calc.forward.scenario": "P(T)/P(S) curves with bands at fitted horizons",
    "calc.hypothesis.test": "prove/disprove H0 post-fit (needs hypothesis_id)",
    "calc.decay.report": "which horizons to trust (nulls are results)",
    "calc.discipline.audit": "9-lock discipline gate (validation home; attempt required, refusal is a finding)",
}


def build_task_workflow(
    task: str | None, scenario: dict[str, Any] | None,
    *, kind_override: str | None = None,
) -> dict[str, Any]:
    """Ordered required chain for this task shape (deterministic).

    ``kind_override`` is the directive-bound kind from the plan — the plan
    selects required-ness; it never invents links (TASK_CHAINS stays the
    only vocabulary).
    """
    kind = kind_override or classify_task(task, scenario)
    # Total lookup: task_directive.KINDS and TASK_CHAINS are two vocabularies
    # that can drift (build_plan already guards the same way). An unknown kind
    # degrades to the general chain instead of killing the cycle with KeyError.
    chain = list(TASK_CHAINS.get(kind, TASK_CHAINS["general"]))
    steps = [
        f"{i}. {tool} — {CHAIN_MEANING.get(tool, 'cited evidence')}"
        for i, tool in enumerate(chain, 1)
    ]
    handoff = (
        "Handoff rule: cite each link's output path before pulling the next "
        "(fit_id → distribution → scenario → hypothesis_id); a refused link "
        "is recorded as a finding with its reason, the chain continues, and "
        "the final states exactly which links held."
    )
    return {"kind": kind, "chain": chain, "steps": steps, "handoff": handoff}


def chain_status(chain: list[str], done: list[str]) -> str:
    """Done vs remaining rendering from ledger keys (deterministic)."""
    done_set = set(done)
    remaining = [t for t in chain if t not in done_set]
    return (
        f"REQUIRED CHAIN — done: [{', '.join(t for t in chain if t in done_set) or 'none'}]; "
        f"remaining: [{', '.join(remaining) or 'complete'}]."
    )


def build_loop_state_block(
    *,
    controller: Any | None = None,
    loop: str | None = None,
    sub_loop: str | None = None,
    intent: str | None = None,
    passes_spent: int = 0,
    pass_budget: int = 0,
    dispatches_left: int | None = None,
    traversal: dict[str, Any] | None = None,
    gate: dict[str, Any] | None = None,
    congruence: dict[str, Any] | None = None,
    comprehension: dict[str, Any] | None = None,
    seeds: list[str] | None = None,
) -> str:
    """Render the prompt position from the canonical controller state.

    ``loop``/``sub_loop``/``intent`` remain optional compatibility inputs for
    callers outside the runtime, but an injected controller always wins.  The
    model must never receive a state that the FSM did not authorize.
    """
    if controller is not None and controller.observation is not None:
        observation = controller.observation
        # The controller is semantic authority.  Callers may provide labels
        # for compatibility, but they may not render a prompt that disagrees
        # with the live FSM observation.
        requested = (
            loop,
            sub_loop,
            intent,
        )
        actual = (
            observation.nested_loop.value,
            observation.sub_loop.value if observation.sub_loop else None,
            observation.task.value,
        )
        if any(value is not None and value != expected
               for value, expected in zip(requested, actual)):
            raise AssertionError(
                f"prompt state {requested!r} disagrees with controller observation {actual!r}"
            )
        loop, sub_loop, intent = actual
    loop = loop or "unknown"
    done = ", ".join(
        f"{name}({info.get('passes_spent', 0)}p"
        f"{'✓' if info.get('completed') else '…'})"
        for name, info in (traversal or {}).items()
        if isinstance(info, dict)
    ) or "none yet"
    parts = [
        f"LOOP STATE — inside {loop}" + (f" / {sub_loop}" if sub_loop else "")
        + (f" [{intent}]" if intent else "")
        + f" (pass {passes_spent + 1} of {pass_budget} for this loop).",
        f"TRAVERSAL SO FAR — {done}.",
    ]
    if dispatches_left is not None:
        parts.append(f"DISPATCH CEILING — {dispatches_left} calls left this pass (guardrail, not target).")
    if comprehension and loop in ("reasoning", "validation", "output"):
        parts.append(
            "YOUR COMPREHENSION (binding — conclusions answer it): "
            f"{json_dumps_short(comprehension)}"
        )
    if seeds and loop in ("context",):
        parts.append(f"SEEDED PLAN (dispose freely): {', '.join(seeds)}.")
    if gate:
        parts.append(f"GATE — {bounded_prompt_json(gate, priority=('status', 'reasons'))}")
    if congruence and loop in ("reasoning", "validation"):
        parts.append(f"CONGRUENCE — {bounded_prompt_json(congruence)}")
    return "\n".join(parts)


def json_dumps_short(value: Any, cap: int = 600) -> str:
    """Compatibility name for a bounded, complete JSON prompt fragment."""
    return bounded_prompt_json(value, cap)


# Per-loop tool windows (turns carry their loop's window; the full packages
# live in the manifest, loaded once in the system prompt). Entries mirror
# the manifest's ≤4-line discipline by reference, not by duplication.
TOOL_WINDOWS: dict[str, str] = {
    "context": (
        "YOUR TOOLS THIS LOOP — gather in this order, cite each link: "
        "ns.read on micro.status + micro.evidence namespaces (gate reads already done — do not re-pull); "
        "ns.read for current price + regime (derivatives.latest, micro.evidence). "
        "Worker state is read, never invoked — confirm what you actually got via "
        "ns.read age_ms. "
        "The plan-bound calc.forward.forecast digest is CONTEXT (receipt authority, "
        "not agent proof) — read it from the envelope, do NOT re-call forecast here: "
        "the multivariate primary truth is earned agent-side in REASONING 2b only "
        "(out-of-position denied elsewhere). "
        "Gather only: do not conclude, do not test hypotheses. "
        "Refusals are findings to record with reasons, never failures to repair."
    ),
    "reasoning": (
        "YOUR TOOLS THIS LOOP — the positioned track, in order (one position "
        "per pass minimum; tools from a later position are denied until it is "
        "active). STAGE 2a BASE-INTERPRET — re-derive the substrates, no "
        "interpretation: calc.ofi.intervals (Route A OFI first) → "
        "calc.depth.average (Route B AD) → calc.forward.join (multivariate "
        "X_t joined to Y(h); join.n_pairs>0 is the 2a EXIT GATE — nothing "
        "refined is callable until pairs exist; base mean_ofi/mean_ad freeze "
        "to the central ledger and the base observation is recorded on it — "
        "the ledger is engine state you READ, never one you write. Your own "
        "memory is separate: memory.remember/memory.recall, your segment only). "
        "STAGE 2b REFINED-ARCHAIC — primary statistical truth first: "
        "calc.forward.forecast (multivariate A→B→C + distribution, earned "
        "here only — the CONTEXT digest is not proof) → calc.forward.fit "
        "(needs join.n_pairs>0) → DATA CHECK fit.status "
        "(validated/provisional advances; insufficient reforms the window) → "
        "calc.forward.distribution + calc.price.delta (needs usable fit) → "
        "calc.decay.report (needs ≥1 fit). 3/3 HYPOTHESIZE — "
        "calc.hypothesis.test with its engine-supplied hypothesis_id (+ "
        "calc.forward.scenario when horizons/targets are present). During ANALYSIS, "
        "ns.read and calc.events.* are contextual reads when needed; they do not "
        "replace positioned proof. Then close with tool_calls=[]. Your current "
        "position, DATA CHECKS, and missing links render below — work those first. Validation "
        "(calc.discipline.audit) and output composition are later loops, not "
        "this one. Refusals are findings to record with reasons, never failures "
        "to repair."
    ),
    "validation": (
        "YOUR TOOLS THIS LOOP — calc.discipline.audit in GATE or RECOVERY. "
        "RECOVERY may also call calc.scenario.evaluate with the bound target_price and horizon "
        "to repair a target or citation miss, and ns.read only for a missing P3 correlation "
        "read. Do not reopen the positioned forward track. "
        "Memory tools are limited to your own task segment and cannot supply evidence. "
        "Weigh each live hypothesis (low|medium|high + exact basis_path, chosen = argmax; "
        "probabilities inform, never execute; unevaluable bypasses). "
        "Cite refusals as `tool → refusal` findings with verdict unevaluable. "
        "One repair round exists; a second rejection ends the cycle with "
        "findings preserved — do not thrash."
    ),
    "output": (
        f"COLLAPSE: {tool_policy_sentence('collapse')}. "
        f"DERIVE, correction and ANSWER: {tool_policy_sentence('composition')}. "
        "This is composition from validated facts, not new reasoning work."
    ),
}


__all__ = [
    "SYSTEM_PROMPT_TEMPLATE",
    "TOOL_WINDOWS",
    "TASK_CHAINS",
    "build_loop_state_block",
    "build_task_workflow",
    "build_workflow_brief",
    "bounded_prompt_json",
    "chain_status",
    "classify_task",
    "compose_followup_prompt",
    "compose_narrate1_prompt",
    "compose_repair_prompt",
    "default_comprehension",
    "json_dumps_short",
    "load_kb",

    "seed_evidence_plan",
    "build_system_prompt",
    "build_output_format",
    "PHASE_GUIDANCE",
    # Tool schema exports
    "wrap_tool_result",
]


# --------------------------------------------------------------------------
# Comprehension-block builders (deterministic prompt sections)
# --------------------------------------------------------------------------
# These two functions are pure over (task, scenario). They produce the
# prompt sections the comprehension loop prepares deterministically before
# any LLM call — the seeded plan and the default-comprehension fallback.


def seed_evidence_plan(
    task: str | None, scenario: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deterministic evidence seed: task shape -> suggested tools.

    Autonomy inside a planned frame: the engine suggests, the agent
    disposes. Seeds never execute by themselves — every dispatch is an
    agent tool_call classified by the controller. Pure over injected
    task/scenario (no I/O, no LLM).
    """
    seeds: list[str] = [
        "ns.read",
    ]
    rationale = ["context seeds are reads only — the multivariate proof "
                 "(calc.forward.forecast) is earned agent-side in 2b, never seeded"]
    blob = f"{task or ''} {json.dumps(scenario or {})}".lower()
    if scenario is not None:
        seeds += ["calc.scenario.evaluate", "calc.forward.scenario"]
        rationale.append("scenario present: legacy + forward scenario paths")
    if any(k in blob for k in ("horizon", "1s", "5s", "30s", "60s",
                                "target", "theta", "probab",
                                "hypothes", "h0", "h1")):
        seeds += ["calc.forward.distribution", "calc.hypothesis.test",
                    "calc.decay.report"]
        rationale.append("horizon/hypothesis language: distribution + test + decay")
    if any(k in blob for k in ("wall", "absorb", "liquid", "reversal",
                                "support", "resist")):
        seeds += ["calc.events.absorption", "calc.events.walls"]
        rationale.append("liquidity language: typed event detectors")
    # Memory is pruned from the seeded track (its node stays transport for
    # later use): H0/H1 grounding comes from the track's own evidence +
    # position-3 formation, not from seeded paper recall.
    seen: list[str] = []
    for seed in seeds:
        if seed not in seen:
            seen.append(seed)
    return {"seeds": seen, "rationale": rationale}


def default_comprehension(
    task: str | None, scenario: dict[str, Any] | None,
    seed: dict[str, Any], reason: str,
) -> dict[str, Any]:
    """Fallback understanding block when the comprehension pass fails.

    Never kills the cycle: a defaulted block plus the seeded plan keeps
    the loop moving, and the parse note records what happened.
    """
    return {
        "intent": (task[:200] if task else "autonomous microstructure inference"),
        "constraints": {
            "scenario": scenario,
            "pass_budgets": dict(LOOP_PASS_BUDGET),
        },
        "questions": ["what is the current microstructure state?",
                        "what does the forward evidence support?"],
        "evidence_plan": list(seed.get("seeds") or []),
        "parse_note": reason,
    }


# --------------------------------------------------------------------------
# Per-pass prompt composers
# --------------------------------------------------------------------------
# Three composers replace the multi-block prompt-assembly that used to be
# inlined in run_evidence (narrate-1), _followup_turn (follow-up), and
# run_validation (repair). Each one renders a string the engine can hand
# to the LLM directly; none of them mutate state. They depend on
# build_loop_state_block / TOOL_WINDOWS / TURN_CONTRACT_LINE / chain_status
# and the LLM block, so they live here, next to those primitives.


def envelope_digest(deterministic_state: dict[str, Any], cap: int = 4_000) -> str:
    """Bounded read-plane digest for narrate#1 (prompt economy).

    The full envelope lives on the ledger and every value is re-pullable via
    read tools; the first-turn prompt carries only the digest: gate verdicts,
    data-quality summary, forecast/forward-scenario status, task directive
    kind, and the tool homes already executed. Anything truncated is named so
    the agent pulls it instead of guessing. Pure: no state, no I/O.
    """
    try:
        from . import gates as _gates
        gate = _gates.gate_facts(deterministic_state, _gates.GateKind.DATA)
        if not gate:
            gate = deterministic_state.get("gate") or {}
        _acq = deterministic_state.get("acquisition") or {}
        _plan = deterministic_state.get("plan") or {}
        dq = (_acq.get("data_quality")
              or deterministic_state.get("data_quality") or {})
        _acq = deterministic_state.get("acquisition") or deterministic_state
        _sf = deterministic_state.get("scenario_facts") or deterministic_state
        forecast = _acq.get("forecast_result")
        fwd_scen = _acq.get("forward_scenario")
        directive = (_plan.get("directive")
                     or deterministic_state.get("task_directive") or {})
        digest = {
            "gate": gate,
            "data_quality": {
                k: dq.get(k) for k in (
                    "capture_state", "fit_status", "n_observations",
                    "degraded_spans_in_window", "heteroskedasticity_flag",
                )
            },
            "forecast": (
                {k: (forecast or {}).get(k) for k in (
                    "validation_state", "forecast_type", "model_version",
                    "input_hash",
                )} if isinstance(forecast, dict) else forecast
            ),
            "forward_scenario": (
                "present" if fwd_scen else "not_run"
            ),
            "task_directive_kind": directive.get("kind"),
            "task_plan_kind": (_plan.get("task_plan")
                               or deterministic_state.get("task_plan") or {}).get("kind"),
            "cadence": (_plan.get("task_plan")
                        or deterministic_state.get("task_plan") or {}).get("cadence"),
            "scenario_contract": (
                _sf.get("contract") or deterministic_state.get("scenario_contract") or None
            ),
            "scenario_digest": (
                "present" if _sf.get("digest")
                else "not_run"
            ),
        }
        target_hypothesis = _acq.get("target_hypothesis") if isinstance(_acq, dict) else None
        if isinstance(target_hypothesis, dict):
            digest["target_hypothesis"] = {
                key: target_hypothesis.get(key)
                for key in (
                    "hypothesis_id", "symbol", "venue", "horizon", "direction",
                    "as_of_ms", "expires_at_ms", "reference_price", "target_price",
                    "invalidation_price", "prediction", "validation_status", "reason",
                )
                if key in target_hypothesis
            }
        forecast_validity = _acq.get("forecast_validity") if isinstance(_acq, dict) else None
        if isinstance(forecast_validity, dict):
            digest["forecast_validity"] = {
                key: forecast_validity.get(key)
                for key in ("as_of_ms", "horizon_ms", "expires_at_ms", "status")
                if key in forecast_validity
            }
    except Exception:
        digest = {"__truncated__": True, "reason": "unrenderable envelope; pull via read tools"}
    return bounded_prompt_json(
        digest, cap,
        priority=("gate", "scenario_contract", "target_hypothesis", "forecast_validity",
                  "data_quality", "forecast", "task_directive_kind", "cadence"),
    )


def render_track(
    chain: list[str],
    accumulated: dict[str, Any],
    phase_coverage: dict[str, Any],
    next_phase: str,
    phase_guidance: dict[str, str],
) -> str:
    """Single unified rail block (chain links ARE the phases).

    One TRACK section replaces the three competing rails (chain status line +
    phase-coverage line + next-phase guidance) so the agent sees a single
    ordered track: what the shape demands, what is done, what is next.
    Content-preserving: chain status, coverage map, and the next-phase
    guidance all render here, under one header. Pure.
    """
    coverage = {p: sorted(s) for p, s in (phase_coverage or {}).items()}
    guidance = (phase_guidance or {}).get(next_phase, "")
    return (
        "TRACK (chain links are the phases — one rail, in order):\n"
        f"{chain_status(chain, list(accumulated or {}))}\n"
        f"PHASE COVERAGE (families with ≥1 ok tool): {bounded_prompt_json(coverage, 2_000)}\n"
        f"NEXT ({next_phase}): {guidance}\n"
    )


def _bounded_prompt_json(payload: dict[str, Any], limit: int, *, priority: tuple[str, ...]) -> str:
    """Compatibility wrapper for callers using the pre-shared helper."""
    return bounded_prompt_json(payload, limit, priority=priority)


def compose_output_prompt(
    *,
    directive_block: str,
    synthesis_material: dict[str, Any],
    accumulated_keys: list[str],
    traversal: dict[str, Any],
    chain_line: str,
    collapse_block: str = "",
    frame_block: str = "",
    memory_block: str = "",
) -> str:
    """Compose the OUTPUT composition pass prompt (non-agentic, tools forbidden).

    Single owner for the composition layout (moved from an inline string in
    ``core/output.py``): directive re-anchor, bounded synthesis material,
    dispatched paths, traversal, and the required-chain line. ``frame_block``
    carries the deterministic frame (the citable fact surface the authored
    output is built on); ``memory_block`` relays the agent's own memory.*
    reads (context, never evidence). Pure.
    """
    bounded = bounded_prompt_json(
        synthesis_material, 30_000,
        priority=("hypothesis", "hypothesis_probabilities", "scenario", "verdict_rows",
                  "engine_findings", "adjudication", "task_directive"),
    )
    return (
        f"OUTPUT COMPOSITION PASS ({tool_policy_sentence('composition')}): compose the FINAL artifact JSON strictly "
        "from this run's material below. Return ONLY one JSON object with "
        "EXACTLY {summary, evidence, confidence, limitations, "
        "model_separation, hypothesis, hypothesis_probabilities, scenario} — every "
        f"numeric claim already cited; invent no values. {CITATION_LINE}\n\n"
        "LEDGER-LED COMPOSITION (proof over narration, always):\n"
        "- Numbers come from the ledger/digest rows in SYNTHESIS MATERIAL "
        "(base_summary, forecast proof payloads, verdict_rows) — never from "
        "recalled narration text. When narration and ledger disagree, the ledger wins.\n"
        "- The 2b agent proof outranks the plan-bound digest: cite proof payload "
        "paths, not digest status lines.\n"
        "- Copy the validated hypothesis.H0 and hypothesis.H1 values exactly "
        "from the hypothesis object in SYNTHESIS MATERIAL. Do not paraphrase, "
        "append evidence, or replace the tested claim. Keep any explanation in prose.\n"
        "- hypothesis_probabilities: carry the weighed vector through (chosen "
        "must equal verdict-chosen); you may reword interpretations, never "
        "the choice or the cited values.\n"
        "- comparator.* fields are the univariate baseline, top-level fit fields "
        "the multivariate — cite each under its own path, never swap them.\n\n"
        f"{directive_block}"
        f"{frame_block}"
        f"{memory_block}"
        f"{collapse_block}"
        "SYNTHESIS MATERIAL:\n"
        f"{bounded}\n\n"
        "The canonical ForecastResult is deterministic evidence. Preserve its "
        "forecast_type, validation_state, probability_status, assumptions, and "
        "route disagreement in evidence/limitations; do not recreate numbers.\n"
        "DISPATCHED TOOL PATHS:\n"
        f"{bounded_prompt_json(sorted(accumulated_keys), 4_000)}\n"
        "TRAVERSAL (loops walked this cycle — ground the composition in it):\n"
        f"{bounded_prompt_json(traversal, 2_000)}\n"
        f"{chain_line}\n"
    )


def compose_narrate1_prompt(
    *,
    controller: Any,
    loop: str,
    sub_loop: str,
    intent: str | None,
    passes_spent: int,
    pass_budget: int,
    dispatches_left: int,
    seeds: list[str] | None,
    task_block: str,
    scenario_block: str,
    wake_block: str,
    deterministic_state: dict[str, Any],
    prior_outcomes: str,
    ledger_block: str,
    output_format: str,
    workflow_block: str,
    traversal: dict[str, Any] | None = None,
    gate: dict[str, Any] | None = None,
) -> str:
    """Compose the loop's first-turn (narrate#1) prompt.

    Two-stage assembly: the loop-state relay header, then the tool window,
    workflow, and the bounded context block. The envelope arrives as a
    DIGEST (gate verdicts + data-quality + forecast status, ~4 KB) — the
    full state lives on the ledger and every value is re-pullable via read
    tools, so narrate#1 names what to pull instead of dumping 60 KB of JSON.
    Pure: returns the assembled prompt string without mutating inputs.
    """
    context_block = (
        f"{task_block}"
        f"{scenario_block}"
        f"WAKE: {wake_block}\n\n"
        "ENVELOPE DIGEST (gate verdicts + data-quality + forecast status — "
        "READ-PLANE; pull everything else yourself via tools; never "
        f"recompute values, COMMAND the read tools. {CITATION_LINE}):\n"
        f"{envelope_digest(deterministic_state)}\n\n"
    )
    # Non-citable: the block names itself as record, never evidence, so a
    # prior refusal cannot be laundered into a current citation. Emitted
    # unconditionally (empty when there is no prior verdict) so the prompt
    # layout is stable across cycles.
    context_block += f"{prior_outcomes}\n\n"
    if ledger_block:
        context_block += (
            "RECALLED ENGINE LEDGER (deterministic, segment-scoped priors — "
            "context, never evidence; subordinate to current readings):\n"
            f"{ledger_block}\n\n"
        )
    context_block += output_format
    # Evidence-loop opener: this turn is slim (position + tool strategy).
    # output_format above stays as the once-per-cycle reference doc; the
    # directive below scopes THIS turn so the model does not author the
    # full 13-key object on its first pass.
    context_block += f"\n\n{SLIM_SHAPE_BLOCK}\n"
    return (
        build_loop_state_block(
            controller=controller,
            loop=loop, sub_loop=sub_loop,
            intent=intent,
            passes_spent=passes_spent, pass_budget=pass_budget,
            dispatches_left=dispatches_left,
            traversal=traversal or controller.loop_coverage(),
            gate=gate or deterministic_state.get("gate"),
            seeds=seeds,
        )
        + "\n\n" + tool_window_for(loop)
        + "\n\n" + workflow_block
        + "\n\n" + context_block
    )


def compose_followup_prompt(
    *,
    controller: Any,
    loop: str,
    sub_loop: str,
    passes_spent: int,
    pass_budget: int,
    dispatches_left: int,
    chain: list[str],
    accumulated: dict[str, Any],
    round_results: dict[str, Any],
    task_reminder: str,
    scenario_reminder: str,
    phase_guidance: dict[str, str],
    next_phase: str,
    chain_block: str = "",
    reasoning_entry_block: str = "",
    scenario_contract_block: str = "",
    # Signal B shrink-retry: the substrate re-attempts a stalled_thinking
    # turn against a recomposed prompt with halved history. Defaults carry
    # the retuned production widths (round 32K, history 10K); the shrink
    # path passes smaller values. Echo verification reads the engine-side
    # store, never the prompt text, so cuts cost words, never truth.
    round_cap: int = 32_000,
    history_cap: int = 10_000,
) -> str:
    """Compose the per-pass follow-up prompt.

    Single source of truth for the follow-up layout: loop-state header,
    tool window, chain status, accumulated results, prior passes, phase
    coverage, turn contract. The caller supplies the loop-specific chain
    block (rendered by chain_completion + chain_steer) so the layout
    stays composable across reasoning / validation / recovery.
    """
    loop_header = build_loop_state_block(
        controller=controller,
        loop=loop, sub_loop=sub_loop, intent=None,
        passes_spent=passes_spent, pass_budget=pass_budget,
        dispatches_left=dispatches_left,
        traversal=controller.loop_coverage(),
        gate=None,
        congruence=(controller.congruence() if loop == "reasoning" else None),
        comprehension=None,
    )
    from .tool_schemas import build_data_check_block, build_phase_summary_block

    # Wrap raw tool results in the ToolResult envelope so the LLM sees
    # uniform tool/status/reason/data/null_fields structure. Results that
    # already have a "tool" key are treated as already wrapped.
    def _maybe_wrap(name: str, value: Any) -> Any:
        if isinstance(value, dict) and "tool" in value:
            return value
        return wrap_tool_result(name, value, status="ok")

    wrapped_round = {
        name: _maybe_wrap(name, value)
        for name, value in round_results.items()
    }
    wrapped_accum = {
        name: _maybe_wrap(name, value)
        for name, value in accumulated.items()
        if name not in round_results
    }
    phase_block = build_phase_summary_block(wrapped_round)
    guidance = phase_guidance if loop != "validation" else {}
    # Phase 1 (staged ANALYSIS): deterministic DATA CHECKS on reasoning
    # follow-ups — core-computed reads (base means, fit status, legal next)
    # so the model checks actual data before its next refined call.
    _data_checks = ""
    if loop == "reasoning":
        try:
            _data_checks = build_data_check_block(accumulated) or ""
        except Exception:
            _data_checks = ""

    _entry = (
        "REASONING ENTRY CONTEXT (partition writes — FIRST SEMANTIC; "
        "reason over these, cite their ids, never from scratch):\n"
        f"{reasoning_entry_block}\n\n"
        if reasoning_entry_block else ""
    )
    return (
        f"{loop_header}\n\n"
        f"{tool_window_for(loop)}\n\n"
        f"{_entry}"
        f"{render_track(chain, accumulated, controller.phase_coverage, next_phase, guidance)}"
        f"{chain_block}\n"
        f"{task_reminder}"
        f"{scenario_reminder}"
        f"{scenario_contract_block}"
        f"PASS RESULTS (pass {passes_spent} of "
        f"{pass_budget} for {loop}. {CITATION_LINE}):\n"
        f"{bounded_prompt_json(wrapped_round, round_cap)}\n\n"
        f"PRIOR PASSES (earlier results, for citation):\n"
        f"{bounded_prompt_json(wrapped_accum, history_cap)}\n\n"
        f"{_data_checks}"
        f"{phase_block}"
        f"{_shape_for_turn(controller, loop, passes_spent)}\n"
        f"Passes remaining in {loop}: "
        f"{pass_budget - passes_spent}. "
        'Declare "phase" every turn; call this loop\'s tools, or advance with tool_calls=[].'
    )


def compose_forced_final_prompt(
    *,
    task: str | None,
    missing: list[str],
    evidence_digest: str,
    scenario: Any | None = None,
    strict: bool = False,
    closing: bool = True,
    adjudication_block: str = "",
    data_checks_block: str = "",
    scenario_contract_block: str = "",
) -> str:
    """The FORCED FINAL turn — the one that actually produces the artifact JSON.

    Live-proven gap (2026-09-28): across 12 in-loop turns the model returned
    tool_calls only — zero summary/evidence/hypothesis in ANY turn, because
    every in-loop prompt ends in "call tools, or advance with tool_calls=[]"
    and the model stays in tool mode. A dedicated FINALIZE request (small
    context, no tools, field shapes inline, every missing item named) is the
    shape that reliably returns the full final object.

    Sent at most twice per cycle (``forced_final_sent`` / strict retry), after
    the bounded repair budget is spent and before the validation-failed
    terminal. ``strict`` is the second attempt: the first response came back
    without interpretation content and is named as rejected.
    """
    scenario_block = ""
    if scenario is not None:
        scenario_block = (
            "SCENARIO (given; if the tool refused, set verdict=\"unevaluable\" "
            "and cite the refusal — never invent numbers):\n"
            f"{bounded_prompt_json(scenario, 1_000, priority=('target_price', 'horizon'))}\n\n"
        )
    strict_block = ""
    if strict:
        strict_block = (
            "STRICT RETRY — your previous turn was DISCARDED: it carried no "
            "summary, no evidence, no hypothesis. A turn without ALL THREE is "
            "a failed cycle. Put the JSON first; prose before or after it is "
            "ignored.\n\n"
        )
    heading = "FINALIZE NOW" if closing else "SYNTHESIZE P6 FOR VALIDATION"
    instructions = ("WHY THE PREVIOUS FINAL WAS REJECTED — EVERY item below must be fixed:\n"
                    + "\n".join(f"- {item}" for item in missing) if missing else "")
    return (
        f"{heading} — {tool_policy_sentence('finalize')}. Return the authored interpretation JSON only.\n\n"
        f"{strict_block}"
        f"TASK (the question this output answers):\n{(task or '(autonomous microstructure inference)')[:2_000]}\n\n"
        f"{scenario_block}"
        f"{scenario_contract_block}"
        f"{instructions}\n\n{adjudication_block}"
        f"{data_checks_block}"
        "\n\nTHIS RUN'S TOOL EVIDENCE (choose scalar paths from this list, including the ΔP or its refusal; never cite a whole series):\n"
        f"{evidence_digest}\n\n"
        f"{FINAL_SHAPE_BLOCK}\n\n"
        'Return one JSON object inside a single ```json fence: {phase: "P6", summary, evidence, '
        "confidence, limitations, model_separation, hypothesis, hypothesis_probabilities, scenario, "
        'tool_calls: []}. No prose, draft objects, or examples outside the fence. '
        'Use 3–6 exact scalar citations total. Interpret point estimates, intervals and calibration separately; '
        'cite the fit ID when comparing model outputs and compare skill to the corresponding baseline. '
        'If calibration is refused, leave both p values null; cite the one-sided test only as a test of '
        'mean forward move at mean X, never as a posterior or evidence of a flat market. '
        'When comparison is present, discuss its measured counts or explicitly say not tested and why. '
        'Exclusions over all horizons are not five-second exclusions.'
    )


def compose_correction_prompt(
    *,
    task: str | None,
    misses: list[str],
    authored: dict[str, Any] | None = None,
    validated_fields: dict[str, Any] | None = None,
    frame_block: str = "",
    memory_block: str = "",
) -> str:
    """The OUTPUT correction turn — the agent fixes ITS OWN authored output.

    Sent at most once per cycle (the spare third output pass) when the
    authored object fails the relaxed hard gate at ASSEMBLE/GROUND. The
    engine never rewrites the agent's words: it names the misses and the
    agent re-authors; the corrected turn ships verbatim. Pure.
    """
    authored_block = ""
    if isinstance(authored, dict):
        authored_block = (
            "YOUR AUTHORED OUTPUT (correct THIS — keep your wording where it "
            "already satisfies the misses; never start from scratch):\n"
            f"{bounded_prompt_json(authored, 8_000, priority=('hypothesis', 'hypothesis_probabilities', 'scenario'))}\n\n"
        )
    return (
        "CORRECTION TURN — your authored output was checked against the "
        "deterministic frame and failed the hard gate. Fix EVERY item below, "
        f"then return the complete final JSON again; {tool_policy_sentence('composition')}. "
        "This is the last correction opportunity; preserve the validated fields.\n\n"
        "WHY THE OUTPUT WAS REJECTED — EVERY item must be fixed:\n"
        + "\n".join(f"- {item}" for item in misses)
        + f"\n\n{frame_block}"
        + f"{memory_block}"
        + ("VALIDATED FIELDS — copy these exact JSON values; do not paraphrase:\n"
           + bounded_prompt_json(validated_fields, 12_000,
                                 priority=("hypothesis", "hypothesis_probabilities", "scenario"))
           + "\n\n" if validated_fields else "")
        + authored_block
        + f"{FINAL_SHAPE_BLOCK}\n\n"
        "Return ONE JSON object with EXACTLY {summary, evidence, confidence, limitations, "
        "model_separation, hypothesis, hypothesis_probabilities, scenario}. No prose before or after it."
    )


def compose_answer_prompt(
    *,
    material: dict[str, Any],
    frame_block: str = "",
    memory_block: str = "",
) -> str:
    """Let the final model turn prioritize verified claims, not change their facts."""
    bounded = bounded_prompt_json(
        material, 12_000,
        priority=("prose_catalog", "task", "gate_status", "gate_reasons", "engine_verdict",
                  "verdict_reason", "engine_findings", "conformance", "adjudication", "scenario"),
    )
    return (
        "ANSWER TURN — the deterministic foundation is complete and FROZEN. "
        "Choose and order claims that answer the requested question. Distinguish tape observations, "
        "model estimates and the evidence that would resolve uncertainty. Do not write or alter claims. "
        f"{tool_policy_sentence('answer')}.\n\n"
        "GATED FOUNDATION and prose_catalog (read-only — verbalize from this, never against it):\n"
        f"{bounded}\n\n"
        f"{frame_block}"
        f"{memory_block}"
        'Return one JSON object {"summary_claims":[...],"limitation_claims":[...]}. '
        "Use 1–4 IDs from prose_catalog.summary_claims, in answer order; use at most 4 IDs "
        "from prose_catalog.limitation_claims. Return IDs only, not the sentences or any new prose."
    )


def compose_adjudication_block(
    *,
    frame_steer: str = "",
    memory_block: str = "",
) -> str:
    """Adjudication layer for validation turns (pure).

    The repair/forced-final turn weighs before it fixes: the deterministic
    H0/H1 frame (prompt × data) plus the recalled verdict-basis ledger rows.
    Probabilities inform, never execute. Empty inputs render empty (the turn
    still judges — adjudication degrades to unguided, never blocks).
    """
    parts: list[str] = []
    if frame_steer:
        parts.append(frame_steer)
    if memory_block:
        parts.append(
            "ADJUDICATION MEMORY (recalled verdict-basis + stage observations — "
            "weigh against these, cite their ids, never from scratch):\n"
            f"{memory_block}"
        )
    if not parts:
        return ""
    return (
        "ADJUDICATION (weigh each live hypothesis, then choose — probabilities "
        "inform, never execute; unevaluable bypasses weighing):\n"
        + "\n\n".join(parts) + "\n\n"
    )


def compose_repair_prompt(
    *,
    controller: Any,
    loop: str,
    sub_loop: str,
    passes_spent: int,
    pass_budget: int,
    dispatches_left: int,
    missing: list[str],
    accumulated: dict[str, Any],
    task_reminder: str,
    scenario_reminder: str,
    scenario_steer: str,
    phase_guidance: dict[str, str],
    next_phase: str,
    adjudication_block: str = "",
    data_checks_block: str = "",
    scenario_contract_block: str = "",
) -> str:
    """Compose the validation-loop repair-turn prompt.

    Mirror of compose_followup_prompt, structured for the bounded retry:
    rejection header, accumulated results, missing items, phase guidance.
    """
    from .tool_schemas import build_phase_summary_block, wrap_tool_result

    def _maybe_wrap(name: str, value: Any) -> Any:
        if isinstance(value, dict) and "tool" in value:
            return value
        return wrap_tool_result(name, value, status="ok")

    wrapped_accum = {
        name: _maybe_wrap(name, value)
        for name, value in accumulated.items()
    }
    phase_block = build_phase_summary_block(wrapped_accum)
    coverage = bounded_prompt_json({p: sorted(s) for p, s in controller.phase_coverage.items()}, 2_000)
    next_guidance = (f"Uncovered family: {next_phase} (only the validation tool window above applies)."
                     if loop == "validation" else phase_guidance[next_phase])

    repair_header = build_loop_state_block(
        controller=controller,
        loop=loop, sub_loop=sub_loop,
        intent=None,
        passes_spent=passes_spent, pass_budget=pass_budget,
        dispatches_left=dispatches_left,
        traversal=controller.loop_coverage(),
        gate=None,
        congruence=controller.congruence(),
        comprehension=None,
    )
    return (
        f"{repair_header}\n\n"
        f"{tool_window_for(loop)}\n\n"
        f"{task_reminder}"
        f"{scenario_reminder}"
        f"{scenario_steer}"
        f"{scenario_contract_block}"
        f"{CITATION_LINE}\n"
        f"{adjudication_block}"
        f"{data_checks_block}"
        "FINAL REJECTED — staged inference incomplete. Missing:\n"
        + "\n".join(f"- {item}" for item in missing)
        + f"\n\nACCUMULATED TOOL RESULTS (ToolResult envelopes):\n{bounded_prompt_json(wrapped_accum, 24_000)}\n\n"
        f"{phase_block}"
        f"PHASE COVERAGE: {coverage}\n"
        f"{next_guidance}\n"
        f"{TURN_CONTRACT_LINE}\n"
        f"{FINAL_SHAPE_BLOCK}\n"
        "Return the next turn now: declare \"phase\", include the missing tool_calls, "
        "and finalize (tool_calls=[]) only when every missing item is addressed."
    )


# ---------------------------------------------------------------------------
# Per-phase intent + constraints (P1→P6), appended to follow-up turns.
# Moved from engine/narration.py (Pass-C redistribution): guidance is
# prompt-layer content composed next to the prompts that carry it.
# narration.py re-exports this name until its deletion pass.
# ---------------------------------------------------------------------------


PHASE_GUIDANCE: dict[str, str] = {
    "P1": ("PHASE P1 — OFI INFERENCE: call calc.ofi.intervals "
           "(and/or ns.read on the micro.ofi namespace). Judge tape quality: n vs minimum, "
           "capture gaps, hetero flag. Verdict: is this OFI tape usable or degraded, and why. "
           "You may vary interval_seconds (10/15/30) and window_minutes (15/30/60) in tool args."),
    "P2": ("PHASE P2 — AD INFERENCE: call calc.depth.average + "
           "calc.observation.build (and/or micro.fit_beta, calc.fit.price_impact). "
           "Judge AD stability and observation count separately from OFI — never merge. "
           "You may vary interval_seconds/window_minutes in tool args."),
    "P3": ("PHASE P3 — CORRELATE: ns.read is the evidence (one namespace per call: "
           "derivatives.latest, substrate.<name>, analysis.<name>, inference.latest as regime context). "
           "Worker state is read-only — the agent never invokes workers. "
           "Judge freshness from each read's own age_ms against its cadence — "
           "never one global threshold. An empty read or unreachable plane is a FINDING "
           "(report it and continue), never a retry. Cross-validate P1/P2 against the warm plane; name agreements AND "
           "contradictions explicitly."),
    "P4": ("PHASE P4 — EXPLAIN: no new tools required. Write the synthesis: what the fits show "
           f"(≥{SUMMARY_MIN_CHARS} chars in summary) AND why it is happening now — regime, capture quality, "
           "flow/positioning drivers. Then proceed to P5."),
    "P5": ("PHASE P5 — DERIVE the NUMERIC derived ΔP with 95% band (route A direct + route B when c/λ exist). "
           "Available means: calc.price.delta for the diagnostic; the forward stack (forecast → scenario for "
           "P(T)/P(S) when calibrated; feature/join/fit/distribution tools as diagnostics); legacy "
           "calc.scenario.evaluate as a linear flow-requirement scenario; calc.hypothesis.test; "
           "calc.decay.report for surviving horizons; calc.discipline.audit for the Phase-12 go/no-go. "
           "Constraints: a refusal (insufficient fit) is a finding, not a failure — report it; hypothesis "
           "test only after a fit exists (p<0.05 is evidence, never execution); nulls are results."),
    "P6": ("PHASE P6 — OUTPUT GENERATION (final): no tools. Synthesize the PRIMARY inference output "
           "strictly from this run's reasoning: H0/H1 verdict, numeric ΔP with band, regime explanation, "
           "confidence, limitations. Every numeric claim cites its tool path, including a "
           "calc.price.delta → … path for the ΔP. Return FINAL JSON: tool_calls=[], full summary/evidence/"
           "confidence/limitations/model_separation/hypothesis{H0,H1,evidence_refs}."),
}

