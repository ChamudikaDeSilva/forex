"""Paper trading simulation engine and performance metrics calculator.

Simulates execution, tracks limit order fills, stop losses, and profit targets,
and computes institutional trading metrics: Win Rate, Profit Factor, Max Drawdown,
Total R-multiples, and Expectancy without risking real capital.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any

from .broker import format_price
from .models import Signal, TIMEFRAMES, duration


def _parse_iso(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(stamp)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass
class PaperPosition:
    id: str
    pair: str
    timeframe: str
    side: str  # "buy" or "sell"
    entry: float
    stop: float
    target: float
    units: float
    risk_usd: float
    reward_risk: float
    status: str  # "PENDING", "OPEN", "WIN", "LOSS", "CANCELLED", "EXPIRED", "BREAK_EVEN"
    setup_time: str
    filled_time: str | None = None
    closed_time: str | None = None
    realized_r: float = 0.0
    realized_pnl: float = 0.0
    close_price: float | None = None
    close_reason: str = ""
    classification: str = "PRO_TREND"
    initial_stop: float | None = None
    is_break_even: bool = False
    expires: str | None = None

    def __post_init__(self) -> None:
        if self.initial_stop is None:
            self.initial_stop = self.stop


class PaperTrader:
    """Zero-risk paper trading broker that tracks positions and performance."""

    def __init__(
        self,
        initial_balance: float = 10000.0,
        risk_pct: float = 1.0,
        state_file: str | Path = "paper_trades.json",
        be_trigger_r: float | None = 1.0,
        be_offset_r: float = 0.0,
    ):
        self.initial_balance = initial_balance
        self.balance = initial_balance
        self.risk_pct = risk_pct
        self.state_file = Path(state_file)
        self.be_trigger_r = be_trigger_r
        self.be_offset_r = be_offset_r
        self.positions: list[PaperPosition] = []
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.balance = float(data.get("balance", self.initial_balance))
            self.positions = [PaperPosition(**p) for p in data.get("positions", [])]
        except Exception:
            pass

    def save(self) -> None:
        try:
            data = {
                "initial_balance": self.initial_balance,
                "balance": self.balance,
                "positions": [asdict(p) for p in self.positions],
            }
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(prefix=f".{self.state_file.name}.", dir=self.state_file.parent)
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as file:
                    json.dump(data, file, indent=2)
                    file.flush()
                os.replace(temporary, self.state_file)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except Exception:
            pass

    def reset(self, new_balance: float | None = None) -> None:
        """Reset paper trading state to clean starting balance."""
        if new_balance is not None:
            self.initial_balance = new_balance
        self.balance = self.initial_balance
        self.positions = []
        self.save()

    def get_account_summary(self) -> dict[str, Any]:
        """Conform to Broker summary interface."""
        unrealized = 0.0
        open_count = 0
        for p in self.positions:
            if p.status == "OPEN":
                open_count += 1

        nav = self.balance + unrealized
        return {
            "account_id": "PAPER_TRADING",
            "NAV": nav,
            "balance": self.balance,
            "currency": "USD",
            "unrealizedPL": unrealized,
            "marginUsed": 0.0,
            "marginAvailable": nav,
            "openTradeCount": open_count,
        }

    def calculate_units(
        self,
        pair: str,
        side: str,
        entry: float,
        stop: float,
        risk_pct: float = 1.0,
    ) -> float:
        precision = 2 if pair == "XAU_USD" else (3 if "JPY" in pair or pair == "XAG_USD" else 5)
        distance = round(abs(entry - stop), precision)
        if distance <= 0:
            raise ValueError("Stop loss distance must be positive")
        risk_usd = self.balance * (risk_pct / 100.0)
        if pair == "XAU_USD":
            lots = risk_usd / (100.0 * distance)
        elif pair == "XAG_USD":
            lots = risk_usd / (5000.0 * distance)
        elif "JPY" in pair:
            lots = (risk_usd * entry) / (100000.0 * distance)
        else:
            lots = risk_usd / (100000.0 * distance)
        return max(0.01, round(lots, 2))

    def create_limit_order(
        self,
        pair: str,
        side: str,
        entry: float,
        stop: float,
        target: float,
        units: float | None = None,
        risk_pct: float = 1.0,
        client_tag: str | None = None,
    ) -> dict[str, Any]:
        """Conform to Broker interface for limit order creation."""
        order_id = f"paper_{pair}_{int(datetime.now(timezone.utc).timestamp())}"
        return {
            "orderCreateTransaction": {"id": order_id},
            "lastTransactionID": order_id,
        }

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Conform to Broker interface for cancelling a pending order."""
        for p in self.positions:
            if p.id == order_id and p.status == "PENDING":
                p.status = "CANCELLED"
                p.close_reason = "Order cancelled"
                self.save()
                break
        return {"orderCancelTransaction": {"orderID": order_id}}

    def get_open_trades(self) -> list[dict[str, Any]]:
        """Conform to Broker interface for listing active trades."""
        trades = []
        for p in self.positions:
            if p.status == "OPEN":
                signed = p.units if p.side == "buy" else -p.units
                trades.append({
                    "id": p.id,
                    "instrument": p.pair,
                    "currentUnits": str(signed),
                    "price": format_price(p.pair, p.entry),
                    "unrealizedPL": "0.0",
                })
        return trades

    def get_pending_orders(self) -> list[dict[str, Any]]:
        """Conform to Broker interface for listing pending orders."""
        orders = []
        for p in self.positions:
            if p.status == "PENDING":
                signed = p.units if p.side == "buy" else -p.units
                orders.append({
                    "id": p.id,
                    "instrument": p.pair,
                    "units": str(signed),
                    "price": format_price(p.pair, p.entry),
                    "type": "LIMIT",
                })
        return orders

    def close_trade(self, trade_id: str) -> dict[str, Any]:
        """Conform to Broker interface for manually closing a trade."""
        for p in self.positions:
            if p.id == trade_id and p.status == "OPEN":
                p.status = "CANCELLED"
                p.closed_time = datetime.now(timezone.utc).isoformat()
                p.close_reason = "Closed manually via /closeall"
                self.save()
                break
        return {"orderCreateTransaction": {"id": trade_id}}

    def on_setup(self, signal: Signal, pair: str, timeframe: str) -> PaperPosition | None:
        """Place a virtual limit order when SMC setup appears."""
        # Only allow 1 active (PENDING or OPEN) position per pair & timeframe
        for p in self.positions:
            if p.pair == pair and p.timeframe == timeframe and p.status in ("PENDING", "OPEN"):
                return None

        pos_id = f"paper_{pair}_{timeframe}_{int(datetime.now(timezone.utc).timestamp())}"
        eff_risk_pct = self.risk_pct * getattr(signal, "risk_factor", 1.0)
        lots = self.calculate_units(pair, signal.side, signal.entry, signal.stop, eff_risk_pct)
        risk_usd = self.balance * (eff_risk_pct / 100.0)
        rr = round(abs(signal.target - signal.entry) / abs(signal.entry - signal.stop), 2)

        pos = PaperPosition(
            id=pos_id,
            pair=pair,
            timeframe=timeframe,
            side=signal.side,
            entry=signal.entry,
            stop=signal.stop,
            target=signal.target,
            units=lots,
            risk_usd=risk_usd,
            reward_risk=rr,
            status="PENDING",
            setup_time=signal.setup_time.isoformat(),
            classification=getattr(signal, "classification", "PRO_TREND"),
            initial_stop=signal.stop,
            is_break_even=False,
            expires=signal.expires.isoformat(),
        )
        self.positions.append(pos)
        self.save()
        return pos

    def on_candle(
        self,
        pair: str,
        candle_high: float,
        candle_low: float,
        candle_time: datetime,
        candle_open: float | None = None,
        timeframe: str | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate open & pending paper orders against incoming price action."""
        events: list[dict[str, Any]] = []
        bar_span = duration(timeframe) if (timeframe and timeframe in TIMEFRAMES) else None

        for p in self.positions:
            if p.pair != pair:
                continue
            if timeframe is not None and p.timeframe != timeframe:
                continue

            buying = p.side == "buy"
            just_filled = False

            # 1. Check if pending order gets filled, expired, or invalidated
            if p.status == "PENDING":
                setup_dt = _parse_iso(p.setup_time)
                bar_start = candle_time - bar_span if bar_span is not None else candle_time
                if setup_dt is not None and bar_start < setup_dt:
                    continue

                expires_dt = _parse_iso(p.expires)
                if expires_dt is not None and candle_time > expires_dt:
                    p.status = "EXPIRED"
                    p.closed_time = candle_time.isoformat()
                    p.close_reason = "Setup expired before limit fill"
                    events.append({"type": "EXPIRED", "position": p})
                    continue

                if candle_open is not None:
                    gap_through = candle_open < p.entry if buying else candle_open > p.entry
                    if gap_through:
                        p.status = "CANCELLED"
                        p.closed_time = candle_time.isoformat()
                        p.close_reason = "Candle opened beyond entry before fill"
                        events.append({"type": "CANCELLED", "position": p})
                        continue

                stop_first = candle_low <= p.stop if buying else candle_high >= p.stop
                touched_entry = candle_low <= p.entry if buying else candle_high >= p.entry
                if stop_first and not touched_entry:
                    p.status = "CANCELLED"
                    p.closed_time = candle_time.isoformat()
                    p.close_reason = "Stop touched before limit fill"
                    events.append({"type": "CANCELLED", "position": p})
                    continue
                if touched_entry:
                    p.status = "OPEN"
                    p.filled_time = candle_time.isoformat()
                    just_filled = True
                    events.append({"type": "FILLED", "position": p})

            # 2. Check open position conservatively: SL first, then TP, then Break-Even arming on surviving bars
            if p.status == "OPEN":
                init_stop = p.initial_stop if p.initial_stop is not None else p.stop
                r_dist = abs(p.entry - init_stop)

                hit_stop = candle_low <= p.stop if buying else candle_high >= p.stop
                if hit_stop:
                    if p.is_break_even:
                        locked_r = (
                            ((p.stop - p.entry) if buying else (p.entry - p.stop)) / r_dist
                            if r_dist > 0
                            else 0.0
                        )
                        p.status = "BREAK_EVEN"
                        p.realized_r = round(locked_r, 2)
                        p.realized_pnl = round(p.risk_usd * locked_r, 2)
                        p.close_price = p.stop
                        p.closed_time = candle_time.isoformat()
                        p.close_reason = f"Break-even stop triggered ({p.realized_r:+.2f}R / ${p.realized_pnl:+,.2f})"
                        self.balance += p.realized_pnl
                        events.append({"type": "CLOSED", "result": "BREAK_EVEN", "position": p})
                    else:
                        p.status = "LOSS"
                        p.realized_r = -1.0
                        p.realized_pnl = -p.risk_usd
                        p.close_price = p.stop
                        p.closed_time = candle_time.isoformat()
                        p.close_reason = "Stop loss hit (-1.0R)"
                        self.balance += p.realized_pnl
                        events.append({"type": "CLOSED", "result": "LOSS", "position": p})
                    continue

                hit_target = candle_high >= p.target if buying else candle_low <= p.target
                if hit_target:
                    p.status = "WIN"
                    p.realized_r = p.reward_risk
                    p.realized_pnl = p.risk_usd * p.reward_risk
                    p.close_price = p.target
                    p.closed_time = candle_time.isoformat()
                    p.close_reason = f"Target hit (+{p.reward_risk:.1f}R)"
                    self.balance += p.realized_pnl
                    events.append({"type": "CLOSED", "result": "WIN", "position": p})
                    continue

                # Arm Break-Even on subsequent surviving bars (prevents same-bar fill/stop ambiguity)
                if (
                    not just_filled
                    and not p.is_break_even
                    and self.be_trigger_r is not None
                    and r_dist > 0
                ):
                    trig_dist = self.be_trigger_r * r_dist
                    reached_be = (
                        candle_high >= p.entry + trig_dist
                        if buying
                        else candle_low <= p.entry - trig_dist
                    )
                    if reached_be:
                        lock_dist = self.be_offset_r * r_dist
                        p.stop = (p.entry + lock_dist) if buying else (p.entry - lock_dist)
                        p.is_break_even = True
                        events.append({"type": "BREAK_EVEN", "position": p})

        if events:
            self.save()
        return events

    def cancel_pending(self, pair: str, timeframe: str, reason: str = "Setup cancelled") -> list[PaperPosition]:
        cancelled = []
        for p in self.positions:
            if p.pair == pair and p.timeframe == timeframe and p.status == "PENDING":
                p.status = "CANCELLED"
                p.close_reason = reason
                cancelled.append(p)
        if cancelled:
            self.save()
        return cancelled

    def get_metrics(self) -> dict[str, Any]:
        """Compute comprehensive performance statistics."""
        closed = [p for p in self.positions if p.status in ("WIN", "LOSS", "BREAK_EVEN")]
        wins = [p for p in closed if p.status == "WIN"]
        losses = [p for p in closed if p.status == "LOSS"]
        break_evens = [p for p in closed if p.status == "BREAK_EVEN"]

        total_trades = len(closed)
        win_rate = (len(wins) / total_trades * 100.0) if total_trades > 0 else 0.0

        gross_profit = sum(p.realized_pnl for p in closed if p.realized_pnl > 0)
        gross_loss = abs(sum(p.realized_pnl for p in closed if p.realized_pnl < 0))
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (gross_profit if gross_profit > 0 else 1.0)

        total_r = sum(p.realized_r for p in closed)
        net_pnl = sum(p.realized_pnl for p in closed)
        return_pct = ((self.balance - self.initial_balance) / self.initial_balance) * 100.0

        # Maximum Drawdown calculation
        peak = self.initial_balance
        max_dd = 0.0
        running_bal = self.initial_balance
        for p in closed:
            running_bal += p.realized_pnl
            if running_bal > peak:
                peak = running_bal
            dd = ((peak - running_bal) / peak) * 100.0 if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd

        expectancy_r = (total_r / total_trades) if total_trades > 0 else 0.0

        open_positions = [p for p in self.positions if p.status == "OPEN"]
        pending_orders = [p for p in self.positions if p.status == "PENDING"]

        return {
            "initial_balance": self.initial_balance,
            "current_balance": self.balance,
            "return_pct": return_pct,
            "net_pnl": net_pnl,
            "total_trades": total_trades,
            "wins": len(wins),
            "losses": len(losses),
            "break_evens": len(break_evens),
            "win_rate": win_rate,
            "profit_factor": profit_factor,
            "total_r": total_r,
            "max_drawdown_pct": max_dd,
            "expectancy_r": expectancy_r,
            "open_positions": len(open_positions),
            "pending_orders": len(pending_orders),
        }

