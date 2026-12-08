from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite


TIMEFRAMES = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600, "H4": 14400, "D": 86400}
PAIRS = (
    "EUR_USD",
    "GBP_USD",
    "USD_JPY",
    "AUD_USD",
    "USD_CAD",
    "USD_CHF",
    "NZD_USD",
    "EUR_GBP",
    "EUR_JPY",
    "GBP_JPY",
    "XAU_USD",
    "XAG_USD",
)
TREND_TIMEFRAMES = ("H1", "H4", "D")


@dataclass(frozen=True)
class Candle:
    """An OHLC candle; time is its close time, always timezone-aware."""

    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        if self.time.tzinfo is None or self.time.utcoffset() is None:
            raise ValueError("Candle close time must include a timezone")
        prices = (self.open, self.high, self.low, self.close)
        if not all(isfinite(p) and p > 0 for p in prices):
            raise ValueError("OHLC prices must be finite and positive")
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("OHLC prices fall outside the candle's high/low")
        if self.low > self.high:
            raise ValueError("Candle low exceeds high")
        if not isfinite(self.volume) or self.volume < 0:
            raise ValueError("Candle volume must be finite and non-negative")


@dataclass(frozen=True)
class Config:
    swing_window: int = 2
    reward_risk: float = 2.0
    stop_buffer: float = 0.0001
    min_gap: float = 0.00005
    sweep_timeout: int = 12
    entry_timeout: int = 12
    quality: str = "standard"

    def __post_init__(self) -> None:
        if self.swing_window < 1 or self.sweep_timeout < 1 or self.entry_timeout < 1:
            raise ValueError("Swing window and expiry bars must be positive integers")
        if not isfinite(self.reward_risk) or self.reward_risk <= 0:
            raise ValueError("Reward/risk must be positive and finite")
        if not isfinite(self.stop_buffer) or self.stop_buffer <= 0:
            raise ValueError("Stop buffer must be positive and finite")
        if not isfinite(self.min_gap) or self.min_gap <= 0:
            raise ValueError("Minimum FVG size must be positive and finite")
        if self.quality not in ("standard", "high", "wyckoff", "institutional"):
            raise ValueError("Quality must be 'standard', 'high', 'wyckoff', or 'institutional'")


def config_for(pair: str, quality: str = "standard", **overrides: object) -> Config:
    is_gold = pair == "XAU_USD"
    is_silver = pair == "XAG_USD"
    is_jpy = "JPY" in pair

    effective_quality = str(overrides.get("quality", quality))
    if effective_quality in ("high", "wyckoff", "institutional"):
        if is_gold:
            stop_buffer, min_gap = 0.15, 0.15
        elif is_silver:
            stop_buffer, min_gap = 0.05, 0.03
        elif is_jpy:
            stop_buffer, min_gap = 0.015, 0.008
        else:
            stop_buffer, min_gap = 0.00015, 0.00008

        values: dict[str, object] = {
            "swing_window": 3,
            "reward_risk": 1.8 if effective_quality in ("wyckoff", "institutional") else 2.0,
            "stop_buffer": stop_buffer,
            "min_gap": min_gap,
            "quality": effective_quality,
        }
    else:
        if is_gold:
            stop_buffer, min_gap = 0.10, 0.05
        elif is_silver:
            stop_buffer, min_gap = 0.03, 0.02
        elif is_jpy:
            stop_buffer, min_gap = 0.010, 0.005
        else:
            stop_buffer, min_gap = 0.00010, 0.00005

        values = {
            "swing_window": 2,
            "stop_buffer": stop_buffer,
            "min_gap": min_gap,
            "quality": "standard",
        }
    values.update(overrides)
    return Config(**values)


@dataclass(frozen=True)
class Signal:
    kind: str  # setup, retest, cancelled, expired
    time: datetime
    setup_time: datetime
    side: str  # buy, sell
    entry: float
    stop: float
    target: float
    gap_low: float
    gap_high: float
    expires: datetime
    reason: str
    classification: str = "PRO_TREND"
    risk_factor: float = 1.0
    poi_target: float | None = None

    def key(self, pair: str, timeframe: str) -> str:
        return f"{pair}:{timeframe}:{self.setup_time.isoformat()}:{self.side}:{self.kind}"


def duration(timeframe: str) -> timedelta:
    return timedelta(seconds=TIMEFRAMES[timeframe])
