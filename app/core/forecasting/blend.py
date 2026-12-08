"""Horizon-dependent blend of long-history seasonality and recent trend.

Seasonality (weekday pattern, yearly curve, holidays, long-run level) supplies the *shape* of the forecast. What is
blended is the *level*: how busy recent weeks were compared with what the long-history baseline expected. That is
measured over three recent windows (last week, last month, last three months) and mixed with the baseline using weights
that depend on how far ahead each forecast day is:

    forecast(day) = baseline(day) * exp( w_3m(h) ln r_3m + w_1m(h) ln r_1m + w_1w(h) ln r_1w )

``h`` is the number of days from the end of the data to that day and ``r_k`` the ratio of actual to baseline calls over
window ``k``. The weights and the seasonal remainder (ratio 1) sum to one, so near days follow the recent trend and far
days fall back to the long-history view. Comparing with the baseline (not with raw volume) stops a seasonal peak in
the last three months from being read as a trend.

Guards: a window holding few calls is mostly noise and gives its weight back to seasonality (shrinkage by its sampling
noise); the total adjustment is capped; and a confirmed level change (``trend.py``) re-bases the baseline to the
post-change level (fully for the next ~6 months, fading for longer horizons) and measures the windows against that
new level, truncated at the change date.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

# Forecast horizons (days ahead) the weights are defined at: 1 week, 1 month, 3, 6, 12 and 24 months.
ANCHOR_DAYS = (7, 30, 91, 182, 365, 730)
# Columns: seasonal / long history, last 3 months, last month, last week. Each row sums to 1.
DEFAULT_ANCHOR_WEIGHTS = (
    (0.10, 0.20, 0.30, 0.40),
    (0.20, 0.25, 0.35, 0.20),
    (0.40, 0.30, 0.20, 0.10),
    (0.60, 0.25, 0.10, 0.05),
    (0.80, 0.15, 0.05, 0.00),
    (0.90, 0.10, 0.00, 0.00),
)
WINDOW_DAYS = (91, 28, 7)  # matches the three recent-weight columns
WINDOW_NAMES = ("last_3_months", "last_month", "last_week")
HORIZON_PRESETS = {"1w": 7, "1m": 30, "3m": 91, "6m": 182, "12m": 365, "24m": 730}

# Shrinkage of a window's weight by its sampling noise: keep = tau^2 / (tau^2 + 1/N + overdispersion^2 / weeks), with N
# the window's expected calls, tau the size of level shifts worth following (log units, about 15%) and the overdispersion
# the extra week-to-week spread of daily call counts beyond Poisson (log units). The rest goes back to seasonality.
PRIOR_SD = 0.15
OVERDISPERSION = 0.04
# Largest total adjustment either way (a ratio of 1.5 / 0.5).
MAX_ADJUSTMENT = 0.5
# Windows longer than this share of the history carry no information beyond the baseline itself.
MAX_WINDOW_SHARE = 0.7
# A confirmed level change re-bases the baseline: fully up to FULL_DAYS ahead, fading linearly to FLOOR at END_DAYS
# (a new level is not assumed to last for ever). Without a yearly curve (under a year of history) a change cannot be
# told from a season, so it fades sooner and further.
# A detected steady growth continues, damped: its weight halves every this many days.
GROWTH_HALF_LIFE_DAYS = 30
PERSISTENCE_ANNUAL = (182, 730, 0.6)   # full days, end days, share still applied at end days
PERSISTENCE_SHORT = (60, 182, 0.0)


@dataclass
class BlendConfig:
    mode: str = "auto"  # auto | off
    blend_by: str = "days_ahead"  # days_ahead | requested_horizon
    requested_days: int = 365
    anchor_weights: tuple = DEFAULT_ANCHOR_WEIGHTS
    prior_sd: float = PRIOR_SD
    max_adjustment: float = MAX_ADJUSTMENT
    detect_changes: bool = True
    growth: bool = True

    def active(self) -> bool:
        return self.mode != "off"


def weights_at(days_ahead, anchor_weights=DEFAULT_ANCHOR_WEIGHTS) -> np.ndarray:
    """Weights (seasonal, 3 months, 1 month, 1 week) per ``days_ahead``, interpolated linearly in log days.

    Shape (len(days_ahead), 4); rows sum to 1. Below the first anchor / above the last the end row applies.
    """
    h = np.maximum(np.atleast_1d(np.asarray(days_ahead, dtype=float)), 1.0)
    table = np.asarray(anchor_weights, dtype=float)
    log_anchor = np.log(np.asarray(ANCHOR_DAYS, dtype=float))
    log_h = np.clip(np.log(h), log_anchor[0], log_anchor[-1])
    return np.column_stack([np.interp(log_h, log_anchor, table[:, column]) for column in range(table.shape[1])])


@dataclass
class WindowStat:
    name: str
    days: int          # nominal window length
    used_days: int     # days actually used (after truncation at a change point)
    calls: float       # actual calls in the window (usable days)
    expected: float    # baseline calls over the same days
    ratio: float       # actual / baseline (clipped), 1.0 when the window is unavailable
    available: bool
    truncated: bool = False


@dataclass
class BlendResult:
    adjustment: np.ndarray          # ln-multiplier per future day
    diagnostics: dict = field(default_factory=dict)


def window_stats(actual: np.ndarray, baseline: np.ndarray, usable: np.ndarray,
                 change_index: int | None = None) -> list[WindowStat]:
    """Ratios of actual to baseline calls over the last 91, 28 and 7 days (usable days only).

    ``change_index``: first day (index into the arrays) of a confirmed level change; windows reaching back past it
    are cut at it.
    """
    n = len(actual)
    stats = []
    for name, days in zip(WINDOW_NAMES, WINDOW_DAYS):
        start = max(0, n - days)
        truncated = False
        if change_index is not None and change_index > start:
            start, truncated = change_index, True
        mask = usable[start:]
        calls = float(actual[start:][mask].sum())
        expected = float(baseline[start:][mask].sum())
        used = int(n - start)
        available = expected > 0 and used >= min(days, 5) and (days <= MAX_WINDOW_SHARE * n or truncated)
        ratio = float(np.clip(calls / expected, 0.2, 5.0)) if available else 1.0
        stats.append(WindowStat(name, days, used, round(calls, 1), round(expected, 1), ratio, bool(available), truncated))
    return stats


def blend_adjustment(
    days_ahead: np.ndarray,
    stats: list[WindowStat],
    config: BlendConfig,
    change: dict | None = None,
    growth_slope: float = 0.0,
    rebase_ln: float = 0.0,
    persistence: tuple = PERSISTENCE_ANNUAL,
) -> BlendResult:
    """The ln-multiplier to apply to the baseline for each forecast day.

    ``rebase_ln``: with a confirmed change, ln of post-change actual over baseline calls; the window ratios in
    ``stats`` are then already measured against the re-based level.
    """
    days_ahead = np.asarray(days_ahead, dtype=float)
    if config.blend_by == "requested_horizon":
        w = np.repeat(weights_at([config.requested_days], config.anchor_weights), len(days_ahead), axis=0)
    else:
        w = weights_at(days_ahead, config.anchor_weights)
    recent = w[:, 1:].copy()  # 3 months, 1 month, 1 week

    # Noise guard and unavailable windows: their weight goes back to seasonality.
    tau2 = config.prior_sd ** 2
    keep = np.array([
        tau2 / (tau2 + 1.0 / max(s.expected, 1e-9) + OVERDISPERSION ** 2 / max(s.used_days / 7.0, 1.0))
        if s.available and s.expected > 0 else 0.0
        for s in stats
    ])
    recent = recent * keep[None, :]
    seasonal_weight = 1.0 - recent.sum(axis=1)
    ln_ratio = np.log(np.array([s.ratio for s in stats]))
    adjustment = recent @ ln_ratio

    persist = np.zeros(len(days_ahead))
    if change is not None:
        full, end, floor = persistence
        fade = 1.0 - (1.0 - floor) * np.clip((days_ahead - full) / (end - full), 0.0, 1.0)
        persist = fade
        adjustment = adjustment + fade * rebase_ln

    growth_term = np.zeros(len(days_ahead))
    if config.growth and growth_slope != 0.0 and change is None:
        # A steady ramp is not a level change: continue it, damped (half-life GROWTH_HALF_LIFE_DAYS) and only as far as the
        # forecast leans on recent data.
        phi = 0.5 ** (1 / GROWTH_HALF_LIFE_DAYS)
        reach = phi * (1 - phi ** days_ahead) / (1 - phi)
        growth_term = growth_slope * reach * (1 - seasonal_weight)
    raw = adjustment + growth_term
    total_adjustment = np.clip(raw, -config.max_adjustment, config.max_adjustment)
    capped = bool(np.any(np.abs(raw) > config.max_adjustment))

    def at(day: int) -> dict:
        index = int(np.argmin(np.abs(days_ahead - day))) if len(days_ahead) else 0
        return {
            "days_ahead": int(day),
            "weights": {
                "seasonal": round(float(seasonal_weight[index]), 3),
                **{s.name: round(float(recent[index, k]), 3) for k, s in enumerate(stats)},
            },
            "adjustment_percent": round(float((np.exp(total_adjustment[index]) - 1) * 100), 2),
        }

    wanted = [d for d in ANCHOR_DAYS if len(days_ahead) and d <= days_ahead.max() + 0.5]
    diagnostics = {
        "mode": config.mode,
        "blend_by": config.blend_by,
        "windows": [
            {"window": s.name, "days": s.days, "used_days": s.used_days, "available": s.available,
             "truncated_at_change": s.truncated, "actual_calls": s.calls, "baseline_calls": s.expected,
             "ratio": round(s.ratio, 4)}
            for s in stats
        ],
        "by_days_ahead": [at(d) for d in wanted],
        "adjustment_cap_percent": round(config.max_adjustment * 100, 1),
        "capped": capped,
        "growth_slope_per_30_days_percent": round(float(growth_slope) * 30 * 100, 2) if growth_term.any() else 0.0,
        "baseline_rebased_percent": round(float((np.exp(rebase_ln) - 1) * 100), 2) if change is not None else 0.0,
    }
    return BlendResult(total_adjustment, diagnostics)
