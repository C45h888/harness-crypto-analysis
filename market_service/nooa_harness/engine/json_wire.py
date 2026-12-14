"""Bounded JSON at the model boundary; no tool or market authority lives here."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Set
from decimal import Decimal
from itertools import chain, islice
from typing import Any

MAX_TURN_RESPONSE_CHARS = 262_144
MAX_TURN_CANDIDATE_CHARS = 65_536
MAX_TURN_JSON_DEPTH = 48
MAX_TURN_JSON_ROOTS = 256
_MAX_NUMBER_CHARS = 256

_FENCE_OPEN = re.compile(r"[ \t]*(`{3,}|~{3,})([^`\r\n]*)\r?\n")
_FENCE_CLOSE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*\r?$", re.MULTILINE)
_BACKTICK_RUN = re.compile(r"`+")
_LEADING_THINK = re.compile(r"\s*<think>", re.IGNORECASE)
_THINK_TAG = re.compile(r"</?think>", re.IGNORECASE)
_SURROGATE = re.compile("[\ud800-\udfff]")
_CLOSE = {"{": "}", "[": "]"}


class _RejectedJSON(ValueError):
    """The response cannot be safely scanned or represented as a JSON turn."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _RejectedJSON("duplicate_keys")
        result[key] = value
    return result


def _reject_nonfinite(_: str) -> float:
    raise _RejectedJSON("nonfinite")


def _number(parser: Any, token: str) -> int | float:
    if len(token) > _MAX_NUMBER_CHARS:
        raise _RejectedJSON("number_limit")
    value = parser(token)
    if isinstance(value, float) and not math.isfinite(value):
        raise _RejectedJSON("nonfinite")
    return value


_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object,
    parse_constant=_reject_nonfinite,
    parse_int=lambda token: _number(int, token),
    parse_float=lambda token: _number(float, token),
)


def _check_strings(value: Any) -> None:
    """Reject isolated UTF-16 surrogates before an accepted turn reaches a sink."""
    if isinstance(value, str):
        if _SURROGATE.search(value):
            raise _RejectedJSON("invalid_unicode")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_strings(key)
            _check_strings(item)
    elif isinstance(value, list):
        for item in value:
            _check_strings(item)


def _skip_legacy_scratch(raw: str) -> str:
    """Ignore leading provider scratch wrappers only, not tags in JSON strings."""
    pos = 0
    while opening := _LEADING_THINK.match(raw, pos):
        depth = 1
        pos = opening.end()
        while pos < len(raw) and depth:
            if raw[pos] == '"':
                pos = _quoted_end(raw, pos, len(raw))
            elif raw[pos] == "<" and (tag := _THINK_TAG.match(raw, pos)):
                depth += -1 if tag[0][1] == "/" else 1
                pos = tag.end()
            else:
                pos += 1
        if depth:
            raise _RejectedJSON("malformed")
    return raw[pos:].strip()


def _quoted_end(text: str, start: int, stop: int, *, error: str = "malformed") -> int:
    quote = text[start]
    pos = start + 1
    while pos < stop:
        char = text[pos]
        if char == quote:
            return pos + 1
        pos += 2 if char == "\\" else 1
    raise _RejectedJSON(error)


def _container_end(text: str, start: int) -> int:
    """Find a whole root boundary even when that root fails JSON decoding."""
    stop = min(len(text), start + MAX_TURN_CANDIDATE_CHARS)
    error = "candidate_limit" if stop < len(text) else "malformed"
    expected = [_CLOSE[text[start]]]
    pos = start + 1
    while pos < stop:
        char = text[pos]
        if char in "\"'":
            # Even an invalid single-quoted member is opaque to boundary
            # detection; its braces cannot reveal a nested decoy.
            pos = _quoted_end(text, pos, stop, error=error)
            continue
        if char == "\\":
            raise _RejectedJSON("malformed")  # no escapes outside JSON strings
        if char in _CLOSE:
            expected.append(_CLOSE[char])
            if len(expected) > MAX_TURN_JSON_DEPTH:
                raise _RejectedJSON("depth_limit")
        elif char in "]}":
            if char != expected.pop():
                raise _RejectedJSON("malformed")
            if not expected:
                return pos + 1
        pos += 1
    raise _RejectedJSON(error)


