"""Qualify a freshly built clintrAI wheel installed cleanly outside the checkout."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]

_WHEEL_SMOKE_CODE = """
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile

import polars as pl
import psycopg
import pgvector
import clintrai
from clintrai.analytics.marts import export_analytics_marts
from clintrai.analytics.retrieval import HybridRetrievalQuery, hybrid_retrieve
from clintrai.config import DatabaseSettings, LoggingSettings, ProcessingSettings
from clintrai.logging import REDACTED_VALUE, configure_logging
from clintrai.metaflow.harmonization import harmonize_data
from clintrai.models.csv_models import ClinicalTrialCSVRecord
from clintrai.models.json_models import ClinicalTrialJSONRecord
from clintrai.models.types import DeduplicationStrategy
from clintrai.processing.documents import _persist_raw_artifact
from clintrai.processing.schema import OUTPUT_SCHEMA
from loguru import logger
from pydantic import ValidationError

repo_root = Path(sys.argv[1]).resolve()
pkg_file = Path(clintrai.__file__).resolve()
assert "site-packages" in pkg_file.parts, f"Expected site-packages origin, got {pkg_file}"
assert repo_root not in pkg_file.parents, f"Imported from checkout instead of wheel: {pkg_file}"

# Optional/removed stacks must not be pulled into the core wheel.
for excluded in ("spacy", "nltk", "torch", "sentence_transformers", "metaflow", "airflow"):
    assert importlib.util.find_spec(excluded) is None, f"Unexpected core package: {excluded}"

# PostgreSQL driver/pgvector core contract imports cleanly without provisioning a DB.
assert hasattr(psycopg, "connect")
assert pgvector is not None

# Valid and invalid model boundary checks.
csv_rec = ClinicalTrialCSVRecord(**{"NCT Number": "NCT12345678", "Study Title": "Wheel Smoke"})
assert csv_rec.nct_number == "NCT12345678"
try:
    ClinicalTrialCSVRecord(**{"NCT Number": "INVALID123", "Study Title": "Bad"})
except ValidationError:
    pass
else:
    raise AssertionError("Expected ValidationError for invalid NCT Number")

json_rec = ClinicalTrialJSONRecord(
    **{"protocolSection": {"identificationModule": {"nctId": "NCT12345678", "briefTitle": "Smoke"}}}
)
assert json_rec.nct_id == "NCT12345678"

# Hybrid retrieval contract.
hits = hybrid_retrieve(
    [
        {
            "document_chunk_id": 1,
            "nct_id": "NCT12345678",
            "chunk_text": "EGFR mutation NSCLC eligibility",
            "country": "US",
            "embedding": [1.0, 0.0],
            "source_snapshot_id": "snap-1",
            "source_content_sha256": "abc",
        }
    ],
    HybridRetrievalQuery(
        query_text="EGFR mutation",
        query_embedding=[1.0, 0.0],
        metadata_filters={"country": "US"},
        top_k=1,
    ),
)
assert len(hits) == 1 and hits[0]["nct_id"] == "NCT12345678"

