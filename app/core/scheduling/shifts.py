from __future__ import annotations
import math
import re
import numpy as np
import pandas as pd
from app.core.constants import SHIFT_DEFINITIONS
from app.core.ingestion.cleaner import clean_percent
from app.core.queuing.peak_staffing import simulate_shift_agents

_START = re.compile(r"(?:[01]\d|2[0-3]):[03]0")
MAX_SHIFTS = 24


def _num(value: float) -> int | float:
    """8.0 -> 8, so whole hours read the same as the fixed definitions."""
    return int(value) if float(value) == int(value) else float(value)


def _clock(minute: float) -> str:
    total = int(round(minute)) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def resolve_shift_layout(
    shift_start: str | None = None,
    shift_hours: float | None = None,
    shift_count: int | None = None,
) -> tuple[str, float, int]:
    """The first start, shift length (hours) and shifts per day from what the caller sent.

    Missing values are filled so the shifts cover the day: 3 x 8 hours when nothing is given, a count of 24 / hours
    when only the length is given (it must divide 24), a length of 24 / count when only the count is given. Shifts may
    leave closed hours (count x hours below 24) but may not overlap (above 24).
    """
    start = "00:00" if shift_start is None else shift_start
    if not isinstance(start, str) or not _START.fullmatch(start):
        raise ValueError("shift_start must be a time on the hour or half hour in HH:MM format, like 06:00 or 06:30.")
    if shift_hours is not None:
        if isinstance(shift_hours, bool) or not isinstance(shift_hours, (int, float)) or not 1 <= shift_hours <= 24 or (shift_hours * 2) % 1:
            raise ValueError("shift_hours must be from 1 to 24, in steps of half an hour.")
    if shift_count is not None:
        if isinstance(shift_count, bool) or not isinstance(shift_count, int) or not 1 <= shift_count <= MAX_SHIFTS:
            raise ValueError(f"shift_count must be a whole number from 1 to {MAX_SHIFTS}.")
    if shift_hours is None and shift_count is None:
        return start, 8, 3
    if shift_count is None:
        if 48 % int(shift_hours * 2):
            raise ValueError(f"shift_count is required when shift_hours ({shift_hours:g}) does not divide 24.")
        return start, shift_hours, int(24 / shift_hours)
    if shift_hours is None:
        if 48 % shift_count:
            raise ValueError(f"{shift_count} shifts do not split 24 hours into whole or half hours; send shift_hours as well.")
        return start, _num(24 / shift_count), shift_count
    if shift_count * shift_hours > 24:
        raise ValueError(
            f"{shift_count} shifts of {shift_hours:g} hours add up to {shift_count * shift_hours:g} hours; "
            "shifts may not overlap, so the total must be 24 hours or less."
        )
    return start, shift_hours, shift_count


def shift_definitions(
    start_times: list[str] | None = None,
    shift_start: str | None = None,
    shift_hours: float | None = None,
    shift_count: int | None = None,
) -> list[dict]:
    """The day's shifts: fixed (nothing sent), three 8-hour shifts at `start_times`, or `shift_count` shifts of
    `shift_hours` from `shift_start`. Every shift of a date starts on that date; an overnight one ends the next day."""
    flexible = shift_start is not None or shift_hours is not None or shift_count is not None
    if flexible and start_times is not None:
        raise ValueError("Send shift_start_times, or shift_start / shift_hours / shift_count, not both.")
    if not flexible:
        return _fixed_definitions(start_times)
    start, hours, count = resolve_shift_layout(shift_start, shift_hours, shift_count)
    first = int(start[:2]) * 60 + int(start[3:])
    if hours == 8 and count == 3:
        # The classic layout keeps its NIGHT / MORNING / EVENING codes, so saved schedules and edits stay valid.
        return _fixed_definitions([_clock(first + 480 * index) for index in range(3)])
    length = int(round(hours * 60))
    result = []
    for index in range(count):
        begin = (first + index * length) % 1440
        result.append({
            "code": f"S{index + 1}",
            "name": f"Shift {index + 1}",
            "start_hour": begin / 60,
            "end_hour": (begin + length) / 60,
            "label": f"{_clock(begin)}-{_clock(begin + length)}",
        })
    return result


