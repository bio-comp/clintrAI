#!/bin/sh
# Fail closed: each gate must succeed in the locked project environment.
set -eu
uv lock --check
uv sync --locked
uv run --locked ruff check --no-fix .
uv run --locked ruff format --check .
uv run --locked python scripts/check_verification_integrity.py
uv run --locked mypy --no-incremental
uv run --locked --all-extras mypy --no-incremental
uv sync --locked
uv run --locked pytest -p no:randomly --cov=clintrai --cov-branch --cov-report=term-missing
uv run --locked pytest --randomly-seed=20261202
uv build
uv run --locked python scripts/verify_wheel.py
