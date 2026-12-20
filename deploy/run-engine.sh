#!/bin/sh
# Starts the engine + private phone API from environment settings.
# Used by the Docker image and by deploy/trading-ai.service, so both start the
# same way. Extra arguments are passed through to `trading-ai run`.
#
#   TRADING_AI_SYMBOLS     default AAPL,MSFT
#   TRADING_AI_TIMEFRAME   default 1h          (15m | 1h | 4h | 1d)
#   TRADING_AI_BROKER      default paper       (paper | alpaca)
#   TRADING_AI_MODE        default paper       (paper | live; live also needs
#                          TRADING_AI_CONFIRM_LIVE=I_UNDERSTAND_REAL_MONEY)
#   TRADING_AI_PAPER_BOOK  default main        (persistent paper account name;
#                          set to "none" for a fresh account each start)
#   TRADING_AI_TRADE       default true        (false = signals only, no orders)
set -eu

symbols="${TRADING_AI_SYMBOLS:-AAPL,MSFT}"
timeframe="${TRADING_AI_TIMEFRAME:-1h}"
broker="${TRADING_AI_BROKER:-paper}"
mode="${TRADING_AI_MODE:-paper}"
book="${TRADING_AI_PAPER_BOOK:-main}"
trade="${TRADING_AI_TRADE:-true}"

set -- --symbols "$symbols" --timeframe "$timeframe" --broker "$broker" --with-api "$@"

case "$mode" in
  paper) set -- "$@" --paper ;;
  live)  set -- "$@" --live ;;   # the CLI refuses unless TRADING_AI_CONFIRM_LIVE is set
  *) echo "TRADING_AI_MODE must be paper or live, got '$mode'" >&2; exit 64 ;;
esac

case "$trade" in
  true|1|yes) ;;
  false|0|no) set -- "$@" --no-trade ;;
  *) echo "TRADING_AI_TRADE must be true or false, got '$trade'" >&2; exit 64 ;;
esac

# The CLI reads TRADING_AI_PAPER_BOOK itself; "none" switches it off.
if [ "$book" = "none" ]; then
  unset TRADING_AI_PAPER_BOOK
else
  export TRADING_AI_PAPER_BOOK="$book"
fi

# exec so the engine gets SIGTERM directly from Docker / systemd.
exec trading-ai run "$@"
