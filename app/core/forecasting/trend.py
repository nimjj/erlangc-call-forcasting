"""Level-change and growth detection on the ratio of actual to baseline calls.

Both work on weekly blocks (7 days, counted back from the last day of data) so that weekday mix and daily noise cancel.
They are deliberately conservative: a one-off spike, a holiday week or an outage must not be mistaken for a lasting
change, because a confirmed change moves weight from the long-history baseline onto recent data.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

BLOCK_DAYS = 7
MIN_POST_BLOCKS = 3        # at least 3 weeks of evidence
MAX_POST_BLOCKS = 13       # a change older than ~3 months is already inside the long baseline
PRE_BLOCKS = 12            # the weeks before the change it is compared with
MIN_PRE_BLOCKS = 6
MIN_STEP = 0.10            # |ln ratio| of the step (about 10%)
MIN_Z = 4.0
OVERDISPERSION = 0.04      # weekly sd beyond Poisson noise (ln units)
MAX_GROWTH_PER_30_DAYS = 0.04
DAILY_OVERDISPERSION = 0.10  # day-to-day spread beyond Poisson (ln units)


def _blocks(actual: np.ndarray, baseline: np.ndarray, usable: np.ndarray):
    """Weekly (calls, baseline) pairs, oldest first, aligned to the end of the data."""
    n = len(actual)
    count = n // BLOCK_DAYS
    calls, expected = [], []
    for j in range(count):
        end = n - (count - 1 - j) * BLOCK_DAYS
        sl = slice(end - BLOCK_DAYS, end)
        mask = usable[sl]
        # A block with most of its days masked (holidays, outliers) says nothing.
        if mask.sum() < 4:
            calls.append(np.nan)
            expected.append(np.nan)
            continue
        calls.append(float(actual[sl][mask].sum()))
        expected.append(float(baseline[sl][mask].sum()))
    return np.asarray(calls), np.asarray(expected)


def detect_level_change(actual: np.ndarray, baseline: np.ndarray, usable: np.ndarray,
                        days: pd.DatetimeIndex) -> dict | None:
    """A confirmed, lasting step in level, or None.

    Compares the weeks since each candidate date (3 to 13 weeks back) with the 12 weeks before it, on the weekly
    ratio of actual to baseline calls. Confirmed when the step is at least about 10%, at least 4 standard errors
    (Poisson plus overdispersion), and every week since sits on the new side of the old level.
    """
    calls, expected = _blocks(actual, baseline, usable)
    ln_r = np.log(np.where((calls > 0) & (expected > 0), calls / expected, np.nan))
    blocks = len(ln_r)
    best = None
    for post in range(MIN_POST_BLOCKS, MAX_POST_BLOCKS + 1):
        post_slice = slice(blocks - post, blocks)
        pre_slice = slice(max(0, blocks - post - PRE_BLOCKS), blocks - post)
        after, before = ln_r[post_slice], ln_r[pre_slice]
        if np.isnan(after).any() or (~np.isnan(before)).sum() < MIN_PRE_BLOCKS:
            continue
        before = before[~np.isnan(before)]
        step = float(after.mean() - before.mean())
        if abs(step) < MIN_STEP:
            continue
        pre_calls = np.nansum(calls[pre_slice]) / max(len(before), 1)
        var_week = 1.0 / max(pre_calls, 1.0) + OVERDISPERSION ** 2
        se = np.sqrt(var_week * (1.0 / post + 1.0 / len(before)))
        z = abs(step) / se
        # Persistence: every week since is clearly on the new side.
        if not np.all(np.sign(after - before.mean()) == np.sign(step)) or np.any(np.abs(after - before.mean()) < 0.4 * abs(step)):
            continue
        if z >= MIN_Z and (best is None or z > best["z"]):
            start_index = len(actual) - post * BLOCK_DAYS
            best = {
                "date": days[start_index].date().isoformat(),
                "start_index": int(start_index),
                "weeks_since": int(post),
                "step_percent": round((np.exp(step) - 1) * 100, 1),
                "z": round(float(z), 1),
                "direction": "up" if step > 0 else "down",
            }
    return best


def growth_slope(actual: np.ndarray, baseline: np.ndarray, usable: np.ndarray, window: int = 91) -> float:
    """Continuing growth (ln per day) over the last ``window`` days, or 0 when it is not clearly there.

    Weighted least squares of ln(actual / baseline) on the day, weights the inverse of each day's variance (Poisson
    plus daily overdispersion), so busy days count more. The slope is shrunk by its significance
    (1 - 4 / t^2, zero at t = 2) and capped at about 4% per 30 days. Callers skip it when a level change was confirmed:
    a step in the window looks like a slope.
    """
    n = min(window, len(actual))
    sl = slice(len(actual) - n, None)
    mask = usable[sl] & (baseline[sl] > 0) & (actual[sl] > 0)
    if mask.sum() < 28:
        return 0.0
    t = np.arange(n, dtype=float)[mask]
    expected = baseline[sl][mask]
    y = np.log(actual[sl][mask] / expected)
    w = 1.0 / (1.0 / expected + DAILY_OVERDISPERSION ** 2)
    t_mean = np.average(t, weights=w)
    sxx = float(np.sum(w * (t - t_mean) ** 2))
    if sxx <= 0:
        return 0.0
    slope = float(np.sum(w * (t - t_mean) * (y - np.average(y, weights=w))) / sxx)
    t_stat = slope * np.sqrt(sxx)
    if abs(t_stat) <= 2.0:
        return 0.0
    cap = MAX_GROWTH_PER_30_DAYS / 30.0
    return float(np.clip(slope * (1 - 4.0 / t_stat ** 2), -cap, cap))
