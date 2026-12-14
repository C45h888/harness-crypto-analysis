"""HTTP front door for the interpretation probe.

The Hermes runtime shell reaches the data only through this process. It is a
pure read surface: no writes, no compute, no trigger. The container shares a
private network with the agent and an internal network with Redis and
Postgres; it has no internet egress.

    GET  /health          liveness + the tool list
    GET  /surface         the declaration (same payload as market.surface)
    POST /tool/<name>     JSON object body -> the response envelope

Every call is logged as one line — tool, status, wall time, response bytes —
because the fourth phase of this integration is a measurement, not a guess.
"""

from __future__ import annotations

import json
import logging
import os
import time

from aiohttp import web

from market_service.runtime import probe

log = logging.getLogger("market_probe")

MAX_BODY = 64 * 1024


async def _health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "tools": list(probe.TOOL_NAMES)})


async def _surface(_request: web.Request) -> web.Response:
    return web.json_response(
        await probe.dispatch("ns.read", {"namespace": probe.SURFACE_NAMESPACE}))


async def _tool(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    body: dict[str, object] = {}
    if request.can_read_body:
        raw = await request.read()
        if raw:
            try:
                decoded = json.loads(raw)
            except (ValueError, json.JSONDecodeError):
                return web.json_response(
                    {"tool": name, "status": "error",
                     "reason": "body must be a JSON object",
                     "data": {}, "null_fields": [], "budget_receipt": {}},
                    status=400,
                )
            if isinstance(decoded, dict):
                body = decoded
            else:
                return web.json_response(
                    {"tool": name, "status": "error",
                     "reason": "body must be a JSON object",
                     "data": {}, "null_fields": [], "budget_receipt": {}},
                    status=400,
                )

    started = time.perf_counter()
    envelope = await probe.dispatch(name, body)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    payload = json.dumps(envelope, default=str)
    log.info(
        "probe tool=%s status=%s ms=%s bytes=%s",
        name, envelope.get("status"), elapsed_ms, len(payload),
    )
    return web.Response(text=payload, content_type="application/json")


async def _close(_app: web.Application) -> None:
    await probe.close_store()


def create_app() -> web.Application:
    app = web.Application(client_max_size=MAX_BODY)
    app.router.add_get("/health", _health)
    app.router.add_get("/surface", _surface)
    app.router.add_post("/tool/{name}", _tool)
    app.on_cleanup.append(_close)
    return app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    port = int(os.environ.get("PROBE_PORT", "8050"))
    log.info("market probe listening on 0.0.0.0:%s tools=%s", port, ",".join(probe.TOOL_NAMES))
    web.run_app(create_app(), host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
