"""forecast_start: an upload whose history ends weeks ago still forecasts from the requested day.
Run: python -m unittest discover -s tests -t ."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd
from fastapi import HTTPException

from app.api.v1.forecast import _check_forecast_start
from app.core.forecasting.stl import build_stl_forecast
from tests.test_review_fixes import synthetic_calls

# 1-21 Jan 2026: the history ends 21 Jan.
CSV = "Caller ID,Queue,Date,Talk Time,Unique ID\n" + "\n".join(
    f"100,200,{when},{duration},{index}"
    for index, (when, duration) in enumerate(synthetic_calls(pd.date_range("2026-01-01", periods=21, freq="D"), 60, 3))
)


class ForecastStart(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = Path(cls.dir.name) / "a.csv"
        cls.path.write_text(CSV)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def run_forecast(self, days, start=None):
        return build_stl_forecast(
            [self.path], forecast_days=days, annual_seasonality="off",
            forecast_start=pd.Timestamp(start) if start else None,
        )

    def test_a_later_start_is_honoured_and_counts_the_days_from_it(self):
        forecast, summary = self.run_forecast(10, "2026-02-15")
        days = sorted(forecast["date"].unique())
        self.assertEqual((days[0], days[-1], len(days)), ("2026-02-15", "2026-02-24", 10))
        self.assertEqual(summary["days"], 10)
        self.assertTrue(summary["decomposition_summary"]["prediction_start"].startswith("2026-02-15"))

    def test_the_days_in_between_do_not_change_the_forecast_itself(self):
        joined, _ = self.run_forecast(35)
        later, _ = self.run_forecast(10, "2026-02-15")
        by_time = dict(zip(joined["interval_start"], joined["call_volume"]))
        for when, calls in zip(later["interval_start"], later["call_volume"]):
            self.assertEqual(calls, by_time[when])

    def test_an_earlier_start_or_none_starts_the_day_after_the_history(self):
        self.assertEqual(self.run_forecast(3, "2026-01-10")[0]["date"].iloc[0], "2026-01-22")
        self.assertEqual(self.run_forecast(3)[0]["date"].iloc[0], "2026-01-22")

    def test_a_start_too_far_past_the_history_is_refused(self):
        with self.assertRaisesRegex(ValueError, "more recent history"):
            self.run_forecast(3, "2027-06-01")

    def test_the_form_value_is_checked(self):
        self.assertEqual(_check_forecast_start(" 2026-02-15 "), "2026-02-15")
        self.assertIsNone(_check_forecast_start(None))
        self.assertIsNone(_check_forecast_start(""))
        with self.assertRaises(HTTPException) as bad:
            _check_forecast_start("next week")
        self.assertEqual(bad.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
