"""Automated trading orchestrator connecting the SMC signal scanner,

OANDA v20 execution, and the Telegram bot controller.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .broker import BrokerError, OandaBroker, format_price
from .context import AlignedBias
from .feeds import FeedError, OandaFeed
from .models import PAIRS, Config, Signal, config_for, duration
from .paper import PaperTrader
from .regime import HierarchicalRegimeDetector
from .state import State
from .strategy import scan
from .telegram import TelegramClient, TelegramController

logger = logging.getLogger("smc_bot.autotrader")


def currency_exposures(pair: str, side: str) -> set[tuple[str, str]]:
    """Return directional currency legs, e.g. ('EUR_JPY', 'buy') -> {('EUR', 'long'), ('JPY', 'short')}."""
    parts = pair.split("_")
    base, quote = (parts[0], parts[1]) if len(parts) == 2 else (pair, "USD")
    if side == "buy":
        return {(base, "long"), (quote, "short")}
    return {(base, "short"), (quote, "long")}


class AutoTrader:
    """Coordinates candle scanning, automated order execution, and Telegram alerts."""

    def __init__(
        self,
        broker: OandaBroker | None = None,
        telegram_client: TelegramClient | None = None,
        telegram_chat_id: str | int | None = None,
        risk_pct: float = 1.0,
        paused: bool = False,
        dry_run: bool = False,
        pairs: list[str] | None = None,
        timeframes: list[str] | None = None,
        live: bool = False,
        verbose: bool = True,
        paper_trader: PaperTrader | None = None,
        trend_timeframes: list[str] | tuple[str, ...] | None = None,
        engine: str = "hierarchical",
        quality: str = "institutional",
        max_open_positions: int = 4,
        correlation_guard: bool = True,
        cooldown_minutes: int = 90,
    ):
        self.broker = broker
        self.telegram_client = telegram_client
        self.telegram_chat_id = telegram_chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")
        self.risk_pct = risk_pct
        self.paused = paused
        self.dry_run = dry_run
        self.pairs = pairs or list(PAIRS)
        self.timeframes = timeframes or ["M5", "M15"]
        self.live = live
        self.verbose = verbose
        self.paper_trader = paper_trader
        self.trend_timeframes = list(trend_timeframes) if trend_timeframes else ["H1", "H4", "D"]
        self.engine = engine
        self.quality = quality
        self.max_open_positions = max_open_positions
        self.correlation_guard = correlation_guard
        self.cooldown_minutes = cooldown_minutes
        self.active_orders: dict[str, str] = {}  # signal_key -> broker_order_id

    def send_alert(self, text: str) -> None:
        """Send message to Telegram if configured."""
        if self.telegram_client and self.telegram_chat_id:
            try:
                self.telegram_client.send_message(self.telegram_chat_id, text)
            except Exception as exc:
                print(f"[Telegram Error] {exc}", file=sys.stderr)

    def handle_signal(self, signal: Signal, pair: str, timeframe: str) -> None:
        """React to strategy signal: place/cancel orders and notify Telegram."""
        sig_key = f"{pair}:{timeframe}:{signal.setup_time.isoformat()}:{signal.side}"
        quality_label = getattr(self, "quality", "institutional")

        if signal.kind == "setup":
            new_exp = currency_exposures(pair, signal.side)
            # Guard: Prevent duplicate pair risk, correlated currency stacking, heat overload, and revenge entries
            if self.paper_trader:
                open_count = sum(1 for p in self.paper_trader.positions if p.status == "OPEN")
                if open_count >= self.max_open_positions:
                    if self.verbose:
                        print(f"[{pair}] {timeframe} Setup skipped: Max open positions ({self.max_open_positions}) reached")
                    return
                for p in self.paper_trader.positions:
                    if p.pair == pair and p.status in ("PENDING", "OPEN"):
                        if self.verbose:
                            print(f"[{pair}] {timeframe} Setup skipped: Active position #{p.id} ({p.timeframe}) is already {p.status}")
                        return
                    if self.correlation_guard and p.status in ("PENDING", "OPEN"):
                        if new_exp & currency_exposures(p.pair, p.side):
                            if self.verbose:
                                print(
                                    f"[{pair}] {timeframe} Setup skipped: Correlated currency exposure with active {p.pair} {p.side.upper()}"
                                )
                            return
                    if p.pair == pair and p.side == signal.side and p.status == "LOSS" and p.closed_time:
                        try:
                            closed_dt = datetime.fromisoformat(p.closed_time)
                            if (signal.time - closed_dt) < timedelta(minutes=self.cooldown_minutes):
                                if self.verbose:
                                    print(
                                        f"[{pair}] {timeframe} Setup skipped: {self.cooldown_minutes}m post-loss cooldown on {signal.side.upper()}"
                                    )
                                return
                        except ValueError:
                            pass
            elif self.active_orders:
                for active_key in self.active_orders:
                    kp = active_key.split(":")
                    if len(kp) >= 4:
                        act_pair, act_side = kp[0], kp[-1]
                        if act_pair == pair:
                            return
                        if self.correlation_guard and (new_exp & currency_exposures(act_pair, act_side)):
                            return

            order_status = "⚠️ Execution Paused"
            units_text = "N/A"
            risk_usd = 0.0

            classification = getattr(signal, "classification", "PRO_TREND")
            risk_factor = getattr(signal, "risk_factor", 1.0)
            effective_risk_pct = self.risk_pct * risk_factor
            poi_target = getattr(signal, "poi_target", None)

            if not self.paused and self.broker:
                try:
                    summary = self.broker.get_account_summary()
                    nav = float(summary.get("NAV", summary.get("balance", 0.0)))
                    risk_usd = nav * (effective_risk_pct / 100.0)
                    units = self.broker.calculate_units(
                        pair, signal.side, signal.entry, signal.stop, risk_pct=effective_risk_pct
                    )
                    if isinstance(units, float):
                        units_text = f"{units:.2f} lots"
                    else:
                        units_text = f"{abs(units):,} units ({abs(units)/100000:.2f} lots)" if pair != "XAU_USD" else f"{abs(units)} oz"

                    if self.dry_run:
                        order_status = "🧪 Simulated (Dry Run - No Order Sent)"
                    elif self.paper_trader and self.broker is self.paper_trader:
                        order_status = "📝 Paper Limit Order Placed (Virtual)"
                    else:
                        resp = self.broker.create_limit_order(
                            pair=pair,
                            side=signal.side,
                            entry=signal.entry,
                            stop=signal.stop,
                            target=signal.target,
                            units=units,
                            client_tag=f"smc_{pair}_{timeframe}",
                        )
                        order_created = resp.get("orderCreateTransaction", {})
                        order_id = order_created.get("id") or resp.get("lastTransactionID", "Unknown")
                        self.active_orders[sig_key] = str(order_id)
                        order_status = f"✅ Limit Order #{order_id} Placed ({'Live' if self.live else 'Practice'})"

                except Exception as exc:
                    order_status = f"❌ Execution Failed: {exc}"
            elif self.paused:
                order_status = "⏸️ Auto-Trading Paused (Alert Only)"

            side_emoji = "🟢" if signal.side == "buy" else "🔴"
            action = f"{signal.side.upper()} LIMIT"
            type_icon = (
                "🏛️"
                if classification == "WYCKOFF_RANGE"
                else ("🚀" if classification == "PRO_TREND" else ("🔄" if classification == "RETRACEMENT" else "🎯"))
            )
            if risk_factor >= 1.0:
                risk_label = "Full 1.0x Risk"
            elif risk_factor <= 0.5:
                risk_label = "Half 0.5x Risk (Retracement)"
            else:
                risk_label = f"{risk_factor:.2f}x Risk (Range)"
            poi_line = f"• <b>Anchor POI:</b> <code>{format_price(pair, poi_target)}</code>\n" if poi_target else ""
            zone_label = (
                "OB / Zone"
                if quality_label == "institutional"
                else ("LPS / Zone" if quality_label == "wyckoff" else "FVG Range")
            )

            msg = (
                f"{type_icon} <b>SMC SETUP: {pair} ({timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Type:</b> <b>{classification.replace('_', ' ')}</b> ({risk_label})\n"
                f"• <b>Action:</b> {side_emoji} <b>{action}</b>\n"
                f"• <b>Entry:</b> <code>{format_price(pair, signal.entry)}</code>\n"
                f"• <b>Stop Loss:</b> <code>{format_price(pair, signal.stop)}</code>\n"
                f"• <b>Take Profit:</b> <code>{format_price(pair, signal.target)}</code>\n"
                f"{poi_line}"
                f"• <b>{zone_label}:</b> {format_price(pair, signal.gap_low)} – {format_price(pair, signal.gap_high)}\n"
                f"• <b>Position Size:</b> {units_text}\n"
                f"• <b>Planned Risk:</b> ${risk_usd:,.2f} ({effective_risk_pct:.2f}%)\n"
                f"• <b>Status:</b> {order_status}\n"
                f"• <b>Expiry:</b> ~{signal.expires.strftime('%H:%M UTC')}\n"
            )
            if self.verbose:
                print(f"[{signal.time.isoformat()}] {pair} {timeframe} [{classification}] SETUP -> {order_status}")
            if self.paper_trader:
                self.paper_trader.on_setup(signal, pair, timeframe)
            self.send_alert(msg)

        elif signal.kind == "retest":
            msg = (
                f"🔔 <b>SMC RETEST: {pair} ({timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"Completed candle touched entry price <code>{format_price(pair, signal.entry)}</code>.\n"
                f"If order was pending, it was filled."
            )
            if self.verbose:
                print(f"[{signal.time.isoformat()}] {pair} {timeframe} RETEST")
            self.send_alert(msg)

        elif signal.kind in ("cancelled", "expired"):
            order_info = ""
            order_id = self.active_orders.pop(sig_key, None)
            if order_id and self.broker and not self.dry_run:
                try:
                    self.broker.cancel_order(order_id)
                    order_info = f"\n• <b>Order Action:</b> Cancelled pending order #{order_id}"
                except Exception:
                    order_info = f"\n• <b>Order Action:</b> Pending order #{order_id} cleared"

            icon = "❌" if signal.kind == "cancelled" else "⏳"
            header = "SETUP CANCELLED" if signal.kind == "cancelled" else "SETUP EXPIRED"
            msg = (
                f"{icon} <b>SMC {header}: {pair} ({timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Reason:</b> {signal.reason}"
                f"{order_info}"
            )
            if self.verbose:
                print(f"[{signal.time.isoformat()}] {pair} {timeframe} {signal.kind.upper()} -> {signal.reason}")
            if self.paper_trader:
                self.paper_trader.cancel_pending(pair, timeframe, signal.reason)
            self.send_alert(msg)


def _resolve_stream_config(
    pair: str,
    timeframe: str,
    quality: str,
    swing_window: int,
    reward_risk: float,
    sweep_bars: int,
    entry_bars: int,
    fx_buffer: float,
    gold_buffer: float,
    fx_gap: float,
    gold_gap: float,
) -> Config:
    """Resolve instrument- and timeframe-appropriate Config without cross-asset bleed."""
    is_gold = pair == "XAU_USD"
    is_standard_fx = pair not in ("XAU_USD", "XAG_USD") and "JPY" not in pair
    is_m1 = timeframe == "M1"

    overrides: dict[str, object] = {
        "swing_window": swing_window,
        "reward_risk": reward_risk,
        "sweep_timeout": sweep_bars if is_m1 or sweep_bars != 24 else 12,
        "entry_timeout": entry_bars if is_m1 or entry_bars != 24 else 12,
    }
    if is_gold:
        if gold_buffer not in (0.1, 0.15):
            overrides["stop_buffer"] = gold_buffer
        if gold_gap not in (0.05, 0.15):
            overrides["min_gap"] = gold_gap
    elif is_standard_fx:
        if fx_buffer not in (0.0001, 0.00015):
            overrides["stop_buffer"] = fx_buffer
        if is_m1 and fx_gap == 0.00002:
            overrides["min_gap"] = 0.00002
        elif fx_gap not in (0.00005, 0.00008, 0.00002):
            overrides["min_gap"] = fx_gap

    return config_for(pair, quality=quality, **overrides)


def _dispatch_paper_events(trader: AutoTrader, resolved: list[dict[str, Any]]) -> None:
    """Send Telegram notifications and console logs for resolved paper trading events."""
    if not trader.paper_trader:
        return
    for ev in resolved:
        ev_type = ev.get("type")
        pos = ev["position"]
        if ev_type == "FILLED":
            be_trig = getattr(trader.paper_trader, "be_trigger_r", 1.3)
            be_off = getattr(trader.paper_trader, "be_offset_r", 0.15)
            be_note = (
                f"Auto BE @ +{be_trig:.1f}R -> +{be_off:.2f}R"
                if be_trig is not None
                else "Fixed TP/SL"
            )
            fill_msg = (
                f"📬 <b>SMC PAPER ORDER FILLED: {pos.pair} ({pos.timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Side:</b> {pos.side.upper()}\n"
                f"• <b>Fill Price:</b> <code>{format_price(pos.pair, pos.entry)}</code>\n"
                f"• <b>Target:</b> <code>{format_price(pos.pair, pos.target)}</code>\n"
                f"• <b>Stop:</b> <code>{format_price(pos.pair, pos.stop)}</code>\n"
                f"Position is now OPEN and actively tracking TP/SL ({be_note})."
            )
            trader.send_alert(fill_msg)
            print(f"[{pos.pair}] {pos.timeframe} PAPER ORDER FILLED @ {format_price(pos.pair, pos.entry)}")
        elif ev_type == "BREAK_EVEN":
            be_trig = getattr(trader.paper_trader, "be_trigger_r", 1.3) or 1.0
            be_off = getattr(trader.paper_trader, "be_offset_r", 0.0)
            be_msg = (
                f"🛡️ <b>SMC BREAK-EVEN ACTIVATED: {pos.pair} ({pos.timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Trigger:</b> Profit reached +{be_trig:.1f}R!\n"
                f"• <b>Action:</b> Stop Loss moved to <code>{format_price(pos.pair, pos.stop)}</code> (+{be_off:.2f}R locked)\n"
                f"• <b>Status:</b> Position is now 100% <b>RISK-FREE</b>."
            )
            trader.send_alert(be_msg)
            print(f"[{pos.pair}] {pos.timeframe} BREAK-EVEN ACTIVATED @ {format_price(pos.pair, pos.entry)}")
        elif ev_type in ("EXPIRED", "CANCELLED"):
            icon = "⏳" if ev_type == "EXPIRED" else "❌"
            msg = (
                f"{icon} <b>PAPER ORDER {ev_type}: {pos.pair} ({pos.timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Reason:</b> {pos.close_reason}"
            )
            trader.send_alert(msg)
            print(f"[{pos.pair}] {pos.timeframe} PAPER ORDER {ev_type}: {pos.close_reason}")
        elif ev_type == "CLOSED":
            res = ev["result"]
            icon = "🎯" if res == "WIN" else ("🛡️" if res == "BREAK_EVEN" else "🛑")
            exit_str = format_price(pos.pair, pos.close_price) if pos.close_price is not None else "N/A"
            msg = (
                f"{icon} <b>SMC PAPER TRADE RESOLVED: {pos.pair} ({pos.timeframe})</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Outcome:</b> <b>{res.replace('_', ' ')}</b>\n"
                f"• <b>Realized:</b> {pos.realized_r:+.1f}R (${pos.realized_pnl:+,.2f})\n"
                f"• <b>Exit Price:</b> <code>{exit_str}</code>\n"
                f"• <b>Reason:</b> {pos.close_reason}\n"
                f"• <b>Paper Balance:</b> ${trader.paper_trader.balance:,.2f}\n\n"
                f"Type /stats to see overall win rate and profit factor."
            )
            trader.send_alert(msg)


def run_autotrader(
    broker: OandaBroker | None,
    feed: OandaFeed,
    telegram_client: TelegramClient | None,
    telegram_chat_id: str | int | None,
    pairs: list[str],
    timeframes: list[str],
    state_path: str = "autotrade_state.json",
    risk_pct: float = 1.0,
    interval: float = 30.0,
    swing_window: int = 2,
    reward_risk: float = 1.8,
    sweep_bars: int = 12,
    entry_bars: int = 12,
    fx_buffer: float = 0.0001,
    gold_buffer: float = 0.1,
    fx_gap: float = 0.00005,
    gold_gap: float = 0.05,
    count: int = 300,
    dry_run: bool = False,
    live: bool = False,
    paper_trader: PaperTrader | None = None,
    intraday_trend: bool = False,
    trend_timeframes: list[str] | tuple[str, ...] | None = None,
    engine: str = "hierarchical",
    quality: str = "institutional",
) -> int:
    """Main execution loop for scanning and trading."""
    trend_frames: tuple[str, ...]
    if engine == "hierarchical":
        trend_frames = ("M15", "H1", "H4", "D")
    elif trend_timeframes:
        trend_frames = tuple(trend_timeframes)
    elif intraday_trend:
        trend_frames = ("H1", "H4")
    elif engine == "standalone":
        trend_frames = ()
    else:
        trend_frames = ("H1", "H4", "D")

    state = State(Path(state_path))
    trader = AutoTrader(
        broker=broker,
        telegram_client=telegram_client,
        telegram_chat_id=telegram_chat_id,
        risk_pct=risk_pct,
        dry_run=dry_run,
        pairs=pairs,
        timeframes=timeframes,
        live=live,
        paper_trader=paper_trader,
        trend_timeframes=trend_frames,
        engine=engine,
        quality=quality,
    )

    quality_banner = (
        "🏦 Institutional Sweep + Order Block"
        if quality == "institutional"
        else ("🏛️ Wyckoff + SMC Hybrid" if quality == "wyckoff" else ("💎 High Conviction" if quality == "high" else "Standard"))
    )
    controller: TelegramController | None = None
    if telegram_client and telegram_chat_id:
        controller = TelegramController(
            client=telegram_client,
            allowed_chat_ids={telegram_chat_id},
            autotrader=trader,
        )
        controller.start()
        trader.send_alert(
            f"🚀 <b>Forex SMC Auto-Trader Started</b>\n"
            f"• <b>Engine:</b> {engine.replace('_', ' ').title()}\n"
            f"• <b>Quality Filter:</b> {quality_banner}\n"
            f"• <b>Pairs:</b> {', '.join(pairs)}\n"
            f"• <b>Timeframes:</b> {', '.join(timeframes)}\n"
            f"• <b>Trend Filter:</b> {', '.join(trend_frames) if trend_frames else 'Standalone Blueprint'}\n"
            f"• <b>Risk:</b> {risk_pct:.2f}%\n"
            f"• <b>Mode:</b> {'Dry Run (Simulated)' if dry_run else ('LIVE' if live else 'Practice')}\n"
            f"Send /help to view controls."
        )

    print(f"AutoTrader active. Monitoring {', '.join(pairs)} on {', '.join(timeframes)} [Quality: {quality.upper()}].")
    print(f"SMC Engine: {engine.upper()} | Context: {', '.join(trend_frames) if trend_frames else 'Standalone'}")
    print("Press Ctrl+C to stop.")

    warmed_up: dict[str, bool] = {}

    try:
        while True:
            started = time.monotonic()
            for pair in pairs:
                try:
                    bundle = feed.bundle(pair, tuple(timeframes), trend_timeframes=trend_frames if trend_frames else None)

                    detector: HierarchicalRegimeDetector | None = None
                    bias: AlignedBias | None = None
                    if engine == "hierarchical":
                        detector = HierarchicalRegimeDetector(
                            bundle,
                            macro_timeframes=("H4", "D"),
                            intermediate_timeframes=("M15", "H1"),
                            swing_window=swing_window,
                        )
                        bias_fn = detector.evaluate_at
                    elif engine == "standalone":
                        bias_fn = lambda _: "both"
                    else:
                        bias = AlignedBias(bundle, swing_window, trend_timeframes=trend_frames)
                        bias_fn = bias

                    for tf in timeframes:
                        candles = bundle[tf]
                        if not candles:
                            continue
                        latest = candles[-1].time

                        if detector:
                            reg = detector.evaluate_at(latest)
                            status_info = f"Phase: {reg.phase} (Macro: {reg.macro_bias.upper()}, Inter: {reg.intermediate_bias.upper()}) | Active: {reg.active_side.upper()} ({reg.classification})"
                        elif bias:
                            cur_bias = bias(latest)
                            bias_info = " ".join(f"{k}={v}" for k, v in bias.values_at(latest).items())
                            status_info = f"Trend: {cur_bias.upper()} ({bias_info})"
                        else:
                            status_info = "Standalone Blueprint"

                        stream_key = f"{pair}:{tf}"
                        if stream_key not in warmed_up:
                            warmed_up[stream_key] = True
                            print(f"[{pair}] {tf} Active | {status_info} | Watching close: {latest.strftime('%H:%M:%S UTC')}")

                        checkpoint = state.last(stream_key)
                        if checkpoint is not None and latest <= checkpoint:
                            continue

                        # 1. Resolve existing paper orders on newly closed bar BEFORE emitting new setups
                        if trader.paper_trader:
                            last_bar = candles[-1]
                            resolved = trader.paper_trader.on_candle(
                                pair,
                                last_bar.high,
                                last_bar.low,
                                last_bar.time,
                                candle_open=last_bar.open,
                                timeframe=tf,
                            )
                            _dispatch_paper_events(trader, resolved)

                        # 2. Scan for new closed-candle setups
                        cfg = _resolve_stream_config(
                            pair,
                            tf,
                            quality,
                            swing_window,
                            reward_risk,
                            sweep_bars,
                            entry_bars,
                            fx_buffer,
                            gold_buffer,
                            fx_gap,
                            gold_gap,
                        )
                        events = scan(candles, cfg, tf, bias_fn, pair=pair)
                        now = datetime.now(timezone.utc)
                        if checkpoint is None:
                            # Initial stream warmup: mark current latest candle so only new closed bars trade
                            pass
                        else:
                            print(f"[{pair}] {tf} Bar closed @ {latest.strftime('%H:%M:%S UTC')} | {status_info} | Scanning...")
                            fresh = now - 2 * duration(tf)
                            for event in events:
                                if event.time > checkpoint and event.time >= fresh:
                                    trader.handle_signal(event, pair, tf)

                        state.advance(f"{pair}:{tf}", latest)

                except (ValueError, OSError, FeedError, BrokerError) as exc:
                    print(f"[{pair}] Error: {exc}", file=sys.stderr)

            elapsed = time.monotonic() - started
            time.sleep(max(1.0, interval - elapsed))

    except KeyboardInterrupt:
        print("\nStopping AutoTrader...")
        if controller:
            controller.stop()
        trader.send_alert("🛑 <b>Forex SMC Auto-Trader Stopped.</b>")
        return 0
