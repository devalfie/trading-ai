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
	    --timeframe $(or $(TF),1d)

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

# ── Deployment (docs/deployment.md, docs/runbook.md) ───────────

COMPOSE    ?= docker compose
BACKUP     ?= latest

.PHONY: deploy-check
deploy-check: ## Validate .env before starting (tokens, bind host, live-mode guards)
	$(PYTHON) deploy/check_env.py .env

.PHONY: deploy-up
deploy-up: deploy-check ## Build and start engine + nightly backups in the background
	mkdir -p data logs models
	$(COMPOSE) up -d --build
	@echo "Phone over HTTPS (once):  tailscale serve --bg $${TRADING_API_PORT:-8765}"

.PHONY: deploy-down
deploy-down: ## Stop everything (graceful: positions stay open)
	$(COMPOSE) down

.PHONY: deploy-restart
deploy-restart: ## Restart the engine (graceful)
	$(COMPOSE) restart engine

.PHONY: deploy-logs
deploy-logs: ## Follow engine logs
	$(COMPOSE) logs -f --tail 200 engine

.PHONY: deploy-status
deploy-status: ## Container health + API liveness
	$(COMPOSE) ps
	@curl -fsS http://127.0.0.1:$${TRADING_API_PORT:-8765}/healthz && echo || echo "API not answering"

.PHONY: deploy-upgrade
deploy-upgrade: ## Backup, pull latest main, rebuild, restart
	$(COMPOSE) run --rm backup create
	git pull --ff-only
	$(MAKE) deploy-up

.PHONY: backup
backup: ## Take a database backup now (works with or without Docker)
	$(PYTHON) scripts/backup.py create

.PHONY: backup-list
backup-list: ## List backups
	$(PYTHON) scripts/backup.py list

.PHONY: backup-verify
backup-verify: ## Checksum + integrity-check a backup (BACKUP=latest or a file name)
	$(PYTHON) scripts/backup.py verify $(BACKUP)

.PHONY: restore
restore: ## Restore a backup (BACKUP=name). Stops the engine first, restarts after
	$(COMPOSE) stop engine
	$(COMPOSE) run --rm backup restore $(BACKUP) --yes
	$(COMPOSE) start engine

.PHONY: docker-build
docker-build: ## Build the Docker image only
	$(COMPOSE) build

.PHONY: docker-test
docker-test: ## Run unit tests in a throwaway container
	docker run --rm -v "$(PWD):/src" -w /src python:3.12-slim \
	    sh -c 'pip install -q -e ".[dev]" && pytest tests/unit/ --no-cov -q'

.PHONY: docker-backtest
docker-backtest: ## Run a backtest inside the image (SYMBOL=AAPL)
	mkdir -p reports
	docker run --rm --entrypoint trading-ai \
	    -v "$(PWD)/reports:/app/reports" \
	    trading-ai:local \
	    backtest --symbol $(or $(SYMBOL),AAPL) --start 2022-01-01 --output reports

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
