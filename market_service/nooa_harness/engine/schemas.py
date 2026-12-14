"""Wire contracts for one model turn, independent of model transport.

Runtime turns use bounded JSON extraction followed by a turn-specific field
projection. Domain values stay proposals: controllers, grounding checks and
persistence validators still own tool authorization, fact and shape repair.
The optional Pydantic narration model is retained for legacy opt-in consumers.
"""

from __future__ import annotations

import logging
from collections.abc import Set
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from .json_wire import select_json_object

log = logging.getLogger(__name__)

try:
    from pydantic import BaseModel, Field
except ImportError:  # pragma: no cover — narration falls back to raw JSON
    BaseModel = None  # type: ignore[assignment]
    Field = None  # type: ignore[assignment]


if BaseModel is not None:
    class NarrationToolCall(BaseModel):
        """One validated tool dispatch request from a narration turn."""
        name: str
        args: dict[str, Any] = Field(default_factory=dict)

    class NarrationTurn(BaseModel):
        """Structured narration turn — enforced via output_model when supported.

        Interpretation fields are optional so a tool-request turn parses;
        tool_calls entries REQUIRE a non-empty name (nameless calls fail
        validation here instead of dying later as tool.unknown).
        """
        summary: str | None = None
        evidence: list[dict[str, Any]] | None = None
        confidence: str | None = None
        limitations: list[str] | None = None
        model_separation: str | None = None
        hypothesis: dict[str, Any] | None = None
        # Contract parity with kb.build_output_format: the structured probe
        # must be able to carry EVERY key the turn contract demands, or a
        # successful probe silently drops the scenario / P(T)P(S) / H0-test
        # payloads the validator reads (drift pinned by test).
        scenario: dict[str, Any] | None = None
        scenario_intent: dict[str, Any] | None = None
        forward_scenario: dict[str, Any] | None = None
        hypothesis_evidence: dict[str, Any] | None = None
        # Probabilistic adjudication (validation GATE): per-hypothesis enum
        # (low|medium|high, required) + optional numeric P, each with the
        # exact tool+field basis path and the argmax choice. Probabilities
        # inform, never execute.
        hypothesis_probabilities: dict[str, Any] | None = None
        phase: str = "P1"
        tool_calls: list[NarrationToolCall] = Field(default_factory=list)
else:
    NarrationToolCall = None  # type: ignore[assignment]
    NarrationTurn = None  # type: ignore[assignment]


class NarrationParseError(ValueError):
    """Narration output was not parseable into the required JSON contract."""


__all__ = [
    "NarrationParseError",
    "NarrationToolCall",
    "NarrationTurn",
    "TurnKind",
    "coerce_turn",
    "extract_json_candidate",
    "extract_json_object",
    "extract_narration_turn",
    "extract_turn_candidate",
    "parse_turn",
    "project_turn",
]


class TurnKind(StrEnum):
    """The caller selects the turn contract; the model cannot select its own."""

    ASSESSMENT = "assessment"
    EVIDENCE = "evidence"
    REASONING = "reasoning"
    REPAIR = "repair"
    AUTHORING = "authoring"
    FORCED_FINAL = "forced_final"
    COLLAPSE = "collapse"
    DERIVE = "derive"
    CORRECTION = "correction"
    ANSWER = "answer"


@dataclass(frozen=True)
class _TurnContract:
    # Recognize a turn by its own content, not just shared decoration like
    # `phase` in an ANSWER or `confidence` in an ASSESSMENT.
    anchors: frozenset[str]
    fields: frozenset[str]
    tools: Literal["normalize", "empty", "drop"] = "drop"


_ASSESSMENT_FIELDS = frozenset({
    "intent_assessment", "proposed_horizon", "proposed_targets",
    "proposed_invalidations", "hypothesis_seed", "confidence",
})
_COMPOSITION_FIELDS = frozenset({
    "summary", "evidence", "confidence", "limitations", "model_separation",
    "hypothesis", "hypothesis_probabilities", "scenario",
})
_COMPOSITION_ANCHORS = _COMPOSITION_FIELDS - {"confidence", "limitations", "model_separation"}
_VALIDATION_READINGS = frozenset({"forward_scenario", "hypothesis_evidence"})
_FINAL_FIELDS = _COMPOSITION_FIELDS | _VALIDATION_READINGS | {"phase"}
_ACTION_FIELDS = _FINAL_FIELDS | {"tool_calls", "scenario_intent"}
_ACTION_ANCHORS = _COMPOSITION_ANCHORS | _VALIDATION_READINGS | {"phase", "tool_calls", "scenario_intent"}
_COLLAPSE_FIELDS = frozenset({"readings", "not_applicable", "contradictions", "direction", "tool_calls"})
_ANSWER_FIELDS = frozenset({
    "summary_claims", "limitation_claims",
    # Legacy prose still goes through the same closed claim catalog/grounding.
    "summary", "limitations", "model_separation", "scenario_rationale",
})

