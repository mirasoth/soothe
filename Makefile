# Makefile for Soothe Multi-Package Monorepo
#
# Monorepo-owned packages (format / lint / test / publish here):
# 2. soothe-cli        - CLI client (Typer CLI + Textual TUI)
# 3. soothe            - StrangeLoop / host composition
# 4. soothe-daemon     - Daemon server (WebSocket/HTTP transports, cron)
#
# Submodules (consume code only — do not format, lint, test, or release here):
#   client/* (python/go/ts/rust)
# PyPI-only first-party deps (not in this tree): soothe-nano, soothe-deepagents
#
# Uses .venv managed by uv for development.

.PHONY: help setup sync sync-no-cache sync-verify
.PHONY: helm-lint helm-template helm-dev-up helm-dev-down helm-dev-status
.PHONY: helm-prod-up helm-prod-down helm-prod-status

# Helm deployment. One chart with dev/prod overlays; see deploy/helm/soothe/.
HELM := helm
KUBECTL := kubectl
HELM_CHART := deploy/helm/soothe
HELM_DEV_RELEASE := soothe-dev
HELM_PROD_RELEASE := soothe-prod
HELM_DEV_NAMESPACE := soothe-dev
HELM_PROD_NAMESPACE := soothe-prod
# Extra values files, e.g. HELM_EXTRA_VALUES="-f /secure/path/secrets.yaml".
HELM_EXTRA_VALUES ?=
# Provider keys forwarded from the host environment to prod (env-only).
HELM_SECRETS_KEYS := OPENAI_BASE_URL OPENAI_API_KEY DASHSCOPE_BASE_URL DASHSCOPE_API_KEY TAVILY_API_KEY TYPESAFE_API_KEY
.PHONY: format format-check lint lint-src lint-fix autofix vulture vulture-whitelist
.PHONY: test test-unit test-integration test-coverage build clean
.PHONY: bench-alert-slo
.PHONY: cli-publish soothe-publish daemon-publish sdk-publish publish
.PHONY: cli-publish-test soothe-publish-test daemon-publish-test sdk-publish-test publish-test

# ============================================================================
# Configuration
# ============================================================================

PACKAGES = soothe-cli soothe soothe-daemon

# Root-level directories to lint (outside packages)
ROOT_LINT_DIRS = examples scripts

ifdef UV_PYPI_MIRROR
UV_SYNC = uv sync --all-packages --all-extras --default-index $(UV_PYPI_MIRROR)
else
# Default to PyPI for reliable package resolution.
# Tencent mirror can lag on new releases (e.g., soothe-nano>=1.1.8).
# Tsinghua PEP 691 `versions` can lag `files` (breaks soothe-nano>=1.1.5 resolution).
# After sync, rewrite lock URLs back to canonical PyPI (rewrite_uv_lock_to_pypi.sh).
UV_PYPI_MIRROR ?= https://pypi.org/simple
UV_SYNC = UV_INDEX_URL= UV_DEFAULT_INDEX= uv sync --all-packages --all-extras --default-index $(UV_PYPI_MIRROR)
endif

# ============================================================================
# Help
# ============================================================================

help:
	@echo "Soothe Multi-Package Monorepo"
	@echo ""
	@echo "Setup:"
	@echo "  make setup            - Sync workspace dependencies"
	@echo "  make sync             - Sync all packages + extras + dev deps"
	@echo "  make sync-no-cache   - Sync with --no-cache --refresh (clean cache)"
	@echo ""
	@echo "Helm (Deploy):"
	@echo "  make helm-lint         - Lint chart with dev + prod overlays"
	@echo "  make helm-template     - Render dev + prod manifests locally"
	@echo "  make helm-dev-up       - Install/upgrade dev stack (pgvector + Langfuse)"
	@echo "  make helm-dev-down     - Uninstall dev release (PVCs retained)"
	@echo "  make helm-dev-status   - Show dev release + pod status"
	@echo "  make helm-prod-up      - Install/upgrade prod stack (pgvector + soothed)"
	@echo "  make helm-prod-down    - Uninstall prod release (PVCs retained)"
	@echo "  make helm-prod-status  - Show prod release + pod status"
	@echo ""
	@echo "Quality:"
	@echo "  make format           - Format all packages (src + tests)"
	@echo "  make format-check     - Check formatting (for CI)"
	@echo "  make lint             - Lint all packages (src + tests)"
	@echo "  make lint-src         - Lint only src/ (lighter check)"
	@echo "  make lint-fix         - Auto-fix linting issues"
	@echo "  make autofix          - Run all auto-fixes (format + lint-fix)"
	@echo "  make vulture          - Dead-code analysis (vulture, min 90% confidence)"
	@echo "  make test             - Run all tests"
	@echo "  make test-unit        - Run unit tests"
	@echo "  make test-integration - Run integration tests"
	@echo "  make test-coverage    - Run tests with coverage"
	@echo "  make bench-alert-slo  - Run alert pipeline latency benchmarks & SLO gates"
	@echo "  make build            - Build all packages"
	@echo "  make clean            - Clean all artifacts"
	@echo ""
	@echo "Publish:"
	@echo "  make publish          - Publish all to PyPI"
	@echo "  make publish-test     - Publish all to TestPyPI"

