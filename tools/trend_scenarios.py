"""Synthetic scenarios with a known truth, to check how the forecast follows (or ignores) a changed trend.

A queue is generated with a weekday pattern, a yearly cycle, an hourly profile and Poisson noise, plus an optional
trend (a level step, a growth ramp, a one-week spike). History from 2025-01-01 to a cutoff is forecast with
trend_blend=off (the original single recent-level calibration) and trend_blend=auto, and the forecast is compared
with the generator's expected daily calls, so the numbers show model bias rather than Poisson noise.

    python tools/trend_scenarios.py                 # scenarios at one cutoff
    python tools/trend_scenarios.py --rolling       # weekly re-runs: bias and week-to-week revision
    python tools/trend_scenarios.py --start 2026-01-01 --cutoff 2026-06-30 --days 182   # under a year of history

Not a test of accuracy on real data: weights were set by design and the generator's trends are assumptions.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
warnings.filterwarnings("ignore")

from app.core.forecasting.stl import build_stl_forecast  # noqa: E402

WEEKDAY = np.array([1.00, 1.05, 1.05, 1.02, 0.95, 0.30, 0.12])
HOURS = np.exp(-0.5 * ((np.arange(24) - 13.0) / 3.2) ** 2) * ((np.arange(24) >= 7) & (np.arange(24) < 21))
HOURS = HOURS / HOURS.sum()
T0 = pd.Timestamp("2025-01-01")


def true_daily(day: pd.Timestamp, base: float, trend=None) -> float:
    yearly = 1 + 0.15 * np.sin(2 * np.pi * (day.dayofyear - 60) / 365)
    return base * WEEKDAY[day.dayofweek] * yearly * (trend(day) if trend else 1.0)


def make_csv(path: Path, start: str, days: int, base: float = 60, trend=None, seed: int = 7) -> None:
    rng = np.random.default_rng(seed)
    rows = ["Call ID,Date,Caller ID,Queue,Talk time"]
    n = 0
    for offset in range(days):
        day = pd.Timestamp(start) + pd.Timedelta(days=offset)
        count = rng.poisson(true_daily(day, base, trend))
        hours = rng.choice(24, size=count, p=HOURS)
        for hour in hours:
            when = day + pd.Timedelta(hours=int(hour), minutes=int(rng.integers(0, 60)), seconds=int(rng.integers(0, 60)))
            rows.append(f"{n},{when:%Y-%m-%d %H:%M:%S},555,Support,00:04:00")
            n += 1
    Path(path).write_text("\n".join(rows) + "\n")


def step(start: str, factor: float):
    s = pd.Timestamp(start)
    return lambda d: factor if d >= s else 1.0


def ramp(start: str, per_day: float):
    s = pd.Timestamp(start)
    return lambda d: 1.0 + per_day * max((d - s).days, 0)


def spike(start: str, days: int, factor: float):
    s = pd.Timestamp(start)
    return lambda d: factor if s <= d < s + pd.Timedelta(days=days) else 1.0


SCENARIOS = {
    "stable": None,
    "step +30% from 1 Apr": step("2026-04-01", 1.30),
    "step -30% from 1 Apr": step("2026-04-01", 0.70),
    "step +30% from 9 Jun (3 weeks ago)": step("2026-06-09", 1.30),
    "ramp +6%/month from 1 Apr": ramp("2026-04-01", 0.002),
    "one-week spike +80% (not a trend)": spike("2026-06-20", 7, 1.8),
}


def run(path: Path, mode: str, days: int, **kwargs):
    return build_stl_forecast([path], forecast_days=days, forecast_start=pd.Timestamp(kwargs.pop("start")),
                              trend_blend=mode, **kwargs)


def bias_by_window(forecast: pd.DataFrame, trend, base: float, windows) -> list[float]:
    daily = forecast.groupby(forecast["interval_start"].dt.normalize())["call_volume"].sum()
    truth = pd.Series({d: true_daily(d, base, trend) for d in daily.index})
    out = []
    for first, last in windows:
        sl = slice(first, last)
        out.append(100 * (daily.iloc[sl].sum() - truth.iloc[sl].sum()) / truth.iloc[sl].sum())
    return out


def scenarios(args) -> None:
    out = Path(tempfile.mkdtemp(prefix="scen_"))
    cutoff = pd.Timestamp(args.cutoff)
    first = pd.Timestamp(args.start)
    days = (cutoff - first).days + 1
    windows = [(0, 7), (0, 30), (0, 91), (91, 182), (182, 365)]
    windows = [(a, min(b, args.days)) for a, b in windows if a < args.days]
    labels = ["wk 1", "mo 1", "mo 1-3", "mo 4-6", "mo 7-12"][:len(windows)]
    print(f"history {first.date()} .. {cutoff.date()}, forecast {args.days} days from the next day; bias % vs truth by horizon\n")
    print(f"{'scenario':<38}{'mode':<6}" + "".join(f"{label:>9}" for label in labels))
    for name, trend in SCENARIOS.items():
        path = out / f"{abs(hash(name))}.csv"
        make_csv(path, first.isoformat(), days, base=args.base, trend=trend, seed=11)
        for mode in ("off", "auto"):
            forecast, summary = run(path, mode, args.days, start=(cutoff + pd.Timedelta(days=1)).isoformat())
            row = bias_by_window(forecast, trend, args.base, windows)
            change = (summary.get("trend_blend") or {}).get("level_change")
            print(f"{name:<38}{mode:<6}" + "".join(f"{v:>+9.1f}" for v in row) + (f"   change: {change}" if change else ""))
            sys.stdout.flush()


def rolling(args) -> None:
    """Re-run every week on all data to date and forecast 91 days: bias per run and how much the same days move."""
    out = Path(tempfile.mkdtemp(prefix="roll_"))
    last = pd.Timestamp("2026-12-27")
    cutoffs = pd.date_range("2026-06-28", last, freq="7D")
    for name in ("stable", "step +30% from 1 Apr", "ramp +6%/month from 1 Apr"):
        trend = SCENARIOS[name]
        full = out / f"{abs(hash(name))}.csv"
        make_csv(full, T0.isoformat(), (last - T0).days + 1, base=args.base, trend=trend, seed=11)
        frame = pd.read_csv(full, dtype=str)
        when = pd.to_datetime(frame["Date"])
        for mode in ("off", "auto"):
            previous, biases, moves = None, [], []
            for cutoff in cutoffs:
                part = out / f"cut_{abs(hash((name, str(cutoff))))}.csv"
                frame[when < cutoff + pd.Timedelta(days=1)].to_csv(part, index=False)
                forecast, _ = run(part, mode, 91, start=(cutoff + pd.Timedelta(days=1)).isoformat())
                daily = forecast.groupby(forecast["interval_start"].dt.normalize())["call_volume"].sum()
                truth = pd.Series({d: true_daily(d, args.base, trend) for d in daily.index})
                biases.append(100 * (daily.sum() - truth.sum()) / truth.sum())
                if previous is not None:
                    common = daily.index.intersection(previous.index)
                    moves.append(100 * (daily[common].sum() - previous[common].sum()) / previous[common].sum())
                previous = daily
            b, m = np.array(biases), np.array(moves)
            print(f"{name:<30}{mode:<5} 91-day bias: mean {b.mean():+.1f}%, worst {b[np.abs(b).argmax()]:+.1f}% | "
                  f"week-to-week revision of the same days: mean {np.abs(m).mean():.1f}%, max {np.abs(m).max():.1f}%")
            sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cutoff", default="2026-06-30", help="last day of history (default 2026-06-30)")
    parser.add_argument("--start", default="2025-01-01", help="first day of history (default 2025-01-01)")
    parser.add_argument("--days", type=int, default=365, help="days to forecast (default 365)")
    parser.add_argument("--base", type=float, default=60, help="weekday calls per day")
    parser.add_argument("--rolling", action="store_true", help="weekly re-run experiment")
    args = parser.parse_args()
    (rolling if args.rolling else scenarios)(args)


if __name__ == "__main__":
    main()
