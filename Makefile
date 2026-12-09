# Live Underwriter — root convenience commands.

.PHONY: install demo demo-api api frontend test lint audit key

## Install backend + frontend dependencies
install:
	cd backend && uv sync --extra dev
	cd frontend && npm install

## Zero-setup demo: no LLM, no API key, loopback only. Open http://localhost:5173
demo:
	@echo "Starting in DEMO MODE (deterministic rules, no LLM, no key) - http://localhost:5173"
	@$(MAKE) -j2 demo-api frontend

demo-api:
	cd backend && LLM_MODE=demo uv run live-underwriter-api

## API with your own configuration (backend/.env)
api:
	cd backend && uv run live-underwriter-api

frontend:
	cd frontend && npm run dev

test:
	cd backend && uv run python -m pytest

lint:
	cd backend && uv run ruff check src tests && uv run mypy src

## Dependency audit (Python + npm)
audit:
	cd backend && uv export --no-hashes --no-emit-project --extra dev > /tmp/lu-req.txt && uvx pip-audit -r /tmp/lu-req.txt --no-deps --disable-pip
	cd frontend && npm audit --audit-level=high

## Print a strong random API key / audit key
key:
	@python3 -c "import secrets; print(secrets.token_urlsafe(32))"
