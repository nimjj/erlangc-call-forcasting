"""Shift length, shift count and first start are configurable; the classic 3 x 8 layout is unchanged."""
import unittest

import numpy as np
import pandas as pd
from pydantic import ValidationError

from app.core.constants import SHIFT_DEFINITIONS
from app.core.scheduling.roster import build_monthly_agent_schedule
from app.core.scheduling.shifts import (
    build_shift_requirements,
    night_shift_codes,
    resolve_shift_layout,
    shift_definitions,
)
from app.schemas.schedule import MonthlyScheduleRequest


def month_forecast(year: int = 2026, month: int = 3) -> pd.DataFrame:
    """A month of 30-minute rows plus the next day (overnight shifts of the last day need it), busiest 08:00-20:00."""
    start = pd.Timestamp(year=year, month=month, day=1)
    index = pd.date_range(start, start + pd.offsets.MonthEnd(0) + pd.Timedelta(days=2), freq="30min", inclusive="left")
    hour = index.hour + index.minute / 60
    calls = np.where((hour >= 8) & (hour < 20), 40.0, 4.0) * np.where(index.dayofweek >= 5, 0.5, 1.0)
    return pd.DataFrame({
        "interval_start": index,
        "call_volume": calls,
        "expected_calls": calls,
        "aht_seconds": 240.0,
        "scheduled_agents": np.ceil(calls / 6).astype(int),
    })


def labels(definitions):
    return [shift["label"] for shift in definitions]


class Layouts(unittest.TestCase):
    def test_nothing_sent_is_the_fixed_three_shifts(self):
        self.assertEqual(shift_definitions(), [dict(shift) for shift in SHIFT_DEFINITIONS])

    def test_a_start_alone_is_three_eight_hour_shifts_like_the_old_start_times(self):
        self.assertEqual(
            shift_definitions(shift_start="06:00"),
            shift_definitions(["06:00", "14:00", "22:00"]),
        )
        night = next(shift for shift in shift_definitions(shift_start="06:00") if shift["code"] == "NIGHT")
        self.assertEqual(night["label"], "22:00-06:00")

    def test_eight_hours_times_three_keeps_the_classic_codes(self):
        shifts = shift_definitions(shift_start="09:30", shift_hours=8, shift_count=3)
        self.assertEqual(sorted(shift["code"] for shift in shifts), ["EVENING", "MORNING", "NIGHT"])
        self.assertEqual(shifts, shift_definitions(["09:30", "17:30", "01:30"]))

    def test_four_six_hour_shifts(self):
        shifts = shift_definitions(shift_start="06:00", shift_hours=6)
        self.assertEqual([shift["code"] for shift in shifts], ["S1", "S2", "S3", "S4"])
        self.assertEqual(labels(shifts), ["06:00-12:00", "12:00-18:00", "18:00-00:00", "00:00-06:00"])
        self.assertEqual([shift["start_hour"] for shift in shifts], [6, 12, 18, 0])
        self.assertEqual([shift["end_hour"] for shift in shifts], [12, 18, 24, 6])

    def test_two_twelve_hour_shifts_from_a_half_hour_start(self):
        shifts = shift_definitions(shift_start="07:30", shift_hours=12, shift_count=2)
        self.assertEqual(labels(shifts), ["07:30-19:30", "19:30-07:30"])
        self.assertEqual(shifts[1]["start_hour"], 19.5)
        self.assertEqual(shifts[1]["end_hour"], 31.5)

    def test_six_four_hour_shifts_and_one_all_day_shift(self):
        self.assertEqual(len(shift_definitions(shift_hours=4)), 6)
        self.assertEqual(labels(shift_definitions(shift_start="08:00", shift_hours=24)), ["08:00-08:00"])

    def test_the_count_alone_splits_the_day(self):
        self.assertEqual(labels(shift_definitions(shift_start="00:00", shift_count=4)), ["00:00-06:00", "06:00-12:00", "12:00-18:00", "18:00-00:00"])
        self.assertEqual(resolve_shift_layout(shift_count=16), ("00:00", 1.5, 16))

    def test_closed_hours_are_allowed(self):
        shifts = shift_definitions(shift_start="08:00", shift_hours=10, shift_count=2)
        self.assertEqual(labels(shifts), ["08:00-18:00", "18:00-04:00"])
        shifts = shift_definitions(shift_start="08:00", shift_hours=8, shift_count=2)
        self.assertEqual(labels(shifts), ["08:00-16:00", "16:00-00:00"])

    def test_bad_input_is_refused_with_a_reason(self):
        cases = [
            (dict(shift_start="08:00", shift_hours=10, shift_count=3), "may not overlap"),
            (dict(shift_hours=10), "shift_count is required"),
            (dict(shift_count=5), "do not split 24 hours"),
            (dict(shift_start="06:15"), "shift_start"),
            (dict(shift_hours=0.75), "shift_hours"),
            (dict(shift_hours=25), "shift_hours"),
            (dict(shift_count=25), "shift_count"),
            (dict(shift_count=0), "shift_count"),
        ]
        for kwargs, text in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, text):
                    shift_definitions(**kwargs)

    def test_old_and_new_fields_cannot_be_mixed(self):
        with self.assertRaisesRegex(ValueError, "not both"):
            shift_definitions(["06:00", "14:00", "22:00"], shift_start="06:00")