def _root_spans(text: str, *, fenced: bool = False) -> Iterator[tuple[str, str]]:
    """Scan disjoint root containers, never retry from a nested brace.

    Markdown fences are recognized only at a line boundary and close on a
    matching delimiter line, not on backticks in a JSON string. Other code
    fences, inline code spans and quoted prose are opaque to turn selection.
    """
    pos = 0
    while pos < len(text):
        char = text[pos]
        if (not fenced and char in " \t`~" and (pos == 0 or text[pos - 1] == "\n")
                and (opening := _FENCE_OPEN.match(text, pos))):
            marker = opening[1]
            for closing in _FENCE_CLOSE.finditer(text, opening.end()):
                if closing[1][0] == marker[0] and len(closing[1]) >= len(marker):
                    break
            else:
                raise _RejectedJSON("malformed")
            if opening[2].strip().lower() in ("", "json"):
                yield from _root_spans(text[opening.end():closing.start()], fenced=True)
            pos = closing.end()
        elif char in _CLOSE:
            end = _container_end(text, pos)
            source = "fenced" if fenced else ("whole" if pos == 0 and end == len(text) else "embedded")
            yield text[pos:end], source
            pos = end
        elif char in "]}":
            raise _RejectedJSON("malformed")
        elif char in "\"'" and (pos == 0 or not text[pos - 1].isalnum()):
            # A prose apostrophe (e.g. "it's") is not a quoted span.
            pos = _quoted_end(text, pos, len(text))
        elif char == "`":
            opening_run = _BACKTICK_RUN.match(text, pos)
            assert opening_run is not None
            for closing_run in _BACKTICK_RUN.finditer(text, opening_run.end()):
                if len(closing_run[0]) == len(opening_run[0]):
                    pos = closing_run.end()
                    break
            else:
                raise _RejectedJSON("malformed")
        else:
            pos += 1


