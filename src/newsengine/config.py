"""Settings: defaults < config.toml < .env < environment < init kwargs (ARCH 4.1) [D-09, O-32].

- Non-secret overrides use the ``NE_`` prefix with ``__`` for nesting, e.g.
  ``NE_PRICE__TRIGGER_PCT=5``.
- Secrets use their standard unprefixed names (``FINNHUB_API_KEY`` ...) and are ``SecretStr``.
  A missing secret never crashes start-up; the matching provider is simply disabled (D-02).
- ``Settings.masked_dump()`` is the only way config is printed or logged.
- Provider lists are plain strings, so a provider added later needs no schema change.
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import time
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

DEFAULT_CONFIG_PATH = Path("config.toml")
_toml_path: ContextVar[Path | None] = ContextVar("newsengine_toml_path", default=None)

SECRET_FIELDS: tuple[str, ...] = (
    "finnhub_api_key",
    "alpaca_api_key_id",
    "alpaca_api_secret_key",
    "massive_api_key",
    "sec_user_agent",
    "anthropic_api_key",
    "mongodb_uri",
)
MASK = "***"


def _clock_time(v: str) -> str:
    try:
        hours, minutes = v.split(":")
        time(int(hours), int(minutes))
    except ValueError:
        raise ValueError("use a 24-hour time such as 09:00") from None
    return v


def _zone(v: str) -> str:
    try:
        ZoneInfo(v)
    except (KeyError, ValueError, OSError):
        raise ValueError(f"unknown time zone {v!r}, use a name such as Europe/London") from None
    return v


ClockTime = Annotated[str, AfterValidator(_clock_time)]
ZoneName = Annotated[str, AfterValidator(_zone)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppSettings(_Section):
    state_dir: str = "state"
    recordings_dir: str = "data/recordings"
    record: bool = True
    seed: int = 17
    log_level: str = "INFO"
    log_json: bool = True


class TickerConfig(_Section):
    symbol: str
    company: str
    cik: str | None = None
    aliases: list[str] = Field(default_factory=list)
    # People whose exit is company news even when the headline gives no job title. Apart from
    # ``aliases``, which also hold products ("YouTube exits India" is not a CEO exit).
    executives: list[str] = Field(default_factory=list)
    ir_feeds: list[str] = Field(default_factory=list)

    @field_validator("symbol")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()


DEFAULT_TICKERS: tuple[TickerConfig, ...] = (
    TickerConfig(
        symbol="NVDA",
        company="NVIDIA Corporation",
        cik="0001045810",
        aliases=["Nvidia", "NVIDIA", "Jensen Huang"],
        executives=["Jensen Huang", "Colette Kress"],
        ir_feeds=["https://nvidianews.nvidia.com/cats/press_release.xml"],
    ),
    TickerConfig(
        symbol="AAPL",
        company="Apple Inc.",
        cik="0000320193",
        aliases=["Apple", "Tim Cook", "iPhone"],
        executives=["John Ternus", "Kevan Parekh", "Tim Cook"],
        ir_feeds=["https://www.apple.com/newsroom/rss-feed.rss"],
    ),
    TickerConfig(
        symbol="MSFT",
        company="Microsoft Corporation",
        cik="0000789019",
        aliases=["Microsoft", "Satya Nadella", "Azure"],
        executives=["Satya Nadella", "Amy Hood"],
    ),
    TickerConfig(
        symbol="GOOGL",
        company="Alphabet Inc.",
        cik="0001652044",
        aliases=["GOOG", "Alphabet", "Google", "YouTube"],
        executives=["Sundar Pichai", "Anat Ashkenazi"],
    ),
    TickerConfig(
        symbol="AMZN",
        company="Amazon.com, Inc.",
        cik="0001018724",
        aliases=["Amazon", "AWS", "Andy Jassy"],
        executives=["Andy Jassy", "Brian Olsavsky"],
        ir_feeds=["https://press.aboutamazon.com/.rss"],
    ),
)


class MarketSettings(_Section):
    tz: ZoneName = "America/New_York"
    pre: ClockTime = "04:00"
    post_end: ClockTime = "20:00"
    early_close_post_end: ClockTime = "17:00"


class QuietHoursSettings(_Section):
    tz: ZoneName = "Europe/London"
    work_days: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5])  # ISO: Mon=1
    start: ClockTime = "09:00"
    end: ClockTime = "18:00"


class PriceSettings(_Section):
    trigger_pct: float = 4.0  # D-06
    early_bar_pct: float = 1.5  # D-08, O-35
    move_since_news_window_min: int = 60  # O-35: the early bar only counts this long after news
    digest_pct: float = 2.5
    ladder: list[float] = Field(default_factory=lambda: [4.0, 7.0, 10.0])  # O-13, O-24
    rearm_below_pct: float = 3.0
    confirm_polls: int = 2
    extended_price_multiplier: float = 1.0
    disagreement_pp: float = 0.5  # O-26
    split_guard_pct: float = 40.0  # O-32
    market_wide_min_tickers: int = 3  # O-24
    market_wide_window_min: int = 10
    market_wide_peer_frac: float = 0.75  # O-50: peers count past 0.75 x trigger
    price_only_hold_polls: int = 1  # O-40: confirm poll before a price-only alert pushes


class ScoringSettings(_Section):
    heavy_news: float = 55.0  # O-13
    digest_news: float = 30.0
    critical_min_confidence: float = 0.9
    critical_min_tier1_outlets: int = 2
    velocity_window_min: int = 30  # O-23
    velocity_k: float = 2.0
    relevance_min: float = 60.0
    roundup_min_tickers: int = 3  # O-23
    enrich_min_severity: int = 7  # O-42: candidate heavy stories (S >= 7 and N >= 40)
    enrich_min_score: float = 40.0
    enrich_recheck_min: int = 15  # one re-check, never more (ARCH 10.4)


class AlertSettings(_Section):
    ticker_cooldown_min: int = 60  # O-13
    max_interrupts_per_hour: int = 2
    max_interrupts_per_day: int = 6
    critical_news_interrupts: bool = True  # O-33
    quiet_hours_breakthrough: list[str] = Field(default_factory=list)  # O-01
    quiet_breakthrough_pct: float | None = None
    # O-40, O-49: ladder steps >= this and confirmed critical news skip the hourly and daily cap
    hourly_cap_exempt_ladder_pct: float = 7.0


class ProviderLimit(_Section):
    """Per-provider pacing, set to about 80% of each free tier [O-08]."""

    per_minute: float | None = None
    per_day: int | None = None


class PriceProviders(_Section):
    # O-20 minus Twelve Data (cut by consultant review 2; a 4th source can be appended later)
    chain: list[str] = Field(default_factory=lambda: ["finnhub", "alpaca", "yfinance"])
    regular_interval_s: int = 60
    extended_interval_s: int = 60
    sticky_s: int = 300  # O-26
    stale_after_s: int = 180  # regular session: older provider timestamps are StaleData [O-26]
    extended_stale_after_s: int = 1800  # PRE/POST trades are sparse (ARCH 8 freshness)
    cross_check_every: int = 5  # polls between second-source cross-checks [O-26]
    frozen_polls: int = 5  # same provider timestamp this many polls while another moved
    yfinance_interval_s: int = 300  # O-20: yfinance at most every 5 min, also as fallback
    limits: dict[str, ProviderLimit] = Field(
        default_factory=lambda: {
            "finnhub": ProviderLimit(per_minute=48),
            "alpaca": ProviderLimit(per_minute=160),
            "yfinance": ProviderLimit(per_minute=4),
        }
    )


class NewsProviders(_Section):
    primaries: list[str] = Field(default_factory=lambda: ["edgar", "ir_rss"])  # O-34
    media_chain: list[str] = Field(
        default_factory=lambda: ["finnhub_news", "massive_news", "yahoo_rss"]
    )
    fan_in: int = 2  # O-26
    # GDELT cut by consultant review 2; Google News RSS does on-demand outlet counts.
    enrichers: list[str] = Field(default_factory=lambda: ["google_news"])
    limits: dict[str, ProviderLimit] = Field(
        default_factory=lambda: {
            "edgar": ProviderLimit(per_minute=300),
            "finnhub_news": ProviderLimit(per_minute=48),
            "massive_news": ProviderLimit(per_minute=4),
            "google_news": ProviderLimit(per_minute=1),
        }
    )


class ProvidersSettings(_Section):
    price: PriceProviders = Field(default_factory=PriceProviders)
    news: NewsProviders = Field(default_factory=NewsProviders)


class NetworkSettings(_Section):
    """Network gate and wake probing (ARCH 6, 3.2) [O-09, O-43]."""

    offline_probe_interval_s: float = 10.0
    wake_probe_max_s: float = 120.0


class EmbedderThresholds(_Section):
    """Cosine thresholds for one embedder (research 04 s5.3). ``t_high`` merges on its own;
    ``t_low`` merges only when corroborated."""

    t_high: float = Field(default=0.80, gt=0, le=1)
    t_low: float = Field(default=0.62, gt=0, le=1)


class ClusteringSettings(_Section):
    """Three-layer clusterer (ARCH 9.5) [O-17, O-19, O-22, O-31, O-46].

    Every number is an untuned starting point, to be calibrated by replay (O-31, D-14).
    """

    embedder: str = "minilm"  # minilm | hashing | fixture; minilm falls back to hashing (O-19)
    fixture_path: str | None = None  # FixtureEmbedder JSON, only for embedder="fixture"
    thresholds: dict[str, EmbedderThresholds] = Field(
        default_factory=lambda: {"minilm": EmbedderThresholds(t_high=0.80, t_low=0.62)}
    )
    idle_window_h: int = 24  # a story accepts members while last activity is this recent
    max_window_h: int = 72  # ... and while it is younger than this (lifespan)
    late_copy_lookback_h: int = 72  # layer 2 also checks recently closed stories
    follows_lookback_h: int = 168  # how far back a new story looks for the story it follows
    syndicated_jaccard: float = 0.80  # O-17
    shingle_n: int = 3  # word n-grams on title + snippet; titles alone use 2-grams
    centroid_margin: float = 0.10  # anti-chaining: centroid cos >= t_low - margin
    money_tolerance: float = 0.05
    similar_k: int = 10  # Store.similar candidates per article [O-22]
    embed_snippet_chars: int = 300


class SummariserSettings(_Section):
    enabled: bool = True  # false, or no ANTHROPIC_API_KEY, means headline fallback only (D-02)
    model: str = "claude-sonnet-5-5"  # O-02
    effort: str = "low"
    max_tokens: int = 400
    timeout_s: float = 30.0
    pipeline_deadline_s: float = 8.0
    max_articles: int = 8
    max_words: int = 25
    daily_budget_usd: float = 0.50  # O-03
    monthly_budget_usd: float = 8.0
    max_calls_per_day: int = 30  # O-28
    max_per_story_per_day: int = 3
    # USD per million tokens for the spend guard (research 07 section 1: Sonnet 5.5)
    prices_per_mtok: dict[str, float] = Field(
        default_factory=lambda: {"input": 2.0, "output": 10.0}
    )
    hard_timeout_s: float = 45.0  # research 07 section 7 step 4: hard stop around the SDK call
    breaker_failures: int = 3  # research 07 section 7 step 3
    breaker_cooldown_s: float = 300.0
    resummarise_after_min: float = 10.0  # ARCH 11: new articles + 10 min -> summarise again
    estimate_input_tokens: int = 2000  # dollars held per in-flight call (with max_tokens out)
    retry_attempts: int = 3  # our own retry on transient errors; the SDK retries nothing
    retry_backoff_s: float = 0.5  # doubles per attempt, max 8 s


class SecondOpinionSettings(_Section):
    """One cheap Claude question about unclear news (``summarise.second_opinion``) [O-96].
    Its spend also counts towards ``summariser.monthly_budget_usd``."""

    enabled: bool = False  # Danny's decision [D-13]: run `make score-news` first
    model: str = "claude-haiku-5-5"
    max_tokens: int = 100
    deadline_s: float = Field(default=4.0, ge=0, le=10)  # how long an interrupt may wait for it
    timeout_s: float = 10.0  # when the call itself is given up
    retry_attempts: int = 1
    daily_budget_usd: float = 0.05
    max_calls_per_day: int = 400
    max_per_story_per_day: int = 3
    # USD per million tokens, Haiku 5.5, prompts up to 100k tokens
    prices_per_mtok: dict[str, float] = Field(
        default_factory=lambda: {"input": 0.10, "output": 0.50}
    )


class StorageSettings(_Section):
    # auto: MongoDB (behind the SQLite outbox) when MONGODB_URI is set, else in-memory [P9b]
    backend: Literal["auto", "memory", "mongo"] = "auto"
    db: str = "newsengine"
    snapshot_interval_s: int = 30
    hot_window_h: float = 72.0  # DurableStore keeps this much in memory [O-25]
    remote_timeout_s: float = 5.0  # one Mongo call, at most; the engine never waits on it
    init_timeout_s: float = 60.0  # Mongo connect: index check + window warm-up


class ApiSettings(_Section):
    host: str = "127.0.0.1"  # O-05; Docker overrides to 0.0.0.0 inside the container (O-29)
    port: int = 8787


class RetentionSettings(_Section):
    recordings_days: int = Field(default=14, ge=1)
    enabled: bool = True
    interval_min: int = 15


class CorporateAction(_Section):
    ticker: str
    date: str
    ratio: float


class _KnownKeysOnly(PydanticBaseSettingsSource):
    """Wraps the .env source and drops keys that are not settings, so a shared .env holding
    other tools' variables does not trip ``extra="forbid"`` [consultant P1-G]. Typos inside
    config.toml and init kwargs are still rejected."""

    def __init__(self, settings_cls: type[BaseSettings], inner: PydanticBaseSettingsSource):
        super().__init__(settings_cls)
        self._inner = inner
        allowed: set[str] = set()
        for name, field in settings_cls.model_fields.items():
            allowed.add(name)
            alias = field.validation_alias
            if isinstance(alias, AliasChoices):
                allowed.update(str(c).lower() for c in alias.choices if isinstance(c, str))
        self._allowed = allowed

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # pragma: no cover (unused: __call__ is overridden)

    def __call__(self) -> dict[str, Any]:
        return {k: v for k, v in self._inner().items() if k.lower() in self._allowed}


def _secret(env: str) -> Any:
    # Read from the standard unprefixed env name; the field name also works as a kwarg.
    return Field(default=None, validation_alias=AliasChoices(env, env.lower()))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NE_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        populate_by_name=True,
        hide_input_in_errors=True,  # a rejected value may be a key
    )

    app: AppSettings = Field(default_factory=AppSettings)
    tickers: list[TickerConfig] = Field(default_factory=lambda: list(DEFAULT_TICKERS))
    market: MarketSettings = Field(default_factory=MarketSettings)
    quiet_hours: QuietHoursSettings = Field(default_factory=QuietHoursSettings)
    price: PriceSettings = Field(default_factory=PriceSettings)
    scoring: ScoringSettings = Field(default_factory=ScoringSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    providers: ProvidersSettings = Field(default_factory=ProvidersSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    clustering: ClusteringSettings = Field(default_factory=ClusteringSettings)
    summariser: SummariserSettings = Field(default_factory=SummariserSettings)
    second_opinion: SecondOpinionSettings = Field(default_factory=SecondOpinionSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    api: ApiSettings = Field(default_factory=ApiSettings)
    retention: RetentionSettings = Field(default_factory=RetentionSettings)
    corporate_actions: list[CorporateAction] = Field(default_factory=list)

    # secrets (never logged, never in repr)
    finnhub_api_key: SecretStr | None = _secret("FINNHUB_API_KEY")
    alpaca_api_key_id: SecretStr | None = _secret("ALPACA_API_KEY_ID")
    alpaca_api_secret_key: SecretStr | None = _secret("ALPACA_API_SECRET_KEY")
    massive_api_key: SecretStr | None = _secret("MASSIVE_API_KEY")
    sec_user_agent: SecretStr | None = _secret("SEC_USER_AGENT")
    anthropic_api_key: SecretStr | None = _secret("ANTHROPIC_API_KEY")
    mongodb_uri: SecretStr | None = _secret("MONGODB_URI")

    @field_validator(*SECRET_FIELDS, mode="before")
    @classmethod
    def _clean_secret(cls, v: Any, info: ValidationInfo) -> Any:
        """Blank is None. Spaces around a pasted key go; anything odd inside it is an error
        here, not a 401 or a broken header later. The message never holds the value."""
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        if not isinstance(v, str):
            return v
        v = v.strip()
        prose = info.field_name == "sec_user_agent"  # "name email", the only one with spaces
        if not v.isprintable() or (not prose and (" " in v or not v.isascii())):
            raise ValueError("has a space, line break or odd character inside; paste it again")
        return v or None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        toml_file = _toml_path.get() or DEFAULT_CONFIG_PATH
        toml_source = TomlConfigSettingsSource(settings_cls, toml_file=toml_file)
        dotenv = _KnownKeysOnly(settings_cls, dotenv_settings)
        return (init_settings, env_settings, dotenv, toml_source)

    # ------------------------------------------------------------ helpers
    @property
    def symbols(self) -> list[str]:
        return [t.symbol for t in self.tickers]

    def ticker(self, symbol: str) -> TickerConfig | None:
        sym = symbol.upper()
        return next((t for t in self.tickers if t.symbol == sym), None)

    def has_secret(self, name: str) -> bool:
        value = getattr(self, name)
        return isinstance(value, SecretStr) and bool(value.get_secret_value())

    def masked_dump(self) -> dict[str, Any]:
        """Effective config with every secret replaced by ``***`` (or None when unset)."""
        data = self.model_dump(mode="python", exclude=set(SECRET_FIELDS))
        for name in SECRET_FIELDS:
            data[name] = MASK if self.has_secret(name) else None
        return data


def load_settings(toml_path: Path | None = None, **overrides: Any) -> Settings:
    """Build settings from defaults, ``toml_path`` (default ``./config.toml``), ``.env``, the
    environment, then ``overrides`` (highest priority). Pass ``_env_file=None`` to skip ``.env``.
    """
    token = _toml_path.set(Path(toml_path) if toml_path is not None else None)
    try:
        return Settings(**overrides)
    finally:
        _toml_path.reset(token)