with tempfile.TemporaryDirectory(prefix="clintrai-wheel-run-") as work:
    work_path = Path(work)

    # Polars harmonization & schema contract.
    csv_path = work_path / "empty.csv"
    csv_path.write_text("NCT Number\\n", encoding="utf-8")
    frame, stats = harmonize_data(
        csv_path,
        work_path,
        {"overlap": set(), "json_only": set(), "csv_only": set()},
        DeduplicationStrategy.JSON_PRIORITY,
    )
    assert frame.is_empty() and frame.columns == list(OUTPUT_SCHEMA)
    assert stats["output_records"] == 0

    # Document provenance intact + corrupted control.
    raw_dir = work_path / "raw_artifacts"
    payload = b"%PDF-1.7 wheel integrity check"
    artifact_path, digest = _persist_raw_artifact(raw_dir, payload, "protocol.pdf")
    assert digest == hashlib.sha256(payload).hexdigest()
    artifact_path.write_bytes(b"corrupted")
    try:
        _persist_raw_artifact(raw_dir, payload, "protocol.pdf")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Expected integrity error on corrupted artifact")

    # DuckDB analytics marts export contract.
    canonical_dir = work_path / "canonical"
    canonical_dir.mkdir()
    for name in ("trial", "arm", "endpoint", "site", "publication"):
        pl.DataFrame({"id": [1], "label": [name]}).write_parquet(canonical_dir / f"{name}.parquet")
    marts_out = work_path / "marts"
    mart_results = export_analytics_marts(
        canonical_dir=canonical_dir,
        output_dir=marts_out,
        source_snapshot_id="snap-wheel",
        benchmark_runs=1,
    )
    assert mart_results["trial_fact"]["row_count"] == 1
    assert (marts_out / "mart_lineage_map.json").is_file()

# Local structured logging redaction check (URI, query token, Bearer, template, traceback).
buf = io.StringIO()
configure_logging(LoggingSettings(level="INFO", json_output=True), sink=buf)
logger.info(
    "url=https://u:wheel-secret@localhost:5432/db?token=wheel-qtok Authorization: Bearer wheel-jwt",
    event="wheel_ok",
    password="wheel-pw",
)
raw_log = buf.getvalue()
for leaked in ("wheel-secret", "wheel-qtok", "wheel-jwt", "wheel-pw"):
    assert leaked not in raw_log, f"Leaked {leaked}"
assert json.loads(raw_log)["record"]["extra"]["password"] == REDACTED_VALUE
assert ProcessingSettings().max_concurrent_downloads == 10
assert "secret-db" not in repr(DatabaseSettings(password="secret-db"))

print(f"WHEEL_QUALIFIED {pkg_file}")
"""


def _run(argv: list[str], *, cwd: Path) -> None:
    print("+", " ".join(argv), flush=True)
    subprocess.run(argv, cwd=cwd, check=True)


def verify_wheel(wheel_path: Path | None = None) -> None:
    with tempfile.TemporaryDirectory(prefix="clintrai-wheel-verify-") as tmp:
        tmp_path = Path(tmp)
        dist_dir = tmp_path / "dist"
        if wheel_path is None:
            _run(
                ["uv", "build", "--wheel", "--out-dir", str(dist_dir)],
                cwd=REPO_ROOT,
            )
            wheels = sorted(dist_dir.glob("clintrai-*.whl"))
            if len(wheels) != 1:
                raise RuntimeError(f"Expected 1 built wheel, found {wheels}")
            target_wheel = wheels[0]
        else:
            target_wheel = wheel_path.resolve()

        req_file = tmp_path / "requirements-core.txt"
        _run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--format",
                "requirements-txt",
                "--output-file",
                str(req_file),
            ],
            cwd=REPO_ROOT,
        )

        venv_dir = tmp_path / "venv"
        _run(["uv", "venv", "--python", "3.12.16", str(venv_dir)], cwd=tmp_path)
        venv_python = venv_dir / "bin" / "python"

        _run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_python),
                "--require-hashes",
                "-r",
                str(req_file),
            ],
            cwd=tmp_path,
        )
        _run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_python),
                "--no-deps",
                str(target_wheel),
            ],
            cwd=tmp_path,
        )

        smoke_path = tmp_path / "wheel_smoke.py"
        smoke_path.write_text(_WHEEL_SMOKE_CODE.lstrip(), encoding="utf-8")
        _run(
            [str(venv_python), "-I", str(smoke_path), str(REPO_ROOT)],
            cwd=tmp_path,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and qualify the clintrAI wheel outside the repository checkout."
    )
    parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Optional pre-built wheel path to qualify instead of building a fresh wheel.",
    )
    args = parser.parse_args(argv)
    verify_wheel(args.wheel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
