"""Emit the plugin's baked tool schemas from the read-surface declaration.

The plugin runs inside Hermes' Python 3.14 venv and must not import repo
code, so it ships a snapshot of the contracts instead. This command is the
only writer of that snapshot:

    python -m market_service.commands.probe_schema            # rewrite
    python -m market_service.commands.probe_schema --check    # CI drift guard

``--check`` exits 1 when the file on disk differs from the declaration — the
same discipline the worker-name tests use for ``NAMESPACES``. A stale schema
would mean the model is told about a tool the probe no longer serves.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from market_service.runtime import surface

DEFAULT_OUT = Path("hermes/plugins/market/schemas.json")


def render() -> str:
    """The exact file body: stable key order, one trailing newline."""
    payload = {
        "surface_version": surface.SURFACE_VERSION,
        "tools": surface.tool_schemas(),
    }
    return json.dumps(payload, indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--check", action="store_true",
                        help="fail if the file is stale instead of writing it")
    args = parser.parse_args(argv)

    out = Path(args.out)
    body = render()

    if args.check:
        if not out.is_file():
            print(f"schemas: {out} is missing", file=sys.stderr)
            return 1
        if out.read_text(encoding="utf-8") != body:
            print(
                f"schemas: {out} is stale — run "
                f"`python -m market_service.commands.probe_schema`",
                file=sys.stderr,
            )
            return 1
        print(f"schemas: {out} is current ({len(surface.tool_schemas())} tools)")
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body, encoding="utf-8")
    print(f"schemas: wrote {out} ({len(surface.tool_schemas())} tools)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
