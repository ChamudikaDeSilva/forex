import unittest
from datetime import datetime, timedelta, timezone

from smc_bot.institutional import institutional_scan
from smc_bot.models import Candle, Config, config_for
from smc_bot.regime import HierarchicalRegimeDetector, MarketRegime
from smc_bot.strategy import scan


START = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)  # Active London session


def bar(idx: int, o: float, h: float, l: float, c: float, vol: float = 1000.0) -> Candle:
    return Candle(START + timedelta(minutes=5 * idx), o, h, l, c, volume=vol)


def discount_ob_sequence(vol_break: float = 1200.0, avg_vol: float = 1000.0) -> list[Candle]:
    """52-bar sequence establishing a 100..112 dealing range, then Discount Sweep + Displacement OB."""
    candles: list[Candle] = []
    for i in range(44):
        if i < 8:
            candles.append(bar(i, 104.0, 112.0 if i == 3 else 107.0, 102.0, 105.0, avg_vol))
        elif i % 2 == 0:
            candles.append(bar(i, 103.5, 105.5, 102.5, 104.8, avg_vol))
        else:
            candles.append(bar(i, 104.8, 105.2, 102.6, 103.5, avg_vol))

    candles.append(bar(44, 103.2, 103.8, 101.8, 102.2, avg_vol))
    candles.append(bar(45, 102.2, 102.8, 100.5, 101.6, avg_vol))  # Confirmed low = 100.5 (in deep discount!)
    candles.append(bar(46, 101.6, 103.0, 101.2, 102.6, avg_vol))  # Confirms pivot at 45 (window=1)
    candles.append(bar(47, 102.6, 103.1, 101.5, 102.2, avg_vol))
    candles.append(bar(48, 102.2, 102.8, 101.3, 101.9, avg_vol))
    # Index 49: Discount liquidity sweep below 100.5 -> 97.5, strong rejection close at 101.2
    candles.append(bar(49, 101.2, 101.8, 97.5, 101.2, avg_vol))
    # Index 50: Displacement Order Block candle closing strongly above 101.8 at 103.8
    candles.append(bar(50, 101.2, 104.2, 100.8, 103.8, vol_break))
    return candles


def mirror_seq(candles: list[Candle]) -> list[Candle]:
    return [Candle(c.time, 200.0 - c.open, 200.0 - c.low, 200.0 - c.high, 200.0 - c.close, c.volume) for c in candles]


class InstitutionalScannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config(
            swing_window=1,
            reward_risk=1.8,
            stop_buffer=0.15,
            min_gap=0.05,
            sweep_timeout=12,
            entry_timeout=8,
            quality="institutional",
        )

    def test_discount_sweep_and_displacement_ob_buy_and_retest(self) -> None:
        candles = discount_ob_sequence()
        events = scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events], ["setup"])
        setup = events[0]
        self.assertEqual(setup.side, "buy")
        self.assertIn("INSTITUTIONAL", setup.reason)

        mitigation_bar = bar(51, 103.2, 103.5, setup.entry - 0.1, 102.8)
        events2 = institutional_scan(candles + [mitigation_bar], self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events2], ["setup", "retest"])

    def test_premium_sweep_and_displacement_ob_sell_mirror(self) -> None:
        candles = mirror_seq(discount_ob_sequence())
        events = institutional_scan(candles, self.cfg, "M5", lambda _: "bearish", pair="XAU_USD")
        self.assertEqual([e.kind for e in events], ["setup"])
        self.assertEqual(events[0].side, "sell")

    def test_pro_trend_still_blocks_upper_half_roof_chasing(self) -> None:
        candles = discount_ob_sequence()
        # Move swing low & sweep into upper half (>50% of 100..112 range, e.g. 107.5)
        candles[0] = bar(0, 102.0, 112.0, 100.0, 105.0)
        candles[45] = bar(45, 108.5, 109.0, 107.5, 108.2)
        candles[46] = bar(46, 108.2, 109.2, 107.9, 108.8)
        candles[49] = bar(49, 108.2, 108.9, 106.8, 108.5)
        candles[50] = bar(50, 108.5, 110.8, 108.2, 110.5)
        pro = MarketRegime(
            time=candles[-1].time,
            macro_bias="bullish",
            intermediate_bias="bullish",
            phase="EXPANSION",
            active_side="buy",
            classification="PRO_TREND",
            risk_factor=1.0,
        )
        self.assertEqual(institutional_scan(candles, self.cfg, "M5", lambda _: pro, pair="XAU_USD"), [])

    def test_h1_immediate_breakdown_blocks_lagged_bullish_entry(self) -> None:
        candles = discount_ob_sequence()
        end_t = candles[-1].time
        # Build strict HH + HL bullish H4 structure (window=1: highs at idx 1=105 & idx 3=108; lows at idx 2=99 & idx 4=101)
        h4_base = START - timedelta(days=5)
        bull_specs = [
            (100, 102, 100, 101),
            (101, 105, 100.5, 104),  # Pivot High 1 = 105
            (104, 104.2, 99.0, 101),  # Pivot Low 1 = 99
            (102, 108, 101.5, 107),  # Pivot High 2 = 108 (> 105)
            (107, 107.2, 101.0, 103),  # Pivot Low 2 = 101 (> 99)
            (103, 110, 102.5, 109),
            (109, 109.5, 108.0, 109),
        ]
        h4 = [Candle(h4_base + timedelta(hours=4 * (i + 1)), *s) for i, s in enumerate(bull_specs)]
        while h4[-1].time < end_t:
            h4.append(Candle(h4[-1].time + timedelta(hours=4), 109, 109.5, 108.5, 109))

        h1_start = end_t - timedelta(hours=10)
        h1_healthy = [Candle(h1_start + timedelta(hours=i), 105, 106, 103, 105) for i in range(1, 11)]
        m15 = [Candle(end_t, 102, 103, 101, 102)]

        # 1. With healthy H1 holding above 6-bar low, setup IS emitted
        det_ok = HierarchicalRegimeDetector(
            {"M15": m15, "H1": h1_healthy, "H4": h4, "D": h4},
            macro_timeframes=("H4",),
            intermediate_timeframes=("M15", "H1"),
            swing_window=1,
        )
        self.assertEqual(det_ok.evaluate_at(end_t).active_side, "buy")
        self.assertEqual([e.kind for e in institutional_scan(candles, self.cfg, "M5", det_ok.evaluate_at, pair="XAU_USD")], ["setup"])

        # 2. When latest closed H1 dumps below previous 6-bar low (103 -> 99.5), lagged buy is blocked!
        h1_broken = h1_healthy[:-1] + [Candle(end_t, 104, 104.5, 99.0, 99.5)]
        det_broken = HierarchicalRegimeDetector(
            {"M15": m15, "H1": h1_broken, "H4": h4, "D": h4},
            macro_timeframes=("H4",),
            intermediate_timeframes=("M15", "H1"),
            swing_window=1,
        )
        self.assertEqual(det_broken.evaluate_at(end_t).active_side, "buy")
        self.assertEqual(institutional_scan(candles, self.cfg, "M5", det_broken.evaluate_at, pair="XAU_USD"), [])

    def test_prefix_causality_has_zero_lookahead(self) -> None:
        candles = discount_ob_sequence() + [
            bar(51, 103.2, 103.5, 99.0, 102.5),
            bar(52, 102.5, 107.0, 102.0, 106.5),
        ]
        full = institutional_scan(candles, self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
        for k in range(1, len(candles) + 1):
            pref = institutional_scan(candles[:k], self.cfg, "M5", lambda _: "bullish", pair="XAU_USD")
            expected = [e for e in full if e.time <= candles[k - 1].time]
            self.assertEqual(pref, expected, f"Causality mismatch at prefix {k}")

    def test_config_for_institutional_defaults(self) -> None:
        cfg = config_for("EUR_USD", quality="institutional")
        self.assertEqual(cfg.quality, "institutional")
        self.assertEqual(cfg.swing_window, 3)
        self.assertEqual(cfg.reward_risk, 1.8)


if __name__ == "__main__":
    unittest.main()
