"""Local-only structured diagnostic logging configuration for clintrAI.

Supported protection boundary:
- Redacts recognized sensitive structured keys (`password`, `passwd`, `secret`,
  `token`, `api_key`, `apikey`, `authorization`, `credential`, `session`,
  `signature`, `sig`).
- Redacts credential-bearing URI userinfo (`scheme://user:secret@host`,
  including passwords containing `@`), recognized sensitive URL query
  parameters (`?token=...`, `&api_key=...`, etc.), HTTP
  `Authorization: Bearer/Basic ...` and standalone `Bearer <token>` values,
  and free-form quoted (including whitespace-bearing) or unquoted
  `key=value` / `key: value` credential assignments across messages,
  templates, structured fields, exception values, and rendered tracebacks in
  both JSON and text sinks.
- Sanitizes structured fields before JSON serialization so every emitted JSON
  line remains valid JSON.
- Honors `LoggingSettings.format`, `max_file_size`, and `backup_count`, and
  isolates sink failures via a safe local fallback warning so diagnostic sink
  errors do not break application outcomes or mask application exceptions.
- Does not claim universal detection of arbitrary unlabeled secrets or opaque
  high-entropy strings outside these recognized patterns.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import re
import sys
import threading
import traceback
from typing import TYPE_CHECKING, Any, TextIO
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from loguru import logger

from clintrai.config import LoggingSettings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

REDACTED_VALUE = "[REDACTED]"

_DEFAULT_TEXT_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss} | {level} | {name}:{function}:{line} | {message}"
)

_SENSITIVE_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "session",
    "signature",
)

_SENSITIVE_QUERY_EXACT = frozenset({"key", "sig", "auth"})

_CREDENTIAL_URI_PATTERN = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)"
    r"(?P<user>[^:/@\s\"'<>]+):"
    r"(?P<secret>[^\s\"'<>/?#]+)@"
    r"(?P<host>[^/@\s\"'<>?#]+)"
)

_URL_QUERY_SECRET_PATTERN = re.compile(
    r"(?P<prefix>[?&][^=&\s\"']*?(?:token|api[_-]?key|apikey|password|passwd|secret|"
    r"authorization|auth|credential|signature|sig|session|(?<![A-Za-z0-9_])key)"
    r"[^=&\s\"']*=)(?P<value>[^&#\s\"']+)",
    re.IGNORECASE,
)

_AUTH_HEADER_PATTERN = re.compile(
    r"(?P<prefix>(?:authorization\s*[:=]\s*)?(?:bearer|basic)\s+)"
    r"(?:(?P<quote>['\"])(?P<qvalue>(?:\\.|[^\"'\\\r\n])+)(?P=quote)"
    r"|(?P<value>[^\s\"',;]+))",
    re.IGNORECASE,
)

_FREEFORM_KEYS = (
    r"\b(?:password|passwd|secret|client_secret|api[_-]?key|apikey|"
    r"access_token|refresh_token|auth_token|token|authorization|credential)\b"
)

_DOUBLE_QUOTED_SECRET_PATTERN = re.compile(
    rf"(?P<prefix>{_FREEFORM_KEYS}\s*(?:=|:)\s*)\"(?P<value>(?:\\.|[^\"\\\r\n])+)\"",
    re.IGNORECASE,
)

_SINGLE_QUOTED_SECRET_PATTERN = re.compile(
    rf"(?P<prefix>{_FREEFORM_KEYS}\s*(?:=|:)\s*)'(?P<value>(?:\\.|[^'\\\r\n])+)'",
    re.IGNORECASE,
)

_ESCAPED_DOUBLE_QUOTED_SECRET_PATTERN = re.compile(
    rf"(?P<prefix>{_FREEFORM_KEYS}\s*(?:=|:)\s*)\\\"(?P<value>(?:(?!\\\")[^\r\n])+)\\\"",
    re.IGNORECASE,
)

_UNQUOTED_SECRET_PATTERN = re.compile(
    rf"(?P<prefix>{_FREEFORM_KEYS}\s*(?:=|:)\s*)"
    r"(?!\[REDACTED\]|(?:bearer|basic)\b)(?P<value>[^\s'\",;&}\]\)]+)",
    re.IGNORECASE,
)

_BYTE_SIZE_PATTERN = re.compile(
    r"^\s*(?P<amount>\d+(?:\.\d+)?)\s*(?P<unit>[kmgt]?i?b|b)?\s*$",
    re.IGNORECASE,
)

_UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "b": 1,
    "kb": 1_000,
    "kib": 1_024,
    "mb": 1_000_000,
    "mib": 1_048_576,
    "gb": 1_000_000_000,
    "gib": 1_073_741_824,
    "tb": 1_000_000_000_000,
    "tib": 1_099_511_627_776,
}

_MANAGED_HANDLER_IDS: list[int] = []
_MANAGED_FILE_SINKS: list[_RotatingFileSink] = []


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_QUERY_EXACT or any(
        fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS
    )


def _replace_auth_match(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    quote = match.group("quote")
    if quote is not None:
        return f"{prefix}{quote}{REDACTED_VALUE}{quote}"
    return f"{prefix}{REDACTED_VALUE}"


def parse_byte_size(spec: str) -> int:
    """Parse a human-readable byte size string (e.g. '100 B', '10MB', '1 KiB')."""
    match = _BYTE_SIZE_PATTERN.match(spec)
    if match is None:
        raise ValueError(f"Invalid max_file_size specification: {spec!r}")
    amount = float(match.group("amount"))
    unit = (match.group("unit") or "").lower()
    multiplier = _UNIT_MULTIPLIERS.get(unit)
    if multiplier is None:
        raise ValueError(f"Unsupported size unit in max_file_size: {spec!r}")
    total_bytes = int(amount * multiplier)
    if total_bytes < 1:
        raise ValueError(f"max_file_size must be at least 1 byte, got {spec!r}")
    return total_bytes


def redact_url(url: str) -> str:
    """Redact userinfo passwords (including `@` in passwords) and sensitive query params."""
    parts = urlsplit(url)
    if not parts.scheme and not parts.netloc:
        return redact_text(url)

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostpart = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, _secret = userinfo.split(":", 1)
            netloc = f"{user}:{REDACTED_VALUE}@{hostpart}"
        else:
            netloc = f"{REDACTED_VALUE}@{hostpart}"

    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        sanitized_pairs = [
            (k, REDACTED_VALUE if _is_sensitive_key(k) else redact_text(v))
            for k, v in pairs
        ]
        query = urlencode(sanitized_pairs, safe="[]")

    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def redact_text(value: str) -> str:
    """Redact recognized credential patterns from free-form diagnostic strings."""
    redacted = _CREDENTIAL_URI_PATTERN.sub(
        rf"\g<scheme>\g<user>:{REDACTED_VALUE}@\g<host>",
        value,
    )
    redacted = _URL_QUERY_SECRET_PATTERN.sub(
        rf"\g<prefix>{REDACTED_VALUE}",
        redacted,
    )
    redacted = _AUTH_HEADER_PATTERN.sub(_replace_auth_match, redacted)
    redacted = _ESCAPED_DOUBLE_QUOTED_SECRET_PATTERN.sub(
        rf"\g<prefix>\"{REDACTED_VALUE}\"",
        redacted,
    )
    redacted = _DOUBLE_QUOTED_SECRET_PATTERN.sub(
        rf'\g<prefix>"{REDACTED_VALUE}"',
        redacted,
    )
    redacted = _SINGLE_QUOTED_SECRET_PATTERN.sub(
        rf"\g<prefix>'{REDACTED_VALUE}'",
        redacted,
    )
    redacted = _UNQUOTED_SECRET_PATTERN.sub(
        rf"\g<prefix>{REDACTED_VALUE}",
        redacted,
    )
    return redacted


def redact_value(value: Any) -> Any:
    """Recursively redact sensitive keys and credential patterns in structured payloads."""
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
    if isinstance(value, set):
        return [redact_value(item) for item in sorted(value, key=str)]
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact_text(str(value))


def _format_redacted_exception(exc: Any) -> dict[str, str | None] | None:
    """Render an exception tuple into redacted type, message, and traceback text."""
    if exc is None:
        return None
    exc_type = getattr(exc, "type", None)
    exc_value = getattr(exc, "value", None)
    exc_tb = getattr(exc, "traceback", None)
    if exc_type is None and exc_value is None:
        return None
    rendered = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    return {
        "type": exc_type.__name__ if exc_type is not None else None,
        "value": redact_text(str(exc_value)) if exc_value is not None else None,
        "traceback": redact_text(rendered),
    }


def _redacting_patcher(record: Any) -> None:
    """Loguru record patcher that scrubs sensitive values before formatting."""
    record["message"] = redact_text(str(record["message"]))
    if "template" in record:
        record["template"] = redact_text(str(record["template"]))
    extra: dict[str, Any] = record["extra"]
    for key in list(extra):
        if _is_sensitive_key(key):
            extra[key] = REDACTED_VALUE
        else:
            extra[key] = redact_value(extra[key])


def _format_extra_fields(extra: Mapping[str, Any]) -> str:
    """Format sanitized structured fields concisely for plain-text sinks."""
    if not extra:
        return ""
    ordered_keys = sorted(extra.keys(), key=lambda key: (key != "event", key))
    parts: list[str] = []
    for key in ordered_keys:
        val = extra[key]
        if isinstance(val, dict | list):
            rendered_val = json.dumps(val, default=str, sort_keys=True)
        else:
            rendered_val = str(val)
        parts.append(f"{key}={rendered_val}")
    return " ".join(parts)


def _render_text_line(record: Mapping[str, Any], text_format: str) -> str:
    """Format a Loguru record using configured text format with redaction and context."""
    message = redact_text(str(record["message"]))
    extra: dict[str, Any] = redact_value(dict(record.get("extra", {})))
    exc_payload = _format_redacted_exception(record.get("exception"))
    exc_text = (
        exc_payload["traceback"]
        if exc_payload is not None and exc_payload["traceback"]
        else ""
    )

    safe_record = dict(record)
    safe_record["message"] = message
    safe_record["extra"] = extra
    safe_record["exception"] = exc_text

    fmt_template = text_format.rstrip("\n") or _DEFAULT_TEXT_FORMAT
    try:
        rendered = fmt_template.format_map(safe_record)
    except (KeyError, ValueError, IndexError):
        rendered = _DEFAULT_TEXT_FORMAT.format_map(safe_record)

    if extra and "{extra" not in fmt_template:
        rendered = f"{rendered} | {_format_extra_fields(extra)}"

    if not rendered.endswith("\n"):
        rendered += "\n"

    if exc_text and "{exception" not in fmt_template:
        rendered += exc_text

    return redact_text(rendered)


def _render_json_line(record: Mapping[str, Any], text_format: str) -> str:
    """Serialize a Loguru record into a valid JSON line after sanitizing all fields."""
    exc_payload = _format_redacted_exception(record.get("exception"))
    message = redact_text(str(record["message"]))
    template = redact_text(str(record.get("template", message)))
    extra = redact_value(dict(record.get("extra", {})))
    level = record["level"]
    file_info = record["file"]
    time_obj = record["time"]

    envelope = {
        "text": _render_text_line(record, text_format),
        "record": {
            "time": {
                "repr": time_obj.isoformat(),
                "timestamp": time_obj.timestamp(),
            },
            "level": {"name": str(level.name), "no": int(level.no)},
            "name": redact_text(str(record["name"])),
            "module": redact_text(str(record["module"])),
            "function": redact_text(str(record["function"])),
            "line": int(record["line"]),
            "file": {
                "name": redact_text(str(file_info.name)),
                "path": redact_text(str(file_info.path)),
            },
            "message": message,
            "template": template,
            "extra": extra,
            "exception": exc_payload,
        },
    }
    return json.dumps(envelope, default=lambda obj: redact_text(str(obj))) + "\n"


def _write_raw(target: TextIO | Callable[[str], Any], payload: str) -> None:
    if callable(target):
        target(payload)
    else:
        target.write(payload)
        if hasattr(target, "flush"):
            target.flush()


def _emit_sink_failure_notice(
    *,
    event: str,
    error: Exception,
    json_output: bool,
    fallback_sink: TextIO | Callable[[str], Any],
    file_path: Path | None = None,
) -> None:
    """Emit a safe redacted local fallback notice when an owned sink fails."""
    safe_error = redact_text(str(error))
    details: dict[str, Any] = {
        "event": event,
        "error_type": type(error).__name__,
        "error": safe_error,
    }
    if file_path is not None:
        details["file_path"] = redact_text(str(file_path))

    if json_output:
        payload = (
            json.dumps(
                {
                    "text": f"WARNING | clintrai.logging | {event}: {safe_error}\n",
                    "record": {
                        "level": {"name": "WARNING", "no": 30},
                        "name": "clintrai.logging",
                        "message": f"{event}: {safe_error}",
                        "extra": details,
                        "exception": None,
                    },
                },
                default=str,
            )
            + "\n"
        )
    else:
        payload = (
            f"WARNING | clintrai.logging | {event}: {safe_error} | "
            f"{_format_extra_fields(details)}\n"
        )

    with suppress(Exception):
        _write_raw(fallback_sink, payload)


class _RotatingFileSink:
    """Bounded local rotating file sink honoring max_file_size and backup_count."""

    def __init__(self, file_path: Path, *, max_bytes: int, backup_count: int) -> None:
        self.file_path = file_path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._lock = threading.Lock()
        self._closed = False

        # Validate destination eagerly so unavailable paths fail at configuration time.
        if file_path.exists() and file_path.is_dir():
            raise IsADirectoryError(f"Log file path is a directory: {file_path}")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with file_path.open("a", encoding="utf-8"):
            pass

    def _rotate_locked(self) -> None:
        if self.backup_count == 0:
            with self.file_path.open("w", encoding="utf-8"):
                pass
            return

        oldest = self._backup_path(self.backup_count)
        if oldest.exists():
            oldest.unlink()

        for idx in range(self.backup_count - 1, 0, -1):
            src = self._backup_path(idx)
            if src.exists():
                src.replace(self._backup_path(idx + 1))

        if self.file_path.exists():
            self.file_path.replace(self._backup_path(1))

    def _backup_path(self, index: int) -> Path:
        return self.file_path.with_name(f"{self.file_path.name}.{index}")

    def write(self, rendered: str) -> None:
        encoded = rendered.encode("utf-8")
        with self._lock:
            if self._closed:
                return
            current_size = (
                self.file_path.stat().st_size if self.file_path.exists() else 0
            )
            if current_size > 0 and current_size + len(encoded) > self.max_bytes:
                self._rotate_locked()
            with self.file_path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()

    def close(self) -> None:
        with self._lock:
            self._closed = True


def _make_safe_sink(
    target_sink: TextIO | Callable[[str], Any] | _RotatingFileSink,
    *,
    text_format: str,
    json_output: bool,
    fallback_sink: TextIO | Callable[[str], Any],
    file_path: Path | None = None,
) -> Callable[[Any], None]:
    """Wrap a local sink so text/JSON output is redacted and sink errors are isolated."""

    def _write(message: Any) -> None:
        record: dict[str, Any] = message.record
        rendered = (
            _render_json_line(record, text_format)
            if json_output
            else _render_text_line(record, text_format)
        )
        try:
            if isinstance(target_sink, _RotatingFileSink):
                target_sink.write(rendered)
            else:
                _write_raw(target_sink, rendered)
        except Exception as exc:
            notice_sink: TextIO | Callable[[str], Any] = (
                sys.stderr if fallback_sink is target_sink else fallback_sink
            )
            _emit_sink_failure_notice(
                event="logging_sink_failed",
                error=exc,
                json_output=json_output,
                fallback_sink=notice_sink,
                file_path=file_path,
            )

    return _write


def _remove_managed_handlers(*, remove_default: bool) -> None:
    """Remove only clintrAI-managed handlers (and optionally Loguru default ID 0)."""
    for handler_id in list(_MANAGED_HANDLER_IDS):
        with suppress(ValueError):
            logger.remove(handler_id)
    _MANAGED_HANDLER_IDS.clear()

    for file_sink in list(_MANAGED_FILE_SINKS):
        file_sink.close()
    _MANAGED_FILE_SINKS.clear()

    if remove_default:
        with suppress(ValueError):
            logger.remove(0)


def configure_logging(
    logging_settings: LoggingSettings | None = None,
    *,
    sink: TextIO | Callable[[Any], None] | None = None,
    remove_default: bool = True,
) -> list[int]:
    """Configure local-only Loguru sinks with redaction, rotation, and sink isolation.

    Removes only previously clintrAI-managed handlers (and Loguru's initial
    default stderr handler 0 when `remove_default=True`) so unrelated consumer
    handlers are preserved while repeated configuration calls never duplicate
    events and never enable external telemetry export.
    """
    cfg = logging_settings or LoggingSettings()
    _remove_managed_handlers(remove_default=remove_default)
    logger.configure(patcher=_redacting_patcher)

    target_sink: TextIO | Callable[[str], Any] = (
        sink if sink is not None else sys.stderr
    )
    handler_ids: list[int] = [
        logger.add(
            _make_safe_sink(
                target_sink,
                text_format=cfg.format,
                json_output=cfg.json_output,
                fallback_sink=sys.stderr,
            ),
            level=cfg.level,
            format="{message}",
            backtrace=False,
            diagnose=False,
            catch=False,
        )
    ]

    if cfg.file_path is not None:
        try:
            max_bytes = parse_byte_size(cfg.max_file_size)
            rotating_sink = _RotatingFileSink(
                cfg.file_path,
                max_bytes=max_bytes,
                backup_count=cfg.backup_count,
            )
        except (OSError, ValueError) as exc:
            _emit_sink_failure_notice(
                event="logging_file_sink_unavailable",
                error=exc,
                json_output=cfg.json_output,
                fallback_sink=target_sink,
                file_path=cfg.file_path,
            )
        else:
            _MANAGED_FILE_SINKS.append(rotating_sink)
            handler_ids.append(
                logger.add(
                    _make_safe_sink(
                        rotating_sink,
                        text_format=cfg.format,
                        json_output=cfg.json_output,
                        fallback_sink=target_sink,
                        file_path=cfg.file_path,
                    ),
                    level=cfg.level,
                    format="{message}",
                    backtrace=False,
                    diagnose=False,
                    catch=False,
                )
            )

    _MANAGED_HANDLER_IDS.extend(handler_ids)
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
