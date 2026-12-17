"""The raw HTTP byte ceiling, using only an in-process test server and fake data."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from hermes.tooling import probe_client
from market_service.commands import probe_server

_RAW_LIMIT_ENV = "PROBE_RAW_MAX_RESPONSE_BYTES"
_NS = "substrate.tape"


def _raw_result_with_size(size: int) -> dict:
    result = {
        "status": "ok",
        "reason": None,
        "namespace": _NS,
        "source": "redis-live",
        "payload": {"text": "é😀", "ticks": [1, 2]},
    }
    result["payload"]["text"] += "a" * (size - len(json.dumps(result).encode("utf-8")))
    return result


class RawHttpBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_ceiling_accepts_exact_wire_bytes(self):
        default_limit = 4 * 1024 * 1024
        result = _raw_result_with_size(default_limit)
        expected = json.dumps(result, default=str).encode("utf-8")
        self.assertEqual(len(expected), default_limit)

        with patch.dict(os.environ):
            os.environ.pop(_RAW_LIMIT_ENV, None)
            app = probe_server.create_app()

        with (
            patch.object(probe_server.probe, "raw_read", return_value=result) as read,
            patch.object(probe_server.probe, "close_store"),
            self.assertLogs("market_probe", level="INFO") as captured,
        ):
            async with TestClient(TestServer(app)) as client:
                response = await client.post("/raw/ns.read", json={"namespace": _NS, "count": 2})
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")
                self.assertEqual(response.content_length, default_limit)
                self.assertEqual(await response.read(), expected)

        read.assert_awaited_once_with(
            _NS, symbol=None, venue=None, count=2, offset=None, substrate=None,
        )
        self.assertIn("status=ok", captured.output[0])
        self.assertIn(f"bytes={default_limit} http_status=200", captured.output[0])

    async def test_unicode_response_one_byte_over_configured_ceiling_returns_json_error(self):
        limit = 256
        result = _raw_result_with_size(limit + 1)
        self.assertEqual(len(json.dumps(result).encode("utf-8")), limit + 1)
        self.assertLess(len(json.dumps(result, ensure_ascii=False).encode("utf-8")), limit)

        with patch.dict(os.environ, {_RAW_LIMIT_ENV: str(limit)}):
            app = probe_server.create_app()

        with (
            patch.object(probe_server.probe, "raw_read", return_value=result),
            patch.object(probe_server.probe, "close_store"),
            self.assertLogs("market_probe", level="INFO") as captured,
        ):
            async with TestClient(TestServer(app)) as client:
                response = await client.post("/raw/ns.read", json={"namespace": _NS, "count": 2})
                raw_body = await response.read()
                self.assertEqual(response.status, 413)
                self.assertEqual(response.content_type, "application/json")
                self.assertEqual(response.content_length, len(raw_body))
                self.assertLessEqual(len(raw_body), limit)
                error = json.loads(raw_body.decode("utf-8"))

                with patch.dict(os.environ, {
                    "MARKET_PROBE_URL": str(client.make_url("/")),
                    "MARKET_PROBE_TIMEOUT_S": "5",
                    "no_proxy": "*",
                }):
                    # Exercise the real client's urllib HTTPError decoding path.
                    tooling_error = await asyncio.to_thread(probe_client.raw_read, _NS, count=2)

        self.assertEqual(tooling_error, error)
        self.assertEqual(set(error), {"status", "code", "reason", "max_response_bytes"})
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["code"], "raw_response_too_large")
        self.assertEqual(error["max_response_bytes"], limit)
        self.assertIn("smaller count", error["reason"])
        self.assertIn("status=error", captured.output[0])
        self.assertIn(f"bytes={len(raw_body)} http_status=413", captured.output[0])