class Minimums(unittest.TestCase):
    def requirements(self, **kwargs):
        defaults = dict(coverage_percent=None, night_minimum_agents=0, weekend_minimum_agents=0)
        return build_shift_requirements(month_forecast(), year=2026, month=3, **{**defaults, **kwargs})

    def test_the_night_minimum_lands_on_the_shift_over_two_am(self):
        shifts = shift_definitions(shift_start="06:00", shift_hours=6)
        self.assertEqual(night_shift_codes(shifts), {"S4"})
        req = self.requirements(shift_start="06:00", shift_hours=6, night_minimum_agents=30)
        night = req.loc[req["shift_code"] == "S4", "required_agents"]
        others = req.loc[req["shift_code"] != "S4", "required_agents"]
        self.assertTrue((night >= 30).all())
        self.assertTrue((others < 30).all())

    def test_no_night_minimum_when_a_gap_hides_two_am(self):
        shifts = shift_definitions(shift_start="08:00", shift_hours=8, shift_count=2)
        self.assertEqual(night_shift_codes(shifts), set())
        req = self.requirements(shift_start="08:00", shift_hours=8, shift_count=2, night_minimum_agents=30)
        self.assertTrue((req["required_agents"] < 30).all())

    def test_the_weekend_minimum_is_for_weekend_day_shifts_only(self):
        req = self.requirements(shift_start="06:00", shift_hours=6, weekend_minimum_agents=25)
        weekend = req["date"].dt.dayofweek >= 5
        night = req["shift_code"] == "S4"
        self.assertTrue((req.loc[weekend & ~night, "required_agents"] >= 25).all())
        self.assertTrue((req.loc[weekend & night, "required_agents"] < 25).all())
        self.assertTrue((req.loc[~weekend, "required_agents"] < 25).all())

    def test_an_all_day_shift_gets_the_larger_minimum(self):
        req = self.requirements(shift_hours=24, night_minimum_agents=5, weekend_minimum_agents=25)
        weekend = req["date"].dt.dayofweek >= 5
        self.assertTrue((req.loc[weekend, "required_agents"] >= 25).all())
        self.assertTrue((req.loc[~weekend, "required_agents"] >= 5).all())

    def test_shifts_per_day_follow_the_layout(self):
        for kwargs, per_day in [(dict(shift_hours=6), 4), (dict(shift_hours=12), 2), (dict(shift_hours=4), 6), (dict(), 3)]:
            with self.subTest(kwargs=kwargs):
                req = self.requirements(**kwargs)
                self.assertEqual(set(req.groupby("date").size()), {per_day})


