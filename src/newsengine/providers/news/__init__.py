"""News adapters (ARCH 7.3) [O-34, O-46].

Primaries, always polled: ``edgar`` (8-K, Form 4), ``ir_rss`` (company newsrooms).
Media chain, top 2 fanned in: ``finnhub_news``, ``massive_news``, ``yahoo_rss``.
On-demand enricher: ``google_news``. GDELT and the earnings calendar are cut (O-46).
"""

from __future__ import annotations

from newsengine.providers.news.edgar import EdgarFilings
from newsengine.providers.news.finnhub import FinnhubNews
from newsengine.providers.news.google_news import GoogleNews
from newsengine.providers.news.ir_rss import IrRss
from newsengine.providers.news.massive import MassiveNews
from newsengine.providers.news.yahoo_rss import YahooRss

__all__ = ["EdgarFilings", "FinnhubNews", "GoogleNews", "IrRss", "MassiveNews", "YahooRss"]
