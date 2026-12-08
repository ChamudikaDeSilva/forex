from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from smc_bot.autotrader import AutoTrader, _resolve_stream_config
from smc_bot.models import Signal
from smc_bot.paper import PaperPosition, PaperTrader


class TestAutoTrader(unittest.TestCase):
    def setUp(self):
        self.broker = MagicMock()
        self.telegram = MagicMock()
        self.chat_id = "123456"

        self.trader = AutoTrader(
            broker=self.broker,
            telegram_client=self.telegram,
            telegram_chat_id=self.chat_id,
            risk_pct=1.0,
            paused=False,
            dry_run=False,
            verbose=False,
        )

    def test_setup_signal_places_order_and_alerts(self):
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
            reason="Confirmed SMC setup",
        )

        self.broker.get_account_summary.return_value = {"NAV": "10000.00"}
        self.broker.calculate_units.return_value = 50000
        self.broker.create_limit_order.return_value = {
            "orderCreateTransaction": {"id": "123"}
        }

        self.trader.handle_signal(sig, "EUR_USD", "M15")

        self.broker.create_limit_order.assert_called_once()
        self.telegram.send_message.assert_called_once()
        msg_text = self.telegram.send_message.call_args[0][1]
        self.assertIn("SMC SETUP", msg_text)
        self.assertIn("Limit Order #123 Placed", msg_text)
        self.assertIn("50,000 units", msg_text)

    def test_cancelled_signal_cancels_pending_order(self):
        now = datetime.now(timezone.utc)
        sig_key = f"EUR_USD:M15:{now.isoformat()}:buy"
        self.trader.active_orders[sig_key] = "123"

        cancel_sig = Signal(
            kind="cancelled",
            time=now,
            setup_time=now,
            side="buy",
            entry=1.08500,
            stop=1.08300,
            target=1.08900,
            gap_low=1.08450,
            gap_high=1.08550,
            expires=now,
            reason="Stop touched",
        )

        self.trader.handle_signal(cancel_sig, "EUR_USD", "M15")

        self.broker.cancel_order.assert_called_once_with("123")
        self.assertNotIn(sig_key, self.trader.active_orders)
        self.telegram.send_message.assert_called_once()
        msg_text = self.telegram.send_message.call_args[0][1]
        self.assertIn("SETUP CANCELLED", msg_text)
        self.assertIn("Cancelled pending order #123", msg_text)

    def test_paused_mode_skips_broker_order(self):
        self.trader.paused = True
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
            reason="Confirmed SMC setup",
        )

        self.trader.handle_signal(sig, "EUR_USD", "M15")
        self.broker.create_limit_order.assert_not_called()
        self.telegram.send_message.assert_called_once()
        msg_text = self.telegram.send_message.call_args[0][1]
        self.assertIn("Auto-Trading Paused", msg_text)

    def test_dry_run_mode_calculates_without_broker_order(self):
        self.trader.dry_run = True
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
            reason="Confirmed SMC setup",
        )

        self.broker.get_account_summary.return_value = {"NAV": "10000.00"}
        self.broker.calculate_units.return_value = 50000

        self.trader.handle_signal(sig, "EUR_USD", "M15")
        self.broker.create_limit_order.assert_not_called()
        self.telegram.send_message.assert_called_once()
        msg_text = self.telegram.send_message.call_args[0][1]
        self.assertIn("Simulated (Dry Run", msg_text)

    def test_resolve_stream_config_prevents_silver_jpy_and_m5_bleed(self):
        # Even when M1 CLI tuning passes fx_gap=0.00002 & sweep=24, XAG_USD, USD_JPY, and EUR_USD M5 stay protected!
        silver_m5 = _resolve_stream_config("XAG_USD", "M5", "wyckoff", 3, 1.8, 24, 24, 0.00015, 0.15, 0.00002, 0.15)
        self.assertEqual(silver_m5.stop_buffer, 0.05)
        self.assertEqual(silver_m5.min_gap, 0.03)
        self.assertEqual(silver_m5.sweep_timeout, 12)

        jpy_m5 = _resolve_stream_config("USD_JPY", "M5", "wyckoff", 3, 1.8, 24, 24, 0.00015, 0.15, 0.00002, 0.15)
        self.assertEqual(jpy_m5.stop_buffer, 0.015)
        self.assertEqual(jpy_m5.min_gap, 0.008)

        eur_m5 = _resolve_stream_config("EUR_USD", "M5", "wyckoff", 3, 1.8, 24, 24, 0.00015, 0.15, 0.00002, 0.15)
        self.assertEqual(eur_m5.min_gap, 0.00008)
        self.assertEqual(eur_m5.entry_timeout, 12)

        eur_m1 = _resolve_stream_config("EUR_USD", "M1", "wyckoff", 3, 1.8, 24, 24, 0.00015, 0.15, 0.00002, 0.15)
        self.assertEqual(eur_m1.min_gap, 0.00002)
        self.assertEqual(eur_m1.entry_timeout, 24)

    def test_post_loss_cooldown_blocks_immediate_same_side_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            pt = PaperTrader(initial_balance=10000.0, risk_pct=1.0, state_file=Path(tmp) / "pt.json")
            now = datetime(2026, 12, 4, 9, 32, tzinfo=timezone.utc)
            pt.positions.append(
                PaperPosition(
                    id="p1",
                    pair="GBP_JPY",
                    timeframe="M5",
                    side="buy",
                    entry=208.23,
                    stop=208.17,
                    target=208.34,
                    units=1.0,
                    risk_usd=100.0,
                    reward_risk=1.8,
                    status="LOSS",
                    setup_time=(now - timedelta(minutes=20)).isoformat(),
                    closed_time=(now - timedelta(minutes=2)).isoformat(),
                )
            )
            trader = AutoTrader(
                broker=pt,
                telegram_client=self.telegram,
                telegram_chat_id=self.chat_id,
                paper_trader=pt,
                verbose=False,
            )
            sig = Signal(
                kind="setup",
                time=now,
                setup_time=now,
                side="buy",
                entry=208.22,
                stop=208.15,
                target=208.35,
                gap_low=208.20,
                gap_high=208.24,
                expires=now + timedelta(minutes=60),
                reason="Repeated setup",
            )
            trader.handle_signal(sig, "GBP_JPY", "M5")
            self.assertEqual(len(pt.positions), 1)
            self.telegram.send_message.assert_not_called()

    def test_currency_correlation_and_same_pair_cross_tf_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            pt = PaperTrader(initial_balance=10000.0, risk_pct=1.0, state_file=Path(tmp) / "pt_corr.json")
            now = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
            trader = AutoTrader(
                broker=pt,
                telegram_client=self.telegram,
                telegram_chat_id=self.chat_id,
                paper_trader=pt,
                verbose=False,
            )
            eur_jpy_buy = Signal(
                kind="setup",
                time=now,
                setup_time=now,
                side="buy",
                entry=174.05,
                stop=173.90,
                target=174.32,
                gap_low=174.00,
                gap_high=174.10,
                expires=now + timedelta(hours=1),
                reason="EUR_JPY buy",
            )
            trader.handle_signal(eur_jpy_buy, "EUR_JPY", "M5")
            self.assertEqual(len(pt.positions), 1)

            # Same pair on M15 must be blocked while M5 is active
            trader.handle_signal(eur_jpy_buy, "EUR_JPY", "M15")
            self.assertEqual(len(pt.positions), 1)

            # Correlated short-JPY exposure (GBP_JPY BUY) must be blocked
            gbp_jpy_buy = Signal(
                kind="setup",
                time=now,
                setup_time=now,
                side="buy",
                entry=208.80,
                stop=208.60,
                target=209.16,
                gap_low=208.75,
                gap_high=208.85,
                expires=now + timedelta(hours=1),
                reason="GBP_JPY buy",
            )
            trader.handle_signal(gbp_jpy_buy, "GBP_JPY", "M5")
            self.assertEqual(len(pt.positions), 1)

            # Uncorrelated AUD_USD BUY has neither EUR nor JPY exposure -> allowed!
            aud_usd_buy = Signal(
                kind="setup",
                time=now,
                setup_time=now,
                side="buy",
                entry=0.6500,
                stop=0.6485,
                target=0.6527,
                gap_low=0.6498,
                gap_high=0.6502,
                expires=now + timedelta(hours=1),
                reason="AUD_USD buy",
            )
            trader.handle_signal(aud_usd_buy, "AUD_USD", "M15")
            self.assertEqual(len(pt.positions), 2)


if __name__ == "__main__":
    unittest.main()
