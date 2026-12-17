"""Ingest plane — the REST firehose and the WS depth capture in ONE container.

Consolidation: `poller` and the former `microstructure-capture` service run as
two supervised asyncio tasks in one container and one event loop. The capture
keeps its logical isolation (own Redis namespaces, own reconnect state
machine, own ledger) — what it no longer has is its own container.

Failure policy is fail-fast and symmetric: whichever ingest task exits first
(exception OR clean return — neither is supposed to exit) cancels the other
and the container exits non-zero. A half-ingest runtime (REST alive, tape
frozen, or the reverse) is worse than an obvious restart, and restart policy
stays operator-owned (`RESTART_POLICY`, default `no`) per the compose note on
the poller.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from market_service import poller
from market_service.microstructure import capture

log = logging.getLogger("ingest")


async def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    symbol = os.environ.get("MICROSTRUCTURE_SYMBOL", "SOLUSDT")
    venue = os.environ.get("MICROSTRUCTURE_VENUE") or None
    tasks = {
        "poller": asyncio.ensure_future(poller.main()),
        "microstructure": asyncio.ensure_future(capture.main_async(symbol, venue)),
    }
    log.info("ingest plane up: poller + microstructure capture (%s/%s)", symbol, venue)
    try:
        done, pending = await asyncio.wait(
            tasks.values(), return_when=asyncio.FIRST_COMPLETED
        )
        for name, task in tasks.items():
            if task in done:
                err = task.exception()
                if err is not None:
                    log.error("ingest task %s failed", name, exc_info=err)
                else:
                    log.error("ingest task %s exited unexpectedly", name)
        return 1
    finally:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


def run() -> int:
    return asyncio.run(main())


if __name__ == "__main__":
    sys.exit(run())
