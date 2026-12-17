#!/bin/sh
# Telemetry hygiene spec — Option C.
# Two processes inside the redis container, sharing /data and the
# network namespace. No socket, no sidecar, no shell-out.
#
#   redis-server  ← the real redis (PID 1)
#   telemetry_hygiene_local.py  ← the cleaner (background)
#   redis_prune_local.py        ← the retention worker (background)

set -e

# Phase H1 (docs/HORIZON_RETENTION_SPEC.md §1.3): the widened raw
# retention (12h, time-trimmed) needs the larger cap — 3 GB hard cap with
# allkeys-lru eviction. The poller's boot-time budget guard makes this
# contract observable at every start. 64 MB / 100% rewrite threshold +
# RDB-preamble AOF = small, frequent, crash-safe rewrites instead of one
# giant fragmented rewrite every few hours.

redis-server \
  --appendonly yes \
  --appendfsync everysec \
  --maxmemory "${REDIS_MAXMEMORY:-1400mb}" \
  --maxmemory-policy allkeys-lru \
  --auto-aof-rewrite-min-size 64mb \
  --auto-aof-rewrite-percentage 100 \
  --aof-use-rdb-preamble yes \
  --save 60 1000 \
  --unixsocket /tmp/redis.sock \
  --unixsocketperm 700 \
  --daemonize no &
REDIS_PID=$!

# Wait until Redis answers PING (the socket exists while the dataset is
# still loading, so a socket-only check races ACL seeding on large AOFs).
for i in $(seq 1 120); do
  if [ -S /tmp/redis.sock ] && redis-cli -s /tmp/redis.sock ping >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done


# ---------------------------------------------------------------------------
# Read-only ACL user for the interpretation probe.
#
# Created at boot so the password lives in the environment, never in a file
# on disk. The default user is untouched: every existing service keeps its
# current REDIS_URL, and this is a second door with fewer permissions, not a
# lock on the first one (see docs/HERMES_RUNTIME_INTEGRATION.md §6.2).
# ---------------------------------------------------------------------------
if [ -n "${REDIS_READER_PASSWORD:-}" ]; then
  PREFIX="${REDIS_KEY_PREFIX:-marketflow}"
  if redis-cli -s /tmp/redis.sock ACL SETUSER interpret on \
       ">${REDIS_READER_PASSWORD}" "~${PREFIX}:*" "&*" \
       "+@read" "-@dangerous" "+ping" >/dev/null 2>&1; then
    echo "acl: interpret user ready (read-only, ${PREFIX}:*)"
  else
    echo "acl: FAILED to seed the interpret user" >&2
  fi

  # Self-test: a write on an in-scope key must be refused.
  ACL_OUT=$(redis-cli -s /tmp/redis.sock --user interpret \
              --pass "${REDIS_READER_PASSWORD}" --no-auth-warning \
              SET "${PREFIX}:acl:probe" 1 2>&1 || true)
  case "$ACL_OUT" in
    *NOPERM*|*denied*|*"no permissions"*)
      echo "acl: write correctly refused for interpret" ;;
    *)
      echo "acl: WARNING interpret write was not refused (${ACL_OUT})" >&2 ;;
  esac
fi

# Start the cleaner in the background.
python3 /usr/local/bin/telemetry_hygiene_local.py \
  >/proc/1/fd/2 2>&1 &
CLEANER_PID=$!

# Start the retention worker in the background (time-vector pruning).
python3 /usr/local/bin/redis_prune_local.py \
  >/proc/1/fd/2 2>&1 &
PRUNE_PID=$!

# Forward SIGTERM/SIGINT to both children, then wait.
shutdown() {
  kill -TERM "$PRUNE_PID"  2>/dev/null || true
  kill -TERM "$CLEANER_PID" 2>/dev/null || true
  kill -TERM "$REDIS_PID"   2>/dev/null || true
  wait "$REDIS_PID" 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT

# Block on redis-server; if it dies, the container exits and
# the orchestrator restart policy kicks in.
wait "$REDIS_PID"
RC=$?

kill -TERM "$PRUNE_PID"  2>/dev/null || true
kill -TERM "$CLEANER_PID" 2>/dev/null || true
exit $RC
