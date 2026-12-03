"""Local-only structured diagnostic logging configuration for clintrAI."""

from __future__ import annotations

from contextlib import contextmanager
import re
import sys
from typing import TYPE_CHECKING, Any, TextIO

from loguru import logger

from clintrai.config import LoggingSettings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

REDACTED_VALUE = "[REDACTED]"

_SENSITIVE_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
)

_CREDENTIAL_URI_PATTERN = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<user>[^:/@\s]+):(?P<secret>[^@\s]+)@"
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_text(value: str) -> str:
    """Redact embedded URI credentials from free-form diagnostic strings."""
    return _CREDENTIAL_URI_PATTERN.sub(
        rf"\g<scheme>\g<user>:{REDACTED_VALUE}@",
        value,
    )


def redact_value(value: Any) -> Any:
    """Recursively redact sensitive keys and URI credentials in structured payloads."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            str(k): REDACTED_VALUE if _is_sensitive_key(str(k)) else redact_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value


def _redacting_patcher(record: Any) -> None:
    """Loguru record patcher that scrubs sensitive values before emission."""
    record["message"] = redact_text(str(record["message"]))
    if "template" in record:
        record["template"] = redact_text(str(record["template"]))
    extra: dict[str, Any] = record["extra"]
    for key in list(extra):
        if _is_sensitive_key(key):
            extra[key] = REDACTED_VALUE
        else:
            extra[key] = redact_value(extra[key])


def configure_logging(
    logging_settings: LoggingSettings | None = None,
    *,
    sink: TextIO | Callable[[Any], None] | None = None,
) -> list[int]:
    """Configure local-only Loguru sinks with redaction and duplicate prevention.

    Removes existing Loguru handlers before adding configured local sink(s),
    ensuring repeated calls never duplicate events and never configure external
    telemetry export.
    """
    cfg = logging_settings or LoggingSettings()
    logger.remove()
    logger.configure(patcher=_redacting_patcher)

    target_sink: TextIO | Callable[[Any], None] = (
        sink if sink is not None else sys.stderr
    )
    handler_ids: list[int] = []
    if cfg.json_output:
        handler_ids.append(
            logger.add(
                target_sink,
                level=cfg.level,
                serialize=True,
                backtrace=False,
                diagnose=False,
            )
        )
    else:
        handler_ids.append(
            logger.add(
                target_sink,
                level=cfg.level,
                format=cfg.format,
                backtrace=False,
                diagnose=False,
            )
        )

    if cfg.file_path is not None and sink is None:
        cfg.file_path.parent.mkdir(parents=True, exist_ok=True)
        handler_ids.append(
            logger.add(
                cfg.file_path,
                level=cfg.level,
                format=cfg.format,
                serialize=cfg.json_output,
                rotation=cfg.max_file_size,
                retention=cfg.backup_count,
                backtrace=False,
                diagnose=False,
            )
        )

    return handler_ids


@contextmanager
def diagnostic_context(**fields: Any) -> Iterator[None]:
    """Bind redacted structured context fields for the duration of an operation."""
    sanitized: Mapping[str, Any] = {
        key: REDACTED_VALUE if _is_sensitive_key(key) else redact_value(val)
        for key, val in fields.items()
    }
    with logger.contextualize(**sanitized):
        yield