# ============================================================================
# Workspace Setup
# ============================================================================

# Sync workspace dependencies using the configured mirror, then rewrite
# uv.lock package URLs back to canonical PyPI hosts (keeps version bumps).
# $(1): extra uv sync flags (e.g. --no-cache --refresh). Passed to uv sync, not
# the rewrite script — the trailing `\` would otherwise attach them to
# rewrite_uv_lock_to_pypi.sh (which treats $1 as the lock path).
define uv_sync_with_fallback
	$(UV_SYNC) $(1) \
		&& ./scripts/rewrite_uv_lock_to_pypi.sh
endef

setup:
	@echo "Syncing workspace dependencies..."
	@$(call uv_sync_with_fallback)
	@echo "Workspace ready"

sync:
	@echo "Syncing all workspace packages..."
	@$(call uv_sync_with_fallback)
	@$(MAKE) sync-verify
	@echo "All packages synced"

sync-no-cache:
	@echo "Syncing all workspace packages (no cache, refresh install)..."
	uv cache clean
	@$(call uv_sync_with_fallback,--no-cache --refresh)
	@$(MAKE) sync-verify
	@echo "All packages synced (cache bypassed)"

sync-verify:
	@.venv/bin/python -c "import importlib.util; pkgs=('psycopg_pool','jsonschema','langfuse','jinja2'); missing=[p for p in pkgs if importlib.util.find_spec(p) is None]; assert not missing, f'Missing: {missing}'"
	@echo "Critical dependencies verified"

# ============================================================================
# Helm Commands
# ============================================================================
#
# One chart with two overlays:
#   dev:  pgvector (NodePort 6432) + Langfuse stack
#   prod: pgvector (ClusterIP) + soothed daemon with PVC state
#
# Provider keys are read from the host environment for prod (never committed).
# Use HELM_EXTRA_VALUES for another values file, e.g.
# HELM_EXTRA_VALUES="-f /secure/path/secrets.yaml", or set `existingSecret` to
# reference an externally managed Secret.

helm-lint:
	@echo "Linting Helm chart (dev + prod)..."
	$(HELM) lint $(HELM_CHART) -f $(HELM_CHART)/values-dev.yaml
	$(HELM) lint $(HELM_CHART) -f $(HELM_CHART)/values-prod.yaml --set-file daemon.config.nanoYml=config/production/nano.yml

helm-template:
	$(HELM) template $(HELM_DEV_RELEASE) $(HELM_CHART) -f $(HELM_CHART)/values-dev.yaml
	$(HELM) template $(HELM_PROD_RELEASE) $(HELM_CHART) -f $(HELM_CHART)/values-prod.yaml --set-file daemon.config.nanoYml=config/production/nano.yml

helm-dev-up:
	@echo "Installing/upgrading dev stack..."
	$(HELM) upgrade --install $(HELM_DEV_RELEASE) $(HELM_CHART) \
		--namespace $(HELM_DEV_NAMESPACE) --create-namespace \
		-f $(HELM_CHART)/values-dev.yaml $(HELM_EXTRA_VALUES)
	@echo ""
	@echo "Dev database: NodePort 6432 (or: kubectl -n $(HELM_DEV_NAMESPACE) port-forward svc/soothe-pgvector 6432:5432)"
	@echo "Langfuse UI: http://localhost:3300"
	@echo "Sign-in: dev@soothe.local / SootheLangfuseLocalDev1"

helm-dev-down:
	@echo "Uninstalling dev release (PVCs are retained)..."
	$(HELM) uninstall $(HELM_DEV_RELEASE) --namespace $(HELM_DEV_NAMESPACE) --ignore-not-found

