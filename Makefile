.PHONY: help test test-api test-e2e test-deps install-e2e

help:
	@echo "Targets:"
	@echo "  make test       — run API tests (pytest) + E2E tests (playwright)"
	@echo "  make test-api   — run API tests only"
	@echo "  make test-e2e   — run Playwright E2E tests only"
	@echo "  make test-deps  — install api dev deps via uv"
	@echo "  make install-e2e — install Playwright + chromium (one-time)"

test: test-api test-e2e

test-api:
	cd api && uv run pytest

test-e2e:
	npx playwright test --config=tests/e2e/playwright.config.ts

test-deps:
	cd api && uv sync --group dev

install-e2e:
	npm i -D --legacy-peer-deps @playwright/test
	npx playwright install --with-deps chromium