def night_shift_codes(definitions: list[dict]) -> set[str]:
    """Shifts over the middle of the night (02:00); the night minimum applies to them. None when a gap hides 02:00."""
    return {
        shift["code"] for shift in definitions
        if (120 - shift["start_hour"] * 60) % 1440 < (shift["end_hour"] - shift["start_hour"]) * 60
    }


def shift_hours_of(definitions: list[dict]) -> int | float:
    return _num(definitions[0]["end_hour"] - definitions[0]["start_hour"])


def uncovered_hours(definitions: list[dict]) -> int | float:
    return _num(max(24 - sum(shift["end_hour"] - shift["start_hour"] for shift in definitions), 0))


def _fixed_definitions(start_times: list[str] | None = None) -> list[dict]:
    if start_times is None:
        return [dict(shift) for shift in SHIFT_DEFINITIONS]
    if len(start_times) != 3 or any(
        not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)
        for value in start_times
    ):
        raise ValueError("Enter exactly three shift start times in HH:MM format.")
    minutes = [int(value[:2]) * 60 + int(value[3:]) for value in start_times]
    if any((minutes[(index + 1) % 3] - minutes[index]) % 1440 != 480 for index in range(3)):
        raise ValueError("Shifts must start 8 hours apart, in shift order, with no gaps or overlaps.")
    # Codes follow the clock, not the input order: the shift covering 02:00 (mid-night) is NIGHT, so the
    # night minimum lands on it even when the list starts with the morning shift (e.g. 06:00, 14:00, 22:00).
    night = next(index for index, minute in enumerate(minutes) if (120 - minute) % 1440 < 480)
    minutes = minutes[night:] + minutes[:night]
    start_times = list(start_times[night:]) + list(start_times[:night])
    result = []
    for index, minute in enumerate(minutes):
        end = (minute + 480) % 1440
        result.append({
            **SHIFT_DEFINITIONS[index],
            "start_hour": minute / 60,
            "end_hour": (minute + 480) / 60,
            "label": f"{start_times[index]}-{end // 60:02d}:{end % 60:02d}",
        })
    return result