helm-dev-status:
	$(HELM) status $(HELM_DEV_RELEASE) --namespace $(HELM_DEV_NAMESPACE)
	$(KUBECTL) -n $(HELM_DEV_NAMESPACE) get pods

helm-prod-up:
	@echo "Installing/upgrading production stack..."
	@set -e; \
	secrets_file=$$(mktemp); \
	trap 'rm -f "$$secrets_file"' EXIT; \
	printf 'secrets:\n' > "$$secrets_file"; \
	for key in $(HELM_SECRETS_KEYS); do \
		val=$$(printenv "$$key" || true); \
		if [ -n "$$val" ]; then printf '  %s: "%s"\n' "$$key" "$$val" >> "$$secrets_file"; fi; \
	done; \
	$(HELM) upgrade --install $(HELM_PROD_RELEASE) $(HELM_CHART) \
		--namespace $(HELM_PROD_NAMESPACE) --create-namespace \
		-f $(HELM_CHART)/values-prod.yaml $(HELM_EXTRA_VALUES) -f "$$secrets_file" \
		--set-file daemon.config.nanoYml=config/production/nano.yml
	@echo ""
	@echo "Daemon: kubectl -n $(HELM_PROD_NAMESPACE) port-forward svc/soothe-daemon 18765:18765"
	@echo "Config: config/production/nano.yml (mounted from ConfigMap)"

helm-prod-down:
	@echo "Uninstalling production release (PVCs are retained)..."
	$(HELM) uninstall $(HELM_PROD_RELEASE) --namespace $(HELM_PROD_NAMESPACE) --ignore-not-found

helm-prod-status:
	$(HELM) status $(HELM_PROD_RELEASE) --namespace $(HELM_PROD_NAMESPACE)
	$(KUBECTL) -n $(HELM_PROD_NAMESPACE) get pods
	@$(KUBECTL) -n $(HELM_PROD_NAMESPACE) logs deploy/soothe-daemon --tail=300 2>/dev/null \
		| grep -Ei '\[Autopilot\].*(failed|constructed)|ImportError: cannot import' \
		| tail -3 || true

# ============================================================================
# Format & Lint
# ============================================================================

format: sync
	@echo "Formatting all packages..."
	@for pkg in $(PACKAGES); do \
		paths="packages/$$pkg/src/"; \
		test -d "packages/$$pkg/tests" && paths="packages/$$pkg/src/ packages/$$pkg/tests/"; \
		echo "  $$pkg"; \
		.venv/bin/ruff format $$paths; \
	done
	@echo "Formatting root directories..."
	@for dir in $(ROOT_LINT_DIRS); do \
		echo "  $$dir"; \
		.venv/bin/ruff format $$dir; \
	done
	@echo "Done"

format-check: sync
	@echo "Checking formatting..."
	@failed=0; \
	for pkg in $(PACKAGES); do \
		paths="packages/$$pkg/src/"; \
		test -d "packages/$$pkg/tests" && paths="packages/$$pkg/src/ packages/$$pkg/tests/"; \
		.venv/bin/ruff format --check $$paths || failed=1; \
	done; \
	for dir in $(ROOT_LINT_DIRS); do \
		echo "  $$dir"; \
		.venv/bin/ruff format --check $$dir || failed=1; \
	done; \
	test $$failed -eq 0 && echo "OK" || exit 1

lint: sync
	@echo "Linting all packages (src + tests)..."
	@failed=0; \
	for pkg in $(PACKAGES); do \
		paths="packages/$$pkg/src/"; \
		test -d "packages/$$pkg/tests" && paths="packages/$$pkg/src/ packages/$$pkg/tests/"; \
		echo "  $$pkg"; \
		.venv/bin/ruff format --check $$paths && .venv/bin/ruff check $$paths || failed=1; \
	done; \
	echo "Linting root directories..."; \
	for dir in $(ROOT_LINT_DIRS); do \
		echo "  $$dir"; \
		.venv/bin/ruff format --check $$dir && .venv/bin/ruff check $$dir || failed=1; \
	done; \
	test $$failed -eq 0 && echo "Done" || exit 1