_TURN_CONTRACTS = {
    TurnKind.ASSESSMENT: _TurnContract(_ASSESSMENT_FIELDS - {"confidence"}, _ASSESSMENT_FIELDS),
    # Slim/standard prompts ask for less, but early partial interpretations
    # may historically have included final fields. The merged gate reads them.
    TurnKind.EVIDENCE: _TurnContract(_ACTION_ANCHORS, _ACTION_FIELDS, "normalize"),
    TurnKind.REASONING: _TurnContract(_ACTION_ANCHORS, _ACTION_FIELDS, "normalize"),
    TurnKind.REPAIR: _TurnContract(_ACTION_ANCHORS, _ACTION_FIELDS, "normalize"),
    # A work-pool turn may author the candidate the validation gate judges.
    # It has the final fields, but it is not a reserved forced-final turn.
    TurnKind.AUTHORING: _TurnContract(
        _COMPOSITION_ANCHORS | _VALIDATION_READINGS, _FINAL_FIELDS, "empty"),
    TurnKind.FORCED_FINAL: _TurnContract(_COMPOSITION_ANCHORS | _VALIDATION_READINGS, _FINAL_FIELDS, "empty"),
    # A recall-only turn is meaningful even if there is no valid collapse.
    # Tool names are still disposed by the runtime's separate recall policy.
    TurnKind.COLLAPSE: _TurnContract(frozenset({"readings", "tool_calls"}), _COLLAPSE_FIELDS, "normalize"),
    TurnKind.DERIVE: _TurnContract(_COMPOSITION_ANCHORS, _COMPOSITION_FIELDS),
    TurnKind.CORRECTION: _TurnContract(_COMPOSITION_ANCHORS, _COMPOSITION_FIELDS),
    TurnKind.ANSWER: _TurnContract(_ANSWER_FIELDS, _ANSWER_FIELDS),
}


