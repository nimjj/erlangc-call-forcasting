from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional, Sequence

import numpy as np
import pandas as pd
from statsmodels.tsa.seasonal import STL

from app.config import MAX_FORECAST_ROWS, MAX_HISTORY_DAYS, MAX_HISTORY_INTERVALS
from app.core.constants import FORECAST_COLUMNS
from app.core.forecasting.aggregates import weighted_kpis
from app.core.forecasting.annual import MIN_ANNUAL_HISTORY_DAYS, predict_annual
from app.core.ingestion.reader import read_cdr_csv
from app.core.ingestion.cleaner import preprocess_cdr, clean_percent
from app.core.ingestion.interval import build_cdr_intervals
from app.core.queuing.staffing import compute_interval_staffing

# Recent seasonal cycles whose residuals are added back to the weekly STL forecast.
RESIDUAL_BIAS_CYCLES = 8
# Residuals beyond this many Poisson standard deviations of the fitted level are not added back.
RESIDUAL_BIAS_SIGMAS = 4.0


def _profile_for_day(frame: pd.DataFrame, day: pd.Timestamp, intervals_per_day: int) -> np.ndarray:
    day_start = pd.Timestamp(day).normalize()
    values = frame.loc[
        frame["interval_start"].dt.normalize() == day_start,
        ["interval_start", "call_volume"],
    ].copy()
    profile = np.zeros(intervals_per_day, dtype=float)
    if values.empty:
        return profile
    slots = (
        values["interval_start"].dt.hour * 60 + values["interval_start"].dt.minute
    ) // (1440 // intervals_per_day)
    for slot, volume in zip(slots.astype(int), values["call_volume"].astype(float)):
        profile[slot] += volume
    return profile


def _predict_day_profile(
    profiles: dict[pd.Timestamp, np.ndarray],
    day: pd.Timestamp,
) -> np.ndarray:
    prior_days = sorted(profile_day for profile_day in profiles if profile_day < day)
    if not prior_days:
        raise ValueError("At least one day of valid records is required for prediction.")

    day_number = len(prior_days)
    if day_number < 7:
        source_days = prior_days
    elif day_number < 31:
        same_weekday = [
            profile_day for profile_day in prior_days
            if profile_day.dayofweek == day.dayofweek
        ]
        source_days = same_weekday or prior_days[-7:]
    elif day_number < 366:
        same_month_position = [
            profile_day for profile_day in prior_days
            if profile_day.day == day.day and profile_day.dayofweek == day.dayofweek
        ]
        same_weekday = [
            profile_day for profile_day in prior_days
            if profile_day.dayofweek == day.dayofweek
        ]
        source_days = same_month_position or same_weekday or prior_days[-31:]
    else:
        same_year_period = [
            profile_day for profile_day in prior_days
            if profile_day.month == day.month
            and profile_day.day == day.day
            and profile_day.dayofweek == day.dayofweek
        ]
        same_month = [
            profile_day for profile_day in prior_days
            if profile_day.month == day.month
            and profile_day.dayofweek == day.dayofweek
        ]
        source_days = same_year_period or same_month or prior_days[-366:]

    return np.mean([profiles[profile_day] for profile_day in source_days], axis=0)


def _round_per_day(values: np.ndarray, intervals_per_day: int) -> np.ndarray:
    """Whole calls per interval that follow the expected calls through each day.

    Rounding every interval on its own turns a quiet night of 0.2 calls per interval into 0 calls, and so
    0 agents. Rounding the running total instead keeps each day's total and puts a call in every few
    quiet intervals, about where they are expected.
    """
    days = np.maximum(np.asarray(values, dtype=float), 0).reshape(-1, intervals_per_day)
    running = np.floor(np.cumsum(days, axis=1) + 0.5)
    return np.diff(running, axis=1, prepend=0).astype(np.int64).reshape(-1)


