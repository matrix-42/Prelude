.PHONY: help test test-unit test-api test-e2e test-e2e-fast test-e2e-golden test-deps install-e2e

help:
	@echo "Targets:"
	@echo "  make test       — Vitest + API tests (pytest) + E2E tests (playwright)"
	@echo "  make test-unit  — frontend Vitest unit tests only"
	@echo "  make test-api   — run API tests only"
	@echo "  make test-e2e   — run all Playwright E2E tests (fast + golden)"
	@echo "  make test-e2e-fast   — fast E2E tier only (skips *.golden.spec.ts)"
	@echo "  make test-e2e-golden — golden E2E tier only (*.golden.spec.ts)"
	@echo "  make test-deps  — install api dev deps via uv"
	@echo "  make install-e2e — install Playwright + chromium (one-time)"

test: test-unit test-api test-e2e

test-unit:
	npm run test:unit

test-e2e:
	npx playwright test --config=tests/e2e/playwright.config.ts

test-e2e-fast:
	npx playwright test --config=tests/e2e/playwright.config.ts --project='fast-*'

test-e2e-golden:
	npx playwright test --config=tests/e2e/playwright.config.ts --project=golden

test-api:
	cd api && uv run pytest -n 4 --dist loadgroup

test-deps:
	cd api && uv sync --group dev

install-e2e:
	npm i -D --legacy-peer-deps @playwright/test
	npx playwright install --with-deps chromium
