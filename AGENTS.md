# clintrAI Repository Instructions

## Purpose and safety boundary

clintrAI is research software for clinical-trial ingestion, normalization,
document provenance, and retrieval experiments. Do not present outputs as
clinical, diagnostic, or treatment advice. Do not run live API integration,
database provisioning, model weight downloads, or live inference without
explicit separate scope.

## Environment and dependency workflow

- Pin Python `3.12.16` (`.python-version`) and `uv` `0.8.4` (`[tool.uv]`).
- Install with `uv sync --locked`. Maintain one authoritative `uv.lock`; never
  hand-edit `uv.lock` or reintroduce Poetry.
- Core dependencies support ingestion, Pydantic models/settings, Polars
  preparation, DuckDB analytics marts, local Loguru diagnostics, and explicit
  Psycopg 3 / pgvector drivers.
- Heavy optional stacks stay in named extras (`nlp`, `ml`, `orchestration`).
  Base unit tests must pass in the locked core environment without optional
  extras or network access.

## Protected contracts

Preserve source-byte SHA-256 hashes, content-addressed raw artifacts, immutable
source snapshot manifests, Polars output schema, SQL migration contracts, and
hybrid retrieval provenance fields.

## Mandatory engineering standards

- **Validation & typing:** Pydantic v2 for untrusted boundaries,
  `pydantic-settings` for configuration, strict `mypy` (`--no-incremental`
  verified in both core and `--all-extras` profiles). Avoid broad ignores.
- **HTTP:** Use `httpx2` for new first-party HTTP clients. Existing `httpx` /
  `curl-cffi` transports are preserved until a separately scoped migration.
- **Structured diagnostics:** Configure local-only redacted Loguru events via
  `clintrai.logging.configure_logging`; never emit raw credentials or enable
  external telemetry export without explicit authorization.
- **Testing & verification integrity:**
  - `.verification-integrity.yaml` is enforced by
    `scripts/check_verification_integrity.py`.
  - Tests must execute real protected semantics rather than replacing them with
    stubs. Replace only permitted infrastructure seams (HTTP transport,
    environment variables, model loaders when inference is not under test).
  - Include deterministic, pinned-seed randomized (`pytest-randomly`), branch
    coverage (`>= 75%`), Hypothesis invariant tests where applicable, and
    intact/corrupted or valid/invalid boundary controls.

## Local-first qualification before push

Run local checks before any push (and keep independent GitHub Actions CI in
`.github/workflows/ci.yml`):

```bash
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
```

Or run `python3 scripts/check_before_push.py` on a clean `HEAD` (wired via
`.pre-commit-config.yaml` `pre-push` stage). Never weaken checks, lower
coverage, or bypass gates to manufacture green results.