def extract_json_candidate(
    raw: str, *, fields: Set[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Read one bounded, unambiguous object, optionally looking for matching keys."""
    return select_json_object(raw, fields=fields)


def extract_turn_candidate(raw: str, kind: TurnKind | str) -> tuple[dict[str, Any] | None, str]:
    """Select a kind-specific candidate; its unprojected shape is for telemetry."""
    return extract_json_candidate(raw, fields=_TURN_CONTRACTS[TurnKind(kind)].anchors)


def parse_turn(raw: str, kind: TurnKind | str) -> tuple[dict[str, Any] | None, str]:
    """Read one unambiguous turn and expose only the fields its kind permits."""
    candidate, source = extract_turn_candidate(raw, kind)
    return project_turn(candidate, kind), source


def extract_json_object(raw: str) -> dict[str, Any] | None:
    """Legacy loose reader: prefer a fenced object, otherwise the first object."""
    return select_json_object(raw, prefer_fenced=True, first=True)[0]


def extract_narration_turn(
    raw: str, *, fields: Set[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Legacy narration reader with fence precedence; use parse_turn for runtime."""
    return select_json_object(raw, fields=fields or _ACTION_ANCHORS, prefer_fenced=True)


#: Per-turn evidence ceiling. A merge_interpretation union across turns is
#: bounded separately in config.MAX_MERGED_EVIDENCE.
EVIDENCE_PER_TURN_CAP = 16


def _normalize_calls(calls: Any, *, preserve_invalid_args: bool = False) -> list[dict[str, Any]]:
    """Accept the live `tool` alias, with a nonblank `name` winning.

    A missing ``args`` means defaults. In a runtime proposal an explicitly
    malformed value must reach dispatch as malformed, never as permission
    to run a default call. Only the legacy coercer replaces it with ``{}``.
    """
    if not isinstance(calls, list):
        return []
    kept: list[dict[str, Any]] = []
    aliases = 0
    for call in calls:
        if not isinstance(call, dict):
            continue
        name = call.get("name")
        if not isinstance(name, str) or not name.strip():
            name = call.get("tool")
            if not isinstance(name, str) or not name.strip():
                continue
            aliases += 1
        args = call.get("args", {})
        if isinstance(args, dict):
            args = dict(args)
        elif not preserve_invalid_args:
            args = {}
        kept.append({"name": name.strip(), "args": args})
    if aliases:
        log.warning("coerced %d tool_call aliases 'tool' → 'name'", aliases)
    if len(calls) != len(kept):
        log.warning("dropped %d tool_calls without a registry name", len(calls) - len(kept))
    return kept


def _pick(value: Any, fields: Set[str]) -> Any:
    # Malformed shapes remain visible to the owning validator, not converted
    # into plausible-looking empty objects that might bypass its findings.
    return {key: item for key, item in value.items() if key in fields} if isinstance(value, dict) else value


def _normalize_evidence_and_intent(parsed: dict[str, Any]) -> None:
    intent = parsed.get("scenario_intent")
    if intent is not None:
        if not isinstance(intent, dict):
            parsed["scenario_intent"] = {"mode": "invalid", "raw": str(intent)[:200]}
        else:
            parsed["scenario_intent"] = {**intent, "mode": str(intent.get("mode") or "").strip().lower()}
    # Lead citations first. The merged gate applies its separate budget.
    evidence = parsed.get("evidence")
    if isinstance(evidence, list) and len(evidence) > EVIDENCE_PER_TURN_CAP:
        log.warning("capping turn evidence %d → %d entries", len(evidence), EVIDENCE_PER_TURN_CAP)
        parsed["evidence"] = evidence[:EVIDENCE_PER_TURN_CAP]


def _wrap_hypothesis(parsed: dict[str, Any]) -> None:
    hypothesis = parsed.get("hypothesis")
    if hypothesis is not None and not isinstance(hypothesis, dict):
        parsed["hypothesis"] = {"raw": hypothesis}


def project_turn(candidate: dict[str, Any] | None, kind: TurnKind | str) -> dict[str, Any] | None:
    """Project a selected candidate without altering it or granting authority.

    Only explicit fields cross the handoff. Legacy model shapes are retained
    where the existing validators can diagnose or repair them, including
    malformed authored evidence and fields that need persistence checks.
    For raw text, use parse_turn so JSON representation limits are enforced.
    """
    kind = TurnKind(kind)
    contract = _TURN_CONTRACTS[kind]
    if not isinstance(candidate, dict) or contract.anchors.isdisjoint(candidate):
        return None
    projected = _pick(candidate, contract.fields)
    if kind is TurnKind.ASSESSMENT and "hypothesis_seed" in projected:
        projected["hypothesis_seed"] = _pick(projected["hypothesis_seed"], {"H0", "H1"})
    if kind is TurnKind.COLLAPSE:
        if isinstance(projected.get("readings"), list):
            projected["readings"] = [
                _pick(reading, {"vector", "path", "value", "meaning"}) for reading in projected["readings"]
            ]
        waived = projected.get("not_applicable")
        if waived is not None and (not isinstance(waived, list)
                                   or not all(isinstance(vector, str) for vector in waived)):
            # An optional, malformed waiver must not hide missing readings
            # or crash coverage rendering after collapse's semantic gate.
            projected.pop("not_applicable")
            log.warning("discarded malformed not_applicable on collapse turn")
    if "scenario_intent" in projected:
        projected["scenario_intent"] = _pick(
            projected["scenario_intent"], {"mode", "target_price", "horizon", "reason", "basis_path"},
        )
    _normalize_evidence_and_intent(projected)
    _wrap_hypothesis(projected)

    calls = candidate.get("tool_calls")
    if contract.tools == "normalize" and calls is not None:
        projected["tool_calls"] = _normalize_calls(calls, preserve_invalid_args=True)
    elif contract.tools != "normalize":
        if calls:
            log.warning("discarded forbidden tool_calls on %s turn", kind)
        if contract.tools == "empty":
            projected["tool_calls"] = []
    return projected


def coerce_turn(parsed: dict[str, Any] | None) -> dict[str, Any] | None:
    """Legacy normalization without turn-specific permission filtering."""
    if not isinstance(parsed, dict):
        return None
    _normalize_evidence_and_intent(parsed)
    calls = parsed.get("tool_calls")
    if calls is not None:
        parsed["tool_calls"] = _normalize_calls(calls)
        if isinstance(calls, list):
            _wrap_hypothesis(parsed)
    return parsed
