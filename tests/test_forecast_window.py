"""Re-runnable forecasts: explicit window, declared history window, as_of, overlapping files, slim CDR, API presets.
Run: python -m unittest discover -s tests -t ."""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from app.core.forecasting.stl import build_stl_forecast
from app.main import app

FIRST = pd.Timestamp("2026-01-05")  # a Monday


def csv_text(days: int, weekday_calls: int = 40, weekend_calls: int = 0, partial_last: int | None = None,
             slim: bool = False, seed: int = 4, start: pd.Timestamp = FIRST, noisy: bool = False) -> str:
    rng = np.random.default_rng(seed)
    header = "Call ID,Date,Talk time" if slim else "Call ID,Date,Caller ID,Queue,Talk time"
    rows = [header]
    n = 0
    for offset in range(days):
        day = start + pd.Timedelta(days=offset)
        count = weekday_calls if day.dayofweek < 5 else weekend_calls
        if noisy and count:
            count = int(rng.poisson(count))
        if partial_last is not None and offset == days - 1:
            count = partial_last
        for _ in range(count):
            when = day + pd.Timedelta(seconds=int(rng.integers(8 * 3600, 18 * 3600)))
            rows.append(f"{n},{when:%Y-%m-%d %H:%M:%S},{'' if slim else '555,Support,'}00:04:00".replace(",,", ","))
            n += 1
    return "\n".join(rows) + "\n"


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path

    @staticmethod
    def daily(forecast: pd.DataFrame) -> pd.Series:
        return forecast.groupby("date")["call_volume"].sum()


class ExplicitWindow(Case):
    def test_forecast_start_makes_365_days_literal(self):
        path = self.write("a.csv", csv_text(120))  # ends 4 May 2026
        forecast, summary = build_stl_forecast([path], forecast_days=365, forecast_start=pd.Timestamp("2026-05-05"))
        self.assertEqual(forecast["date"].nunique(), 365)
        self.assertEqual(forecast["date"].iloc[0], "2026-05-05")

    def test_without_a_start_365_is_still_the_automatic_period(self):
        path = self.write("a.csv", csv_text(120))
        forecast, _ = build_stl_forecast([path], forecast_days=365)
        self.assertEqual(forecast["date"].nunique(), 30)  # June, the next calendar month, as before

    def test_literal_days_without_a_start_begin_the_day_after_the_data(self):
        path = self.write("a.csv", csv_text(120))
        forecast, summary = build_stl_forecast([path], forecast_days=365, literal_days=True)
        self.assertEqual(forecast["date"].nunique(), 365)
        self.assertEqual(forecast["date"].iloc[0], "2026-05-05")

    def test_a_week_of_history_cannot_forecast_a_month_with_an_explicit_window(self):
        path = self.write("a.csv", csv_text(5))
        with self.assertRaises(ValueError):
            build_stl_forecast([path], forecast_days=30, literal_days=True)

    def test_a_late_start_warns(self):
        path = self.write("a.csv", csv_text(120))
        _, summary = build_stl_forecast([path], forecast_days=14, forecast_start=pd.Timestamp("2026-05-20"))
        self.assertTrue(any("days before the forecast starts" in w for w in summary["warnings"]))


class HistoryWindow(Case):
    def test_quiet_days_inside_the_window_are_real_zeros(self):
        path = self.write("a.csv", csv_text(84))  # 12 weeks, weekends have no calls at all
        without, _ = build_stl_forecast([path], forecast_days=14, trend_blend="off")
        window = dict(history_from=FIRST, history_to=FIRST + pd.Timedelta(days=83))
        with_window, summary = build_stl_forecast([path], forecast_days=14, **window)
        weekend = lambda f: self.daily(f)[pd.to_datetime(self.daily(f).index).dayofweek >= 5]
        # Without the window the service reads the empty weekends as export gaps and fills them with weekday calls.
        self.assertGreater(weekend(without).mean(), 10)
        self.assertLess(weekend(with_window).mean(), 2)
        self.assertEqual(summary["decomposition_summary"]["missing_days_filled"], 0)

    def test_days_after_the_last_call_up_to_history_to_are_no_call_days(self):
        # Calls stop on day 70 but the window runs to day 84: the last two weeks had no calls.
        path = self.write("a.csv", csv_text(70))
        forecast, summary = build_stl_forecast(
            [path], forecast_days=7, history_to=FIRST + pd.Timedelta(days=83), trend_blend="auto",
        )
        self.assertEqual(summary["data_sufficiency"]["history_end"], "2026-03-29")
        self.assertEqual(forecast["date"].iloc[0], "2026-03-30")
        without, _ = build_stl_forecast([path], forecast_days=7, literal_days=True)
        self.assertLess(self.daily(forecast).mean(), 0.6 * self.daily(without).mean())

    def test_as_of_drops_a_partial_last_day(self):
        path = self.write("a.csv", csv_text(60, partial_last=22, noisy=True))  # the last day holds ~22 of its ~40 calls
        biased, _ = build_stl_forecast([path], forecast_days=14, literal_days=True)
        fixed, summary = build_stl_forecast([path], forecast_days=14, as_of=FIRST + pd.Timedelta(days=59))
        self.assertEqual(summary["data_sufficiency"]["history_end"], (FIRST + pd.Timedelta(days=58)).date().isoformat())
        weekday = lambda f: self.daily(f)[pd.to_datetime(self.daily(f).index).dayofweek < 5].mean()
        self.assertAlmostEqual(weekday(fixed), 40, delta=4)
        self.assertLess(weekday(biased), weekday(fixed) - 0.2)

    def test_records_outside_the_window_are_ignored(self):
        path = self.write("a.csv", csv_text(84))
        _, summary = build_stl_forecast(
            [path], forecast_days=7, history_from=FIRST + pd.Timedelta(days=28), history_to=FIRST + pd.Timedelta(days=83),
        )
        self.assertEqual(summary["data_sufficiency"]["history_start"], (FIRST + pd.Timedelta(days=28)).date().isoformat())
        self.assertEqual(summary["data_sufficiency"]["history_days"], 56)


