"""Wyckoff Method + SMC Hybrid setup scanner.

Applies Richard Wyckoff's Five-Step Approach, Three Fundamental Laws
(Supply & Demand, Cause & Effect, Effort vs. Result), and Accumulation /
Distribution Schematics (Phases A-E):

1. Law of Cause & Effect: Defines the established multi-bar Trading Range and
   verifies adequate volatility Cause before looking for Spring/UTAD events.
2. Phase C (Spring / UTAD Shakeout): Requires liquidity sweeps to occur near
   Trading Range boundaries (Support for BUY Springs, Resistance for SELL UTADs)
   with immediate closing absorption back into the range.
3. Phase D (SOS / SOW Confirmation & Effort vs. Result): Waits for a closed
   directional Sign of Strength / Weakness candle with strong close location
   (and non-anemic volume Effort when volume data is available).
4. Phase D -> E (LPS / LPSY Entry & Room to Effect): Places the planned entry at
   a calibrated pullback inside the Spring/SOS zone, respecting minimum
   structural stop size and >= 1.3R room to the opposite range boundary.
5. Session Selection: Filters low-liquidity rollover and pre-London dead hours
   for intraday entries where spreads and erratic wicks distort stops.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable

from .models import Candle, Config, Signal, duration
from .strategy import _pivot, _validate_order


@dataclass(frozen=True)
class _WyckoffCandidate:
    side: str
    sweep_index: int
    trigger_level: float
    stop: float
    spring_extreme: float
    tr_target: float


def _close_location_value(candle: Candle) -> float:
    """Return close position within [candle.low, candle.high] in [0.0, 1.0]."""
    rng = candle.high - candle.low
    return (candle.close - candle.low) / rng if rng > 0 else 0.5


def _min_structural_stop(pair: str, timeframe: str) -> float:
    """Instrument- and timeframe-aware minimum stop floor to prevent spread whipsaws."""
    scale = 0.85 if timeframe == "M1" else (1.0 if timeframe == "M5" else 1.2)
    if pair == "XAU_USD":
        return 2.8 * scale
    if pair == "XAG_USD":
        return 0.12 * scale
    if "JPY" in pair:
        return 0.06 * scale
    return 0.0006 * scale


def _is_dead_session(bar_time: datetime) -> bool:
    """True outside liquid London/NY institutional hours (07:00-21:00 UTC)."""
    mins = bar_time.hour * 60 + bar_time.minute
    return mins < 7 * 60 or mins >= 21 * 60


def _has_volume_effort(history: list[Candle], bar: Candle, min_rel_volume: float = 0.60) -> bool:
    """Verify Wyckoff Effort vs. Result when volume is supplied (graceful fallback if vol==0)."""
    if not history or bar.volume <= 0:
        return True
    non_zero = [c.volume for c in history[-14:] if c.volume > 0]
    if len(non_zero) < max(3, len(history[-14:]) // 2):
        return True
    avg_vol = sum(non_zero) / len(non_zero)
    if avg_vol <= 0:
        return True
    return bar.volume >= min_rel_volume * avg_vol


def _resolve_context(
    bias_at: Callable[[datetime], Any],
    time: datetime,
) -> tuple[str, str, float, float | None, float | None, str, str, str, str]:
    val = bias_at(time)
    owner = getattr(bias_at, "__self__", None)
    tf_bias_fn = getattr(owner, "tf_bias", None)
    h4_bias = tf_bias_fn("H4", time) if callable(tf_bias_fn) else "neutral"
    h1_bias = tf_bias_fn("H1", time) if callable(tf_bias_fn) else "neutral"
    m15_bias = tf_bias_fn("M15", time) if callable(tf_bias_fn) else "neutral"

    if hasattr(val, "active_side"):
        return (
            val.active_side,
            getattr(val, "classification", "PRO_TREND"),
            getattr(val, "risk_factor", 1.0),
            getattr(val, "poi_target", None),
            getattr(val, "equilibrium", None),
            getattr(val, "phase", "EXPANSION"),
            h4_bias,
            h1_bias,
            m15_bias,
        )
    if isinstance(val, str):
        side = "buy" if val == "bullish" else ("sell" if val == "bearish" else ("both" if val == "both" else "none"))
        return side, "PRO_TREND", 1.0, None, None, "EXPANSION", "neutral", "neutral", "neutral"
    return "none", "NONE", 0.0, None, None, "CONSOLIDATION", "neutral", "neutral", "neutral"


def _allows_direction(
    side: str,
    timeframe: str,
    active_side: str,
    phase: str,
    classification: str,
    h4_bias: str,
    h1_bias: str,
    m15_bias: str,
    allow_consolidation_range: bool,
    allow_consolidation_m1: bool,
) -> bool:
    buying = side == "buy"
    opp = "bearish" if buying else "bullish"

    if active_side in (side, "both"):
        if classification == "INTRADAY_SWING" and h4_bias == opp:
            return False
        if classification != "RETRACEMENT" and h1_bias == opp:
            return False
        return True

    if allow_consolidation_range and phase == "CONSOLIDATION":
        if not allow_consolidation_m1 and timeframe == "M1":
            return False
        return h4_bias != opp and h1_bias != opp and m15_bias != opp
    return False


def wyckoff_scan(
    candles: list[Candle],
    config: Config,
    timeframe: str,
    bias_at: Callable[[datetime], Any],
    pair: str = "EUR_USD",
    *,
    allow_consolidation_range: bool = True,
    allow_consolidation_m1: bool = False,
    session_filter: bool = True,
    range_lookback: int = 48,
    min_stop_atr: float = 1.2,
    min_effect_r: float = 1.3,
) -> list[Signal]:
    """Scan closed candles for Wyckoff Phase C Spring/UTAD -> Phase D SOS/SOW -> LPS/LPSY."""
    _validate_order(candles)
    interval = duration(timeframe)
    window = config.swing_window
    if any(not isinstance(v, int) or isinstance(v, bool) for v in (window, config.sweep_timeout, config.entry_timeout)):
        raise ValueError("Swing window and expiry bars must be positive integers")

    highs = []
    lows = []
    consumed: set[tuple[str, int]] = set()
    candidate: _WyckoffCandidate | None = None
    plan: Signal | None = None
    plan_index = -1
    events: list[Signal] = []
    confirm_bars = min(6, config.sweep_timeout)

    for index, candle in enumerate(candles):
        pivot_index = index - window - 1
        if pivot_index >= window:
            high, low = _pivot(candles, pivot_index, window)
            if high is not None:
                highs.append(high)
            if low is not None:
                lows.append(low)

        active_side, classification, risk_factor, poi_target, equilibrium, phase, h4_bias, h1_bias, m15_bias = (
            _resolve_context(bias_at, candle.time)
        )

        if plan is not None:
            buying = plan.side == "buy"
            stop_touched = candle.low <= plan.stop if buying else candle.high >= plan.stop
            gap_through = candle.open < plan.entry if buying else candle.open > plan.entry
            touched_entry = candle.low <= plan.entry if buying else candle.high >= plan.entry
            still_valid = _allows_direction(
                plan.side,
                timeframe,
                active_side,
                phase,
                classification,
                h4_bias,
                h1_bias,
                m15_bias,
                allow_consolidation_range,
                allow_consolidation_m1,
            )
            if stop_touched or not still_valid or gap_through:
                reason = (
                    "Stop touched before valid Wyckoff LPS/LPSY retest"
                    if stop_touched
                    else f"Wyckoff/MTF context no longer supports this {plan.classification} setup"
                    if not still_valid
                    else "Candle opened beyond entry; intrabar sequence is unknown"
                )
                events.append(replace(plan, kind="cancelled", time=candle.time, reason=reason))
                plan = None
            elif touched_entry:
                events.append(
                    replace(
                        plan,
                        kind="retest",
                        time=candle.time,
                        reason="Completed candle reached planned Wyckoff LPS/LPSY entry zone",
                    )
                )
                plan = None
            elif index - plan_index >= config.entry_timeout:
                events.append(
                    replace(
                        plan,
                        kind="expired",
                        time=candle.time,
                        reason=f"No valid Wyckoff retest within {config.entry_timeout} completed candles",
                    )
                )
                plan = None
            continue

        if index < 30 or not highs or not lows:
            continue

        hist = candles[max(0, index - range_lookback):index]
        recent_atr_bars = hist[-14:]
        atr = sum(b.high - b.low for b in recent_atr_bars) / len(recent_atr_bars)
        if atr <= 0:
            continue

        tr_high = max(b.high for b in hist)
        tr_low = min(b.low for b in hist)
        tr_span = tr_high - tr_low
        if tr_span < 3.0 * atr:
            continue

        is_trending = classification in ("PRO_TREND", "INTRADAY_SWING")

        if candidate is not None:
            buying = candidate.side == "buy"
            stop_touched = candle.low <= candidate.stop if buying else candle.high >= candidate.stop
            if stop_touched or (index - candidate.sweep_index > confirm_bars):
                candidate = None
                continue

            if not _allows_direction(
                candidate.side,
                timeframe,
                active_side,
                phase,
                classification,
                h4_bias,
                h1_bias,
                m15_bias,
                allow_consolidation_range,
                allow_consolidation_m1,
            ):
                candidate = None
                continue

            clv = _close_location_value(candle)
            confirmed = (
                candle.close > candidate.trigger_level and candle.close > candle.open and clv >= 0.55
                if buying
                else candle.close < candidate.trigger_level and candle.close < candle.open and clv <= 0.45
            )
            if confirmed and _has_volume_effort(hist, candle):
                if session_filter and _is_dead_session(candle.time):
                    candidate = None
                    continue

                if buying:
                    entry = max(candidate.spring_extreme + 0.35 * (candle.close - candidate.spring_extreme), candle.low)
                    entry = min(entry, candle.close - 0.10 * (candle.close - candidate.spring_extreme))
                    stop = candidate.stop
                    risk = entry - stop
                    pos = (entry - tr_low) / tr_span
                    room_r = (tr_high - entry) / risk if risk > 0 else 0.0
                    pos_ok = pos <= (0.80 if is_trending else 0.55)
                    room_ok = True if is_trending else (room_r >= min_effect_r)
                    eq_ok = True if is_trending else (equilibrium is None or entry <= equilibrium)
                else:
                    entry = min(candidate.spring_extreme - 0.35 * (candidate.spring_extreme - candle.close), candle.high)
                    entry = max(entry, candle.close + 0.10 * (candidate.spring_extreme - candle.close))
                    stop = candidate.stop
                    risk = stop - entry
                    pos = (entry - tr_low) / tr_span
                    room_r = (entry - tr_low) / risk if risk > 0 else 0.0
                    pos_ok = pos >= (0.20 if is_trending else 0.45)
                    room_ok = True if is_trending else (room_r >= min_effect_r)
                    eq_ok = True if is_trending else (equilibrium is None or entry >= equilibrium)

                stop_floor = max(_min_structural_stop(pair, timeframe), min_stop_atr * atr)
                if pos_ok and eq_ok and room_ok and risk >= stop_floor:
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
                    if target > 0 and eff_rr >= 1.2:
                        setup_cls = classification if classification != "NONE" else "WYCKOFF_RANGE"
                        setup_risk = risk_factor if risk_factor > 0 else 0.75
                        zone_low = min(entry, candle.close)
                        zone_high = max(entry, candle.close)
                        plan = Signal(
                            kind="setup",
                            time=candle.time,
                            setup_time=candle.time,
                            side=candidate.side,
                            entry=entry,
                            stop=stop,
                            target=target,
                            gap_low=zone_low,
                            gap_high=zone_high,
                            expires=candle.time + interval * config.entry_timeout,
                            reason=(
                                f"[WYCKOFF {setup_cls}] Phase C {'Spring' if buying else 'UTAD'} "
                                f"+ Phase D {'SOS' if buying else 'SOW'}; planned {'LPS' if buying else 'LPSY'} entry"
                            ),
                            classification=setup_cls,
                            risk_factor=setup_risk,
                            poi_target=candidate.tr_target,
                        )
                        plan_index = index
                        events.append(plan)
                candidate = None
            continue

        low_sw = lows[-1]
        high_sw = highs[-1]
        bar_rng = candle.high - candle.low
        clv = _close_location_value(candle)

        can_buy = _allows_direction(
            "buy",
            timeframe,
            active_side,
            phase,
            classification,
            h4_bias,
            h1_bias,
            m15_bias,
            allow_consolidation_range,
            allow_consolidation_m1,
        )
        can_sell = _allows_direction(
            "sell",
            timeframe,
            active_side,
            phase,
            classification,
            h4_bias,
            h1_bias,
            m15_bias,
            allow_consolidation_range,
            allow_consolidation_m1,
        )

        if can_buy and ("buy", low_sw.index) not in consumed and candle.low < low_sw.price < candle.close:
            sw_pos = (low_sw.price - tr_low) / tr_span
            max_sw_pos = 0.75 if is_trending else 0.35
            eq_ok = True if is_trending else (equilibrium is None or candle.close <= equilibrium)
            if sw_pos <= max_sw_pos and bar_rng >= 0.7 * atr and clv >= 0.50 and eq_ok:
                consumed.add(("buy", low_sw.index))
                candidate = _WyckoffCandidate(
                    side="buy",
                    sweep_index=index,
                    trigger_level=max(candle.high, candle.close),
                    stop=candle.low - config.stop_buffer,
                    spring_extreme=candle.low,
                    tr_target=tr_high,
                )
        elif can_sell and ("sell", high_sw.index) not in consumed and candle.high > high_sw.price > candle.close:
            sw_pos = (high_sw.price - tr_low) / tr_span
            min_sw_pos = 0.25 if is_trending else 0.65
            eq_ok = True if is_trending else (equilibrium is None or candle.close >= equilibrium)
            if sw_pos >= min_sw_pos and bar_rng >= 0.7 * atr and clv <= 0.50 and eq_ok:
                consumed.add(("sell", high_sw.index))
                candidate = _WyckoffCandidate(
                    side="sell",
                    sweep_index=index,
                    trigger_level=min(candle.low, candle.close),
                    stop=candle.high + config.stop_buffer,
                    spring_extreme=candle.high,
                    tr_target=tr_low,
                )

    return events