lint-src: sync
	@echo "Linting src/ only..."
	@for pkg in $(PACKAGES); do \
		echo "  $$pkg"; \
		.venv/bin/ruff format --check packages/$$pkg/src/ && .venv/bin/ruff check packages/$$pkg/src/; \
	done
	@echo "Linting root directories..."
	@for dir in $(ROOT_LINT_DIRS); do \
		echo "  $$dir"; \
		.venv/bin/ruff format --check $$dir && .venv/bin/ruff check $$dir; \
	done
	@echo "Done"

lint-fix: sync
	@echo "Fixing linting and formatting issues..."
	@for pkg in $(PACKAGES); do \
		paths="packages/$$pkg/src/"; \
		test -d "packages/$$pkg/tests" && paths="packages/$$pkg/src/ packages/$$pkg/tests/"; \
		echo "  $$pkg"; \
		.venv/bin/ruff format $$paths && .venv/bin/ruff check --fix $$paths; \
	done
	@echo "Fixing root directories..."
	@for dir in $(ROOT_LINT_DIRS); do \
		echo "  $$dir"; \
		.venv/bin/ruff format $$dir && .venv/bin/ruff check --fix $$dir; \
	done
	@echo "Done"

autofix: format lint-fix
	@echo "All auto-fixes applied"

vulture: sync
	@echo "Running vulture dead-code analysis..."
	@.venv/bin/vulture
	@echo "OK — no new high-confidence dead code"

# ============================================================================
# Tests
# ============================================================================

test: sync test-unit test-integration
	@echo "All tests complete"

test-unit: sync
	@echo "Running unit tests..."
	@set -e; for pkg in $(PACKAGES); do \
		if test -d "packages/$$pkg/tests/unit"; then \
			echo "  $$pkg" && uv run pytest packages/$$pkg/tests/unit/ -v --tb=short; \
		fi; \
	done

test-integration: sync
	@echo "Running integration tests..."
	@cd packages/soothe && uv run pytest tests/integration/ --run-integration -v && cd ..
	@cd packages/soothe-daemon && uv run pytest tests/integration/ --run-integration -v && cd ..

test-coverage: sync
	@cd packages/soothe && uv run pytest tests/ --cov=soothe --cov-report=term-missing && cd ..
	@cd packages/soothe-daemon && uv run pytest tests/ --cov=soothe_daemon --cov-report=term-missing && cd ..

# ============================================================================
# Benchmarks & SLO Gates
# ============================================================================

# Alert pipeline latency benchmark + SLO enforcement.
# Runs scripts/benchmark_alert_pipeline.py in --slo-only mode: exits non-zero
# if any latency SLO threshold is breached. The companion pytest SLO checks
# run as part of `make test-unit`.
bench-alert-slo: sync
	@echo "Running alert pipeline latency benchmark & SLO gates..."
	uv run python scripts/benchmark_alert_pipeline.py --slo-only --iterations 200

# ============================================================================
# Build & Clean
# ============================================================================

build: sync
	@echo "Building all packages..."
	@for pkg in $(PACKAGES); do \
		echo "  $$pkg"; \
		cd packages/$$pkg && uv build --out-dir dist && cd ../..; \
	done
	@echo "Done"

clean:
	rm -rf packages/*/dist/ packages/*/*.egg-info
	find packages -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find packages -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find packages -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	@echo "Done"

# ============================================================================
# Publish (monorepo packages — nano publishes from its own repo via its own CI)
# ============================================================================

sdk-publish:

cli-publish:
	cd packages/soothe-cli && uv publish dist/* --native-tls

soothe-publish:
	cd packages/soothe && uv publish dist/* --native-tls

autopilot-publish:
	@echo "soothe-autopilot package removed (merged into soothe); nothing to publish"

daemon-publish:
	cd packages/soothe-daemon && uv publish dist/* --native-tls

publish: build sdk-publish cli-publish soothe-publish daemon-publish
	@echo "Published to PyPI (nano publishes from its own repo)"

sdk-publish-test:

cli-publish-test:
	cd packages/soothe-cli && uv publish dist/* --index-url https://test.pypi.org/simple/ --native-tls

soothe-publish-test:
	cd packages/soothe && uv publish dist/* --index-url https://test.pypi.org/simple/ --native-tls

autopilot-publish-test:
	@echo "soothe-autopilot package removed (merged into soothe); nothing to publish"

daemon-publish-test:
	cd packages/soothe-daemon && uv publish dist/* --index-url https://test.pypi.org/simple/ --native-tls

publish-test: build sdk-publish-test cli-publish-test soothe-publish-test daemon-publish-test
	@echo "Published to TestPyPI"
