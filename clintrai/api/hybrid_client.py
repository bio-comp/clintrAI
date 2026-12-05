"""Hybrid HTTP client that uses curl_cffi for specific domains and httpx for others."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from curl_cffi import CurlError
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral
from curl_cffi.requests import Response as CffiResponse
import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from clintrai.api.exceptions import (
    ClinicalTrialsAPIError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ServerError,
    TimeoutError,
    ValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

    from clintrai.api.protocols import HTTPResponseProtocol


class HybridHTTPClient:
    """Hybrid HTTP client that automatically chooses the best client for each domain."""

    def __init__(
        self,
        *,
        base_url: str = "https://beta-ut.clinicaltrials.gov/api/v2",
        default_timeout: float = 30.0,
        default_headers: dict[str, str] | None = None,
        impersonate_domains: list[str] | None = None,
        impersonate: BrowserTypeLiteral = "chrome110",
    ) -> None:
        """Initialize the hybrid client.

        Args:
            base_url: Base URL for the API
            default_timeout: Default timeout for requests
            default_headers: Default headers to include with requests
            impersonate_domains: List of domains that require browser impersonation
            impersonate: Browser/client to impersonate for curl_cffi
        """
        self.base_url = base_url.rstrip("/")
        self.default_timeout = default_timeout
        self.impersonate_domains = impersonate_domains or ["clinicaltrials.gov"]
        self.impersonate: BrowserTypeLiteral = impersonate

        headers = {
            "User-Agent": "clinTrAI/0.1.0 (research application; contact via GitHub)",
            "Accept": "application/json",
        }
        if default_headers:
            headers.update(default_headers)

        # Initialize both clients
        self._httpx_client = httpx.AsyncClient(
            headers=headers,
            timeout=default_timeout,
        )

        self._cffi_client: AsyncSession[CffiResponse] = AsyncSession()
        self._cffi_headers = headers

    def _get_client_for_url(
        self, url: str
    ) -> tuple[httpx.AsyncClient | AsyncSession[CffiResponse], dict[str, str]]:
        """Get the appropriate client for the given URL.

        Args:
            url: The URL to check

        Returns:
            Tuple of (client, headers) to use for this URL
        """
        # Use curl_cffi for domains that require browser impersonation
        if any(domain in url for domain in self.impersonate_domains):
            return self._cffi_client, self._cffi_headers

        # Use httpx for all other domains
        return self._httpx_client, {}

    def _build_full_url(self, url: str) -> str:
        """Resolve a relative path against base_url."""
        if url.startswith(("http://", "https://")):
            return url
        return f"{self.base_url}/{url.lstrip('/')}"

    def _validate_response(
        self,
        response: httpx.Response | CffiResponse,
        full_url: str,
    ) -> HTTPResponseProtocol:
        """Map non-200 HTTP responses to domain exceptions."""
        status_code = response.status_code
        if status_code == 200:
            return response
        if status_code == 404:
            raise NotFoundError(
                f"Resource not found: {full_url}",
                status_code=status_code,
                response_text=response.text,
            )
        if status_code == 400:
            raise ValidationError(
                f"Invalid request parameters: {response.text}",
                status_code=status_code,
                response_text=response.text,
            )
        if status_code == 403:
            raise ClinicalTrialsAPIError(
                f"Forbidden: {response.text}",
                status_code=status_code,
                response_text=response.text,
            )
        if status_code == 429:
            raise RateLimitError(
                "Rate limit exceeded",
                status_code=status_code,
                response_text=response.text,
            )
        if 500 <= status_code < 600:
            raise ServerError(
                f"Server error: {status_code}",
                status_code=status_code,
                response_text=response.text,
            )
        raise ClinicalTrialsAPIError(
            f"Unexpected status code: {status_code}",
            status_code=status_code,
            response_text=response.text,
        )

    @staticmethod
    def _translate_curl_error(
        exc: CurlError,
        request_timeout: float,
    ) -> TimeoutError | NetworkError:
        """Convert curl_cffi transport errors into domain exceptions."""
        error_msg = str(exc).lower()
        if "timeout" in error_msg or "timed out" in error_msg:
            return TimeoutError(f"Request timed out after {request_timeout}s")
        if "connect" in error_msg or "resolve" in error_msg:
            return NetworkError(f"Network connection failed: {exc}")
        return NetworkError(f"Request failed: {exc}")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry=retry_if_exception_type(
            (TimeoutError, NetworkError, RateLimitError, ServerError)
        ),
    )
    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HTTPResponseProtocol:
        """Make GET request with automatic client selection.

        Args:
            url: URL path (will be joined with base_url if relative)
            params: Query parameters
            headers: Additional headers
            timeout: Request timeout (overrides default)

        Returns:
            HTTPResponseProtocol-compliant response (httpx.Response or curl_cffi.requests.Response)

        Raises:
            ClinicalTrialsAPIError: For API-related errors
            TimeoutError: For timeout errors
            NetworkError: For network-related errors
        """
        full_url = self._build_full_url(url)
        request_timeout = timeout or self.default_timeout
        client, default_headers = self._get_client_for_url(full_url)

        request_headers = dict(default_headers)
        if headers:
            request_headers.update(headers)
        request_params = dict(params) if params is not None else None

        try:
            response: httpx.Response | CffiResponse
            if isinstance(client, AsyncSession):
                response = await client.get(
                    full_url,
                    params=request_params,
                    headers=request_headers,
                    timeout=request_timeout,
                    impersonate=self.impersonate,
                )
            else:
                response = await client.get(
                    full_url,
                    params=request_params,
                    headers=request_headers,
                    timeout=request_timeout,
                )
            return self._validate_response(response, full_url)
        except httpx.TimeoutException as e:
            raise TimeoutError(f"Request timed out after {request_timeout}s") from e
        except httpx.ConnectError as e:
            raise NetworkError(f"Network connection failed: {e}") from e
        except httpx.RequestError as e:
            raise NetworkError(f"Request failed: {e}") from e
        except CurlError as e:
            raise self._translate_curl_error(e, request_timeout) from e
        except ClinicalTrialsAPIError:
            raise
        except Exception as e:
            raise NetworkError(f"Unexpected error: {e}") from e

    async def close(self) -> None:
        """Close both HTTP clients."""
        await self._httpx_client.aclose()
        await self._cffi_client.close()

    async def __aenter__(self) -> Self:
        """Async context manager entry."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Async context manager exit."""
        await self.close()


def create_hybrid_client(
    *,
    impersonate_domains: list[str] | None = None,
    impersonate: BrowserTypeLiteral = "chrome110",
) -> HybridHTTPClient:
    """Create a hybrid HTTP client with sensible defaults.

    Args:
        impersonate_domains: List of domains that require browser impersonation
        impersonate: Browser/client to impersonate for problematic domains

    Returns:
        Configured HybridHTTPClient instance
    """
    return HybridHTTPClient(
        impersonate_domains=impersonate_domains, impersonate=impersonate
    )
