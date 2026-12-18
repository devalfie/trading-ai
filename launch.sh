#!/usr/bin/env bash
# ============================================================
# Trading AI — launch.sh
# One-file menu-driven launcher. No CLI knowledge required.
# Usage:  bash launch.sh
# ============================================================

set -euo pipefail

PYTHON="${PYTHON:-python3}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ── Colours ──────────────────────────────────────────────────
C_ACCENT='\033[36m'     # cyan
C_GREEN='\033[32m'
C_YELLOW='\033[33m'
C_RED='\033[31m'
C_BOLD='\033[1m'
C_RESET='\033[0m'

header() {
    clear
    echo ""
    echo -e "${C_ACCENT}${C_BOLD}"
    echo "  ████████╗██████╗  █████╗ ██████╗ ██╗███╗   ██╗ ██████╗     █████╗ ██╗"
    echo "     ██╔══╝██╔══██╗██╔══██╗██╔══██╗██║████╗  ██║██╔════╝    ██╔══██╗██║"
    echo "     ██║   ██████╔╝███████║██║  ██║██║██╔██╗ ██║██║  ███╗   ███████║██║"
    echo "     ██║   ██╔══██╗██╔══██║██║  ██║██║██║╚██╗██║██║   ██║   ██╔══██║██║"
    echo "     ██║   ██║  ██║██║  ██║██████╔╝██║██║ ╚████║╚██████╔╝   ██║  ██║██║"
    echo "     ╚═╝   ╚═╝  ╚═╝╚═╝  ╚═╝╚═════╝ ╚═╝╚═╝  ╚═══╝ ╚═════╝    ╚═╝  ╚═╝╚═╝"
    echo -e "${C_RESET}"
    echo -e "  ${C_YELLOW}Professional Autonomous Trading Platform${C_RESET}"
    echo ""
}

divider() { echo -e "${C_ACCENT}  ──────────────────────────────────────────────────────${C_RESET}"; }

check_install() {
    if ! $PYTHON -c "import trading_ai" 2>/dev/null; then
        echo -e "${C_YELLOW}  Trading AI package not found — installing …${C_RESET}\n"
        cd "$SCRIPT_DIR"
        $PYTHON -m pip install -e "." --break-system-packages -q
        echo -e "${C_GREEN}  ✓ Installed${C_RESET}\n"
    fi
}

# ── Menu ─────────────────────────────────────────────────────

show_menu() {
    header
    divider
    echo -e "  ${C_BOLD}What would you like to do?${C_RESET}\n"
    echo -e "  ${C_ACCENT}1${C_RESET}  🎬  Run the live demo          (see the whole system in 20s)"
    echo -e "  ${C_ACCENT}2${C_RESET}  🔧  First-time setup wizard     (configure broker + API keys)"
    echo -e "  ${C_ACCENT}3${C_RESET}  🩺  System health check         (packages, connectivity, models)"
    echo -e "  ${C_ACCENT}4${C_RESET}  📊  Analyse a symbol            (signals + regime, no trading)"
    echo -e "  ${C_ACCENT}5${C_RESET}  📈  Run a backtest               (full historical simulation)"
    echo -e "  ${C_ACCENT}6${C_RESET}  🚀  Start paper trading          (live engine, paper mode)"
    echo -e "  ${C_ACCENT}7${C_RESET}  🌐  Open dashboard               (monitoring UI at localhost:8050)"
    echo -e "  ${C_ACCENT}8${C_RESET}  🧪  Run tests                    (verify everything works)"
    echo -e "  ${C_ACCENT}9${C_RESET}  ❓  Show full CLI help"
    echo ""
    echo -e "  ${C_ACCENT}q${C_RESET}  Quit"
    divider
    echo ""
}

prompt_symbol() {
    local default="${1:-AAPL}"
    read -rp "  Symbol [${default}]: " sym
    echo "${sym:-$default}"
}

prompt_date() {
    local default="${1:-2022-01-01}"
    read -rp "  Start date [${default}]: " d
    echo "${d:-$default}"
}

# ── Actions ──────────────────────────────────────────────────

run_demo() {
    echo ""
    echo -e "  ${C_ACCENT}Symbol to demo with [AAPL]:${C_RESET} "
    read -r sym
    sym="${sym:-AAPL}"
    trading-ai demo --symbol "${sym^^}"
}

run_setup() {
    trading-ai setup
}

run_status() {
    trading-ai status
}

run_analyse() {
    echo ""
    sym=$(prompt_symbol "AAPL")
    trading-ai analyse "${sym^^}"
}

run_backtest() {
    echo ""
    sym=$(prompt_symbol "AAPL")
    start=$(prompt_date "2022-01-01")
    echo ""
    read -rp "  Train ML model? [y/N]: " ml
    echo ""
    if [[ "${ml:-n}" =~ ^[Yy]$ ]]; then
        trading-ai backtest --symbol "${sym^^}" --start "$start" --train-ml --monte-carlo
    else
        trading-ai backtest --symbol "${sym^^}" --start "$start" --monte-carlo
    fi
}

run_paper() {
    echo ""
    read -rp "  Symbols (comma-separated) [AAPL,MSFT]: " syms
    syms="${syms:-AAPL,MSFT}"
    echo ""
    read -rp "  Open dashboard at localhost:8050? [Y/n]: " dash
    echo ""
    if [[ "${dash:-y}" =~ ^[Yy]$ ]]; then
        trading-ai run --symbols "$syms" --paper --with-dashboard
    else
        trading-ai run --symbols "$syms" --paper
    fi
}

run_dashboard() {
    echo ""
    read -rp "  Port [8050]: " port
    port="${port:-8050}"
    trading-ai dashboard --port "$port"
}

run_tests() {
    echo ""
    $PYTHON -m pytest tests/unit/ -v --no-cov --tb=short
}

run_help() {
    echo ""
    trading-ai --help
    echo ""
    read -rp "  Press Enter to return to menu …" _
}

# ── Main loop ────────────────────────────────────────────────

main() {
    cd "$SCRIPT_DIR"
    check_install

    while true; do
        show_menu
        read -rp "  Choice: " choice
        echo ""
        case "$choice" in
            1) run_demo ;;
            2) run_setup ;;
            3) run_status ;;
            4) run_analyse ;;
            5) run_backtest ;;
            6) run_paper ;;
            7) run_dashboard ;;
            8) run_tests ;;
            9) run_help ;;
            q|Q|quit|exit) echo -e "\n  ${C_GREEN}Goodbye!${C_RESET}\n"; exit 0 ;;
            *) echo -e "  ${C_RED}Invalid choice — please enter 1-9 or q${C_RESET}" ;;
        esac
        echo ""
        read -rp "  Press Enter to return to menu …" _
    done
}

main "$@"