def _fill_missing_days(series: pd.Series, observed_days: set, intervals_per_day: int) -> tuple[pd.Series, int]:
    """Days with no records at all are an export gap, not a day with no calls.

    Each slot of a missing day takes the median of the same weekday and slot within three weeks either
    side (observed days only), else the slot's mean over all observed days.
    """
    matrix = series.to_numpy(dtype=float).reshape(-1, intervals_per_day)
    days = series.index[::intervals_per_day].normalize()
    missing = np.array([day not in observed_days for day in days])
    if not missing.any():
        return series, 0
    filled = matrix.copy()
    slot_mean = matrix[~missing].mean(axis=0)
    for index in np.flatnonzero(missing):
        neighbours = np.arange(index - 21, index + 22, 7)
        neighbours = neighbours[(neighbours >= 0) & (neighbours < len(days)) & (neighbours != index)]
        neighbours = neighbours[~missing[neighbours]]
        filled[index] = np.median(matrix[neighbours], axis=0) if len(neighbours) else slot_mean
    return pd.Series(filled.reshape(-1), index=series.index), int(missing.sum())


def _stl_predict(
    series: pd.Series,
    future_index: pd.DatetimeIndex,
    period: int,
    trend_lookback_intervals: int,
) -> tuple[np.ndarray, dict]:
    """Fit observed history once; extrapolate trend and repeat the last seasonal cycle."""
    if len(series) < 2 * period:
        raise ValueError("STL requires at least two seasonal cycles of history.")
    values = series.to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError("Historical call counts must be finite and non-negative.")
    fit = STL(values, period=period, robust=True).fit()
    trend = np.asarray(fit.trend)
    seasonal = np.asarray(fit.seasonal)
    residual = np.asarray(fit.resid)
    if not all(np.isfinite(component).all() for component in (trend, seasonal, residual)):
        raise ValueError("STL decomposition produced non-finite components.")

    lookback = min(len(trend), trend_lookback_intervals)
    # Center on the last observation so the intercept is the fitted terminal level.
    x = np.arange(lookback, dtype=float) - (lookback - 1)
    slope, level = np.polyfit(x, trend[-lookback:], 1)
    interval = series.index[1] - series.index[0]
    steps = np.asarray((future_index - series.index[-1]) / interval, dtype=float)
    if (steps < 1).any() or not np.allclose(steps, np.rint(steps)):
        raise ValueError("Forecast dates must follow history on the same interval grid.")
    # Calendar-month/year forecasts may skip dates; advance both trend and phase.
    future_trend = level + slope * steps
    future_seasonal = seasonal[-period:][(steps.astype(np.int64) - 1) % period]
    # Robust STL treats the occasional call in a quiet slot as noise, so trend + seasonal alone sits well
    # below the real average there (1.4 calls a night forecast where the history has 3.4). Add back the
    # mean residual of each position in the cycle over the last few cycles. Each residual is capped at
    # four Poisson standard deviations of that interval's fitted level, so a single call in a quiet
    # slot counts in full but a one-off burst does not carry into every future week. (A cap based on
    # the spread of all residuals does not work: the robust fit leaves most residuals near zero, so
    # that spread is tiny and the cap removes the very calls this correction restores.)
    bias_cycles = min(RESIDUAL_BIAS_CYCLES, len(residual) // period)
    limit = RESIDUAL_BIAS_SIGMAS * np.sqrt(np.maximum(trend + seasonal, 0) + 1)
    capped = np.clip(residual, -limit, limit)
    bias = capped[-bias_cycles * period:].reshape(bias_cycles, period).mean(axis=0)
    future_bias = bias[(steps.astype(np.int64) - 1) % period]
    prediction = np.maximum(future_trend + future_seasonal + future_bias, 0)
    if not np.isfinite(prediction).all() or (prediction >= np.iinfo(np.int64).max).any():
        raise ValueError("STL extrapolation exceeds the supported call-count range.")
    return prediction, {
        "robust": True,
        "trend_lookback_intervals": int(lookback),
        "trend_start": float(trend[0]),
        "trend_end": float(trend[-1]),
        "trend_slope_per_interval": float(slope),
        "seasonal_min": float(seasonal.min()),
        "seasonal_max": float(seasonal.max()),
        "residual_std": float(residual.std()),
        "residual_bias_cycles": int(bias_cycles),
        "residual_bias_calls_per_cycle": float(bias.sum()),
        "reconstruction_max_error": float(np.max(np.abs(values - trend - seasonal - residual))),
    }


# The most days a forecast_start may lie past the history's end (they are modelled, then dropped).
MAX_FORECAST_LEAD_DAYS = 366


def _forecast_window(
    actual_days: Sequence, requested_days: int, explicit: bool = False,
) -> tuple[pd.Timestamp, int]:
    first = pd.Timestamp(min(actual_days)).normalize()
    last = pd.Timestamp(max(actual_days)).normalize()
    next_day = last + pd.Timedelta(days=1)
    history_days = (next_day - first).days
    if explicit:
        return next_day, requested_days
    if history_days < 7:
        return next_day, 1
    # Non-default API horizons remain explicit overrides.
    if requested_days != 365:
        return next_day, requested_days
    if next_day >= first + pd.DateOffset(years=1):
        start = pd.Timestamp(year=last.year + 1, month=1, day=1)
        end = start + pd.DateOffset(years=1)
        return start, (end - start).days
    if history_days >= 28:
        start = (last.to_period("M") + 1).start_time
        return start, start.days_in_month
    return next_day, 7


def build_stl_forecast(
    file_paths: Sequence[str | Path],
    filenames: Sequence[str] | None = None,
    interval_minutes: int = 30,
    forecast_days: int = 365,
    seasonal_period: int | None = None,
    trend_lookback_days: int = 90,
    target_seconds: float = 20,
    target_service_level: float = 80,
    shrinkage: float = 30,
    max_occupancy: float = 85,
    max_agents: int = 1000,
    progress_callback: Optional[Callable[[int, str], None]] = None,
    history_end: Optional[pd.Timestamp] = None,
    annual_seasonality: str = "auto",
    forecast_start: Optional[pd.Timestamp] = None,
) -> tuple[pd.DataFrame, dict]:
    """
    ``forecast_start``: the first day to return, when it is later than the day after the history's last day (an upload
    that ends weeks ago, forecast from tomorrow). ``forecast_days`` then counts from it; the models still run on from
    the history's end so trend and seasonality stay continuous, and the days in between are dropped. Earlier or
    omitted: the forecast starts the day after the history, as before.
    """
    if not file_paths:
        raise ValueError("Upload at least one CDR dataset with one or more days of valid records.")
    if filenames is not None and len(filenames) != len(file_paths):
        raise ValueError("filenames and file_paths must have the same length.")

    interval_minutes = int(interval_minutes)
    forecast_days = int(forecast_days)
    trend_lookback_days = int(trend_lookback_days)
    if interval_minutes <= 0 or 1440 % interval_minutes != 0:
        raise ValueError("interval_minutes must be a positive divisor of 1440.")
    if forecast_days <= 0:
        raise ValueError("forecast_days must be greater than 0.")
    if trend_lookback_days < 7:
        raise ValueError("trend_lookback_days must be at least 7.")
    annual_seasonality = str(annual_seasonality).strip().casefold()
    if annual_seasonality not in {"auto", "off"}:
        raise ValueError("annual_seasonality must be 'auto' or 'off'.")

    intervals_per_day = 1440 // interval_minutes
    resolved_period = int(seasonal_period or intervals_per_day * 7)
    if resolved_period < 2:
        raise ValueError("seasonal_period must be at least 2 intervals.")

    interval_frames: list[pd.DataFrame] = []
    dataset_summary: list[dict] = []
    historical_years: set[int] = set()
    total_files = len(file_paths)

    for index, path in enumerate(file_paths):
        filename = filenames[index] if filenames else Path(path).name
        if progress_callback:
            percent = 10 + int(30 * (index / total_files))
            progress_callback(percent, f"Reading and cleaning {filename} ({index + 1}/{total_files})...")

        raw_frame = read_cdr_csv(path)
        raw_count = len(raw_frame)
        clean = preprocess_cdr(path, raw_frame=raw_frame)
        if history_end is not None:
            # Backtests hold out records on/after the cutoff.
            clean = clean.loc[clean["call_datetime"] < pd.Timestamp(history_end)]
        if clean.empty:
            raise ValueError(f"No valid Answered records found in {filename}.")

        historical_years.update(clean["call_datetime"].dt.year.astype(int).unique().tolist())
        intervals = build_cdr_intervals(clean, interval_minutes=interval_minutes)
        intervals = intervals.rename(columns={"call_datetime": "interval_start"})
        interval_frames.append(intervals)
        answered_calls = int(len(clean))
        total_handle = float(clean["duration_seconds"].sum())
        dataset_summary.append({
            "filename": filename,
            "years": sorted(clean["call_datetime"].dt.year.astype(int).unique().tolist()),
            "raw_rows": int(raw_count),
            "valid_answered_calls": answered_calls,
            "removed_rows": int(raw_count - answered_calls),
            "average_aht_seconds": round(total_handle / answered_calls, 2),
            "first_call": clean["call_datetime"].min().isoformat(),
            "last_call": clean["call_datetime"].max().isoformat(),
        })

    if progress_callback:
        progress_callback(45, "Combining available records and preparing the forecast...")

    historical = (
        pd.concat(interval_frames, ignore_index=True)
        .groupby("interval_start", as_index=False)
        .agg(
            call_volume=("call_volume", "sum"),
            total_handle_time_seconds=("total_handle_time_seconds", "sum"),
        )
        .sort_values("interval_start")
        .reset_index(drop=True)
    )
    if historical["interval_start"].dt.normalize().nunique() < 1:
        raise ValueError("At least one day of valid records is required for prediction.")

    actual_days = sorted(historical["interval_start"].dt.normalize().unique())
    # Backtests set history_end and need the exact held-out horizon, even when it is 365 days.
    start, forecast_days = _forecast_window(actual_days, forecast_days, explicit=history_end is not None)
    # Days modelled between the history's end and forecast_start, then dropped from the output.
    lead_days = 0
    if forecast_start is not None:
        lead_days = max(0, (pd.Timestamp(forecast_start).normalize() - start).days)
        if lead_days > MAX_FORECAST_LEAD_DAYS:
            raise ValueError(
                f"The data ends {(start - pd.Timedelta(days=1)).date()}, more than {MAX_FORECAST_LEAD_DAYS} days before "
                f"forecast_start {pd.Timestamp(forecast_start).date()}. Upload more recent history."
            )
    history_start = pd.Timestamp(actual_days[0])
    history_end = pd.Timestamp(actual_days[-1]) + pd.Timedelta(days=1)
    history_days = (history_end - history_start).days
    # The upload size limit doesn't bound this: one stray row from years back made the history (and
    # every array below) span decades. Refuse before allocating anything per interval.
    if history_days > MAX_HISTORY_DAYS:
        raise ValueError(
            f"The data spans {history_days} days ({history_start.date()} to {(history_end - pd.Timedelta(days=1)).date()}); "
            f"the limit is {MAX_HISTORY_DAYS}. Check for stray rows with wrong dates."
        )
    if history_days * intervals_per_day > MAX_HISTORY_INTERVALS:
        raise ValueError(
            f"{history_days} days at {interval_minutes}-minute intervals is too much history "
            f"(limit {MAX_HISTORY_INTERVALS:,} intervals); use a longer interval or less history."
        )
    if forecast_days * intervals_per_day > MAX_FORECAST_ROWS:
        raise ValueError(
            f"{forecast_days} days at {interval_minutes}-minute intervals is {forecast_days * intervals_per_day:,} rows; "
            f"the limit is {MAX_FORECAST_ROWS:,} (what /schedule/monthly accepts). Use fewer days or a longer interval."
        )
    history_index = pd.date_range(history_start, history_end, freq=f"{interval_minutes}min", inclusive="left")
    call_series = historical.set_index("interval_start")["call_volume"].reindex(history_index, fill_value=0)
    call_series, missing_days = _fill_missing_days(
        call_series, {pd.Timestamp(day) for day in actual_days}, intervals_per_day,
    )
    model_days = lead_days + forecast_days
    future_index = pd.date_range(start=start, periods=model_days * intervals_per_day, freq=f"{interval_minutes}min")
    output_start = start + pd.Timedelta(days=lead_days)
    use_stl = history_days >= 14 and len(call_series) >= 2 * resolved_period
    use_annual = use_stl and annual_seasonality == "auto" and history_days >= MIN_ANNUAL_HISTORY_DAYS
    decomposition = {
        "historical_intervals": int(len(call_series)),
        "observed_intervals": int(len(historical)),
        "zero_filled_intervals": int(len(call_series) - len(historical) - missing_days * intervals_per_day),
        "missing_days_filled": missing_days,
        "historical_span_days": int(history_days),
        "prediction_start": output_start.isoformat(),
        "seasonal_period": resolved_period,
        "applied": use_stl,
        "annual_seasonality": use_annual,
    }
    if not use_annual:
        decomposition["annual_seasonality_reason"] = (
            "Disabled by annual_seasonality=off." if annual_seasonality == "off"
            else f"History spans {history_days} days; annual seasonality needs at least {MIN_ANNUAL_HISTORY_DAYS}."
        )
    if use_annual:
        if progress_callback:
            progress_callback(55, "Fitting daily STL with annual seasonality and US holiday effects...")
        future_values, expected_values, components = predict_annual(
            call_series, future_index, intervals_per_day, trend_lookback_days,
        )
        method = "STL"
        logic = (
            "Daily robust STL (weekly) with annual Fourier seasonality, US holiday multipliers, "
            "damped recent trend, and weekday intraday profiles."
        )
        decomposition.update(components)
    elif use_stl:
        if progress_callback:
            progress_callback(55, "Fitting robust STL trend, seasonal, and residual components...")
        predicted, components = _stl_predict(
            call_series, future_index, resolved_period, trend_lookback_days * intervals_per_day,
        )
        expected_values = predicted
        future_values = _round_per_day(predicted, intervals_per_day)
        method = "STL"
        logic = "Robust STL decomposition with recent linear trend extrapolation and repeating seasonal cycle."
        decomposition.update(components)
        decomposition["model_variant"] = "interval_stl_weekly"
    else:
        if progress_callback:
            progress_callback(55, "Using rolling profiles because history is too short for STL...")
        profiles = {
            pd.Timestamp(day): _profile_for_day(historical, pd.Timestamp(day), intervals_per_day)
            for day in actual_days
        }
        future_values = []
        expected_values = []
        for day in pd.date_range(start=start, periods=model_days, freq="D"):
            profile = _predict_day_profile(profiles, day)
            profiles[day.normalize()] = profile
            expected_values.extend(profile.tolist())
            future_values.extend(_round_per_day(profile, intervals_per_day).tolist())
        method = "ROLLING_PROFILE"
        logic = "Rolling-profile fallback for history under 14 days or fewer than two requested seasonal cycles."
        decomposition["fallback_reason"] = (
            "Historical date span is less than 14 days."
            if history_days < 14 else "History contains fewer than two requested seasonal cycles."
        )
    decomposition["prediction_strategy"] = logic
    future = pd.DataFrame({
        "interval_start": future_index,
        "call_volume": np.asarray(future_values, dtype=np.int64),
        # Staffing uses the unrounded expectation: 0.2 calls per interval still needs someone answering.
        "expected_calls": np.round(np.asarray(expected_values, dtype=float), 4),
    })
    if lead_days:
        # Only forecast_start onwards is returned (and staffed).
        future = future.loc[future["interval_start"] >= output_start].reset_index(drop=True)

    if progress_callback:
        progress_callback(65, "Estimating slot-level Average Handling Times (AHT)...")

    historical["slot"] = (
        historical["interval_start"].dt.hour * 60 + historical["interval_start"].dt.minute
    ) // interval_minutes
    total_calls = historical["call_volume"].sum()
    global_aht = (
        historical["total_handle_time_seconds"].sum() / total_calls
        if total_calls > 0 else 1.0
    )
    slot_aht = historical.groupby("slot").agg(
        total_handle=("total_handle_time_seconds", "sum"),
        calls=("call_volume", "sum"),
    )
    slot_aht["aht_seconds"] = (
        slot_aht["total_handle"] / slot_aht["calls"].replace(0, np.nan)
    ).fillna(global_aht)
    future["slot"] = (
        future["interval_start"].dt.hour * 60 + future["interval_start"].dt.minute
    ) // interval_minutes
    future["aht_seconds"] = future["slot"].map(slot_aht["aht_seconds"]).fillna(global_aht).astype(float)

    if progress_callback:
        progress_callback(75, f"Calculating Erlang C staffing across {len(future):,} intervals...")

    metrics = compute_interval_staffing(
        future_df=future,
        interval_seconds=interval_minutes * 60,
        target_seconds=float(target_seconds),
        target_service_level=float(target_service_level),
        shrinkage=float(shrinkage),
        max_agents=int(max_agents),
        max_occupancy=clean_percent(max_occupancy),
    )
    forecast = pd.concat([future.drop(columns=["slot"]).reset_index(drop=True), metrics], axis=1)
    forecast["date"] = forecast["interval_start"].dt.strftime("%Y-%m-%d")
    forecast["day_of_year"] = forecast["interval_start"].dt.dayofyear
    forecast["month"] = forecast["interval_start"].dt.month
    forecast["day"] = forecast["interval_start"].dt.day
    forecast["weekday"] = forecast["interval_start"].dt.dayofweek
    forecast["weekday_name"] = forecast["interval_start"].dt.day_name()
    forecast["hour"] = forecast["interval_start"].dt.hour
    forecast["minute"] = forecast["interval_start"].dt.minute
    forecast["service_level_percent"] = forecast.pop("service_level") * 100
    forecast["probability_waiting_percent"] = forecast.pop("probability_waiting") * 100
    forecast["occupancy_percent"] = forecast.pop("occupancy") * 100
    forecast = forecast.round({
        "aht_seconds": 2, "traffic_erlangs": 4, "service_level_percent": 2,
        "probability_waiting_percent": 2, "occupancy_percent": 2, "asa_seconds": 2,
    })[FORECAST_COLUMNS]

    peak_row = forecast.loc[forecast["call_volume"].idxmax()]
    target_percent = clean_percent(target_service_level) * 100
    output_year = int(forecast["interval_start"].dt.year.iloc[0])
    summary = {
        "method": method,
        "logic": logic,
        "dataset_count": len(interval_frames),
        "historical_years": sorted(historical_years),
        "historical_days": int(len(actual_days)),
        "output_year": output_year,
        "days": forecast_days,
        "interval_minutes": interval_minutes,
        "seasonal_period": resolved_period,
        "trend_lookback_days": trend_lookback_days,
        "forecast_interval_count": int(len(forecast)),
        "total_predicted_calls": int(forecast["call_volume"].sum()),
        "average_aht_seconds": round(float(np.average(
            forecast["aht_seconds"], weights=forecast["call_volume"].clip(lower=1)
        )), 2),
        "maximum_raw_agents": int(forecast["raw_agents"].max()),
        "maximum_scheduled_agents": int(forecast["scheduled_agents"].max()),
        # Weighted by calls: an empty interval reports 100% service level and 0s ASA, and a plain mean
        # of those flatters the headline.
        **{key: round(value, 2) for key, value in weighted_kpis(forecast).items()},
        "intervals_below_service_target": int((forecast["service_level_percent"] < target_percent).sum()),
        "peak_interval": {
            "interval_start": peak_row["interval_start"].isoformat(),
            "call_volume": int(peak_row["call_volume"]),
            "scheduled_agents": int(peak_row["scheduled_agents"]),
        },
        "source_data": {
            "dataset_count": len(interval_frames),
            "historical_years": sorted(historical_years),
            "datasets": sorted(dataset_summary, key=lambda item: item["first_call"]),
        },
        "decomposition_summary": decomposition,
    }
    return forecast, summary
