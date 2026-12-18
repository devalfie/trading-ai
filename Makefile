# ============================================================
# Trading AI — Makefile
# Common developer and user tasks as single commands.
# Run any target with:  make <target>
# ============================================================

PYTHON     ?= python3
PIP        ?= $(PYTHON) -m pip
PYTEST     ?= $(PYTHON) -m pytest
SRC        := src/trading_ai
TESTS      := tests
REPORTS    := reports

.DEFAULT_GOAL := help

# ── Help ─────────────────────────────────────────────────────

.PHONY: help
help:  ## Show this help
	@echo ""
	@echo "  Trading AI — Available commands"
	@echo ""
	@awk 'BEGIN {FS = ":.*##"; printf ""} /^[a-zA-Z_-]+:.*?##/ \
	    { printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)
	@echo ""

# ── Installation ─────────────────────────────────────────────

.PHONY: install
install: ## Install core package (no extras)
	$(PIP) install -e "." --break-system-packages

.PHONY: install-all
install-all: ## Install everything including optional extras
	$(PIP) install -e ".[all]" --break-system-packages

.PHONY: install-dev
install-dev: ## Install with development tools (pytest, ruff, mypy)
	$(PIP) install -e ".[dev]" --break-system-packages

.PHONY: install-torch
install-torch: ## Add PyTorch (LSTM / Transformer models)
	$(PIP) install -e ".[torch]" --break-system-packages

.PHONY: install-rl
install-rl: ## Add RL support (stable-baselines3 PPO)
	$(PIP) install -e ".[rl]" --break-system-packages

# ── Quick start ───────────────────────────────────────────────

.PHONY: quickstart
quickstart: ## Run the beginner quickstart script (installs deps + demo)
	$(PYTHON) quickstart.py

.PHONY: demo
demo: ## Zero-config demo — full pipeline in ~20 seconds
	trading-ai demo

.PHONY: setup
setup: ## Interactive broker + API key configuration wizard
	trading-ai setup

.PHONY: status
status: ## System health check
	trading-ai status

# ── Analysis & Backtesting ────────────────────────────────────

.PHONY: analyse
analyse: ## Analyse AAPL signal (override with SYMBOL=TSLA)
	trading-ai analyse $(or $(SYMBOL),AAPL)

.PHONY: backtest
backtest: ## Backtest AAPL 2022→today (override: SYMBOL=TSLA START=2021-01-01)
	trading-ai backtest \
	    --symbol $(or $(SYMBOL),AAPL) \
	    --start  $(or $(START),2022-01-01) \
	    --output $(REPORTS)

.PHONY: backtest-ml
backtest-ml: ## Backtest AAPL with ML training + walk-forward
	trading-ai backtest \
	    --symbol      $(or $(SYMBOL),AAPL) \
	    --start       $(or $(START),2020-01-01) \
	    --train-ml    \
	    --walk-forward \
	    --monte-carlo \
	    --output      $(REPORTS)

.PHONY: backtest-portfolio
backtest-portfolio: ## Backtest a small portfolio (sequential)
	@for sym in AAPL MSFT NVDA GOOGL AMZN; do \
	    echo "\n▸ Backtesting $$sym …"; \
	    trading-ai backtest --symbol $$sym --start 2022-01-01 \
	        --output $(REPORTS) --no-html 2>/dev/null || true; \
	done

# ── Paper trading ─────────────────────────────────────────────

.PHONY: run
run: ## Paper trade AAPL (override: SYMBOLS=AAPL,MSFT,NVDA)
	trading-ai run \
	    --symbols  $(or $(SYMBOLS),AAPL) \
	    --paper    \
	    --timeframe $(or $(TF),1h)

.PHONY: run-dashboard
run-dashboard: ## Paper trade with live dashboard at localhost:8050
	trading-ai run \
	    --symbols       $(or $(SYMBOLS),AAPL,MSFT,NVDA) \
	    --paper         \
	    --with-dashboard

.PHONY: dashboard
dashboard: ## Launch standalone dashboard (no engine)
	trading-ai dashboard --port $(or $(PORT),8050)

# ── Testing ───────────────────────────────────────────────────

.PHONY: test
test: ## Run unit tests (fast, ~1 second)
	$(PYTEST) $(TESTS)/unit/ -v --no-cov --tb=short -q

.PHONY: test-all
test-all: ## Run full test suite including integration tests
	$(PYTEST) $(TESTS)/ -v --tb=short

.PHONY: test-cov
test-cov: ## Run tests with coverage report
	$(PYTEST) $(TESTS)/unit/ --cov=$(SRC) --cov-report=term-missing --cov-report=html

.PHONY: test-watch
test-watch: ## Re-run tests automatically on file changes (requires pytest-watch)
	ptw $(TESTS)/unit/ -- -q --no-cov

# ── Code quality ──────────────────────────────────────────────

.PHONY: lint
lint: ## Run ruff linter
	ruff check $(SRC)/ $(TESTS)/

.PHONY: lint-fix
lint-fix: ## Auto-fix ruff lint issues
	ruff check --fix $(SRC)/ $(TESTS)/

.PHONY: format
format: ## Format code with black
	black $(SRC)/ $(TESTS)/ --line-length 100

.PHONY: typecheck
typecheck: ## Run mypy type checker
	mypy $(SRC)/ --ignore-missing-imports

.PHONY: qa
qa: lint typecheck test ## Run all quality checks (lint + types + tests)

# ── Docker ────────────────────────────────────────────────────

.PHONY: docker-build
docker-build: ## Build Docker image
	docker build -t trading-ai:latest .

.PHONY: docker-run
docker-run: ## Run trading engine + dashboard via Docker Compose
	docker-compose up

.PHONY: docker-test
docker-test: ## Run tests inside Docker container
	docker run --rm trading-ai:latest \
	    python -m pytest tests/unit/ --no-cov -q

.PHONY: docker-backtest
docker-backtest: ## Run backtest inside Docker
	docker run --rm \
	    -v "$(PWD)/reports:/app/reports" \
	    trading-ai:latest \
	    trading-ai backtest --symbol $(or $(SYMBOL),AAPL) --start 2022-01-01

# ── Cleanup ───────────────────────────────────────────────────

.PHONY: clean
clean: ## Remove build artifacts and cache files
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc"     -delete 2>/dev/null || true
	rm -rf .pytest_cache/ .mypy_cache/ .ruff_cache/ htmlcov/ *.egg-info/ dist/ build/
	@echo "✓ Cleaned"

.PHONY: clean-reports
clean-reports: ## Remove generated reports
	rm -rf $(REPORTS)/*.html $(REPORTS)/*.csv
	@echo "✓ Reports cleared"

.PHONY: clean-models
clean-models: ## Remove saved ML models
	rm -rf models/saved/*.pkl models/saved/*.zip
	@echo "✓ Models cleared"

# ── Useful aliases ────────────────────────────────────────────

.PHONY: docs
docs: ## Open README in browser
	$(PYTHON) -c "import webbrowser; webbrowser.open('README.md')"

.PHONY: version
version: ## Show package version
	$(PYTHON) -c "import trading_ai; print('Trading AI', trading_ai.__version__)"
