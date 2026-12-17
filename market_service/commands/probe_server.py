"""HTTP front door for the interpretation probe.

The Hermes runtime shell reaches market stores through this read-only app:
no writes, no compute, no trigger. In Compose it binds the calculation
container's toolplane address, separate from the control listener. The
listeners share a process; the probe uses only the configured reader URLs.

    GET  /health          liveness + the tool list
    GET  /surface         the declaration (same payload as market.surface)
    POST /tool/<name>     JSON object body -> the response envelope
    POST /raw/ns.read     tooling-only read (HTTP byte limit; no envelope clamp)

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

# Transitional HTTP body limit, independent of model tool envelopes.
RAW_MAX_RESPONSE_BYTES_ENV = "PROBE_RAW_MAX_RESPONSE_BYTES"
DEFAULT_RAW_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MIN_RAW_MAX_RESPONSE_BYTES = 256  # Leave room for the structured 413 response.
_RAW_MAX_RESPONSE_BYTES = web.AppKey(RAW_MAX_RESPONSE_BYTES_ENV, int)


def _raw_max_response_bytes() -> int:
    message = f"{RAW_MAX_RESPONSE_BYTES_ENV} must be an integer >= {MIN_RAW_MAX_RESPONSE_BYTES}"
    try:
        limit = int(os.environ.get(RAW_MAX_RESPONSE_BYTES_ENV, DEFAULT_RAW_MAX_RESPONSE_BYTES))
    except ValueError as exc:
        raise ValueError(message) from exc
    if limit < MIN_RAW_MAX_RESPONSE_BYTES:
        raise ValueError(message)
    return limit


def _encode_raw_response(result: dict[str, object], limit: int) -> bytearray | None:
    # raw_read returns a JSON-safe tree. Keep the original ASCII escaping and
    # formatting, so each chunk's character length is also its UTF-8 byte length.
    encoder = json.JSONEncoder(default=str, ensure_ascii=True, check_circular=False)
    payload = bytearray()
    for chunk in encoder.iterencode(result):
        if len(chunk) > limit - len(payload):
            return None
        payload.extend(chunk.encode("ascii"))
    return payload


async def _health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "tools": list(probe.TOOL_NAMES)})


async def _surface(_request: web.Request) -> web.Response:
    return web.json_response(probe.surface_envelope())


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


async def _raw_tool(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name != "ns.read":
        return web.json_response(
            {"status": "error", "reason": f"unknown raw tool {name!r}; known: ns.read"},
            status=404)
    body: dict[str, object] = {}
    if request.can_read_body:
        raw = await request.read()
        if raw:
            try:
                decoded = json.loads(raw)
            except (ValueError, json.JSONDecodeError):
                return web.json_response(
                    {"status": "error", "reason": "body must be a JSON object"},
                    status=400)
            if isinstance(decoded, dict):
                body = decoded
            else:
                return web.json_response(
                    {"status": "error", "reason": "body must be a JSON object"},
                    status=400)

    started = time.perf_counter()
    result = await probe.raw_read(
        body.get("namespace"), symbol=body.get("symbol"),
        venue=body.get("venue"), count=body.get("count"),
        offset=body.get("offset"), substrate=body.get("substrate"))
    limit = request.app[_RAW_MAX_RESPONSE_BYTES]
    status = result.get("status")
    payload = _encode_raw_response(result, limit)
    del result
    if payload is None:
        status = "error"
        response = web.json_response(
            {"status": status, "code": "raw_response_too_large",
             "reason": "Raw response exceeds the HTTP byte limit; retry with a smaller count "
                       "where supported, or use /tool/ns.read for a bounded read.",
             "max_response_bytes": limit},
            status=413,
        )
    else:
        response = web.Response(body=payload, content_type="application/json", charset="utf-8")
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    log.info(
        "probe raw namespace=%s status=%s ms=%s bytes=%s http_status=%s",
        body.get("namespace"), status, elapsed_ms, response.content_length, response.status,
    )
    return response


async def _close(_app: web.Application) -> None:
    await probe.close_store()


def create_app() -> web.Application:
    app = web.Application(client_max_size=MAX_BODY)
    app[_RAW_MAX_RESPONSE_BYTES] = _raw_max_response_bytes()
    app.router.add_get("/health", _health)
    app.router.add_get("/surface", _surface)
    app.router.add_post("/tool/{name}", _tool)
    app.router.add_post("/raw/{name}", _raw_tool)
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
