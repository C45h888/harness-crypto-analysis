"""Market toolset — the runtime shell's only door to the data.

Five tools, one HTTP call each, to the market probe. This module is
deliberately stdlib-only: it runs inside Hermes' own Python 3.14 venv, where
no repository package is importable and nothing may be installed. The
contracts come from ``schemas.json``, generated from the runtime's
declaration by ``python -m market_service.commands.probe_schema``.

What it does NOT hold: Redis credentials, Postgres credentials, repo code, a
socket other than the probe's.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

_SCHEMAS_PATH = Path(__file__).with_name("schemas.json")
_TIMEOUT_S = float(os.environ.get("MARKET_PROBE_TIMEOUT_S", "20"))
_TOOLSET = "market"


def _load_schemas() -> list[dict[str, Any]]:
    with _SCHEMAS_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        raise RuntimeError(f"{_SCHEMAS_PATH} carries no tools")
    return tools


def _probe_url() -> str:
    url = (os.environ.get("MARKET_PROBE_URL") or "").strip().rstrip("/")
    if not url:
        raise RuntimeError(
            "MARKET_PROBE_URL is not set — the market tools cannot reach the runtime")
    return url


def _error(tool: str, reason: str) -> dict[str, Any]:
    """Same envelope as a successful call, so the model sees one shape."""
    return {
        "tool": tool,
        "status": "error",
        "reason": reason,
        "data": {},
        "null_fields": [],
        "budget_receipt": {"truncated": False, "roof": 0, "mode": "compact", "chars": 0},
    }


def call_probe(tool: str, params: dict[str, Any]) -> dict[str, Any]:
    """POST one tool call to the probe. Transport failure -> an error envelope."""
    try:
        base = _probe_url()
    except RuntimeError as exc:
        return _error(tool, str(exc))

    body = json.dumps(params or {}).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/tool/{tool}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # a 4xx still carries an envelope
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            return _error(tool, f"probe returned HTTP {exc.code}")
    except urllib.error.URLError as exc:
        return _error(tool, f"probe unreachable at {base}: {exc.reason}")
    except Exception as exc:  # noqa: BLE001 — a tool must never raise into the loop
        return _error(tool, f"{type(exc).__name__}: {exc}")


def _handler(tool: str) -> Callable[..., str]:
    # The registry invokes ``handler(args, **kwargs)`` — the arguments dict is
    # POSITIONAL (tools/registry.py). A ``**kwargs``-only handler raises
    # "takes 0 positional arguments but 1 was given" on every call.
    def handle(args: dict[str, Any] | None = None, **extra: Any) -> str:
        arguments = dict(args or {})
        arguments.update(extra)
        # A string result keeps the tool output identical whether the model
        # runs one call or inspects it in a transcript.
        return json.dumps(call_probe(tool, arguments), default=str)

    handle.__name__ = f"handle_{tool.replace('.', '_')}"
    return handle


def register(ctx: Any) -> None:
    """Wire the five tools into the ``market`` toolset."""
    for spec in _load_schemas():
        name = spec["name"]
        ctx.register_tool(
            name=spec.get("exposed") or name.replace(".", "_"),
            toolset=_TOOLSET,
            schema={
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
            handler=_handler(name),
            description=spec["description"],
            is_async=False,
            emoji="📈",
            requires_env=["MARKET_PROBE_URL"],
        )


__all__ = ["call_probe", "register"]
