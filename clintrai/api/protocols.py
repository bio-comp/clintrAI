"""Protocol definitions for dependency injection."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping


class HTTPResponseProtocol(Protocol):
    """Minimal response interface shared by httpx and curl_cffi responses."""

    status_code: int

    @property
    def text(self) -> str:
        """Decoded response body text."""
        ...

    def json(self) -> Any:
        """Parse response body as JSON."""
        ...


class HTTPClientProtocol(Protocol):
    """Protocol for HTTP client implementations."""

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HTTPResponseProtocol:
        """Make GET request."""
        ...

    async def close(self) -> None:
        """Close the client and clean up resources."""
        ...
