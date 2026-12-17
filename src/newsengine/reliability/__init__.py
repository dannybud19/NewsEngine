"""Reliability kit: errors, breaker, limits and quotas, retries, network gate, failover chain
(ARCH 6) [O-08, O-26, O-43]."""

from newsengine.reliability.breaker import CircuitBreaker
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import (
    AllProvidersFailed,
    AuthError,
    BadData,
    BreakerOpen,
    Offline,
    ProviderError,
    QuotaExhausted,
    RateLimited,
    StaleData,
    TransientError,
    classify_http,
)
from newsengine.reliability.limiter import ProviderLimiter, QuotaCounter
from newsengine.reliability.netgate import NetworkGate
from newsengine.reliability.retry import RetryConfig, retry_policy

__all__ = [
    "AllProvidersFailed",
    "AuthError",
    "BadData",
    "BreakerOpen",
    "CircuitBreaker",
    "FailoverChain",
    "NetworkGate",
    "Offline",
    "ProviderError",
    "ProviderLimiter",
    "QuotaCounter",
    "QuotaExhausted",
    "RateLimited",
    "RetryConfig",
    "StaleData",
    "TransientError",
    "classify_http",
    "retry_policy",
]
