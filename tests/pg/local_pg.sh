#!/usr/bin/env bash
# Start or stop a throwaway Postgres cluster for tests/pg (no system service needed).
#
#   eval "$(tests/pg/local_pg.sh start)"   # exports TRADING_AI_TEST_PG_URL
#   tests/pg/local_pg.sh stop
#
# Uses initdb/pg_ctl from PATH or /usr/lib/postgresql/*/bin. Runs as the
# `postgres` user when invoked as root (initdb refuses to run as root).
# Data lives in ${PG_TEST_DIR:-/tmp/trading-ai-pg}; port ${PG_TEST_PORT:-55432}.
set -euo pipefail
DIR="${PG_TEST_DIR:-/tmp/trading-ai-pg}"
PORT="${PG_TEST_PORT:-55432}"
BIN="$(dirname "$(command -v initdb 2>/dev/null || ls -d /usr/lib/postgresql/*/bin/initdb | tail -1)")"
as_pg() { if [[ $(id -u) == 0 ]]; then su postgres -s /bin/bash -c "$*"; else bash -c "$*"; fi; }
USER_NAME="$( [[ $(id -u) == 0 ]] && echo postgres || id -un )"

case "${1:-}" in
  start)
    if [[ ! -f $DIR/PG_VERSION ]]; then
      mkdir -p "$DIR"; [[ $(id -u) == 0 ]] && chown postgres "$DIR"
      as_pg "'$BIN/initdb' -D '$DIR' -A trust -U '$USER_NAME' >/dev/null"
    fi
    as_pg "'$BIN/pg_ctl' -D '$DIR' -o '-p $PORT -k /tmp -c listen_addresses=127.0.0.1' -l '$DIR/log' -w start >/dev/null" \
      || { echo "postgres failed to start; see $DIR/log" >&2; exit 1; }
    echo "export TRADING_AI_TEST_PG_URL=postgresql+psycopg://$USER_NAME@127.0.0.1:$PORT/postgres"
    ;;
  stop)
    as_pg "'$BIN/pg_ctl' -D '$DIR' -m fast stop" >/dev/null 2>&1 || true
    ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
