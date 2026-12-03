"""Tests for local structured diagnostic logging and validated settings."""

from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING, Any, NoReturn

import httpx
from loguru import logger
import polars as pl
from pydantic import ValidationError
import pytest

from clintrai.config import (
    DatabaseSettings,
    LoggingSettings,
    ProcessingSettings,
    create_test_settings,
)
from clintrai.logging import REDACTED_VALUE, configure_logging, diagnostic_context
from clintrai.models.types import DeduplicationStrategy, HarmonizedFieldName
from clintrai.processing import documents as documents_module

if TYPE_CHECKING:
    from pathlib import Path


def _parse_json_lines(buffer: io.StringIO) -> list[dict[str, Any]]:
    raw_lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in raw_lines]


def _assert_event_present(
    records: list[dict[str, Any]],
    *,
    event: str,
    level: str,
) -> dict[str, Any]:
    for entry in records:
        record = entry["record"]
        if (
            isinstance(record, dict)
            and record["extra"].get("event") == event
            and record["level"]["name"] == level
        ):
            return record
    raise AssertionError(
        f"Missing expected diagnostic event {event!r} at level {level!r}"
    )


def test_configure_logging_emits_single_redacted_local_json_event() -> None:
    """Repeated configuration must not duplicate handlers and must redact secrets."""
    buffer = io.StringIO()
    settings = LoggingSettings(level="INFO", json_output=True)

    configure_logging(settings, sink=buffer)
    configure_logging(settings, sink=buffer)

    with diagnostic_context(
        run_id="run-001",
        api_key="super-secret-key",
        db_url="postgresql://clintrai:topsecret@localhost:5432/clintrai",
    ):
        logger.info(
            "Connected using postgresql://clintrai:topsecret@localhost:5432/clintrai",
            event="pipeline_diagnostic",
            password="plain-password",
            nested={"token": "bearer-xyz", "safe_count": 3},
        )

    records = _parse_json_lines(buffer)
    assert len(records) == 1
    record = _assert_event_present(records, event="pipeline_diagnostic", level="INFO")
    assert record["extra"]["run_id"] == "run-001"
    assert record["extra"]["api_key"] == REDACTED_VALUE
    assert record["extra"]["password"] == REDACTED_VALUE
    assert record["extra"]["nested"]["token"] == REDACTED_VALUE
    assert record["extra"]["nested"]["safe_count"] == 3
    assert "topsecret" not in buffer.getvalue()
    assert "plain-password" not in buffer.getvalue()
    assert "super-secret-key" not in buffer.getvalue()
    assert "bearer-xyz" not in buffer.getvalue()


def test_diagnostic_context_isolates_fields_after_exit() -> None:
    """Scoped context fields must not leak into subsequent events."""
    buffer = io.StringIO()
    configure_logging(LoggingSettings(level="INFO", json_output=True), sink=buffer)

    with diagnostic_context(snapshot_id="snap-scoped"):
        logger.info("inside", event="scoped_inside")
    logger.info("outside", event="scoped_outside")

    records = _parse_json_lines(buffer)
    assert len(records) == 2
    inside = _assert_event_present(records, event="scoped_inside", level="INFO")
    outside = _assert_event_present(records, event="scoped_outside", level="INFO")
    assert inside["extra"]["snapshot_id"] == "snap-scoped"
    assert "snapshot_id" not in outside["extra"]


@pytest.mark.asyncio
async def test_document_download_failures_emit_structured_events_with_negative_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consequential download and snapshot failures must emit structured diagnostic events."""
    buffer = io.StringIO()
    configure_logging(LoggingSettings(level="INFO", json_output=True), sink=buffer)

    harmonized_df = pl.DataFrame(
        {
            HarmonizedFieldName.NCT_ID.value: ["NCT00001001"],
            HarmonizedFieldName.DOCUMENT_URLS.value: [
                ["Protocol, https://example.com/failing.pdf"],
            ],
        }
    )

    def _failing_client_factory() -> httpx.AsyncClient:
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(503, text="unavailable")
        )
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(
        documents_module, "create_httpx_client", _failing_client_factory
    )

    records_out, stats = await documents_module.process_document_downloads(
        harmonized_df=harmonized_df,
        output_dir=tmp_path,
        snapshot_id="snapshot-http-error",
    )

    assert stats["failed"] == 1
    assert records_out[0]["status"] == "failed"

    parsed = _parse_json_lines(buffer)
    failure_record = _assert_event_present(
        parsed, event="document_download_http_error", level="WARNING"
    )
    assert failure_record["extra"]["status_code"] == 503
    assert failure_record["extra"]["snapshot_id"] == "snapshot-http-error"

    # Negative control: our verifier must fail when a required failure event is absent.
    with pytest.raises(AssertionError, match="Missing expected diagnostic event"):
        _assert_event_present(parsed, event="document_snapshot_failed", level="ERROR")

    # Now exercise an unexpected snapshot failure and verify the ERROR event fires.
    def _raise_failure(*_args: object, **_kwargs: object) -> NoReturn:
        raise RuntimeError("boom-extraction")

    monkeypatch.setattr(documents_module, "extract_document_info", _raise_failure)
    with pytest.raises(RuntimeError, match="boom-extraction"):
        await documents_module.process_document_downloads(
            harmonized_df=harmonized_df,
            output_dir=tmp_path,
            snapshot_id="snapshot-unexpected-error",
        )

    parsed_after = _parse_json_lines(buffer)
    snapshot_err = _assert_event_present(
        parsed_after, event="document_snapshot_failed", level="ERROR"
    )
    assert snapshot_err["extra"]["snapshot_id"] == "snapshot-unexpected-error"
    assert snapshot_err["extra"]["error_type"] == "RuntimeError"


def test_settings_validation_secret_masking_and_env_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings should enforce bounds, mask secrets, and honor CLINTRAI_* env vars."""
    monkeypatch.setenv("CLINTRAI_PROCESSING_MAX_CONCURRENT_DOWNLOADS", "12")
    monkeypatch.setenv("CLINTRAI_PROCESSING_MAX_DOCUMENT_SIZE_MB", "75")
    monkeypatch.setenv("CLINTRAI_PROCESSING_DEDUP_STRATEGY", "csv_priority")

    processing = ProcessingSettings()
    assert processing.max_concurrent_downloads == 12
    assert processing.max_document_size_mb == 75
    assert processing.dedup_strategy == DeduplicationStrategy.CSV_PRIORITY

    with pytest.raises(ValidationError):
        ProcessingSettings(max_concurrent_downloads=0)

    db = DatabaseSettings(password="very-secret-pw")
    assert "very-secret-pw" not in repr(db)
    assert db.password.get_secret_value() == "very-secret-pw"

    test_cfg = create_test_settings(environment="ci-test")
    assert test_cfg.environment == "ci-test"
    assert not test_cfg.is_production
