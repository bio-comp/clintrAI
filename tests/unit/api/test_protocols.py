"""Tests for API protocols."""

from collections.abc import Mapping

import httpx
import pytest

from clintrai.api.protocols import HTTPClientProtocol


class MockHTTPClient:
    """Mock HTTP client for testing protocol compliance."""

    def __init__(self) -> None:
        self.last_request: dict[str, object] | None = None
        self.closed = False

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Mock get method recording request arguments."""
        self.last_request = {
            "url": url,
            "params": dict(params) if params is not None else None,
            "headers": dict(headers) if headers is not None else None,
            "timeout": timeout,
        }
        return httpx.Response(200, json={"test": "data"})

    async def close(self) -> None:
        """Mock close method."""
        self.closed = True


@pytest.mark.asyncio
async def test_protocol_compliance() -> None:
    """Test that MockHTTPClient complies with HTTPClientProtocol."""
    client: HTTPClientProtocol = MockHTTPClient()

    assert hasattr(client, "get")
    assert hasattr(client, "close")
    assert callable(client.get)
    assert callable(client.close)

    response = await client.get(
        "studies",
        params={"pageSize": 5},
        headers={"Accept": "application/json"},
        timeout=10.0,
    )
    assert response.status_code == 200
    assert response.json() == {"test": "data"}
    await client.close()


def test_protocol_methods_exist() -> None:
    """Test that protocol defines required methods."""
    assert hasattr(HTTPClientProtocol, "get")
    assert hasattr(HTTPClientProtocol, "close")