def select_json_object(
    raw: str, *, fields: Set[str] | None = None,
    prefer_fenced: bool = False, first: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Select one matching object, with a bounded linear scan of the response.

    Arrays and unrelated objects are not candidates, but their descendants
    cannot be promoted, even if a balanced container is malformed. An
    uncertain container boundary or a resource/representation violation fails
    closed. By default two matching roots are ambiguous across all sources.
    ``prefer_fenced`` and ``first`` are for legacy readers only.
    """
    if not isinstance(raw, str):
        return None, "empty"
    if len(raw) > MAX_TURN_RESPONSE_CHARS:
        return None, "response_limit"
    selected: dict[str, Any] | None = None
    source = "not_turn"
    malformed = ambiguous = False
    try:
        text = _skip_legacy_scratch(raw)
        if not text:
            return None, "empty"
        for count, (span, kind) in enumerate(_root_spans(text), start=1):
            if count > MAX_TURN_JSON_ROOTS:
                return None, "scan_limit"
            try:
                value = _DECODER.decode(span)
            except json.JSONDecodeError:
                malformed = True
                continue
            _check_strings(value)
            if not isinstance(value, dict) or (fields is not None and fields.isdisjoint(value)):
                continue
            if selected is None or (prefer_fenced and source != "fenced" and kind == "fenced"):
                selected, source, ambiguous = value, kind, False
            elif not first and (not prefer_fenced or kind == source):
                if kind == source == "fenced":
                    return None, "ambiguous_fences"
                if not prefer_fenced:
                    return None, "ambiguous"
                ambiguous = True  # a legacy explicit fence can still win
    except _RejectedJSON as exc:
        return None, str(exc)
    if ambiguous:
        return None, "ambiguous"
    if selected is None and malformed:
        return None, "malformed"
    return selected, source


_OMISSION_KEY = "__truncated__"
_OMISSION_FIELD = f'"{_OMISSION_KEY}": true'
_OMISSION_OBJECT = "{" + _OMISSION_FIELD + "}"
_MAX_PROMPT_DEPTH = 8
_MAX_PROMPT_FIELDS = 512


def _prompt_default(value: Any) -> str:
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("nonfinite decimal")
    return str(value)


_PROMPT_ENCODER = json.JSONEncoder(default=_prompt_default, allow_nan=False)


def _fit_json(value: Any, cap: int) -> str | None:
    """Stop encoding at the budget rather than building the full payload."""
    if cap < 1 or (isinstance(value, str) and len(value) + 2 > cap):
        return None
    parts: list[str] = []
    try:
        for part in _PROMPT_ENCODER.iterencode(value):
            cap -= len(part)
            if cap < 0:
                return None
            parts.append(part)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
    return "".join(parts)


def _trim_array(value: list | tuple, cap: int, *, top_level: bool) -> str:
    marker = _OMISSION_OBJECT if top_level else ""
    remaining = cap - len(marker) - 2
    items: list[str] = []
    for item in value:
        separator = 2 if items or marker else 0
        encoded = _fit_json(item, remaining - separator)
        if encoded is None:
            break  # keep indices valid: preserve a prefix, never skip a row
        items.append(encoded)
        remaining -= len(encoded) + separator
    if marker and remaining >= 0:
        items.append(marker)
    return "[" + ", ".join(items) + "]"


def _trim_container(value: Any, cap: int, depth: int) -> str | None:
    if cap < 2 or depth >= _MAX_PROMPT_DEPTH:
        return None
    if isinstance(value, dict):
        result = _trim_object(value, cap, (), depth + 1)
    elif isinstance(value, (list, tuple)):
        result = _trim_array(value, cap, top_level=False)
    else:
        return None
    return None if result in ("{}", "[]", _OMISSION_OBJECT) else result


def _trim_object(value: dict, cap: int, priority: tuple[str, ...], depth: int) -> str:
    if cap < len(_OMISSION_OBJECT):
        return "{}"
    fields = [_OMISSION_FIELD]
    remaining = cap - len(_OMISSION_OBJECT)
    preferred = dict.fromkeys(priority)
    keys = chain(preferred, (k for k in value if k not in preferred))
    deferred = []
    for key in islice(keys, _MAX_PROMPT_FIELDS):
        if not isinstance(key, str) or key == _OMISSION_KEY or key not in value:
            continue
        quoted_key = _fit_json(key, remaining - 4)  # comma/space and colon/space
        if quoted_key is None:
            continue
        prefix = f"{quoted_key}: "
        item = value[key]
        room = remaining - len(prefix) - 2
        encoded = _fit_json(item, room)
        if encoded is None and key in preferred:
            # Give an oversized authority field room before optional peers,
            # without letting it take all the space from the next authority.
            encoded = _trim_container(item, room // 2, depth)
        if encoded is not None:
            fields.append(prefix + encoded)
            remaining -= len(prefix) + len(encoded) + 2
        elif isinstance(item, (dict, list, tuple)):
            deferred.append((prefix, item))
    # Fit complete optional fields first so one tool payload cannot crowd
    # out all other receipts. Share the remaining room among large fields.
    for index, (prefix, item) in enumerate(deferred):
        room = remaining // min(4, len(deferred) - index) - len(prefix) - 2
        encoded = _trim_container(item, room, depth)
        if encoded is not None:
            fields.append(prefix + encoded)
            remaining -= len(prefix) + len(encoded) + 2
    return "{" + ", ".join(fields) + "}"


def bounded_prompt_json(value: Any, cap: int = 600, *, priority: tuple[str, ...] = ()) -> str:
    """Render complete JSON within ``cap`` ASCII chars (minimum budget: two).

    Omit oversized or unencodable fields rather than clipping bytes or
    substituting invented values. On omission, prefer named object fields,
    preserve array indices, and add a reserved ``__truncated__`` marker when
    it fits (inside an object or at the end of a top-level array).
    """
    cap = max(2, cap)
    full = _fit_json(value, cap)
    if full is not None:
        return full
    if isinstance(value, dict):
        return _trim_object(value, cap, priority, 0)
    if isinstance(value, (list, tuple)):
        return _trim_array(value, cap, top_level=True)
    return _OMISSION_OBJECT if cap >= len(_OMISSION_OBJECT) else "{}"
