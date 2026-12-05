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
  `clintrai.logging.configure_logging` at owned execution entrypoints (never at
  import time, preserving unrelated consumer handlers). Never emit raw
  credentials in URLs, messages, templates, structured fields, or tracebacks,
  and never enable external telemetry export without explicit authorization.
- **Testing & verification integrity:**
  - `.verification-integrity.yaml` is enforced by
    `scripts/check_verification_integrity.py`.
  - Tests must execute real protected semantics rather than replacing them with
    stubs. Replace only permitted infrastructure seams (HTTP transport,
    environment variables, model loaders when inference is not under test).
  - Include deterministic, pinned-seed randomized (`pytest-randomly`), branch
    coverage (`>= 75%` combined), nonvacuous selection/JUnit validation
    (`scripts/check_pytest_gate.py`), Hypothesis invariant tests where
    applicable, and intact/corrupted or valid/invalid boundary controls.

## Local-first qualification before push

Activate tracked `.githooks/` via `sh scripts/install_hooks.sh` (requires pinned
`prek 0.5.10` and `uv 0.8.4`). `.githooks/pre-push` validates exact outgoing
refs, rejects `SKIP`/`PREK_SKIP`, and executes `scripts/check_before_push.py`.
Or run `sh scripts/verify.sh` directly. Keep independent GitHub Actions CI in
`.github/workflows/ci.yml` aligned with local gates and optional-profile
qualification (`scripts/verify_optional_profiles.py`). Never weaken checks,
lower coverage, or bypass gates to manufacture green results.