def build_shift_requirements(
    forecast: pd.DataFrame,
    year: int | None = None,
    month: int | None = None,
    shift_start_times: list[str] | None = None,
    coverage_percent: float | None = None,
    night_minimum_agents: int = 0,
    weekend_minimum_agents: int = 0,
    target_seconds: float = 20,
    target_service_level: float = 80,
    shrinkage: float = 30,
    max_agents: int = 1000,
    max_occupancy: float = 85,
    shift_start: str | None = None,
    shift_hours: float | None = None,
    shift_count: int | None = None,
) -> pd.DataFrame:
    """Agents required per shift.

    Without coverage_percent a shift needs the largest scheduled_agents among its intervals.
    With it, the shift is sized so that share of simulated shifts is fully covered (see
    app.core.queuing.peak_staffing); this needs call_volume and aht_seconds in the forecast.
    The minimums then raise night shifts and weekend day shifts to at least that many agents.
    Shifts are three 8-hour shifts by default; shift_start_times, or shift_start / shift_hours / shift_count,
    change them (see shift_definitions).
    """

    if forecast.empty:
        raise ValueError("Forecast is empty.")

    if "interval_start" not in forecast.columns:
        raise ValueError("Forecast must contain interval_start.")

    if "scheduled_agents" not in forecast.columns:
        raise ValueError("Forecast must contain scheduled_agents.")

    definitions = shift_definitions(shift_start_times, shift_start, shift_hours, shift_count)
    frame = forecast.copy()
    frame["interval_start"] = pd.to_datetime(frame["interval_start"])

    all_intervals = frame.sort_values("interval_start").copy()
    spacing = all_intervals["interval_start"].drop_duplicates().diff().dropna()
    interval = spacing.min() if not spacing.empty else pd.Timedelta(minutes=30)
    all_intervals["interval_end"] = all_intervals["interval_start"] + interval

    if year is not None:
        frame = frame.loc[frame["interval_start"].dt.year == int(year)]

    if month is not None:
        if not 1 <= int(month) <= 12:
            raise ValueError("month must be between 1 and 12.")

        frame = frame.loc[frame["interval_start"].dt.month == int(month)]

    if frame.empty:
        raise ValueError("No forecast rows found for the selected month.")

    frame["date"] = frame["interval_start"].dt.date
    frame["hour"] = frame["interval_start"].dt.hour

    if coverage_percent is not None:
        missing = {"call_volume", "aht_seconds"} - set(all_intervals.columns)
        if missing:
            raise ValueError(
                f"Forecast is missing {sorted(missing)}, which coverage_percent needs; "
                "send the full forecast rows or set coverage_percent to null."
            )

    rows = []
    shift_frames = []

    for date_value, day_frame in frame.groupby("date"):
        for shift in definitions:
            start = pd.Timestamp(date_value) + pd.Timedelta(hours=shift["start_hour"])
            end = pd.Timestamp(date_value) + pd.Timedelta(hours=shift["end_hour"])
            shift_frame = all_intervals.loc[
                (all_intervals["interval_start"] < end)
                & (all_intervals["interval_end"] > start)
            ]
            shift_frames.append(shift_frame)

            required_agents = (
                int(shift_frame["scheduled_agents"].max())
                if not shift_frame.empty
                else 0
            )

            rows.append(
                {
                    "date": pd.Timestamp(date_value),
                    "weekday": pd.Timestamp(date_value).day_name(),
                    "shift_code": shift["code"],
                    "shift_name": shift["name"],
                    "shift_label": shift["label"],
                    "start_hour": shift["start_hour"],
                    "end_hour": shift["end_hour"],
                    "required_agents": required_agents,
                }
            )

    requirements = pd.DataFrame(rows)

    if coverage_percent is not None:
        has_intervals = np.array([not shift_frame.empty for shift_frame in shift_frames])
        if has_intervals.any():
            used = [shift_frame for shift_frame in shift_frames if not shift_frame.empty]
            sizes = [len(shift_frame) for shift_frame in used]
            combined = pd.concat(used)
            requirements.loc[has_intervals, "required_agents"] = simulate_shift_agents(
                volume=combined["expected_calls" if "expected_calls" in combined.columns else "call_volume"].to_numpy(),
                aht_seconds=combined["aht_seconds"].to_numpy(),
                group_starts=np.cumsum([0] + sizes[:-1]),
                coverage_percent=float(coverage_percent),
                interval_seconds=int(interval.total_seconds()),
                target_seconds=float(target_seconds),
                target_service_level=float(target_service_level),
                shrinkage=float(shrinkage),
                max_agents=int(max_agents),
                max_occupancy=clean_percent(max_occupancy),
            )

    night_codes = night_shift_codes(definitions)
    all_day_codes = {shift["code"] for shift in definitions if shift["end_hour"] - shift["start_hour"] >= 24}
    is_night = requirements["shift_code"].isin(night_codes)
    # A single 24-hour shift is both night and weekend day, so it gets the larger of the two minimums.
    is_weekend_day = (~is_night | requirements["shift_code"].isin(all_day_codes)) & (requirements["date"].dt.dayofweek >= 5)
    requirements.loc[is_night, "required_agents"] = requirements.loc[is_night, "required_agents"].clip(lower=int(night_minimum_agents))
    requirements.loc[is_weekend_day, "required_agents"] = requirements.loc[is_weekend_day, "required_agents"].clip(lower=int(weekend_minimum_agents))
    return requirements

def calculate_schedule_headcount(
    shift_requirements: pd.DataFrame,
    working_days_per_week: int = 5,
) -> int:

    if shift_requirements.empty:
        return 0

    if working_days_per_week <= 0 or working_days_per_week > 7:
        raise ValueError("working_days_per_week must be between 1 and 7.")

    frame = shift_requirements.copy()
    frame["date"] = pd.to_datetime(frame["date"])

    required_headcount = 0

    frame["week_start"] = (
        frame["date"]
        - pd.to_timedelta(frame["date"].dt.weekday, unit="D")
    )

    for _, week in frame.groupby("week_start"):
        total_weekly_shift_slots = int(week["required_agents"].sum())

        weekly_capacity_headcount = math.ceil(
            total_weekly_shift_slots / working_days_per_week
        )

        daily_requirements = (
            week.groupby("date")["required_agents"]
            .sum()
        )

        maximum_daily_agents = (
            int(daily_requirements.max())
            if not daily_requirements.empty
            else 0
        )

        required_headcount = max(
            required_headcount,
            weekly_capacity_headcount,
            maximum_daily_agents,
        )

    return required_headcount
