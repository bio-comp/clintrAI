"""Tests for local structured diagnostic logging, redaction, and validated settings."""

from __future__ import annotations

import hashlib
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
from clintrai.logging import (
    REDACTED_VALUE,
    configure_logging,
    diagnostic_context,
    redact_url,
)
from clintrai.models.types import DeduplicationStrategy, HarmonizedFieldName
from clintrai.processing import documents as documents_module
from scripts import export_analytics_marts as marts_cli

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


@pytest.mark.parametrize("json_output", [True, False], ids=["json", "text"])
def test_configure_logging_redacts_urls_freeform_bearer_and_tracebacks(
    json_output: bool,
) -> None:
    """JSON and text sinks must redact URL query tokens, passwords, Bearer headers, and tracebacks."""
    buffer = io.StringIO()
    settings = LoggingSettings(level="INFO", json_output=json_output)

    configure_logging(settings, sink=buffer)
    configure_logging(settings, sink=buffer)

    synthetic_secrets = (
        "synth-uri-secret-1",
        "synth-query-token-2",
        "synth-query-apikey-3",
        "synth-freeform-pw-4",
        "synth-bearer-jwt-5",
        "synth-extra-secret-6",
        "synth-exc-secret-7",
        "synth-exc-query-8",
    )

    with diagnostic_context(
        run_id="run-001",
        api_key="synth-extra-secret-6",
        db_url="postgresql://clintrai:synth-uri-secret-1@localhost:5432/clintrai",
    ):
        logger.info(
            "GET https://example.com/doc.pdf?token=synth-query-token-2&api_key=synth-query-apikey-3&page=2 "
            "password=synth-freeform-pw-4 Authorization: Bearer synth-bearer-jwt-5",
            event="pipeline_diagnostic",
            password="synth-freeform-pw-4",
            nested={"token": "synth-bearer-jwt-5", "safe_count": 3},
        )
        try:
            raise RuntimeError(
                "Upstream failed Authorization: Bearer synth-exc-secret-7 "
                "for https://example.com/file.pdf?access_token=synth-exc-query-8"
            )
        except RuntimeError:
            logger.exception("Credential-bearing failure", event="credential_error")

    raw_output = buffer.getvalue()
    for secret in synthetic_secrets:
        assert secret not in raw_output, f"Leaked synthetic secret {secret!r}"

    if json_output:
        records = _parse_json_lines(buffer)
        assert len(records) == 2
        info_rec = _assert_event_present(
            records, event="pipeline_diagnostic", level="INFO"
        )
        assert info_rec["extra"]["run_id"] == "run-001"
        assert info_rec["extra"]["api_key"] == REDACTED_VALUE
        assert info_rec["extra"]["password"] == REDACTED_VALUE
        assert info_rec["extra"]["nested"]["token"] == REDACTED_VALUE
        assert info_rec["extra"]["nested"]["safe_count"] == 3
        assert "page=2" in info_rec["message"]

        err_rec = _assert_event_present(
            records, event="credential_error", level="ERROR"
        )
        assert err_rec["exception"]["type"] == "RuntimeError"
        assert REDACTED_VALUE in err_rec["exception"]["value"]
        assert REDACTED_VALUE in err_rec["exception"]["traceback"]
    else:
        assert raw_output.count(" | INFO | ") == 1
        assert raw_output.count(" | ERROR | ") == 1
        assert "page=2" in raw_output
        assert "RuntimeError:" in raw_output
        assert REDACTED_VALUE in raw_output


def test_configure_logging_preserves_unrelated_consumer_handlers() -> None:
    """Configuring clintrAI logging must not remove independent consumer handlers."""
    consumer_messages: list[str] = []
    consumer_id = logger.add(consumer_messages.append, level="INFO", format="{message}")
    try:
        clintrai_buf = io.StringIO()
        configure_logging(
            LoggingSettings(level="INFO", json_output=False), sink=clintrai_buf
        )
        configure_logging(
            LoggingSettings(level="INFO", json_output=False), sink=clintrai_buf
        )
        logger.info("safe-consumer-event", event="consumer_check")
    finally:
        logger.remove(consumer_id)

    assert len(consumer_messages) == 1
    assert "safe-consumer-event" in consumer_messages[0]
    assert clintrai_buf.getvalue().count("safe-consumer-event") == 1


