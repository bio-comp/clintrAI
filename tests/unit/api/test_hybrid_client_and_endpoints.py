"""Offline tests for HybridHTTPClient transports and API response validation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from curl_cffi import CurlError
from curl_cffi.requests import Response as CffiResponse
import httpx
from pydantic import ValidationError as PydanticValidationError
import pytest
from tenacity import RetryError

from clintrai.api import stats, studies
from clintrai.api.exceptions import (
    ClinicalTrialsAPIError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ServerError,
    TimeoutError,
    ValidationError,
)
from clintrai.api.hybrid_client import HybridHTTPClient

if TYPE_CHECKING:
    from collections.abc import Mapping


def _make_cffi_response(status_code: int, body: bytes) -> CffiResponse:
    response = CffiResponse()
    response.status_code = status_code
    response.content = body
    response.encoding = "utf-8"
    return response


class _StubClient:
    """Offline HTTPClientProtocol implementation returning real httpx/curl_cffi responses."""

    def __init__(self, response: httpx.Response | CffiResponse) -> None:
        self._response = response

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response | CffiResponse:
        _ = (url, params, headers, timeout)
        return self._response

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_hybrid_client_returns_real_httpx_response_for_non_impersonated_domain() -> (
    None
):
    """Non-impersonated domains must return genuine httpx.Response instances."""
    client = HybridHTTPClient(
        base_url="https://api.example.org/v2",
        impersonate_domains=["clinicaltrials.gov"],
    )
    await client._httpx_client.aclose()
    client._httpx_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"apiVersion": "2.0"})
        )
    )
    try:
        resp = await client.get("version")
        assert isinstance(resp, httpx.Response)
        assert resp.status_code == 200
        assert resp.json() == {"apiVersion": "2.0"}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_hybrid_client_returns_real_cffi_response_for_impersonated_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Impersonated domains must return genuine curl_cffi Response instances without casting."""
    client = HybridHTTPClient(
        base_url="https://beta-ut.clinicaltrials.gov/api/v2",
        impersonate_domains=["clinicaltrials.gov"],
    )
    cffi_resp = _make_cffi_response(200, b'{"apiVersion": "2.0"}')

    async def _fake_cffi_get(*_args: Any, **_kwargs: Any) -> CffiResponse:
        return cffi_resp

    monkeypatch.setattr(client._cffi_client, "get", _fake_cffi_get)
    try:
        resp = await client.get("version")
        assert resp.status_code == 200
        assert resp.json() == {"apiVersion": "2.0"}
        assert isinstance(resp, CffiResponse)
        assert not isinstance(resp, httpx.Response)
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (400, ValidationError),
        (403, ClinicalTrialsAPIError),
        (404, NotFoundError),
        (429, RateLimitError),
        (500, ServerError),
        (503, ServerError),
        (418, ClinicalTrialsAPIError),
    ],
)
@pytest.mark.parametrize("transport_kind", ["httpx", "cffi"])
def test_validate_response_maps_errors_identically_for_both_transports(
    status_code: int,
    expected_exc: type[ClinicalTrialsAPIError],
    transport_kind: str,
) -> None:
    """Both httpx and curl_cffi responses must map error status codes to domain exceptions."""
    client = HybridHTTPClient()
    response: httpx.Response | CffiResponse = (
        httpx.Response(status_code, text="error body")
        if transport_kind == "httpx"
        else _make_cffi_response(status_code, b"error body")
    )
    with pytest.raises(expected_exc) as exc_info:
        client._validate_response(response, "https://example.org/studies")
    assert exc_info.value.status_code == status_code
    assert exc_info.value.response_text == "error body"


