"""Read-only tooling contracts after shell formatter retirement."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hermes"))
from tooling import helper, market_read, probe_client

RETIRED = ("gold_format", "market_state", "state_store", "state_cleanup")


class IsolatedReadTests(unittest.TestCase):
    def test_envelope_is_preserved_except_tool_name(self):
        envelope = {"tool": "ns.read", "status": "ok", "data": {"value": None},
                    "null_fields": ["value"], "budget_receipt": {"truncated": False}}
        result = market_read.isolated_read({}, caller=lambda params: envelope)
        self.assertEqual(result, {**envelope, "tool": "market.read"})
        self.assertEqual(envelope["tool"], "ns.read")

    def test_invalid_response_returns_error(self):
        result = market_read.isolated_read({}, caller=lambda params: [])
        self.assertEqual(result["status"], "error")
        self.assertIn("invalid envelope", result["reason"])

    def test_transport_failure_returns_error(self):
        def failed(params):
            raise probe_client.ProbeError("offline")
        result = market_read.isolated_read({}, caller=failed)
        self.assertEqual(result["status"], "error")
        self.assertIn("offline", result["reason"])

    def test_helper_forwards_isolated_parameters(self):
        with patch.object(probe_client, "call_ns_read", return_value={"status": "ok"}) as call:
            result = helper.isolated_read("substrate", symbol="ETHUSDT", venue="spot",
                mode="manifest", path="output", count=3, offset=2, substrate="tape")
        call.assert_called_once_with({"namespace": "substrate", "symbol": "ETHUSDT",
            "venue": "spot", "mode": "manifest", "path": "output", "count": 3,
            "offset": 2, "substrate": "tape"})
        self.assertEqual(result["tool"], "market.read")

    def test_helper_forwards_raw_parameters(self):
        with patch.object(probe_client, "raw_read", return_value={"status": "ok"}) as call:
            helper.raw_read("substrate.ofi_windows", count=2, offset=1)
        call.assert_called_once_with("substrate.ofi_windows", symbol="SOLUSDT",
            venue="futures", count=2, offset=1, substrate=None)

    def test_retired_modules_and_apis_are_absent(self):
        for name in ("market_state", "build_report_from", "read_report", "prior_snapshot",
                     "floor_history", "gold_format", "state_store"):
            self.assertFalse(hasattr(helper, name), name)
        self.assertFalse(hasattr(market_read, "run_report"))
        for name in RETIRED:
            self.assertFalse((ROOT / "hermes/tooling" / f"{name}.py").exists())


class ProbeClientHTTPTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body))
                refused = body.get("namespace") == "inference.latest"
                self.send_response(403 if refused else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"tool": "ns.read",
                    "status": "refused" if refused else "ok", "data": {}}).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.env = patch.dict(os.environ, {"MARKET_PROBE_URL":
            f"http://127.0.0.1:{self.server.server_port}"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_isolated_and_raw_use_existing_read_doors(self):
        self.assertEqual(helper.isolated_read("substrate.oi")["status"], "ok")
        self.assertEqual(helper.raw_read("substrate.absorption", count=2)["status"], "ok")
        self.assertEqual([p for p, _ in self.requests], ["/tool/ns.read", "/raw/ns.read"])
        self.assertEqual(self.requests[1][1]["count"], 2)

    def test_http_refusal_preserves_probe_envelope(self):
        result = helper.isolated_read("inference.latest")
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["tool"], "market.read")

    def test_missing_url_returns_error(self):
        with patch.dict(os.environ, {"MARKET_PROBE_URL": ""}):
            result = helper.isolated_read("substrate.oi")
        self.assertEqual(result["status"], "error")
        self.assertIn("MARKET_PROBE_URL", result["reason"])


class PersistentHomeUpgradeTests(unittest.TestCase):
    def test_render_removes_only_retired_modules_and_preserves_history(self):
        spec = importlib.util.spec_from_file_location("retirement_render", ROOT / "hermes/render.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            tooling = home / "tooling"
            cache = tooling / "__pycache__"
            cache.mkdir(parents=True)
            for name in RETIRED:
                (tooling / f"{name}.py").write_text("# obsolete")
                (tooling / f"{name}.pyc").write_bytes(b"obsolete")
                (cache / f"{name}.cpython-312.pyc").write_bytes(b"obsolete")
            (tooling / "operator_helper.py").write_text("# preserve")
            history = home / "workspace/state/history.jsonl"
            history.parent.mkdir(parents=True)
            history.write_text("operator history\n")
            with patch.dict(os.environ, {"HERMES_HOME": str(home),
                    "MARKET_PROFILE_DIR": str(ROOT / "hermes/profile"),
                    "MARKET_PLUGINS_DIR": str(ROOT / "hermes/plugins")}):
                module.main()
                module.main()
            for name in RETIRED:
                self.assertFalse((tooling / f"{name}.py").exists())
                self.assertFalse((tooling / f"{name}.pyc").exists())
                self.assertEqual(list(cache.glob(f"{name}.*.pyc")), [])
            self.assertTrue((tooling / "helper.py").is_file())
            self.assertTrue((tooling / "operator_helper.py").is_file())
            self.assertEqual(history.read_text(), "operator history\n")


if __name__ == "__main__":
    unittest.main()
