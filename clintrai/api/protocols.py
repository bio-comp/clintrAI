"""Protocol definitions for dependency injection."""

from collections.abc import Mapping
from typing import Protocol

import httpx


class HTTPClientProtocol(Protocol):
    """Protocol for HTTP client implementations."""

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Make GET request."""
        ...

    async def close(self) -> None:
        """Close the client and clean up resources."""
        ...