@pytest.mark.asyncio
async def test_hybrid_client_translates_httpx_and_curl_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout and connection errors from httpx and curl_cffi map to domain exceptions."""
    client = HybridHTTPClient(
        base_url="https://api.example.org/v2",
        impersonate_domains=["clinicaltrials.gov"],
    )

    async def _noop_sleep(_seconds: float) -> None:
        return None

    # Disable retry backoff sleep so offline error tests run immediately.
    monkeypatch.setattr(client.get.retry, "sleep", _noop_sleep)

    def _raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    await client._httpx_client.aclose()
    client._httpx_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_raise_timeout)
    )
    try:
        with pytest.raises(RetryError) as retry_exc:
            await client.get("studies")
        assert isinstance(retry_exc.value.last_attempt.exception(), TimeoutError)
    finally:
        await client.close()

    assert isinstance(
        HybridHTTPClient._translate_curl_error(CurlError("Operation timed out"), 5.0),
        TimeoutError,
    )
    assert isinstance(
        HybridHTTPClient._translate_curl_error(
            CurlError("Could not resolve host"), 5.0
        ),
        NetworkError,
    )
    assert isinstance(
        HybridHTTPClient._translate_curl_error(CurlError("SSL error"), 5.0),
        NetworkError,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("use_cffi", [False, True], ids=["httpx", "cffi"])
async def test_studies_and_stats_endpoints_validate_valid_responses(
    use_cffi: bool,
) -> None:
    """API endpoint wrappers must accept valid payloads from both httpx and curl_cffi responses."""

    def _resp(payload: Any) -> httpx.Response | CffiResponse:
        raw = json.dumps(payload).encode("utf-8")
        return (
            _make_cffi_response(200, raw)
            if use_cffi
            else httpx.Response(200, content=raw)
        )

    paged = await studies.list_studies(
        _StubClient(
            _resp(
                {
                    "studies": [
                        {
                            "protocolSection": {
                                "identificationModule": {"nctId": "NCT00000102"}
                            }
                        }
                    ],
                    "totalCount": 1,
                }
            )
        ),
        page_size=5,
    )
    assert len(paged.studies) == 1
    assert paged.total_count == 1

    single = await studies.fetch_study(
        _StubClient(
            _resp(
                {"protocolSection": {"identificationModule": {"nctId": "NCT00000102"}}}
            )
        ),
        "NCT00000102",
    )
    assert single.protocolSection is not None
    assert single.protocolSection.identificationModule is not None
    assert single.protocolSection.identificationModule.nctId == "NCT00000102"

    metadata = await studies.get_study_metadata(
        _StubClient(_resp([{"name": "NCTId", "type": "TEXT"}]))
    )
    assert metadata == [{"name": "NCTId", "type": "TEXT"}]

    areas = await studies.search_areas(
        _StubClient(_resp([{"name": "Basic", "areas": [{"name": "Condition"}]}]))
    )
    assert areas[0].name == "Basic"

    enums = await studies.get_enums(
        _StubClient(
            _resp(
                [
                    {
                        "type": "Status",
                        "values": [{"value": "RECRUITING"}],
                        "pieces": ["OverallStatus"],
                    }
                ]
            )
        )
    )
    assert enums[0].type == "Status"

    assert await stats.get_size_stats(_StubClient(_resp({"totalStudies": 500}))) == {
        "totalStudies": 500
    }
    assert await stats.get_field_values_stats(
        _StubClient(_resp([{"field": "Status"}])), fields=["Status"], types=["ENUM"]
    ) == [{"field": "Status"}]
    assert await stats.get_field_sizes_stats(
        _StubClient(_resp([{"field": "Title"}])), fields=["Title"]
    ) == [{"field": "Title"}]
    assert await stats.get_version(_StubClient(_resp({"apiVersion": "2.0.3"}))) == {
        "apiVersion": "2.0.3"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("use_cffi", [False, True], ids=["httpx", "cffi"])
async def test_endpoints_reject_malformed_json_and_schema_mismatches(
    use_cffi: bool,
) -> None:
    """Malformed JSON bodies and schema-invalid payloads must fail closed."""

    def _raw_resp(body: bytes) -> httpx.Response | CffiResponse:
        return (
            _make_cffi_response(200, body)
            if use_cffi
            else httpx.Response(200, content=body)
        )

    # Malformed non-JSON body raises JSONDecodeError / ValueError.
    with pytest.raises((json.JSONDecodeError, ValueError)):
        await stats.get_version(_StubClient(_raw_resp(b"{not-valid-json")))

    # Schema-invalid payloads raise Pydantic ValidationError.
    with pytest.raises(PydanticValidationError):
        await stats.get_size_stats(_StubClient(_raw_resp(b'{"totalStudies": "bad"}')))

    with pytest.raises(PydanticValidationError):
        await stats.get_version(_StubClient(_raw_resp(b'["not-a-dict"]')))

    with pytest.raises(PydanticValidationError):
        await studies.get_study_metadata(_StubClient(_raw_resp(b'{"not": "a-list"}')))

    with pytest.raises(PydanticValidationError):
        await studies.list_studies(_StubClient(_raw_resp(b'{"studies": "not-a-list"}')))
