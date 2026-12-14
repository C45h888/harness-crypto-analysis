"""Direct front door for the interpretation probe.

Same functions as the HTTP server, with no socket in between — for tests and
for an operator who wants one envelope on stdout while debugging.

    python -m market_service.commands.probe_cli read --namespace substrate.tape \
        --symbol SOLUSDT
    python -m market_service.commands.probe_cli read --namespace inference.latest \
        --symbol SOLUSDT
    python -m market_service.commands.probe_cli read --namespace runs \
        --symbol SOLUSDT --count 5
    python -m market_service.commands.probe_cli read --namespace __surface__

Exit codes: 0 ok/empty, 1 error, 2 refused.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from market_service.runtime import probe


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only probe: the runtime's declared read surface.",
    )
    short = tuple(name.split(".", 1)[1] for name in probe.TOOL_NAMES)
    parser.add_argument("tool", nargs="?",
                        choices=(*probe.TOOL_NAMES, *short, "list"),
                        help="tool to run (canonical `market.read` or short "
                             "`read`), or `list` for the names")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--venue", default=None)
    parser.add_argument("--namespace", default=None,
                        help="market.read: a namespace id from market.surface")
    parser.add_argument("--series", default=None,
                        help="deprecated alias for --namespace (a durable series)")
    parser.add_argument("--substrate", default=None,
                        help="market.history --series substrate: the worker name")
    parser.add_argument("--count", type=int, default=None,
                        help="market.read: stream entries (default 3, max 20)")
    parser.add_argument("--limit", type=int, default=None,
                        help="market.history: rows (default 10, max 50)")
    return parser


def _params(args: argparse.Namespace) -> dict[str, object]:
    params: dict[str, object] = {}
    if args.series and not args.namespace:
        args.namespace = args.series
    for key in ("symbol", "venue", "namespace", "substrate", "count", "limit"):
        value = getattr(args, key, None)
        if value is not None:
            params[key] = value
    return params


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.tool in (None, "list"):
        print(json.dumps({"tools": list(probe.TOOL_NAMES)}, indent=2))
        return 0

    tool = args.tool if "." in args.tool else f"market.{args.tool}"
    envelope = asyncio.run(probe.dispatch(tool, _params(args)))
    print(json.dumps(envelope, indent=2, default=str))

    status = envelope.get("status")
    if status == "refused":
        return 2
    return 0 if status in ("ok", "empty") else 1


if __name__ == "__main__":
    sys.exit(main())
