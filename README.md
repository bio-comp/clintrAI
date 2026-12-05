# clintrAI

Clinical-trial ingestion, normalization, document processing, and retrieval experiments.
This is research software, not a clinical decision system.

## Environment

Use Python `3.12.16` and `uv` `0.8.4`:

```bash
uv sync --locked
uv lock --check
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

Or run `sh scripts/verify.sh` (or `python3 scripts/check_before_push.py` on a clean commit).

The default test selection excludes live API integration (`-m "not integration"`).
No database or model weights are needed for the base suite. Existing HTTPX/curl-cffi
transports remain during this migration; new first-party HTTP clients use `httpx2`.

## Local Git hooks

Activate the repository-tracked `.githooks/` dispatchers (`pre-commit` for fast staged Ruff
and verification-integrity checks; `pre-push` for exact outgoing-ref validation, skip-control
rejection, and full locked local qualification via `prek 0.5.10`):

```bash
sh scripts/install_hooks.sh
# In a linked worktree without extensions.worktreeConfig, inspect core.hooksPath first
# or pass --local explicitly if setting hooks for the shared repository.
```

`.githooks/pre-push` validates Git's stdin ref lines, enforces single-ref current-branch
exact-HEAD pushes, rejects `SKIP`/`PREK_SKIP`, non-HEAD refs, tags, deletions, multi-ref,
and non-fast-forward pushes, and delegates to `prek run --stage pre-push --all-files`
(`scripts/check_before_push.py` + `scripts/check_pytest_gate.py` + `scripts/verify_wheel.py`).

GitHub Actions (`.github/workflows/ci.yml`) independently executes the full locked
verification suite (`scripts/verify.sh`) and isolated optional-profile functional checks
(`scripts/verify_optional_profiles.py`) on pushes and pull requests.

## Dependency profiles

Core includes API clients, Pydantic settings/models, Polars preparation, DuckDB
analytics, local redacted Loguru diagnostics (`clintrai.logging`), and explicit
Psycopg 3 / pgvector requirements. Installing drivers does not provision or
integrate a database.

- `uv sync --locked --extra nlp`: spaCy and NLTK helpers; model/corpus assets are separate.
- `uv sync --locked --extra ml`: torch and sentence-transformers embedding helpers.
- `uv sync --locked --extra orchestration`: Metaflow with both helper profiles.

Metaflow is the single supported orchestration execution model. The removed Airflow
prototype referenced nonexistent application operators/tasks and had no supported
consumers; its source remains in Git history. Model inference and downloads are
not part of default qualification.

Unused Dask, DVC, Iceberg, agent, PDF, table-display, and LangChain stacks were
removed from runtime dependencies after auditing tracked application imports.
The comparison script's `deepdiff` dependency belongs to the `dev` dependency group.
