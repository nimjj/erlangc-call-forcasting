"""The recent-trend blend: weights, window ratios, guards, change and growth detection.
Run: python -m unittest discover -s tests -t ."""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from app.core.forecasting.blend import (
    ANCHOR_DAYS, DEFAULT_ANCHOR_WEIGHTS, BlendConfig, blend_adjustment, weights_at, window_stats,
)
from app.core.forecasting.trend import detect_level_change, growth_slope


def series(days: int = 200, level: float = 100.0, noise: float = 0.0, seed: int = 0):
    rng = np.random.default_rng(seed)
    index = pd.date_range("2026-01-01", periods=days, freq="D")
    baseline = np.full(days, level)
    actual = baseline * np.exp(rng.normal(0, noise, days)) if noise else baseline.copy()
    return index, actual, baseline, np.ones(days, dtype=bool)


class Weights(unittest.TestCase):
    def test_rows_sum_to_one_and_match_the_anchors(self):
        for row in DEFAULT_ANCHOR_WEIGHTS:
            self.assertAlmostEqual(sum(row), 1.0)
        w = weights_at(list(ANCHOR_DAYS))
        np.testing.assert_allclose(w, np.asarray(DEFAULT_ANCHOR_WEIGHTS), atol=1e-9)

    def test_interpolation_is_smooth_and_seasonal_share_never_falls_with_distance(self):
        w = weights_at(np.arange(1, 800))
        np.testing.assert_allclose(w.sum(axis=1), 1.0)
        self.assertTrue((np.diff(w[:, 0]) >= -1e-12).all())
        self.assertLess(np.abs(np.diff(w, axis=0)).max(), 0.05)  # no jumps between neighbouring days
        np.testing.assert_allclose(weights_at([1, 3000])[[0, 1]], weights_at([7, 730])[[0, 1]])

    def test_the_users_three_month_row(self):
        w = weights_at([91])[0]
        self.assertAlmostEqual(w[0], 0.40)  # seasonality
        self.assertAlmostEqual(w[1], 0.30)  # last 3 months
        self.assertAlmostEqual(w[2], 0.20)  # last month


class Adjustment(unittest.TestCase):
    def stats_for(self, factor: float, days: int = 300, level: float = 200.0):
        _, actual, baseline, usable = series(days, level)
        actual[-91:] *= factor
        return window_stats(actual, baseline, usable)

    def test_near_days_follow_recent_data_far_days_stay_with_seasonality(self):
        stats = self.stats_for(1.3)
        result = blend_adjustment(np.array([1.0, 30.0, 91.0, 365.0, 730.0]), stats, BlendConfig())
        pct = np.exp(result.adjustment) - 1
        self.assertGreater(pct[0], 0.20)           # one day ahead: most of +30%
        self.assertTrue((np.diff(pct) < 0).all())   # less and less with distance
        self.assertLess(pct[-1], 0.06)              # two years ahead: mostly the baseline

    def test_blend_by_requested_horizon_uses_one_row_for_every_day(self):
        stats = self.stats_for(1.3)
        flat = blend_adjustment(np.array([1.0, 200.0]), stats, BlendConfig(blend_by="requested_horizon", requested_days=182))
        self.assertAlmostEqual(flat.adjustment[0], flat.adjustment[1])

    def test_a_small_window_is_mostly_noise_and_is_discounted(self):
        stats = self.stats_for(1.3, level=2.0)  # 2 calls a day: a week holds ~14 calls
        small = blend_adjustment(np.array([7.0]), stats, BlendConfig()).adjustment[0]
        big = blend_adjustment(np.array([7.0]), self.stats_for(1.3, level=300.0), BlendConfig()).adjustment[0]
        self.assertLess(small, 0.5 * big)

    def test_total_adjustment_is_capped(self):
        stats = self.stats_for(4.0, level=1000.0)
        result = blend_adjustment(np.array([1.0]), stats, BlendConfig(max_adjustment=0.3))
        self.assertLessEqual(result.adjustment[0], 0.3 + 1e-12)
        self.assertTrue(result.diagnostics["capped"])

    def test_windows_longer_than_the_history_are_not_used(self):
        _, actual, baseline, usable = series(60, 100.0)
        stats = {s.name: s for s in window_stats(actual, baseline, usable)}
        self.assertFalse(stats["last_3_months"].available)
        self.assertTrue(stats["last_week"].available)


class Changes(unittest.TestCase):
    def detect(self, actual):
        index, _, baseline, usable = series(len(actual), 100.0)
        return detect_level_change(actual, baseline, usable, index)

    def test_a_lasting_step_is_found_with_its_date(self):
        _, actual, _, _ = series(200, 100.0, noise=0.05, seed=1)
        actual[-45:] *= 1.3
        change = self.detect(actual)
        self.assertIsNotNone(change)
        self.assertEqual(change["direction"], "up")
        self.assertAlmostEqual(change["step_percent"], 30, delta=8)
        self.assertLessEqual(abs(change["weeks_since"] - 6), 1)

    def test_a_one_week_spike_is_not_a_change(self):
        _, actual, _, _ = series(200, 100.0, noise=0.05, seed=2)
        actual[-12:-5] *= 1.8
        self.assertIsNone(self.detect(actual))

    def test_noise_alone_is_not_a_change(self):
        for seed in range(10):
            _, actual, _, _ = series(250, 100.0, noise=0.08, seed=seed)
            self.assertIsNone(self.detect(actual), seed)

    def test_growth_is_found_on_a_ramp_and_not_on_a_flat_series(self):
        index, flat, baseline, usable = series(200, 150.0, noise=0.05, seed=3)
        self.assertEqual(growth_slope(flat, baseline, usable), 0.0)
        ramp = baseline * (1 + 0.002 * np.maximum(np.arange(200) - 100, 0))
        slope = growth_slope(ramp, baseline, usable)
        self.assertGreater(slope * 30, 0.02)
        self.assertLessEqual(slope * 30, 0.04 + 1e-9)


if __name__ == "__main__":
    unittest.main()
