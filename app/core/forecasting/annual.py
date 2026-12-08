"""Daily-level forecast with annual seasonality and US holiday effects.

Used by build_stl_forecast once at least a year of history is available. Daily totals
are modelled on a log1p scale, so weekly, annual and holiday effects are multiplicative:

1. Robust weekly STL on daily totals, refitted after replacing holidays and outliers.
2. Annual Fourier curve fitted jointly with a linear spline trend (one knot per year)
   on the weekly-adjusted series, so seasonal dips are not mistaken for trend.
3. Damped linear trend over the recent deseasonalised series, with the level
   calibrated so the model reproduces the call total of the last four weeks.
4. Holiday multipliers learned from history alone; holidays the history never shows are not adjusted.
5. With ``blend`` on (blend.py) the level is the long-history fit, and the last 3 months, month and week pull it
   towards recent data by an amount that depends on how far ahead each day is; the weekday, yearly and holiday
   shape stay as above. With ``annual=False`` (28 to 364 days of history) the yearly curve is dropped and the
   long-history level is a single constant.
6. Daily totals split into intervals with recent weekday intraday profiles, rounded
   with largest remainders so interval counts add up to the daily total.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from statsmodels.tsa.seasonal import STL

from app.core.forecasting.blend import (
    PERSISTENCE_ANNUAL, PERSISTENCE_SHORT, BlendConfig, blend_adjustment, window_stats,
)
from app.core.forecasting.calendar import us_holidays
from app.core.forecasting.trend import detect_level_change, growth_slope

MIN_ANNUAL_HISTORY_DAYS = 365
TREND_DAMPING_PER_WEEK = 0.6
ANNUAL_HARMONICS = 3  # with 2+ years of history; 2 with less
OUTLIER_SIGMA = 4.0
OUTLIER_MIN_EXPECTED_CALLS = 5.0
# Seasonal smoother spans ~105 same-weekday observations; weekly factors average 13 weeks.
STL_SEASONAL_SMOOTHER = 105
WEEKLY_FACTOR_DAYS = 91
LEVEL_CALIBRATION_DAYS = 28
PROFILE_DAYS = 182
PROFILE_PRIOR_CALLS = 20.0
# With the trend blend on, recent weeks count more in the shape (weekday factors, intraday profiles): the weight of a
# day halves every this many days. Without the blend every day in the window counts the same, as before.
WEEKLY_FACTOR_HALF_LIFE_DAYS = 60
PROFILE_HALF_LIFE_DAYS = 90
MIN_DAILY_HISTORY_DAYS = 28  # the daily model without a yearly curve (the blend needs recent windows to compare)
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _fourier(days: pd.DatetimeIndex, harmonics: int) -> np.ndarray:
    lengths = np.where(days.is_leap_year, 366.0, 365.0)
    frac = (days.dayofyear.to_numpy() - 1) / lengths
    angle = 2 * np.pi * frac[:, None] * np.arange(1, harmonics + 1)[None, :]
    return np.hstack([np.sin(angle), np.cos(angle)])


def _trend_basis(steps: np.ndarray, span_days: int) -> tuple[np.ndarray, np.ndarray]:
    # Yearly knots can bend the trend between years without absorbing the annual cycle.
    knots = np.arange(365, span_days - 180, 365, dtype=float)
    columns = [np.ones_like(steps), steps / 365] + [np.maximum(steps - knot, 0) / 365 for knot in knots]
    return np.column_stack(columns), knots


def _fill_same_weekday(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    filled = values.copy()
    for index in np.flatnonzero(mask):
        neighbours = np.arange(index - 21, index + 22, 7)
        neighbours = neighbours[(neighbours >= 0) & (neighbours < len(values)) & (neighbours != index)]
        neighbours = neighbours[~mask[neighbours]]
        filled[index] = np.median(values[neighbours]) if len(neighbours) else values[~mask].mean()
    return filled


def _profiles(call_series: pd.Series, intervals_per_day: int, excluded: pd.DatetimeIndex,
              holiday_days: pd.DatetimeIndex, half_life_days: float | None = None
              ) -> tuple[dict[int, np.ndarray], np.ndarray]:
    frame = pd.DataFrame({"calls": call_series.to_numpy(dtype=float)}, index=call_series.index)
    frame["day"] = frame.index.normalize()
    frame["slot"] = np.tile(np.arange(intervals_per_day), len(frame) // intervals_per_day)

    def normalise(counts: np.ndarray, prior: np.ndarray) -> np.ndarray:
        smoothed = 0.5 * counts + 0.25 * np.roll(counts, 1) + 0.25 * np.roll(counts, -1)
        return (smoothed + PROFILE_PRIOR_CALLS * prior) / (smoothed.sum() + PROFILE_PRIOR_CALLS)

    recent = frame.loc[(frame["day"] >= frame["day"].max() - pd.Timedelta(days=PROFILE_DAYS - 1))
                       & ~frame["day"].isin(excluded)].copy()
    if half_life_days:
        age = (frame["day"].max() - recent["day"]).dt.days.to_numpy(dtype=float)
        weight = 0.5 ** (age / half_life_days)
        recent["calls"] = recent["calls"].to_numpy() * weight / weight.mean()
    pooled = recent.groupby("slot")["calls"].sum().reindex(range(intervals_per_day), fill_value=0).to_numpy()
    pooled = (pooled + 1e-9) / (pooled.sum() + 1e-9 * intervals_per_day)
    profiles = {}
    for weekday in range(7):
        counts = (recent.loc[recent.index.dayofweek == weekday].groupby("slot")["calls"].sum()
                  .reindex(range(intervals_per_day), fill_value=0).to_numpy())
        profiles[weekday] = normalise(counts, pooled)
    weekday_mean = np.mean([profiles[weekday] for weekday in range(5)], axis=0)
    holiday_counts = (frame.loc[frame["day"].isin(holiday_days)].groupby("slot")["calls"].sum()
                      .reindex(range(intervals_per_day), fill_value=0).to_numpy())
    return profiles, normalise(holiday_counts, weekday_mean)


def _holiday_multipliers(ratios: dict[str, list[float]], names) -> dict[str, float]:
    """Holiday effects taken from the history alone.

    The model knows the date of each US holiday but not how this centre treats it, so a holiday the
    history shows is forecast as the history behaved (median of its past ratios to a normal day), and
    one the history never shows (or only on near-empty days) gets no adjustment. Blending in a fixed
    default per holiday type cut a normal Christmas or Thanksgiving by about 40%.
    """
    return {
        name: float(np.clip(np.median(ratios[name]), 0, 3)) if ratios.get(name) else 1.0
        for name in names
    }


def _allocate(daily_total: float, profile: np.ndarray) -> np.ndarray:
    total = int(round(daily_total))
    expected = total * profile
    counts = np.floor(expected).astype(np.int64)
    remainder = total - counts.sum()
    if remainder > 0:
        counts[np.argsort(-(expected - counts), kind="stable")[:remainder]] += 1
    return counts


def _recency_weekly_factors(weekly: np.ndarray, days: pd.DatetimeIndex, recent: int, half_life: float | None) -> pd.Series:
    """Mean weekly seasonal component per weekday over the last ``recent`` days; recent days count more with a half-life."""
    values = weekly[-recent:]
    weekdays = days[-recent:].dayofweek.to_numpy()
    if not half_life:
        return pd.Series(values).groupby(weekdays).mean()
    weights = 0.5 ** (np.arange(recent)[::-1] / half_life)
    return pd.Series({
        int(day): float(np.average(values[weekdays == day], weights=weights[weekdays == day]))
        for day in np.unique(weekdays)
    })


def predict_annual(
    call_series: pd.Series,
    future_index: pd.DatetimeIndex,
    intervals_per_day: int,
    trend_lookback_days: int,
    annual: bool = True,
    blend: BlendConfig | None = None,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """Forecast interval calls for future_index from a zero-filled interval history.

    Returns whole calls per interval (they add up to each day's total), the unrounded expectation the
    staffing uses, and the model components (``baseline_expected``: the same expectation from the long-history
    baseline alone, without the recent-trend adjustment).

    ``annual=False`` drops the yearly curve (histories of 28 to 364 days); ``blend`` (active) replaces the single
    28-day level calibration with the horizon-dependent blend of blend.py. With no blend the model is the original one.
    """
    use_blend = blend is not None and blend.active()
    daily = call_series.resample("D").sum()
    days = daily.index
    minimum = MIN_ANNUAL_HISTORY_DAYS if annual else MIN_DAILY_HISTORY_DAYS
    if len(days) < minimum:
        raise ValueError(
            f"{'Annual seasonality' if annual else 'The daily model'} needs at least {minimum} days of history."
        )
    future_days = pd.date_range(future_index[0].normalize(), future_index[-1].normalize(), freq="D")
    holidays = us_holidays(days[0], future_days[-1])

    log_calls = np.log1p(daily.to_numpy(dtype=float))
    is_holiday = days.isin(holidays.index)
    smoother = min(STL_SEASONAL_SMOOTHER, 2 * (len(days) // 7) + 1)
    first_pass = STL(
        _fill_same_weekday(log_calls, is_holiday), period=7, seasonal=smoother, robust=True,
    ).fit()
    residual = first_pass.resid
    sigma = 1.4826 * np.median(np.abs(residual - np.median(residual)))
    # Log residuals on near-empty days (weekends) are noisy, so only busier days can be outliers.
    busy = np.expm1(first_pass.trend + first_pass.seasonal) >= OUTLIER_MIN_EXPECTED_CALLS
    outliers = (np.abs(residual) > OUTLIER_SIGMA * sigma) & busy & ~is_holiday
    masked = is_holiday | outliers
    clean = np.where(masked, first_pass.trend + first_pass.seasonal, log_calls)
    fit = STL(clean, period=7, seasonal=smoother, robust=True).fit()
    weekly = np.asarray(fit.seasonal)

    harmonics = (ANNUAL_HARMONICS if len(days) >= 730 else 2) if annual else 0
    steps = np.arange(len(days), dtype=float)
    if annual:
        trend_design, knots = _trend_basis(steps, len(days))
    else:
        # No yearly curve to separate from the trend: the long-history level is one constant.
        trend_design, knots = np.ones((len(days), 1)), np.array([])
    fourier = _fourier(days, harmonics)
    adjusted = clean - weekly
    coefficients, *_ = np.linalg.lstsq(np.hstack([trend_design, fourier]), adjusted, rcond=None)
    annual_coefficients = coefficients[trend_design.shape[1]:]
    deseasonalised = adjusted - fourier @ annual_coefficients
    usable = ~masked
    phi = TREND_DAMPING_PER_WEEK ** (1 / 7)
    horizon = (future_days - days[-1]).days.to_numpy(dtype=float)
    recent = min(WEEKLY_FACTOR_DAYS, len(days))
    weekly_by_day = _recency_weekly_factors(
        weekly, days, recent, WEEKLY_FACTOR_HALF_LIFE_DAYS if use_blend else None,
    )
    future_fourier = _fourier(future_days, harmonics) @ annual_coefficients
    daily_values = daily.to_numpy(dtype=float)

    blend_info: dict = {}
    if use_blend:
        # The long-history level is the average of the fitted trend over the last year (a full seasonal cycle), not its
        # end value: the end of a flexible fit follows the latest weeks, which would make every recent window look
        # like the baseline and leave nothing for the blend to measure.
        trend_fit = trend_design @ coefficients[:trend_design.shape[1]]
        year = min(365, len(days))
        level = float(np.mean(trend_fit[-year:]))
        fitted = np.expm1(level + weekly + fourier @ annual_coefficients)
        usable_year = usable[-year:]
        denominator = fitted[-year:][usable_year].sum()
        calibration = float(daily_values[-year:][usable_year].sum() / denominator) if denominator > 0 else 1.0
        baseline_history = calibration * fitted
        slope = 0.0
        future_log = level + weekly_by_day.reindex(future_days.dayofweek).to_numpy() + future_fourier
        baseline_daily = np.maximum(calibration * np.expm1(future_log), 0)

        stats = window_stats(daily_values, baseline_history, usable)
        change = (
            detect_level_change(daily_values, baseline_history, usable, days)
            if blend.detect_changes and len(days) >= 63 else None
        )
        rebase_ln = 0.0
        if change is not None:
            # Re-base the long-history level to the level since the change, then measure the windows against it.
            post = slice(change["start_index"], None)
            post_usable = usable[post]
            rebase_ln = float(np.log(np.clip(
                daily_values[post][post_usable].sum() / baseline_history[post][post_usable].sum(), 0.2, 5.0,
            )))
            stats = window_stats(daily_values, baseline_history * np.exp(rebase_ln), usable, change["start_index"])
        ramp = growth_slope(daily_values, baseline_history, usable) if blend.growth and change is None else 0.0
        result = blend_adjustment(
            horizon, stats, blend, change, ramp, rebase_ln,
            PERSISTENCE_ANNUAL if annual else PERSISTENCE_SHORT,
        )
        future_daily = baseline_daily * np.exp(result.adjustment)
        lookback = len(days)
        blend_info = {"trend_blend": {
            **result.diagnostics,
            "level_change": None if change is None else {k: v for k, v in change.items() if k != "start_index"},
            "baseline_level_calls_per_day": round(float(np.expm1(level)), 3),
            "baseline_calibration_factor": round(calibration, 4),
        }}
    else:
        lookback = int(min(len(days), trend_lookback_days))
        x = np.arange(lookback, dtype=float) - (lookback - 1)
        slope, level = np.polyfit(x, deseasonalised[-lookback:], 1)
        future_trend = level + slope * phi * (1 - phi ** horizon) / (1 - phi)
        future_log = future_trend + weekly_by_day.reindex(future_days.dayofweek).to_numpy() + future_fourier
        # Back-transforming log1p values biases the level; rescale so the same components
        # reproduce the call total of the last training weeks (holidays and outliers excluded).
        recent_days = min(LEVEL_CALIBRATION_DAYS, lookback)
        backcast = np.expm1(
            level + slope * x[-recent_days:] + weekly[-recent_days:] + (fourier @ annual_coefficients)[-recent_days:]
        )
        recent_usable = usable[-recent_days:]
        recent_calls = daily_values[-recent_days:][recent_usable].sum()
        calibration = float(recent_calls / backcast[recent_usable].sum()) if backcast[recent_usable].sum() > 0 else 1.0
        future_daily = np.maximum(calibration * np.expm1(future_log), 0)
        baseline_daily = future_daily

    # Duan smearing for the in-sample expectation used to learn holiday multipliers.
    smearing = float(np.mean(np.exp(np.asarray(fit.resid)[usable][-365:])))
    expected_history = np.exp(np.asarray(fit.trend) + weekly) * smearing - 1
    ratios: dict[str, list[float]] = {}
    for day, name in holidays.items():
        if day in days:
            expected = expected_history[days.get_loc(day)]
            if expected >= 1:
                ratios.setdefault(name, []).append(float(daily[day] / expected))
    multipliers = _holiday_multipliers(ratios, set(holidays.values))
    future_holidays = holidays.reindex(future_days)
    holiday_factor = np.array([multipliers[name] if isinstance(name, str) else 1.0 for name in future_holidays])
    future_daily = future_daily * holiday_factor
    baseline_daily = baseline_daily * holiday_factor if use_blend else future_daily

    profiles, holiday_profile = _profiles(
        call_series, intervals_per_day, days[masked], days[is_holiday],
        PROFILE_HALF_LIFE_DAYS if use_blend else None,
    )
    by_day = {}
    expected_by_day = {}
    baseline_by_day = {}
    for day, total, base_total, factor in zip(future_days, future_daily, baseline_daily, holiday_factor):
        profile = holiday_profile if factor < 0.9 else profiles[day.dayofweek]
        by_day[day] = _allocate(total, profile)
        # Unrounded, for staffing: a 0.2-call slot still needs an agent even though it rounds to 0.
        expected_by_day[day] = total * profile
        baseline_by_day[day] = base_total * profile
    slots = ((future_index.hour * 60 + future_index.minute) // (1440 // intervals_per_day)).to_numpy()
    index_days = future_index.normalize()
    values = np.array([by_day[day][slot] for day, slot in zip(index_days, slots)], dtype=np.int64)
    expected = np.array([expected_by_day[day][slot] for day, slot in zip(index_days, slots)], dtype=float)
    baseline_expected = np.array([baseline_by_day[day][slot] for day, slot in zip(index_days, slots)], dtype=float)

    components = {
        "model_variant": "daily_stl_annual" if annual else "daily_stl_weekly",
        "annual_seasonality": bool(annual),
        "annual_harmonics": harmonics,
        "trend_knots_days": knots.astype(int).tolist(),
        "trend_lookback_days_used": lookback,
        "trend_damping_per_week": TREND_DAMPING_PER_WEEK,
        "terminal_level_calls_per_day": round(float(np.expm1(level)), 3),
        "level_calibration_factor": round(calibration, 4),
        "weekly_factors": {WEEKDAY_NAMES[d]: round(float(np.exp(v)), 4) for d, v in weekly_by_day.items()},
        "holiday_days_adjusted": int(is_holiday.sum()),
        "holiday_multipliers": {name: round(value, 3) for name, value in sorted(multipliers.items())},
        "outliers_masked": int(outliers.sum()),
        "outlier_dates": [day.date().isoformat() for day in days[outliers]][:25],
        "residual_std_log": round(float(np.std(np.asarray(fit.resid)[usable])), 4),
        "predicted_daily_mean": round(float(future_daily.mean()), 3),
        "baseline_expected": baseline_expected if use_blend else expected,
        **blend_info,
    }
    if annual:
        annual_curve = _fourier(pd.date_range("2001-01-01", periods=365, freq="D"), harmonics) @ annual_coefficients
        components["annual_peak_to_trough_ratio"] = round(float(np.exp(annual_curve.max() - annual_curve.min())), 4)
    if use_blend:
        components["trend_slope_per_day_log"] = float(slope)
    else:
        components["trend_slope_per_day_log"] = float(slope)
        components["level_calibration_days"] = recent_days
    return values, expected, components