class InputFiles(Case):
    def test_overlapping_files_count_each_call_once(self):
        text = csv_text(60)
        one, one_summary = build_stl_forecast([self.write("a.csv", text)], forecast_days=14)
        twice, twice_summary = build_stl_forecast(
            [self.write("b.csv", text), self.write("c.csv", text)], forecast_days=14,
        )
        self.assertEqual(one["call_volume"].sum(), twice["call_volume"].sum())
        self.assertTrue(any("duplicate" in w for w in twice_summary["warnings"]))

    def test_a_slim_export_without_caller_or_queue_is_enough(self):
        full = csv_text(60)
        slim = csv_text(60, slim=True)
        a, _ = build_stl_forecast([self.write("full.csv", full)], forecast_days=14)
        b, _ = build_stl_forecast([self.write("slim.csv", slim)], forecast_days=14)
        self.assertEqual(a["call_volume"].sum(), b["call_volume"].sum())

    def test_a_queue_and_time_only_export_works(self):
        rows = ["Date,Queue,Talk Time"] + [
            f"{when:%Y-%m-%d %H:%M:%S},Support,00:03:00"
            for day in pd.date_range(FIRST, periods=40, freq="D") if day.dayofweek < 5
            for when in [day + pd.Timedelta(hours=h) for h in range(9, 17) for _ in range(5)]
        ]
        forecast, _ = build_stl_forecast([self.write("q.csv", "\n".join(rows) + "\n")], forecast_days=7)
        self.assertGreater(forecast["call_volume"].sum(), 0)


class Output(Case):
    def test_trend_blend_off_has_no_adjustment_column_difference(self):
        path = self.write("a.csv", csv_text(120))
        forecast, summary = build_stl_forecast([path], forecast_days=14, trend_blend="off")
        self.assertEqual(summary["trend_blend"]["mode"], "off")
        np.testing.assert_allclose(forecast["baseline_calls"], forecast["expected_calls"])

    def test_the_response_explains_the_blend_and_the_data(self):
        path = self.write("a.csv", csv_text(150))
        forecast, summary = build_stl_forecast([path], forecast_days=60, literal_days=True)
        blend = summary["trend_blend"]
        self.assertEqual(blend["mode"], "auto")
        self.assertEqual([w["window"] for w in blend["windows"]], ["last_3_months", "last_month", "last_week"])
        self.assertIn(summary["data_sufficiency"]["level"], {"ok", "full"})
        self.assertFalse(summary["data_sufficiency"]["yearly_pattern"])
        self.assertIn("baseline_calls", forecast.columns)

    def test_a_short_history_says_there_is_no_blend(self):
        path = self.write("a.csv", csv_text(20))
        _, summary = build_stl_forecast([path], forecast_days=7)
        self.assertEqual(summary["trend_blend"]["mode"], "not_applicable")
        self.assertEqual(summary["data_sufficiency"]["level"], "short")


class Api(Case):
    def post(self, text: str, **form):
        client = TestClient(app)
        return client.post(
            "/api/v1/cdr/stl-forecast",
            files={"files": ("calls.csv", io.BytesIO(text.encode()), "text/csv")},
            data={"include_forecast_rows": "false", **{k: str(v) for k, v in form.items()}},
        )

    def test_horizon_presets_are_literal_day_counts(self):
        text = csv_text(120)
        for horizon, days in (("1w", 7), ("1m", 30), ("3m", 91)):
            response = self.post(text, horizon=horizon)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["days"], days)

    def test_365_with_a_forecast_start_is_a_year_of_days(self):
        response = self.post(csv_text(120), forecast_days=365, forecast_start="2026-05-05")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["days"], 365)
        self.assertEqual(response.json()["parameters"]["forecast_start"], "2026-05-05")

    def test_bad_values_are_refused(self):
        text = csv_text(60)
        self.assertEqual(self.post(text, horizon="2y").status_code, 422)
        self.assertEqual(self.post(text, history_to="soon").status_code, 400)
        self.assertEqual(self.post(text, history_from="2026-03-01", history_to="2026-02-01").status_code, 400)
        self.assertEqual(self.post(text, trend_blend="max").status_code, 422)


if __name__ == "__main__":
    unittest.main()
