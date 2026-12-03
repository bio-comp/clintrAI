"""API client module for interacting with clinicaltrials.gov"""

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
from clintrai.api.hybrid_client import HybridHTTPClient, create_hybrid_client
from clintrai.api.protocols import HTTPClientProtocol, HTTPResponseProtocol

__all__ = [
    # Exceptions
    "ClinicalTrialsAPIError",
    "HTTPClientProtocol",
    "HTTPResponseProtocol",
    # Client
    "HybridHTTPClient",
    "NetworkError",
    "NotFoundError",
    "RateLimitError",
    "ServerError",
    "TimeoutError",
    "ValidationError",
    "create_hybrid_client",
    "stats",
    # Modules
    "studies",
]
