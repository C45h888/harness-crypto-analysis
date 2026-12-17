"""Absorption substrate — wall-lifecycle detection over the event tape.

Thin deterministic binding over ``market_service.microstructure.events``:
the typed detectors stay the single owner of the semantics; this module only
turns persisted transport payloads into typed events and renders the result
as plain dicts a projection can publish.

Null discipline: an empty tape returns ``None`` — never an empty "no events"
verdict that a reader cannot distinguish from an unread tape.
"""

from __future__ import annotations

from typing import Any

from market_service.microstructure.events import (
    detect_absorption,
    detect_walls,
    replay_agreement,
)
from market_service.microstructure.fitting_common import replay_events_from_payloads


def absorption_and_walls(
    payloads: list[dict[str, Any]] | None,
    *,
    symbol: str,
    venue: str,
) -> dict[str, Any] | None:
    """Run both detectors over a window of persisted event payloads."""
    if not payloads:
        return None
    events, dropped = replay_events_from_payloads(list(payloads))
    if not events:
        return None

    absorption, absorption_log = detect_absorption(events, symbol=symbol, venue=venue)
    walls, wall_log = detect_walls(events, symbol=symbol, venue=venue)
    return {
        "event_count": len(events),
        "dropped_payloads": dropped,
        "absorption": [event.to_dict() for event in absorption],
        "absorption_log": dict(absorption_log or {}),
        "walls": [event.to_dict() for event in walls],
        "wall_log": dict(wall_log or {}),
        "replay_agreement": replay_agreement(events, symbol=symbol, venue=venue),
    }
