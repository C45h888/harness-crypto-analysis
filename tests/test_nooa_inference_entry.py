"""Exercise the mounted console entry and real one-shot runner without live services."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import click
import pytest
from nooa import secrets

from market_service.commands import nooa_cli
from market_service.nooa_harness import inference_runner


@pytest.fixture
def offline_runtime(monkeypatch):
    monkeypatch.setattr(nooa_cli, "_load_repo_env", lambda: None)
    monkeypatch.setattr(secrets, "load_secrets_into_env", lambda: None)
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)
    settings = SimpleNamespace(
        symbols=("SOLUSDT", "ETHUSDT"), venue="futures", redis_url="test",
        redis_key_prefix="test", redis_stream_maxlen=10,
    )
    probe = SimpleNamespace(read=AsyncMock(return_value=["SOLUSDT"]), close=AsyncMock())
    monkeypatch.setattr(inference_runner.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(inference_runner, "RedisRuntimeStore", lambda *_: probe)

    record = {"run_id": "00000000-0000-0000-0000-000000000001", "answer_text": "Authored prose"}
    artifact = SimpleNamespace(
        status="provisional", symbol="SOLUSDT", venue="futures",
        run_id=record["run_id"], answer_text=record["answer_text"], to_dict=lambda: record,
    )
    cycle = {"answer": record["answer_text"], "delivery": {
        "status": "host_handoff", "available": True, "host_handoff": True,
        "sink_acknowledged": False, "delivered": False, "error": None,
    }}
    wake = (object(), {"decision": "fire", "source": "manual"})
    engine = SimpleNamespace(
        acquire_manual_wake=AsyncMock(return_value=wake),
        narrate_cycle=AsyncMock(return_value=(artifact, cycle)),
        close=AsyncMock(),
    )
    build = AsyncMock(return_value=engine)
    monkeypatch.setattr(inference_runner, "_build_engine", build)
    return SimpleNamespace(settings=settings, probe=probe, wake=wake, engine=engine, build=build)


@pytest.mark.parametrize("flags", [(), ("--force",)], ids=["explicit-run", "legacy-force"])
def test_mounted_run_triggers_one_manual_cycle(offline_runtime, capsys, flags):
    narration = offline_runtime.engine.narrate_cycle

    async def noisy_narration(*_args, **_kwargs):
        print("incidental provider banner")
        return narration.return_value

    narration.side_effect = noisy_narration
    code = nooa_cli.main(["market", "inference", "run", "SOLUSDT", "--venue", "futures",
                          "--json", *flags])

    assert code == 0
    streams = capsys.readouterr()
    result = json.loads(streams.out)  # No prose preamble or provider noise.
    assert "incidental provider banner" in streams.err
    assert result["status"] == "provisional"
    assert result["answer"] == "Authored prose" == result["record"]["answer_text"]
    assert result["run_id"] == result["record"]["run_id"]
    assert result["cycle"]["delivery"]["host_handoff"]
    assert not result["cycle"]["delivery"]["sink_acknowledged"]
    offline_runtime.probe.read.assert_awaited_once_with("poller.active", ids={})
    offline_runtime.build.assert_awaited_once_with(
        offline_runtime.settings, symbol="SOLUSDT", venue="futures",
    )
    offline_runtime.engine.acquire_manual_wake.assert_awaited_once_with(task=None)
    offline_runtime.engine.narrate_cycle.assert_awaited_once_with(
        *offline_runtime.wake, task=None, scenario=None,
    )
    offline_runtime.engine.close.assert_awaited_once()


@pytest.mark.parametrize(("symbol", "venue", "reason", "details"), [
    ("SOLUSDT", "spot", "venue_not_captured", {"configured_venue": "futures"}),
    ("ETHUSDT", "futures", "symbol_not_captured", {"captured": ["SOLUSDT"]}),
])
def test_mounted_run_reports_identity_refusal_and_exit_two(
    offline_runtime, capsys, symbol, venue, reason, details,
):
    code = nooa_cli.main(["market", "inference", "run", symbol, "--venue", venue, "--json"])

    assert code == 2
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["reason"]) == ("refused", reason)
    assert (result["symbol"], result["venue"]) == (symbol, venue)
    assert {key: result[key] for key in details} == details
    assert "record" not in result
    offline_runtime.build.assert_not_called()


def test_direct_runner_without_trigger_still_does_not_wake(offline_runtime):
    result = asyncio.run(inference_runner.run_inference_once("SOLUSDT", venue="futures"))

    assert (result["status"], result["symbol"], result["venue"]) == ("no_wake", "SOLUSDT", "futures")
    offline_runtime.build.assert_not_called()


def test_mounted_main_passes_through_explicit_command_return(offline_runtime, monkeypatch):
    @click.command()
    def status_probe():
        return 7

    monkeypatch.setitem(nooa_cli.make_cli().commands, "status-probe", status_probe)
    assert nooa_cli.main(["status-probe"]) == 7
