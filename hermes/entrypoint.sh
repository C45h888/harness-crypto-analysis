#!/bin/sh
# Hermes runtime shell — entrypoint.
#
# Renders our profile into the HERMES_HOME volume, then hands over to
# upstream's dispatcher. The dispatcher execs /init when we are PID 1 and
# falls back to the stage2 bootstrap when the platform owns PID 1 (which is
# what `docker compose run` does), so this wrapper is the only spot that runs
# on BOTH paths.
#
# Why not cont-init.d: s6's cont-init tree only runs under /init, so a
# rendered profile would silently not exist for `docker compose run`.
set -eu

PY=/opt/hermes/.venv/bin/python
[ -x "$PY" ] || PY=python3

"$PY" /opt/market/render.py

exec /opt/hermes/docker/entrypoint-dispatch.sh "$@"
