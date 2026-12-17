"""Provider adapters: price (P3) and news (P4), behind the protocols in ``base`` (ARCH 7)."""

from newsengine.providers.base import (
    Capability,
    NewsProvider,
    OutletEnricher,
    PriceProvider,
    Provider,
    check_quotes,
)
from newsengine.providers.http import make_client

__all__ = [
    "Capability",
    "NewsProvider",
    "OutletEnricher",
    "PriceProvider",
    "Provider",
    "check_quotes",
    "make_client",
]
