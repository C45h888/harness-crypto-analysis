"""Calculation control-plane contract — the sanctioned invocation seam.

``POST /invoke`` on the calculation container is the ONLY way a process
outside ``market_service/substrate_worker/`` may request a fire-tick, because
it runs in the workers' own process (own consumer groups, own supervisor
keys). These tests pin the contract that makes it usable as that seam:

1. It threads the durable ledger through — an HTTP-triggered fire writes
   Postgres exactly like an in-process one, never Redis-only.
2. It validates the request — a bad symbol or an unknown substrate name is a
   4xx the caller can distinguish from "worker dormant".
3. The control and embedded probe use distinct non-wildcard listener addresses.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from market_service.runtime import history, probe
from market_service.substrate_worker import dain_container
from market_service.substrate_worker.dain_container import CalcHttpApp
from tests.test_substrate_worker_core import _FakeRedis, _FakeStore


def _rows(n=1, start_ms=1_700_000_000_000):
    return [{"id": f"{start_ms + i}-0", "fields": {}} for i in range(n)]


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _SpyPgStore:
    """Stand-in for PostgresRuntimeStore — records that it was handed over."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class InvokeLedgerPassthroughTests(unittest.TestCase):
    """The durable ledger must ride the HTTP path, not just the CLI path."""

    def test_invoke_passes_pg_store_and_strict_to_tools(self):
        store = _FakeStore(_FakeRedis(rows=_rows()))
        pg = _SpyPgStore()
        app = CalcHttpApp(store, [], pg_store=pg, pg_strict=True)

        captured: dict = {}

        async def _fake_invoke_many(_store, symbol, substrates, **kwargs):
            captured.update({"symbol": symbol, "substrates": substrates, **kwargs})
            return {"symbol": symbol, "invoked": 1, "fired": 1, "reports": []}

        async def _call():
            with patch("market_service.substrate_worker.tools.invoke_many",
                       new=_fake_invoke_many):
                async with TestClient(TestServer(app.app)) as client:
                    return await client.post(
                        "/invoke",
                        json={"symbol": "SOLUSDT", "substrates": ["density"]},
                    )

        resp = _run(_call())
        self.assertEqual(resp.status, 200)
        self.assertIs(captured.get("pg_store"), pg)
        self.assertTrue(captured.get("pg_strict"))


class InvokeValidationTests(unittest.TestCase):
    """Bad requests are 4xx — distinguishable from a dormant worker."""

    def _post(self, body: dict):
        store = _FakeStore(_FakeRedis(rows=_rows()))
        app = CalcHttpApp(store, [], pg_store=None, pg_strict=False)

        async def _call():
            async with TestClient(TestServer(app.app)) as client:
                return await client.post("/invoke", json=body)

        return _run(_call())

    def test_missing_symbol_is_rejected(self):
        """No hardcoded SOLUSDT fallback — an unaddressed request is a 400."""
        resp = self._post({"substrates": ["density"]})
        self.assertEqual(resp.status, 400)

    def test_unknown_substrate_is_rejected(self):
        """An unregistered name is a bad request, not a per-worker error."""
        resp = self._post({"symbol": "SOLUSDT", "substrates": ["nope"]})
        self.assertEqual(resp.status, 400)

    def test_known_substrate_is_accepted(self):
        resp = self._post({"symbol": "SOLUSDT", "substrates": ["density"]})
        self.assertEqual(resp.status, 200)


class ControlPlaneBindTests(unittest.TestCase):
    _env = {
        "CALC_CONTROL_BIND_HOST": "calculation-control",
        "PROBE_BIND_HOST": "calculation-probe",
        "PROBE_REDIS_URL": "redis://interpret:fixture@redis:6379/0",
    }

    def _resolve(self, addresses):
        return patch.object(dain_container.socket, "gethostbyname_ex",
                            side_effect=lambda host: (host, [], addresses[host]))

    def test_scoped_aliases_resolve_to_distinct_addresses(self):
        with patch.dict(os.environ, self._env, clear=True), self._resolve({
            "calculation-control": ["192.0.2.10"],
            "calculation-probe": ["198.51.100.10"],
        }):
            self.assertEqual(dain_container._listener_addresses(),
                             ("192.0.2.10", "198.51.100.10"))

    def test_aliases_that_select_the_same_interface_are_rejected(self):
        with patch.dict(os.environ, self._env, clear=True), self._resolve({
            "calculation-control": ["192.0.2.10"],
            "calculation-probe": ["192.0.2.10"],
        }), self.assertRaisesRegex(RuntimeError, "different addresses"):
            dain_container._listener_addresses()

    def test_dual_homed_name_and_wildcard_are_not_valid_bind_hosts(self):
        for addresses in (["192.0.2.10", "198.51.100.10"], ["0.0.0.0"]):
            with self.subTest(addresses=addresses), self._resolve({"name": addresses}):
                with self.assertRaises(RuntimeError):
                    dain_container._resolve_bind_address("name")

    def test_embedded_probe_requires_both_bind_hosts(self):
        for missing in ("CALC_CONTROL_BIND_HOST", "PROBE_BIND_HOST"):
            env = {k: v for k, v in self._env.items() if k != missing}
            with self.subTest(missing=missing), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(RuntimeError, "requires .*_BIND_HOST"):
                    dain_container._listener_addresses()

    def test_without_probe_control_defaults_to_loopback(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dain_container._listener_addresses(), ("127.0.0.1", None))


class ProbeCredentialTests(unittest.TestCase):
    def test_writer_urls_are_not_fallbacks_for_either_store(self):
        with patch.dict(os.environ, {"REDIS_URL": "redis://writer",
                                     "DATABASE_URL": "postgresql://writer"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "PROBE_REDIS_URL"):
                probe.open_store()
            with self.assertRaisesRegex(history.HistoryUnavailable, "READER_DATABASE_URL"):
                history.reader_url()

    def test_redis_store_is_opened_with_reader_url(self):
        reader = "redis://interpret:fixture@redis:6379/0"
        with patch.dict(os.environ, {"PROBE_REDIS_URL": reader,
                                     "REDIS_URL": "redis://writer"}, clear=True), \
                patch.object(probe, "RedisRuntimeStore") as store:
            self.assertIs(probe.open_store(), store.return_value)
            self.assertEqual(store.call_args.args[0], reader)


if __name__ == "__main__":
    unittest.main(verbosity=2)
