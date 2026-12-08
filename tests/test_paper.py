from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from pathlib import Path

from smc_bot.models import Signal
from smc_bot.paper import PaperTrader


class TestPaperTrader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_file = Path(self.tmp.name) / "paper_trades.json"
        self.trader = PaperTrader(initial_balance=10000.0, risk_pct=1.0, state_file=self.state_file)

    def test_on_setup_creates_pending_order(self):
        now = datetime.now(timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,
            target=1.08900,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now,
            reason="Confirmed setup",
        )
        pos = self.trader.on_setup(sig, "EUR_USD", "M15")
        self.assertEqual(pos.status, "PENDING")
        self.assertEqual(pos.reward_risk, 2.0)
        self.assertEqual(pos.risk_usd, 100.0)
        self.assertTrue(self.state_file.exists())

    def test_candle_fill_and_win(self):
        now = datetime.now(timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,
            target=1.08900,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now,
            reason="Confirmed setup",
        )
        self.trader.on_setup(sig, "EUR_USD", "M15")

        # Candle 1 touches entry -> Filled
        events = self.trader.on_candle("EUR_USD", candle_high=1.08600, candle_low=1.08490, candle_time=now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "FILLED")
        self.assertEqual(self.trader.positions[0].status, "OPEN")

        # Candle 2 hits target -> Win (+2.0R = +$200)
        events2 = self.trader.on_candle("EUR_USD", candle_high=1.08950, candle_low=1.08600, candle_time=now)
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0]["result"], "WIN")
        self.assertEqual(self.trader.positions[0].status, "WIN")
        self.assertEqual(self.trader.balance, 10200.0)

        # Check performance metrics
        m = self.trader.get_metrics()
        self.assertEqual(m["total_trades"], 1)
        self.assertEqual(m["wins"], 1)
        self.assertEqual(m["win_rate"], 100.0)
        self.assertEqual(m["total_r"], 2.0)
        self.assertEqual(m["net_pnl"], 200.0)

    def test_candle_stop_loss(self):
        now = datetime.now(timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,
            target=1.08900,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now,
            reason="Confirmed setup",
        )
        self.trader.on_setup(sig, "EUR_USD", "M15")

        # Fill order
        self.trader.on_candle("EUR_USD", candle_high=1.08600, candle_low=1.08490, candle_time=now)

        # Hit stop
        events = self.trader.on_candle("EUR_USD", candle_high=1.08450, candle_low=1.08250, candle_time=now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["result"], "LOSS")
        self.assertEqual(self.trader.balance, 9900.0)

        m = self.trader.get_metrics()
        self.assertEqual(m["losses"], 1)
        self.assertEqual(m["win_rate"], 0.0)
        self.assertEqual(m["total_r"], -1.0)
        self.assertEqual(m["max_drawdown_pct"], 1.0)

    def test_on_setup_prevents_duplicate_active_positions(self):
        now = datetime.now(timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,
            target=1.08900,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now,
            reason="Confirmed setup",
        )
        pos1 = self.trader.on_setup(sig, "EUR_USD", "M15")
        self.assertIsNotNone(pos1)
        # Attempt to create duplicate setup on same pair & timeframe while first is PENDING
        pos2 = self.trader.on_setup(sig, "EUR_USD", "M15")
        self.assertIsNone(pos2)
        self.assertEqual(len(self.trader.positions), 1)

    def test_broker_interface_methods(self):
        resp = self.trader.create_limit_order("EUR_USD", "buy", 1.0850, 1.0830, 1.0890, 0.1)
        self.assertIn("orderCreateTransaction", resp)

        sig = Signal(
            kind="setup", time=datetime.now(timezone.utc), setup_time=datetime.now(timezone.utc),
            side="buy", entry=1.0850, stop=1.0830, target=1.0890, gap_low=1.0845, gap_high=1.0855,
            expires=datetime.now(timezone.utc), reason="Setup",
        )
        pos = self.trader.on_setup(sig, "EUR_USD", "M15")
        pending = self.trader.get_pending_orders()
        self.assertEqual(len(pending), 1)

        self.trader.cancel_order(pos.id)
        self.assertEqual(self.trader.positions[0].status, "CANCELLED")

    def test_break_even_at_plus_one_r_and_closed_be(self):
        now = datetime.now(timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,  # 1.0R distance = 0.00200
            target=1.08900,  # 2.0R target
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now,
            reason="Confirmed setup",
        )
        pos = self.trader.on_setup(sig, "EUR_USD", "M15")
        self.assertEqual(pos.stop, 1.08300)
        self.assertFalse(pos.is_break_even)

        # 1. Fill order
        self.trader.on_candle("EUR_USD", candle_high=1.08600, candle_low=1.08490, candle_time=now)
        self.assertEqual(pos.status, "OPEN")

        # 2. Price hits +1.0R (1.08500 + 0.00200 = 1.08700)
        events = self.trader.on_candle("EUR_USD", candle_high=1.08720, candle_low=1.08550, candle_time=now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "BREAK_EVEN")
        self.assertTrue(pos.is_break_even)
        self.assertEqual(pos.stop, 1.08500)  # Stop moved to entry!

        # 3. Price retraces back down to entry (1.08500) -> hit break-even stop
        events_be = self.trader.on_candle("EUR_USD", candle_high=1.08600, candle_low=1.08480, candle_time=now)
        self.assertEqual(len(events_be), 1)
        self.assertEqual(events_be[0]["result"], "BREAK_EVEN")
        self.assertEqual(pos.status, "BREAK_EVEN")
        self.assertEqual(pos.realized_r, 0.0)
        self.assertEqual(pos.realized_pnl, 0.0)
        self.assertEqual(self.trader.balance, 10000.0)  # Capital fully protected!

        m = self.trader.get_metrics()
        self.assertEqual(m["break_evens"], 1)
        self.assertEqual(m["losses"], 0)
        self.assertEqual(m["total_r"], 0.0)

    def test_past_timestamp_cannot_fill_order_and_expiry_expires_zombie_orders(self):
        now = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,
            target=1.08900,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now + timedelta(minutes=60),
            reason="Confirmed setup",
        )
        pos = self.trader.on_setup(sig, "EUR_USD", "M5")

        # Candle timestamp strictly BEFORE setup_time must be ignored
        past_events = self.trader.on_candle(
            "EUR_USD", candle_high=1.08600, candle_low=1.08450, candle_time=now - timedelta(minutes=2)
        )
        self.assertEqual(past_events, [])
        self.assertEqual(pos.status, "PENDING")

        # Candle timestamp strictly AFTER expires must mark EXPIRED instead of zombie filling
        exp_events = self.trader.on_candle(
            "EUR_USD", candle_high=1.08600, candle_low=1.08450, candle_time=now + timedelta(minutes=65)
        )
        self.assertEqual(len(exp_events), 1)
        self.assertEqual(exp_events[0]["type"], "EXPIRED")
        self.assertEqual(pos.status, "EXPIRED")

    def test_same_bar_fill_does_not_immediately_trigger_be_wipeout(self):
        now = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="sell",
            entry=1.08500,
            stop=1.08700,
            target=1.08100,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now + timedelta(minutes=60),
            reason="Confirmed setup",
        )
        pos = self.trader.on_setup(sig, "EUR_USD", "M1")

        # Volatile candle touches both entry (1.0850) and +1R (1.0830) on fill bar -> stays OPEN, not BE closed!
        events = self.trader.on_candle(
            "EUR_USD", candle_high=1.08550, candle_low=1.08250, candle_time=now + timedelta(minutes=1)
        )
        self.assertEqual([e["type"] for e in events], ["FILLED"])
        self.assertEqual(pos.status, "OPEN")
        self.assertFalse(pos.is_break_even)
        # Signed negative units preserved for open SELL in get_open_trades
        open_trades = self.trader.get_open_trades()
        self.assertLess(float(open_trades[0]["currentUnits"]), 0.0)

    def test_cross_timeframe_isolation_prevents_m5_bar_from_filling_m1_order(self):
        setup_t = datetime(2026, 12, 4, 3, 59, tzinfo=timezone.utc)
        sig = Signal(
            kind="setup",
            time=setup_t,
            setup_time=setup_t,
            side="sell",
            entry=160.845,
            stop=160.885,
            target=160.773,
            gap_low=160.818,
            gap_high=160.845,
            expires=setup_t + timedelta(minutes=24),
            reason="M1 setup",
        )
        pos = self.trader.on_setup(sig, "USD_JPY", "M1")

        # 03:55-04:00 M5 candle has high 160.861 from 03:56 (before setup_time!) and must NOT touch M1 order!
        m5_events = self.trader.on_candle(
            "USD_JPY",
            candle_high=160.861,
            candle_low=160.793,
            candle_time=datetime(2026, 12, 4, 4, 0, tzinfo=timezone.utc),
            candle_open=160.855,
            timeframe="M5",
        )
        self.assertEqual(m5_events, [])
        self.assertEqual(pos.status, "PENDING")

        # 03:59-04:00 M1 candle started at 03:59 (== setup_t) with high 160.824 keeps it PENDING cleanly
        m1_events = self.trader.on_candle(
            "USD_JPY",
            candle_high=160.824,
            candle_low=160.793,
            candle_time=datetime(2026, 12, 4, 4, 0, tzinfo=timezone.utc),
            candle_open=160.817,
            timeframe="M1",
        )
        self.assertEqual(m1_events, [])
        self.assertEqual(pos.status, "PENDING")

    def test_custom_be_trigger_locks_positive_offset_and_conservative_sl_priority(self):
        pt = PaperTrader(
            initial_balance=10000.0,
            risk_pct=1.0,
            state_file=Path(self.tmp.name) / "pt_custom.json",
            be_trigger_r=1.3,
            be_offset_r=0.15,
        )
        now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        sig = Signal(
            kind="setup",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.10000,
            stop=1.09800,  # 1R = 0.00200
            target=1.10360,  # 1.8R
            gap_low=1.09980,
            gap_high=1.10020,
            expires=now + timedelta(hours=2),
            reason="Setup",
        )
        pos = pt.on_setup(sig, "EUR_USD", "M15")

        # Fill
        pt.on_candle("EUR_USD", candle_high=1.10050, candle_low=1.09990, candle_time=now + timedelta(minutes=15))
        # +1.1R does NOT prematurely arm BE when trigger is 1.3R
        ev_11 = pt.on_candle("EUR_USD", candle_high=1.10220, candle_low=1.10050, candle_time=now + timedelta(minutes=30))
        self.assertEqual(ev_11, [])
        self.assertFalse(pos.is_break_even)

        # +1.35R arms BE at +0.15R (1.10030)
        ev_13 = pt.on_candle("EUR_USD", candle_high=1.10270, candle_low=1.10100, candle_time=now + timedelta(minutes=45))
        self.assertEqual([e["type"] for e in ev_13], ["BREAK_EVEN"])
        self.assertAlmostEqual(pos.stop, 1.10030)

        # Ambiguous whipsaw bar spanning both locked stop (1.10030) and target (1.10360) resolves conservatively at stop (+0.15R)
        ev_close = pt.on_candle("EUR_USD", candle_high=1.10400, candle_low=1.10010, candle_time=now + timedelta(minutes=60))
        self.assertEqual(ev_close[0]["result"], "BREAK_EVEN")
        self.assertAlmostEqual(pos.realized_r, 0.15)
        self.assertAlmostEqual(pt.balance, 10015.0)


if __name__ == "__main__":
    unittest.main()

