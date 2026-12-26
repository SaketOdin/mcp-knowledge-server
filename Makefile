.PHONY: install lint format test eval eval-search seed run-stdio run-http token up down docker

install:
	pip install -e ".[dev,otel]"

lint:
	ruff check . && ruff format --check . && mypy app client evals tests

format:
	ruff format . && ruff check --fix .

test:
	pytest -q

eval:
	python -m evals.run_eval

eval-search:
	python -m evals.search_eval --compare

seed:
	python -m app.sql.seed --dir data/sql

run-stdio:
	python -m app.main --transport stdio

run-http:
	python -m app.main --transport http

token:
	@python -m app.devtoken --tenant acme --scopes "kb:read sql:read"

docker:
	docker build -t ghcr.io/saketodin/mcp-knowledge-server:dev .

up:
	docker compose up --build -d

down:
	docker compose down -v
