import unittest
from datetime import datetime, timezone, timedelta

from smc_bot.models import Candle
from smc_bot.regime import HierarchicalRegimeDetector, MarketRegime


def make_candle(time: datetime, open_: float, high: float, low: float, close: float) -> Candle:
    return Candle(time=time, open=open_, high=high, low=low, close=close)


def make_bullish_candles(start_time: datetime, delta: timedelta) -> list[Candle]:
    # With window=1: swing highs at index 1 (13), index 3 (15). Swing lows at index 2 (8), index 4 (9).
    # Higher high (15 > 13) and higher low (9 > 8) -> bullish.
    specs = [
        (10, 11, 9, 10),
        (11, 13, 10, 11),
        (10, 11, 8, 10),
        (12, 15, 10, 12),
        (11, 12, 9, 11),
        (13, 16, 11, 14),
        (14, 15, 13, 14),
    ]
    return [make_candle(start_time + delta * (i + 1), o, h, l, c) for i, (o, h, l, c) in enumerate(specs)]


def make_bearish_candles(start_time: datetime, delta: timedelta) -> list[Candle]:
    bullish = make_bullish_candles(start_time, delta)
    return [make_candle(c.time, 100 - c.open, 100 - c.low, 100 - c.high, 100 - c.close) for c in bullish]


