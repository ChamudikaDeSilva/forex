import unittest
from datetime import datetime, timedelta, timezone

from smc_bot.models import Candle, Config, config_for
from smc_bot.regime import HierarchicalRegimeDetector, MarketRegime
from smc_bot.strategy import scan
from smc_bot.wyckoff import wyckoff_scan


START = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)  # Active London session


def bar(idx: int, o: float, h: float, l: float, c: float, vol: float = 0.0) -> Candle:
    return Candle(START + timedelta(minutes=5 * idx), o, h, l, c, volume=vol)


def range_spring_sequence(vol_break: float = 0.0, avg_vol: float = 0.0) -> list[Candle]:
    """Construct a 32-bar Trading Range (100..108) followed by Phase C Spring -> Phase D SOS -> LPS retest."""
    candles = []
    # Establish Trading Range between ~100 and ~108 over 25 bars with steady ~1.8 ATR, then quiet base
    for i in range(25):
        if i < 6:
            candles.append(bar(i, 102.0, 108.0 if i == 2 else 105.0, 101.0, 103.5, avg_vol))
        elif i % 2 == 0:
            candles.append(bar(i, 102.0, 103.5, 101.5, 103.0, avg_vol))
        else:
            candles.append(bar(i, 103.0, 103.2, 101.6, 102.0, avg_vol))

    candles.append(bar(25, 102.0, 102.5, 101.0, 101.5, avg_vol))
    candles.append(bar(26, 101.5, 102.0, 100.0, 101.0, avg_vol))  # Confirmed low=100.0 (bottom of range!)
    candles.append(bar(27, 101.0, 102.5, 100.8, 102.0, avg_vol))  # Confirms 26; pivot usable from 28
    candles.append(bar(28, 102.0, 102.6, 101.2, 101.8, avg_vol))
    candles.append(bar(29, 101.8, 102.4, 101.0, 101.5, avg_vol))
    # Index 30: Phase C Spring sweeping 100.0 -> low=98.0, closing back at 101.5 (clv=0.78, range=4.5 > 0.7*ATR)
    candles.append(bar(30, 101.0, 102.5, 98.0, 101.5, avg_vol))
    # Index 31: Phase D Sign of Strength closing strongly bullish above 102.5
    candles.append(bar(31, 101.5, 105.5, 101.0, 105.0, vol_break))
    return candles


def mirror_candles(candles: list[Candle]) -> list[Candle]:
    return [Candle(c.time, 200 - c.open, 200 - c.low, 200 - c.high, 200 - c.close, c.volume) for c in candles]


class WyckoffTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(
            swing_window=1,
            reward_risk=1.8,
            stop_buffer=0.05,
            min_gap=0.01,
            sweep_timeout=12,
            entry_timeout=6,
            quality="wyckoff",
        )

    def test_phase_c_spring_sos_and_lps_retest_buy(self):
        candles = range_spring_sequence()
        # Add bar 32 dipping into LPS zone to trigger retest
        events_setup = scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events_setup], ["setup"])
        setup = events_setup[0]
        self.assertEqual(setup.side, "buy")
        self.assertAlmostEqual(setup.stop, 97.95)
        self.assertIn("WYCKOFF", setup.classification + setup.reason)

        lps_bar = bar(32, 104.5, 105.0, setup.entry - 0.1, 104.0)
        events = wyckoff_scan(candles + [lps_bar], self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events], ["setup", "retest"])

    def test_phase_c_utad_mirror_sell(self):
        candles = mirror_candles(range_spring_sequence())
        events = wyckoff_scan(candles, self.cfg, "M5", lambda _: "bearish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events], ["setup"])
        self.assertEqual(events[0].side, "sell")
        self.assertAlmostEqual(events[0].stop, 102.05)

    def test_rejects_mid_range_sweep_not_at_support(self):
        candles = range_spring_sequence()
        # Replace swing low at idx 26 with a mid-range low (106.0) and sweep at 105.2 (52% of 100..110 range -> rejected!)
        candles[26] = bar(26, 106.5, 107.0, 106.0, 106.5)
        candles[27] = bar(27, 106.5, 108.0, 106.2, 107.5)
        candles[30] = bar(30, 106.5, 107.0, 105.2, 106.5)
        candles[31] = bar(31, 106.5, 109.5, 106.2, 109.0)
        # Ensure tr_low remains ~100 from earlier bar
        candles[0] = bar(0, 101.0, 110.0, 100.0, 105.0)
        events = wyckoff_scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual(events, [])

    def test_effort_vs_result_rejects_anemic_volume_sos(self):
        # Avg volume = 1000, SOS volume = 200 (< 0.60 * 1000) -> rejected!
        candles = range_spring_sequence(vol_break=200.0, avg_vol=1000.0)
        events_weak = wyckoff_scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual(events_weak, [])

        # Healthy effort volume = 1200 -> accepted!
        candles_strong = range_spring_sequence(vol_break=1200.0, avg_vol=1000.0)
        events_ok = wyckoff_scan(candles_strong, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events_ok], ["setup"])

    def test_dead_session_filter_blocks_rollover_and_allows_london(self):
        # Shift sequence to 22:00 UTC (NY rollover)
        rollover_base = datetime(2026, 1, 5, 19, 30, tzinfo=timezone.utc)  # idx 31 = 22:05 UTC
        candles = [
            Candle(rollover_base + timedelta(minutes=5 * i), c.open, c.high, c.low, c.close, c.volume)
            for i, c in enumerate(range_spring_sequence())
        ]
        events_blocked = wyckoff_scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual(events_blocked, [])

    def test_consolidation_allows_wyckoff_range_unless_htf_opposes(self):
        candles = range_spring_sequence()
        consol = MarketRegime(
            time=candles[-1].time,
            macro_bias="neutral",
            intermediate_bias="neutral",
            phase="CONSOLIDATION",
            active_side="none",
            classification="NONE",
            risk_factor=0.0,
            equilibrium=106.0,
        )
        events = wyckoff_scan(candles, self.cfg, "M5", lambda _: consol, pair="XAU_USD")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].classification, "WYCKOFF_RANGE")
        self.assertEqual(events[0].risk_factor, 0.75)

    def test_weak_close_spring_without_absorption_is_rejected(self):
        candles = range_spring_sequence()
        # Low=98.0, High=102.5 (rng=4.5), Close=100.1 -> CLV=2.1/4.5=0.467 < 0.50
        candles[30] = bar(30, 102.0, 102.5, 98.0, 100.1)
        events = wyckoff_scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual(events, [])

    def test_m1_consolidation_range_chop_is_blocked(self):
        m1_base = START
        candles = [
            Candle(m1_base + timedelta(minutes=i), c.open, c.high, c.low, c.close, c.volume)
            for i, c in enumerate(range_spring_sequence())
        ]
        consol = MarketRegime(
            time=candles[-1].time,
            macro_bias="neutral",
            intermediate_bias="neutral",
            phase="CONSOLIDATION",
            active_side="none",
            classification="NONE",
            risk_factor=0.0,
            equilibrium=106.0,
        )
        # M1 must NOT take directionless CONSOLIDATION range scalps
        self.assertEqual(wyckoff_scan(candles, self.cfg, "M1", lambda _: consol, pair="XAU_USD"), [])

    def test_consolidation_range_blocked_when_m15_opposes(self):
        candles = range_spring_sequence()
        base = START - timedelta(hours=3)
        # Bearish M15 swings (strict LH+LL) while H1/H4/D stay flat neutral
        bear_m15 = [
            Candle(base + timedelta(minutes=15 * i), o, h, l, c)
            for i, (o, h, l, c) in enumerate([
                (110, 112, 109, 110),
                (111, 114, 110, 111),  # High 1 = 114
                (109, 110, 106, 108),  # Low 1 = 106
                (108, 112, 107, 108),  # High 2 = 112 (< 114)
                (106, 107, 104, 105),
                (105, 106, 102, 104),  # Low 2 = 102 (< 106)
                (104, 105, 103, 104),  # Confirms Low 2
            ])
        ]
        end_t = candles[-1].time
        while bear_m15[-1].time < end_t:
            bear_m15.append(Candle(bear_m15[-1].time + timedelta(minutes=15), 103, 103.5, 102.5, 103))
        flat_tf = [Candle(end_t, 105, 106, 104, 105)]
        det = HierarchicalRegimeDetector(
            {"M15": bear_m15, "H1": flat_tf, "H4": flat_tf, "D": flat_tf},
            swing_window=1,
        )
        self.assertEqual(det.tf_bias("M15", end_t), "bearish")
        self.assertEqual(wyckoff_scan(candles, self.cfg, "M5", det.evaluate_at, pair="XAU_USD"), [])

    def test_pro_trend_continuation_pullback_not_blocked_by_range_ceiling(self):
        candles = range_spring_sequence()
        # Keep pre-Spring range top at 104.2 (so tr_span=4.2 >= 3*ATR while room_r below tr_high < 1.3!)
        for i in range(25):
            if i == 2:
                candles[i] = bar(i, 102.0, 104.2, 101.5, 103.0)
            else:
                candles[i] = bar(i, 102.0, 102.8, 101.6, 102.2)
        pro = MarketRegime(
            time=candles[-1].time,
            macro_bias="bullish",
            intermediate_bias="bullish",
            phase="EXPANSION",
            active_side="buy",
            classification="PRO_TREND",
            risk_factor=1.0,
            equilibrium=99.0,  # Above 4H eq, yet allowed cleanly for Phase E PRO_TREND continuation
        )
        events = wyckoff_scan(candles, self.cfg, "M5", lambda _: pro, pair="XAU_USD")
        self.assertEqual([e.kind for e in events], ["setup"])
        self.assertEqual(events[0].classification, "PRO_TREND")

    def test_prefix_causality_matches_full_scan(self):
        candles = range_spring_sequence() + [
            bar(32, 104.5, 105.0, 100.8, 104.0),
            bar(33, 104.0, 108.0, 103.5, 107.0),
        ]
        full = wyckoff_scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        for k in range(1, len(candles) + 1):
            prefix = wyckoff_scan(candles[:k], self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
            expected = [e for e in full if e.time <= candles[k - 1].time]
            self.assertEqual(prefix, expected, f"prefix length {k}")

    def test_config_for_wyckoff_respects_all_asset_classes(self):
        silver = config_for("XAG_USD", quality="wyckoff")
        jpy = config_for("USD_JPY", quality="wyckoff")
        eur = config_for("EUR_USD", quality="wyckoff")
        self.assertEqual(silver.stop_buffer, 0.05)
        self.assertEqual(silver.min_gap, 0.03)
        self.assertEqual(silver.reward_risk, 1.8)
        self.assertEqual(jpy.stop_buffer, 0.015)
        self.assertEqual(eur.stop_buffer, 0.00015)


if __name__ == "__main__":
    unittest.main()