def test_redact_url_preserves_safe_params_and_redacts_secrets() -> None:
    """redact_url should mask userinfo passwords and sensitive query keys only."""
    redacted = redact_url(
        "https://user:pw123@example.com/study.pdf?token=abc&format=pdf&api_key=xyz"
    )
    assert "pw123" not in redacted
    assert "abc" not in redacted
    assert "xyz" not in redacted
    assert "format=pdf" in redacted
    assert "https://user:[REDACTED]@example.com/study.pdf?" in redacted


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
async def test_document_download_redacts_token_url_and_preserves_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mocked HTTP 503 and 200 document paths must not leak URL tokens while preserving provenance."""
    json_buf = io.StringIO()
    configure_logging(LoggingSettings(level="DEBUG", json_output=True), sink=json_buf)

    secret_token = "synth-dl-secret-token-503"
    token_url = f"https://example.com/protocol.pdf?token={secret_token}&version=2"
    harmonized_df = pl.DataFrame(
        {
            HarmonizedFieldName.NCT_ID.value: ["NCT00001001"],
            HarmonizedFieldName.DOCUMENT_URLS.value: [[f"Protocol, {token_url}"]],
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
    # Provenance record preserves exact source URL separately from diagnostic logs.
    assert records_out[0]["url"] == token_url

    raw_json = json_buf.getvalue()
    assert secret_token not in raw_json

    parsed = _parse_json_lines(json_buf)
    failure_record = _assert_event_present(
        parsed, event="document_download_http_error", level="WARNING"
    )
    assert failure_record["extra"]["status_code"] == 503
    assert failure_record["extra"]["snapshot_id"] == "snapshot-http-error"
    assert failure_record["extra"]["nct_id"] == "NCT00001001"
    assert "version=2" in failure_record["extra"]["url"]
    assert REDACTED_VALUE in failure_record["extra"]["url"]

    # Negative control: verifier fails when a required failure event is absent.
    with pytest.raises(AssertionError, match="Missing expected diagnostic event"):
        _assert_event_present(parsed, event="document_snapshot_failed", level="ERROR")

    # Verify success path preserves SHA-256 provenance and emits safe debug/summary events.
    payload = b"%PDF-1.7 verified content"
    text_buf = io.StringIO()
    configure_logging(LoggingSettings(level="DEBUG", json_output=False), sink=text_buf)

    def _ok_client_factory() -> httpx.AsyncClient:
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(200, content=payload)
        )
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(documents_module, "create_httpx_client", _ok_client_factory)
    ok_records, ok_stats = await documents_module.process_document_downloads(
        harmonized_df=harmonized_df,
        output_dir=tmp_path,
        snapshot_id="snapshot-http-ok",
    )
    assert ok_stats["downloaded"] == 1
    assert ok_records[0]["source_content_sha256"] == hashlib.sha256(payload).hexdigest()
    assert ok_records[0]["url"] == token_url
    assert secret_token not in text_buf.getvalue()
    assert "Document download summary" in text_buf.getvalue()

    # Verify unexpected snapshot failure emits ERROR event with redacted message.
    err_buf = io.StringIO()
    configure_logging(LoggingSettings(level="INFO", json_output=True), sink=err_buf)

    def _raise_failure(*_args: object, **_kwargs: object) -> NoReturn:
        raise RuntimeError(f"boom-extraction password={secret_token}")

    monkeypatch.setattr(documents_module, "extract_document_info", _raise_failure)
    with pytest.raises(RuntimeError, match="boom-extraction"):
        await documents_module.process_document_downloads(
            harmonized_df=harmonized_df,
            output_dir=tmp_path,
            snapshot_id="snapshot-unexpected-error",
        )

    assert secret_token not in err_buf.getvalue()
    parsed_after = _parse_json_lines(err_buf)
    snapshot_err = _assert_event_present(
        parsed_after, event="document_snapshot_failed", level="ERROR"
    )
    assert snapshot_err["extra"]["snapshot_id"] == "snapshot-unexpected-error"
    assert snapshot_err["extra"]["error_type"] == "RuntimeError"


def test_export_analytics_marts_cli_configures_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Owned CLI entrypoint should configure logging at execution time."""
    canonical_dir = tmp_path / "canonical"
    canonical_dir.mkdir()
    for name in ("trial", "arm", "endpoint", "site", "publication"):
        pl.DataFrame({"id": [1]}).write_parquet(canonical_dir / f"{name}.parquet")
    output_dir = tmp_path / "marts"

    configured_calls: list[LoggingSettings] = []
    real_configure = configure_logging

    def _spy_configure(
        logging_settings: LoggingSettings | None = None,
        *,
        sink: Any = None,
        remove_default: bool = True,
    ) -> list[int]:
        cfg = logging_settings or LoggingSettings()
        configured_calls.append(cfg)
        return real_configure(
            cfg, sink=sink or io.StringIO(), remove_default=remove_default
        )

    monkeypatch.setattr(marts_cli, "configure_logging", _spy_configure)
    monkeypatch.setattr(
        "sys.argv",
        [
            "export_analytics_marts.py",
            "--canonical-dir",
            str(canonical_dir),
            "--output-dir",
            str(output_dir),
            "--snapshot-id",
            "snap-cli",
            "--benchmark-runs",
            "1",
        ],
    )
    marts_cli.main()
    assert len(configured_calls) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["trial_fact"]["row_count"] == 1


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
