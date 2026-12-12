"""Pure predicate leaves shared by gates and loop bodies.

No I/O, no state, no runtime imports. This is the leaf both ``gates.py`` and
``core/`` import, so the gate substrate never depends on a loop module.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any


# Evidence shape codes — ONE authority shared by the strict gate
# (``validation.validate_final_turn``) and the shipping filter
# (``output._assemble_authored``). The two used to disagree: assembly dropped
# empty/unbacked paths but never checked ``value``; the gate demanded
# path+value but never checked backing. Entries with a good path and a null
# value sailed through assembly and died at the gate — before assembly could
# run. One classifier, two actions (block vs drop+record).
EVIDENCE_OK = "ok"
EVIDENCE_NO_PATH = "no_path"
EVIDENCE_NULL_VALUE = "null_value"
EVIDENCE_UNBACKED = "unbacked"
EVIDENCE_NO_READING = "no_reading"

#: Codes that make an entry UNSHIPPABLE (removal-only doctrine).
EVIDENCE_DROP_CODES = frozenset(
    {EVIDENCE_NO_PATH, EVIDENCE_NULL_VALUE, EVIDENCE_UNBACKED})
#: Codes that make the strict VALIDATION gate refuse the cycle.
EVIDENCE_BLOCK_CODES = frozenset(
    {EVIDENCE_NO_PATH, EVIDENCE_NULL_VALUE, EVIDENCE_NO_READING})


def finite_decimals_equal(left: Any, right: Any) -> bool:
    """Compare finite numeric echoes, including zero and negative readings."""
    try:
        a, b = Decimal(str(left).strip()), Decimal(str(right).strip())
    except (InvalidOperation, ValueError):
        return False
    return a.is_finite() and b.is_finite() and a == b


def unwrap_tool_data(value: Any) -> Any:
    """Unwrap a ToolResult envelope to its ``data`` payload (pure)."""
    if isinstance(value, dict) and "tool" in value and "data" in value:
        return value.get("data")
    return value


def refusal_tool(path: Any) -> str | None:
    """Parse the reserved `<tool> → refusal` citation, not a substring."""
    head, sep, field = str(path or "").partition("→")
    head = head.strip()
    if sep and field.strip() == "refusal" and re.fullmatch(r"[A-Za-z_][\w.-]*", head):
        return head
    return None


def path_resolves(frame: Any, path: Any) -> bool:
    """Does a cited path resolve against the deterministic frame? (pure)

    Head-level authority: a real tool home from THIS run, a
    ``deterministic_state`` key, or the ledger/digest namespaces. Agent
    memory heads NEVER resolve — memory is context, never evidence.
    """
    head = str(path or "").split("→")[0].strip()
    if not head:
        return False
    if head.startswith("memory."):
        return False
    # Refusal findings are citable under null discipline — they carry a
    # reason string, never a number, and the strict gate already demands
    # they be recorded (a refusal is a finding, never a failure to repair).
    if refusal_tool(path):
        return True
    if head.split(".")[0] in ("deterministic_state", "ledger", "digest"):
        return True
    if not isinstance(frame, dict):
        return False
    return (head in set(frame.get("citable_heads") or ())
            or head in set(frame.get("state_keys") or ()))


_FIELD = r"[A-Za-z_][A-Za-z0-9_-]*"
_INDEX = r"\[[0-9]{1,8}\]"
_FIELD_PATH = re.compile(rf"(?:{_FIELD}|{_INDEX})(?:\.{_FIELD}|{_INDEX})*")
_PATH_TOKEN = re.compile(rf"{_FIELD}|{_INDEX}")
_CITATION_ALIASES = {
    "calc.forward.forecast": {"y_pred": "forward_target.y_pred"},
    "calc.forward.fit": {"r2": "estimates.r2", "beta": "estimates.beta"},
}


def _walk_path(data: Any, field: str) -> Any:
    if not _FIELD_PATH.fullmatch(field):
        return None
    for part in _PATH_TOKEN.findall(field):
        if part.startswith("["):
            idx = int(part[1:-1])
            if not isinstance(data, (list, tuple)) or idx >= len(data):
                return None
            data = data[idx]
        elif isinstance(data, dict) and part in data:
            data = data[part]
        else:
            return None
    return data


def resolve_basis_path(
    path: str, accumulated: dict[str, Any] | None,
) -> tuple[str | None, str | None, Any]:
    """Resolve an exact tool-field path; never search for a token in it.

    A leading ``data`` is optional. Documented single-field shorthands
    resolve only to their specified subtree, never to an unrelated field.
    """
    head, _, field = str(path or "").partition("→")
    head, field = head.strip(), field.strip()
    if not head or head.startswith("memory.") or not isinstance(accumulated, dict):
        return None, None, None
    canonical = "calc.derived_diagnostic" if head == "calc.price.delta" else head
    data = unwrap_tool_data(accumulated.get(canonical, accumulated.get(head)))
    if field.startswith("data."):
        field = field[5:]
    elif field.startswith("data["):
        field = field[4:]
    value = _walk_path(data, field)
    if value is None and isinstance(data, dict) and field not in data:
        alias = _CITATION_ALIASES.get(head, {}).get(field)
        if alias is not None:
            value = _walk_path(data, alias)
    # A single OFI interval is unambiguous. A series requires an index.
    if value is None and isinstance(data, list) and len(data) == 1 and head == "calc.ofi.intervals":
        value = _walk_path(data[0], field)
    return (head, field, value) if value is not None else (None, None, None)


def classify_evidence(entry: Any, frame: Any = None) -> str:
    """Classify one evidence entry against the doctrine (pure).

    ``frame=None`` is the gate's view: it judges shape only (path + value +
    reading), because backing is assembly's fact-check and the gate has no
    frame. With a frame, unbacked heads (unknown tools, ``memory.*``) are
    classified too. Refusal findings (``→ refusal``) legally carry a null
    value under null discipline.
    """
    if not isinstance(entry, dict):
        return EVIDENCE_NO_PATH
    path = str(entry.get("path") or "").strip()
    if not path:
        return EVIDENCE_NO_PATH
    if entry.get("value") is None and not refusal_tool(path):
        return EVIDENCE_NULL_VALUE
    if frame is not None and not path_resolves(frame, path):
        return EVIDENCE_UNBACKED
    if not str(entry.get("interpretation") or "").strip():
        return EVIDENCE_NO_READING
    return EVIDENCE_OK


__all__ = [
    "EVIDENCE_BLOCK_CODES",
    "EVIDENCE_DROP_CODES",
    "EVIDENCE_NO_PATH",
    "EVIDENCE_NO_READING",
    "EVIDENCE_NULL_VALUE",
    "EVIDENCE_OK",
    "EVIDENCE_UNBACKED",
    "classify_evidence",
    "path_resolves",
    "resolve_basis_path",
    "unwrap_tool_data",
]