class Roster(unittest.TestCase):
    def schedule(self, **kwargs):
        return build_monthly_agent_schedule(month_forecast(), 2026, 3, coverage_percent=None,
                                            night_minimum_agents=0, weekend_minimum_agents=0, **kwargs)

    def test_summary_reports_the_layout(self):
        _, summary = self.schedule(shift_start="06:00", shift_hours=6)
        self.assertEqual((summary["shift_hours"], summary["shift_count"], summary["uncovered_hours"]), (6, 4, 0))
        self.assertEqual(summary["warnings"], [])
        self.assertEqual(labels(summary["shifts"]), ["06:00-12:00", "12:00-18:00", "18:00-00:00", "00:00-06:00"])
        self.assertEqual({row["shift_code"] for row in summary["coverage"]}, {"S1", "S2", "S3", "S4"})
        self.assertEqual(len(summary["coverage"]), 31 * 4)

    def test_the_classic_summary_still_says_eight_hours(self):
        _, summary = self.schedule()
        self.assertEqual((summary["shift_hours"], summary["shift_count"], summary["uncovered_hours"]), (8, 3, 0))
        self.assertEqual(labels(summary["shifts"]), ["00:00-08:00", "08:00-16:00", "16:00-00:00"])

    def test_closed_hours_are_reported(self):
        _, summary = self.schedule(shift_start="08:00", shift_hours=8, shift_count=2)
        self.assertEqual(summary["uncovered_hours"], 8)
        self.assertEqual(summary["shift_count"], 2)
        self.assertIn("16 of 24 hours", summary["warnings"][0])

    def test_nobody_works_two_shifts_a_day_or_without_rest(self):
        for kwargs in (dict(shift_start="06:00", shift_hours=6), dict(shift_start="07:30", shift_hours=12), dict(shift_hours=4)):
            with self.subTest(kwargs=kwargs):
                schedule, summary = self.schedule(**kwargs)
                work = schedule[schedule["status"] == "WORK"]
                self.assertFalse(work.duplicated(["agent_id", "date"]).any())
                by_code = {shift["code"]: shift for shift in summary["shifts"]}
                work = work.assign(
                    begin=pd.to_datetime(work["date"]) + pd.to_timedelta([by_code[c]["start_hour"] for c in work["shift_code"]], unit="h"),
                    end=pd.to_datetime(work["date"]) + pd.to_timedelta([by_code[c]["end_hour"] for c in work["shift_code"]], unit="h"),
                ).sort_values(["agent_id", "begin"])
                gap = work["begin"] - work.groupby("agent_id")["end"].shift()
                self.assertTrue((gap.dropna() >= pd.Timedelta(hours=8)).all())
                self.assertTrue(summary["coverage_ok"])

    def test_every_day_of_every_agent_is_in_the_schedule(self):
        schedule, summary = self.schedule(shift_start="06:00", shift_hours=6)
        self.assertEqual(set(schedule.groupby("agent_id").size()), {31})


class Request(unittest.TestCase):
    base = dict(forecast=[{"interval_start": "2026-03-02T08:00:00", "scheduled_agents": 3}], year=2026, month=3)

    def test_the_new_fields_are_optional(self):
        request = MonthlyScheduleRequest(**self.base)
        self.assertEqual((request.shift_start, request.shift_hours, request.shift_count), (None, None, None))

    def test_valid_values_are_accepted(self):
        request = MonthlyScheduleRequest(**self.base, shift_start="06:30", shift_hours=7.5, shift_count=3)
        self.assertEqual((request.shift_start, request.shift_hours, request.shift_count), ("06:30", 7.5, 3))

    def test_bad_values_are_refused(self):
        for kwargs in (dict(shift_start="06:15"), dict(shift_start="6:00"), dict(shift_hours=0.75), dict(shift_hours=0.5),
                       dict(shift_hours=25), dict(shift_count=0), dict(shift_count=25)):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValidationError):
                    MonthlyScheduleRequest(**self.base, **kwargs)


if __name__ == "__main__":
    unittest.main()
