# Every command works in PowerShell and sh, so Windows and CI run the same ones.
set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

# List the commands
default:
    @just --list

# Install dependencies and the pre-commit hooks
setup:
    uv sync
    uv run pre-commit install

# Start Postgres (5435), ElasticMQ (9334) and Grafana (http://localhost:3010)
up:
    docker compose up -d --wait

# Stop them, keeping the data
down:
    docker compose --profile app down

# Run the API on http://localhost:8010 with reload
dev:
    uv run ads api --reload

# Run the worker: periodic loops and the event consumer
worker:
    uv run ads worker

# Upgrade the database to the newest migration
migrate:
    uv run ads migrate

# Format the code and fix what the linter can
fix:
    uv run ruff check --fix
    uv run ruff format

# Write the generated docs (OpenAPI, event schemas)
docs:
    uv run ads docs

# Fill an empty database with development data
seed:
    uv run ads seed

# Compare the locking options: full flow (A-D), then the database part alone
bench:
    uv run python -m bench.contention
    uv run python -m bench.pgbench

# Load tests: up, hot_break, rush, wide_holds, all, down
load what:
    uv run python -m loadtest.run {{what}}

# Break it on purpose: guard, deadlock, storm, migration (needs `just load up`)
drill name:
    uv run python -m loadtest.drills {{name}}

# Unit tests (no Docker)
test:
    uv run pytest -m "not integration"

# All tests with coverage (needs Docker)
test-all:
    uv run coverage erase
    uv run coverage run -m pytest -n 3 --dist loadfile
    uv run coverage combine --quiet
    uv run coverage report

# Formatting, lint, types, module boundaries and safe migrations
lint:
    uv run ruff format --check
    uv run ruff check
    uv run ty check
    uv run lint-imports
    uv run python -m migrations.lint

# Everything CI runs
check: lint test-all
