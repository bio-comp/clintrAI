"""Local-only structured diagnostic logging configuration for clintrAI.

Supported protection boundary:
- Redacts recognized sensitive structured keys (`password`, `passwd`, `secret`,
  `token`, `api_key`, `apikey`, `authorization`, `credential`, `session`,
  `signature`, `sig`).
- Redacts credential-bearing URI userinfo (`scheme://user:secret@host`),
  recognized sensitive URL query parameters (`?token=...`, `&api_key=...`, etc.),
  HTTP `Authorization: Bearer/Basic ...` and standalone `Bearer <token>` values,
  and free-form `key=value` / `key: value` credential assignments across
  messages, templates, structured fields, exception values, and rendered
  tracebacks in both JSON and text sinks.
- Does not claim universal detection of arbitrary unlabeled secrets or opaque
  high-entropy strings outside these recognized patterns.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import re
import sys
import traceback
from typing import TYPE_CHECKING, Any, TextIO
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
    "session",
    "signature",
)

_SENSITIVE_QUERY_EXACT = frozenset({"key", "sig", "auth"})

_CREDENTIAL_URI_PATTERN = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<user>[^:/@\s]+):(?P<secret>[^@\s]+)@"
)

_URL_QUERY_SECRET_PATTERN = re.compile(
    r"(?P<prefix>[?&][^=&\s\"']*?(?:token|api[_-]?key|apikey|password|passwd|secret|"
    r"authorization|auth|credential|signature|sig|session|(?<![A-Za-z0-9_])key)"
    r"[^=&\s\"']*=)(?P<value>[^&#\s\"']+)",
    re.IGNORECASE,
)

_AUTH_HEADER_PATTERN = re.compile(
    r"(?P<prefix>(?:authorization\s*[:=]\s*)?(?:bearer|basic)\s+)(?P<value>[^\s\"',;]+)",
    re.IGNORECASE,
)

_FREEFORM_SECRET_PATTERN = re.compile(
    r"(?P<prefix>\b(?:password|passwd|secret|client_secret|api[_-]?key|apikey|"
    r"access_token|refresh_token|auth_token|token|authorization|credential)\b"
    r"\s*(?:=|:)\s*)(?P<quote>['\"]?)(?P<value>[^\s'\",;&}]+)(?P=quote)",
    re.IGNORECASE,
)

_MANAGED_HANDLER_IDS: list[int] = []


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_QUERY_EXACT or any(
        fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS
    )


def redact_url(url: str) -> str:
    """Redact userinfo passwords and sensitive query parameters in a URL."""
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
        rf"\g<scheme>\g<user>:{REDACTED_VALUE}@",
        value,
    )
    redacted = _URL_QUERY_SECRET_PATTERN.sub(
        rf"\g<prefix>{REDACTED_VALUE}",
        redacted,
    )
    redacted = _AUTH_HEADER_PATTERN.sub(
        rf"\g<prefix>{REDACTED_VALUE}",
        redacted,
    )
    redacted = _FREEFORM_SECRET_PATTERN.sub(
        rf"\g<prefix>\g<quote>{REDACTED_VALUE}\g<quote>",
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
    return value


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


def _render_json_line(record: dict[str, Any]) -> str:
    """Serialize a Loguru record into a safe, redacted JSON line."""
    exc_payload = _format_redacted_exception(record.get("exception"))
    message = redact_text(str(record["message"]))
    template = redact_text(str(record.get("template", message)))
    extra = redact_value(dict(record.get("extra", {})))
    level = record["level"]
    file_info = record["file"]
    time_obj = record["time"]

    text_line = (
        f"{time_obj.strftime('%Y-%m-%d %H:%M:%S')} | {level.name} | "
        f"{record['name']}:{record['function']}:{record['line']} | {message}\n"
    )
    if exc_payload is not None and exc_payload["traceback"]:
        text_line += exc_payload["traceback"]

    envelope = {
        "text": redact_text(text_line),
        "record": {
            "time": {
                "repr": time_obj.isoformat(),
                "timestamp": time_obj.timestamp(),
            },
            "level": {"name": level.name, "no": level.no},
            "name": record["name"],
            "module": record["module"],
            "function": record["function"],
            "line": record["line"],
            "file": {"name": file_info.name, "path": file_info.path},
            "message": message,
            "template": template,
            "extra": extra,
            "exception": exc_payload,
        },
    }
    return redact_text(json.dumps(envelope, default=str)) + "\n"


def _render_text_line(record: dict[str, Any]) -> str:
    """Format a Loguru record into a safe, redacted plain-text line."""
    time_obj = record["time"]
    level = record["level"]
    message = redact_text(str(record["message"]))
    line = (
        f"{time_obj.strftime('%Y-%m-%d %H:%M:%S')} | {level.name} | "
        f"{record['name']}:{record['function']}:{record['line']} | {message}\n"
    )
    exc_payload = _format_redacted_exception(record.get("exception"))
    if exc_payload is not None and exc_payload["traceback"]:
        line += exc_payload["traceback"]
    return redact_text(line)


def _make_safe_sink(
    target_sink: TextIO | Callable[[Any], None],
    *,
    json_output: bool,
) -> Callable[[Any], None]:
    """Wrap a local sink so both text and JSON output are fully redacted."""

    def _write(message: Any) -> None:
        record: dict[str, Any] = message.record
        rendered = (
            _render_json_line(record) if json_output else _render_text_line(record)
        )
        if callable(target_sink):
            target_sink(rendered)
        else:
            target_sink.write(rendered)

    return _write


def _remove_managed_handlers(*, remove_default: bool) -> None:
    """Remove only clintrAI-managed handlers (and optionally Loguru default ID 0)."""
    for handler_id in list(_MANAGED_HANDLER_IDS):
        with suppress(ValueError):
            logger.remove(handler_id)
    _MANAGED_HANDLER_IDS.clear()

    if remove_default:
        with suppress(ValueError):
            logger.remove(0)


def configure_logging(
    logging_settings: LoggingSettings | None = None,
    *,
    sink: TextIO | Callable[[Any], None] | None = None,
    remove_default: bool = True,
) -> list[int]:
    """Configure local-only Loguru sinks with redaction and duplicate prevention.

    Removes only previously clintrAI-managed handlers (and Loguru's initial
    default stderr handler 0 when `remove_default=True`) so unrelated consumer
    handlers are preserved while repeated configuration calls never duplicate
    events and never enable external telemetry export.
    """
    cfg = logging_settings or LoggingSettings()
    _remove_managed_handlers(remove_default=remove_default)
    logger.configure(patcher=_redacting_patcher)

    target_sink: TextIO | Callable[[Any], None] = (
        sink if sink is not None else sys.stderr
    )
    handler_ids: list[int] = [
        logger.add(
            _make_safe_sink(target_sink, json_output=cfg.json_output),
            level=cfg.level,
            format="{message}",
            backtrace=False,
            diagnose=False,
            catch=False,
        )
    ]

    if cfg.file_path is not None and sink is None:
        cfg.file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path = cfg.file_path

        def _file_sink(rendered: str) -> None:
            with file_path.open("a", encoding="utf-8") as handle:
                handle.write(rendered)

        handler_ids.append(
            logger.add(
                _make_safe_sink(_file_sink, json_output=cfg.json_output),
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
