"""Institutional SMC Discount Liquidity Sweep + Displacement Order Block Scanner.

Addresses the empirical failure modes of retail breakout-FVG and mid-range setups:
1. Dealing Range & Volatility Cause: Requires a 48-bar dealing range spanning >= 3.0 * ATR.
2. True Discount / Premium Liquidity Sweep: Sweeps a confirmed swing low in the lower 50%
   (Discount) for buys, or swing high in the upper 50% (Premium) for sells, with strong
   same-bar rejection close (CLV >= 0.50 buy / <= 0.50 sell, range >= 0.70 * ATR).
3. Displacement Order Block Confirmation: Within 6 bars, requires a directional displacement
   candle closing beyond the sweep bar's high/low with body >= 40% of range, CLV >= 0.55
   (<= 0.45 for sells), and non-anemic volume effort.
4. Structural Risk, Spread & HTF Breakdown Guards:
   - Enforces ATR-calibrated stop bounds (1.2x to 3.0x ATR) and instrument minimum stop floor.
   - Rejects setups where typical bid/ask spread exceeds 16% of stop distance.
   - Blocks M5 entries when M15 structure opposes, and blocks pro-trend entries right after an
     immediate H1 6-bar breakdown/breakout (CHoCH).
   - Filters illiquid rollover / pre-London dead hours (21:00-07:00 UTC).
   - Requires >= 1.25R clear room to the opposing dealing-range liquidity pool.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable

from .models import Candle, Config, Signal, duration
from .strategy import _pivot, _validate_order
from .wyckoff import (
    _close_location_value,
    _has_volume_effort,
    _is_dead_session,
    _min_structural_stop,
)

ESTIMATED_SPREAD: dict[str, float] = {
    "EUR_USD": 0.00010,
    "GBP_USD": 0.00012,
    "USD_JPY": 0.012,
    "AUD_USD": 0.00012,
    "USD_CAD": 0.00014,
    "USD_CHF": 0.00014,
    "NZD_USD": 0.00015,
    "EUR_GBP": 0.00014,
    "EUR_JPY": 0.018,
    "GBP_JPY": 0.022,
    "XAU_USD": 0.35,
    "XAG_USD": 0.025,
}


def estimated_spread(pair: str) -> float:
    """Return conservative typical spread for spread-to-risk filtering."""
    if pair in ESTIMATED_SPREAD:
        return ESTIMATED_SPREAD[pair]
    if "JPY" in pair:
        return 0.018
    return 0.00014


def _extract_context(
    bias_at: Callable[[datetime], Any],
    time: datetime,
) -> tuple[str, str, float, float | None, str, str, str, list[Candle] | None, list[datetime] | None]:
    val = bias_at(time)
    owner = getattr(bias_at, "__self__", None)
    tf_bias_fn = getattr(owner, "tf_bias", None)
    h4_bias = tf_bias_fn("H4", time) if callable(tf_bias_fn) else "neutral"
    h1_bias = tf_bias_fn("H1", time) if callable(tf_bias_fn) else "neutral"
    m15_bias = tf_bias_fn("M15", time) if callable(tf_bias_fn) else "neutral"

    bundle = getattr(owner, "bundle", None)
    times_map = getattr(owner, "times", None)
    h1_candles = bundle.get("H1") if isinstance(bundle, dict) else None
    h1_times = times_map.get("H1") if isinstance(times_map, dict) else None
    if h1_candles and h1_times is None:
        h1_times = [c.time for c in h1_candles]

    if hasattr(val, "active_side"):
        return (
            val.active_side,
            getattr(val, "classification", "PRO_TREND"),
            getattr(val, "risk_factor", 1.0),
            getattr(val, "poi_target", None),
            h4_bias,
            h1_bias,
            m15_bias,
            h1_candles,
            h1_times,
        )
    if isinstance(val, str):
        side = "buy" if val == "bullish" else ("sell" if val == "bearish" else ("both" if val == "both" else "none"))
        return side, "PRO_TREND", 1.0, None, "neutral", "neutral", "neutral", None, None
    return "none", "NONE", 0.0, None, "neutral", "neutral", "neutral", None, None


def institutional_scan(
    candles: list[Candle],
    config: Config,
    timeframe: str,
    bias_at: Callable[[datetime], Any],
    pair: str = "EUR_USD",
    *,
    max_zone_pos: float = 0.50,
    min_stop_atr: float = 1.2,
    max_stop_atr: float = 3.0,
    max_spread_risk_ratio: float = 0.16,
    min_room_r: float = 1.25,
    range_lookback: int = 48,
    session_filter: bool = True,
) -> list[Signal]:
    """Scan closed candles for Discount/Premium Liquidity Sweep + Displacement Order Block setups."""
    _validate_order(candles)
    interval = duration(timeframe)
    window = config.swing_window
    if any(not isinstance(v, int) or isinstance(v, bool) for v in (window, config.sweep_timeout, config.entry_timeout)):
        raise ValueError("Swing window and expiry bars must be positive integers")

    spread = estimated_spread(pair)
    confirm_bars = min(6, config.sweep_timeout)

    highs = []
    lows = []
    consumed: set[tuple[str, int]] = set()
    candidate: dict[str, Any] | None = None
    plan: Signal | None = None
    plan_index = -1
    events: list[Signal] = []

    for index, candle in enumerate(candles):
        pivot_index = index - window - 1
        if pivot_index >= window:
            hi, lo = _pivot(candles, pivot_index, window)
            if hi is not None:
                highs.append(hi)
            if lo is not None:
                lows.append(lo)

        (
            active_side,
            classification,
            risk_factor,
            poi_target,
            h4_bias,
            h1_bias,
            m15_bias,
            h1_candles,
            h1_times,
        ) = _extract_context(bias_at, candle.time)

        def direction_allowed(side: str) -> bool:
            if active_side not in (side, "both"):
                return False
            opp = "bearish" if side == "buy" else "bullish"
            if classification == "INTRADAY_SWING" and h4_bias == opp:
                return False
            if classification != "RETRACEMENT" and h1_bias == opp:
                return False
            if timeframe in ("M1", "M5") and classification != "RETRACEMENT" and m15_bias == opp:
                return False
            return True

        if plan is not None:
            buying = plan.side == "buy"
            stop_touched = candle.low <= plan.stop if buying else candle.high >= plan.stop
            gap_through = candle.open < plan.entry if buying else candle.open > plan.entry
            touched_entry = candle.low <= plan.entry if buying else candle.high >= plan.entry
            still_valid = direction_allowed(plan.side)
            if stop_touched or not still_valid or gap_through:
                reason = (
                    "Stop touched before Order Block mitigation"
                    if stop_touched
                    else f"MTF regime alignment no longer supports this {plan.classification} setup"
                    if not still_valid
                    else "Candle opened beyond entry; intrabar fill sequence is unknown"
                )
                events.append(replace(plan, kind="cancelled", time=candle.time, reason=reason))
                plan = None
            elif touched_entry:
                events.append(
                    replace(
                        plan,
                        kind="retest",
                        time=candle.time,
                        reason="Completed candle mitigated planned Order Block / displacement zone",
                    )
                )
                plan = None
            elif index - plan_index >= config.entry_timeout:
                events.append(
                    replace(
                        plan,
                        kind="expired",
                        time=candle.time,
                        reason=f"No Order Block mitigation within {config.entry_timeout} completed candles",
                    )
                )
                plan = None
            continue

        if index < range_lookback or not highs or not lows:
            continue

        hist = candles[index - range_lookback:index]
        atr_bars = hist[-14:]
        atr = sum(b.high - b.low for b in atr_bars) / len(atr_bars)
        if atr <= 0:
            continue

        tr_high = max(b.high for b in hist)
        tr_low = min(b.low for b in hist)
        tr_span = tr_high - tr_low
        if tr_span < 3.0 * atr:
            continue

        if candidate is not None:
            buying = candidate["side"] == "buy"
            stop_touched = candle.low <= candidate["stop"] if buying else candle.high >= candidate["stop"]
            if stop_touched or (index - candidate["sweep_index"] > confirm_bars) or not direction_allowed(candidate["side"]):
                candidate = None
                continue

            clv = _close_location_value(candle)
            rng = candle.high - candle.low
            body = abs(candle.close - candle.open)
            confirmed = (
                candle.close > candidate["trigger"] and candle.close > candle.open and clv >= 0.55
                if buying
                else candle.close < candidate["trigger"] and candle.close < candle.open and clv <= 0.45
            )
            if confirmed and rng > 0 and (body / rng) < 0.40:
                confirmed = False

            if confirmed and _has_volume_effort(hist, candle):
                if session_filter and _is_dead_session(candle.time):
                    candidate = None
                    continue

                # H1 immediate 6-bar breakdown/breakout (CHoCH) guard against lagged trend bias
                if h1_candles and h1_times and classification != "RETRACEMENT":
                    hc = bisect_right(h1_times, candle.time)
                    if hc >= 7:
                        last_h1 = h1_candles[hc - 1]
                        lo6 = min(b.low for b in h1_candles[hc - 7:hc - 1])
                        hi6 = max(b.high for b in h1_candles[hc - 7:hc - 1])
                        if buying and last_h1.close < lo6:
                            candidate = None
                            continue
                        if not buying and last_h1.close > hi6:
                            candidate = None
                            continue

                extreme = candidate["extreme"]
                stop = candidate["stop"]
                if buying:
                    entry = max(extreme + 0.35 * (candle.close - extreme), candle.low)
                    entry = min(entry, candle.close - 0.10 * (candle.close - extreme))
                    risk = entry - stop
                    pos = (entry - tr_low) / tr_span
                    room_r = (tr_high - entry) / risk if risk > 0 else 0.0
                    loc_ok = pos <= max_zone_pos
                else:
                    entry = min(extreme - 0.35 * (extreme - candle.close), candle.high)
                    entry = max(entry, candle.close + 0.10 * (extreme - candle.close))
                    risk = stop - entry
                    pos = (entry - tr_low) / tr_span
                    room_r = (entry - tr_low) / risk if risk > 0 else 0.0
                    loc_ok = pos >= (1.0 - max_zone_pos)

                stop_floor = max(_min_structural_stop(pair, timeframe), min_stop_atr * atr)
                stop_ceil = max_stop_atr * atr
                if (
                    risk > 0
                    and loc_ok
                    and room_r >= min_room_r
                    and stop_floor <= risk <= stop_ceil
                    and (spread / risk) <= max_spread_risk_ratio
                ):
                    target = (
                        entry + config.reward_risk * risk
                        if buying
                        else entry - config.reward_risk * risk
                    )
                    if classification == "RETRACEMENT" and poi_target is not None:
                        if buying and poi_target > entry:
                            target = min(target, poi_target)
                        elif not buying and poi_target < entry:
                            target = max(target, poi_target)

                    eff_rr = abs(target - entry) / risk
                    if target > 0 and eff_rr >= min_room_r:
                        zone_low = min(entry, candle.close)
                        zone_high = max(entry, candle.close)
                        plan = Signal(
                            kind="setup",
                            time=candle.time,
                            setup_time=candle.time,
                            side=candidate["side"],
                            entry=entry,
                            stop=stop,
                            target=target,
                            gap_low=zone_low,
                            gap_high=zone_high,
                            expires=candle.time + interval * config.entry_timeout,
                            reason=(
                                f"[INSTITUTIONAL {classification}] {'Discount' if buying else 'Premium'} "
                                "liquidity sweep + displacement Order Block confirmation"
                            ),
                            classification=classification,
                            risk_factor=risk_factor,
                            poi_target=tr_high if buying else tr_low,
                        )
                        plan_index = index
                        events.append(plan)
                candidate = None
            continue

        low_sw = lows[-1]
        high_sw = highs[-1]
        bar_rng = candle.high - candle.low
        clv = _close_location_value(candle)

        if direction_allowed("buy") and ("buy", low_sw.index) not in consumed and candle.low < low_sw.price < candle.close:
            sw_pos = (low_sw.price - tr_low) / tr_span
            if sw_pos <= max_zone_pos and bar_rng >= 0.7 * atr and clv >= 0.50:
                consumed.add(("buy", low_sw.index))
                candidate = {
                    "side": "buy",
                    "sweep_index": index,
                    "trigger": max(candle.high, candle.close),
                    "stop": candle.low - config.stop_buffer,
                    "extreme": candle.low,
                }
        elif direction_allowed("sell") and ("sell", high_sw.index) not in consumed and candle.high > high_sw.price > candle.close:
            sw_pos = (high_sw.price - tr_low) / tr_span
            if sw_pos >= (1.0 - max_zone_pos) and bar_rng >= 0.7 * atr and clv <= 0.50:
                consumed.add(("sell", high_sw.index))
                candidate = {
                    "side": "sell",
                    "sweep_index": index,
                    "trigger": min(candle.low, candle.close),
                    "stop": candle.high + config.stop_buffer,
                    "extreme": candle.high,
                }

    return events
