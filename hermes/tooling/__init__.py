"""Runtime-shell tooling layer (stdlib-only).

Shipped inside the Hermes image and rendered to ``$HERMES_HOME/tooling`` so
``execute_code`` (code-exec helper) can call the probe over the internal
toolplane. Holds no Redis/Postgres credentials and keeps no local state — the
runtime's own projections are the authority.
"""

from __future__ import annotations

__all__ = [
    "market_read",
    "probe_client",
]