class TestHierarchicalRegimeDetector(unittest.TestCase):
    def setUp(self):
        base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        self.base = base

        # Macro: H4 bullish (7 candles of 4h -> up to 28h)
        self.h4_candles = make_bullish_candles(base, timedelta(hours=4))

        # Intermediate: H1 bearish (Retracement) extended to 28 hours so it is not stale
        self.h1_down = make_bearish_candles(base, timedelta(hours=1))
        for i in range(len(self.h1_down), 28):
            prev = self.h1_down[-1]
            self.h1_down.append(make_candle(base + timedelta(hours=i + 1), prev.open, prev.high, prev.low, prev.close))

        # Intermediate: H1 bullish (Expansion) extended to 28 hours
        self.h1_up = make_bullish_candles(base, timedelta(hours=1))
        for i in range(len(self.h1_up), 28):
            prev = self.h1_up[-1]
            self.h1_up.append(make_candle(base + timedelta(hours=i + 1), prev.open, prev.high, prev.low, prev.close))

    def test_retracement_phase_detection(self):
        bundle = {
            "H4": self.h4_candles,
            "H1": self.h1_down,
        }
        detector = HierarchicalRegimeDetector(
            bundle,
            macro_timeframes=("H4",),
            intermediate_timeframes=("H1",),
            swing_window=1,
        )
        eval_time = self.h4_candles[-1].time
        regime = detector.evaluate_at(eval_time)

        self.assertIsInstance(regime, MarketRegime)
        self.assertEqual(regime.macro_bias, "bullish")
        self.assertEqual(regime.intermediate_bias, "bearish")
        self.assertEqual(regime.phase, "RETRACEMENT")
        self.assertEqual(regime.active_side, "sell")
        self.assertEqual(regime.classification, "RETRACEMENT")
        self.assertEqual(regime.risk_factor, 0.5)

    def test_expansion_phase_detection(self):
        bundle = {
            "H4": self.h4_candles,
            "H1": self.h1_up,
        }
        detector = HierarchicalRegimeDetector(
            bundle,
            macro_timeframes=("H4",),
            intermediate_timeframes=("H1",),
            swing_window=1,
        )
        eval_time = self.h4_candles[-1].time
        regime = detector.evaluate_at(eval_time)

        self.assertEqual(regime.macro_bias, "bullish")
        self.assertEqual(regime.intermediate_bias, "bullish")
        self.assertEqual(regime.phase, "EXPANSION")
        self.assertEqual(regime.active_side, "buy")
        self.assertEqual(regime.classification, "PRO_TREND")
        self.assertEqual(regime.risk_factor, 1.0)

    def test_single_m15_trend_does_not_create_fake_expansion_when_htf_neutral(self):
        m15_down = make_bearish_candles(self.base, timedelta(minutes=15))
        flat_end = m15_down[-1].time
        neutral_candles = [
            make_candle(self.base + timedelta(hours=i + 1), 1.1, 1.1, 1.1, 1.1)
            for i in range(6)
        ]
        # Make neutral_candles span beyond flat_end
        neutral_h1 = [make_candle(flat_end, 1.1, 1.2, 1.0, 1.1)]
        neutral_h4 = [make_candle(flat_end, 1.1, 1.2, 1.0, 1.1)]
        neutral_d = [make_candle(flat_end, 1.1, 1.2, 1.0, 1.1)]
        bundle = {"M15": m15_down, "H1": neutral_h1, "H4": neutral_h4, "D": neutral_d}

        detector = HierarchicalRegimeDetector(bundle, swing_window=1)
        regime = detector.evaluate_at(flat_end)
        self.assertEqual(regime.macro_bias, "neutral")
        self.assertEqual(regime.intermediate_bias, "neutral")
        self.assertEqual(regime.phase, "CONSOLIDATION")
        self.assertEqual(regime.active_side, "none")

    def test_fast_shift_invalidates_lagged_swing_window_3_bias(self):
        # Construct an earlier uptrend confirmed at swing_window=3 followed by a rapid drop
        # that flips window=1 bearish BEFORE window=3 can confirm new lower swings.
        base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        prices = [
            (100, 101, 99, 100), (100, 101, 99, 100), (100, 101, 99, 100),
            (100, 102, 100, 101),  # H1=102 (idx 3)
            (101, 101.5, 98, 99), (99, 100, 98.5, 99), (99, 100, 98.5, 99),
            (99, 101, 97, 99),     # L1=97 (idx 7)
            (99, 101, 98.5, 100), (100, 102, 99, 101), (101, 103, 100, 102),
            (102, 106, 101, 104),  # H2=106 > 102 (idx 11)
            (104, 104.5, 101, 102), (102, 103, 100, 101), (101, 102, 99.5, 100),
            (100, 102, 99, 101),   # L2=99 > 97 (idx 15)
            (101, 104, 100.5, 103), (103, 105, 102, 104), (104, 105, 103, 104),
            # Rapid breakdown turning window=1 bearish (two lower highs & two lower lows quickly):
            (104, 104.5, 100, 100.5),
            (100.5, 105.5, 100, 101),  # fast high 105.5 (< 106, > 104.5 and > 101.5)
            (101, 101.5, 96, 97),      # fast low 96
            (97, 100, 96.5, 98),       # fast high 100 (< 105.5)
            (98, 98.5, 94, 95),        # fast low 94 (< 96)
            (95, 96, 94.5, 95.5),      # confirms fast low 94! (not enough right bars for window=3!)
        ]
        h4 = [make_candle(base + timedelta(hours=4 * (i + 1)), *p) for i, p in enumerate(prices)]
        end_t = h4[-1].time
        bundle = {
            "H4": h4,
            "D": h4,
            "H1": [make_candle(end_t, 95, 96, 94, 95)],
            "M15": [make_candle(end_t, 95, 96, 94, 95)],
        }
        detector = HierarchicalRegimeDetector(bundle, swing_window=3)
        self.assertEqual(detector.tf_bias("H4", end_t), "neutral")

    def test_macro_trend_with_neutral_intermediate_enables_pro_trend_pullback(self):
        end_t = self.h4_candles[-1].time
        flat_h1 = [make_candle(end_t, 12.0, 12.5, 11.5, 12.0)]
        detector = HierarchicalRegimeDetector(
            {"H4": self.h4_candles, "H1": flat_h1},
            macro_timeframes=("H4",),
            intermediate_timeframes=("H1",),
            swing_window=1,
        )
        regime = detector.evaluate_at(end_t)
        self.assertEqual(regime.macro_bias, "bullish")
        self.assertEqual(regime.intermediate_bias, "neutral")
        self.assertEqual(regime.phase, "EXPANSION")
        self.assertEqual(regime.active_side, "buy")
        self.assertEqual(regime.classification, "PRO_TREND")
        self.assertEqual(regime.risk_factor, 1.0)

    def test_precomputed_bias_matches_reference_structure_bias_and_fast_shift(self):
        from smc_bot.strategy import structure_bias

        base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        candles = []
        val = 100.0
        for i in range(65):
            wave = (i % 7) - 3
            o = val
            c = val + wave * 0.6 + (0.25 if i < 40 else -0.45)
            h = max(o, c) + 0.8 + (i % 3) * 0.2
            l = min(o, c) - 0.7 - ((i + 1) % 3) * 0.2
            candles.append(make_candle(base + timedelta(hours=i + 1), o, h, l, c))
            val = c

        series = HierarchicalRegimeDetector._build_bias_series(candles, swing_window=3)
        for count in range(1, len(candles) + 1):
            sub = candles[:count]
            ref = structure_bias(sub, 3)
            if ref in ("bullish", "bearish") and count >= 6:
                fast = structure_bias(sub[-40:], window=1)
                if (ref == "bullish" and fast == "bearish") or (ref == "bearish" and fast == "bullish"):
                    ref = "neutral"
            self.assertEqual(series[count - 1], ref, f"Mismatch at count={count}")


if __name__ == "__main__":
    unittest.main()
