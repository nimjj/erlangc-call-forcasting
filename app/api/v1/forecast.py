from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from app.config import (
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_FILES,
    MAX_FORECAST_DAYS,
    MAX_AGENT_COUNT,
)
from app.core.forecasting.backtest import run_backtest
from app.core.forecasting.blend import HORIZON_PRESETS
from app.logger import logger
from app.workers.compute import busy, compute, release_slot, reserve_slot
from app.workers.task_manager import task_manager
from app.workers.jobs import build_forecast_response, run_stl_forecast_worker

router = APIRouter(prefix="/cdr", tags=["Demand Forecasting"])

async def _save_upload(upload: UploadFile, destination: Path) -> None:
    total_bytes = 0
    with destination.open("wb") as output:
        while chunk := await upload.read(1024 * 1024):
            total_bytes += len(chunk)
            if total_bytes > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Uploaded files must be {MAX_UPLOAD_BYTES // (1024 * 1024)} MB or smaller.",
                )
            output.write(chunk)
    if total_bytes == 0:
        raise HTTPException(status_code=400, detail=f"{upload.filename or 'Uploaded file'} is empty.")

def _check_forecast_start(value: str | None) -> str | None:
    """A YYYY-MM-DD date, or None. Returned as an ISO date string (it crosses into the worker process)."""
    if value is None or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="forecast_start must be a date like 2026-12-01.") from None


def _check_date(value: str | None, name: str) -> str | None:
    if value is None or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a date like 2026-12-01.") from None


def _window_options(
    forecast_days: int, horizon: str | None, history_from: str | None, history_to: str | None, as_of: str | None,
) -> dict:
    """Validated window options for the worker. ``horizon`` (1w, 1m, 3m, 6m, 12m, 24m) sets forecast_days and makes it literal."""
    literal = False
    if horizon is not None and horizon.strip():
        key = horizon.strip().lower()
        if key not in HORIZON_PRESETS:
            raise HTTPException(status_code=400, detail=f"horizon must be one of {', '.join(HORIZON_PRESETS)}.")
        forecast_days, literal = HORIZON_PRESETS[key], True
    if forecast_days < 1 or forecast_days > MAX_FORECAST_DAYS:
        raise HTTPException(status_code=400, detail=f"forecast_days must be between 1 and {MAX_FORECAST_DAYS}.")
    options = {
        "forecast_days": forecast_days,
        "literal_days": literal,
        "history_from": _check_date(history_from, "history_from"),
        "history_to": _check_date(history_to, "history_to"),
        "as_of": _check_date(as_of, "as_of"),
    }
    if options["history_from"] and options["history_to"] and options["history_to"] < options["history_from"]:
        raise HTTPException(status_code=400, detail="history_to must not be before history_from.")
    return options


def _check_percentages(shrinkage: float) -> None:
    # Percent fields take whole percentages. Between 0 and 1 the core would read a value as a fraction
    # (0.5 -> 50%), so it is refused here rather than guessed.
    if 0 < shrinkage < 1:
        raise HTTPException(status_code=400, detail="shrinkage is a percentage: use 0, or a value from 1 to 99 (e.g. 30 for 30%).")


def _check_uploads(files: list[UploadFile]) -> None:
    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one CDR dataset.")
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=400, detail=f"Upload no more than {MAX_UPLOAD_FILES} files at a time.")


async def _save_all(files: list[UploadFile], directory: Path) -> tuple[list[Path], list[str]]:
    paths: list[Path] = []
    filenames: list[str] = []
    for index, upload in enumerate(files, start=1):
        filename = upload.filename or f"dataset_{index}.csv"
        suffix = Path(filename).suffix or ".csv"
        if suffix.lower() not in {".csv", ".txt"}:
            raise HTTPException(status_code=400, detail=f"Unsupported file type for {filename}.")
        path = directory / f"dataset_{index}{suffix}"
        await _save_upload(upload, path)
        paths.append(path)
        filenames.append(filename)
    return paths, filenames


def _unexpected(what: str, exc: Exception) -> HTTPException:
    # The detail stays in the log; callers (and ciap-web) get a plain message.
    logger.exception(f"{what} failed: {exc}")
    return HTTPException(status_code=500, detail=f"{what} failed unexpectedly. See the forecasting service logs.")


@router.post("/stl-forecast", summary="Forecast demand and staffing", description="Generate STL forecasts and Erlang C staffing, with a labeled rolling-profile fallback for short history.")
async def stl_forecast(
    files: Annotated[list[UploadFile], File(description="One or more CDR CSV files with at least one day of valid records")],
    interval_minutes: Annotated[int, Form()] = 30,
    forecast_days: Annotated[int, Form(description="365 selects automatic duration when neither forecast_start nor horizon is given: 1-6 historical days -> next day; 7-27 -> next 7 days; 28 days to under 12 months -> next calendar month; 12+ months -> next calendar year. Other values (and any value with forecast_start or horizon) are literal days, except histories under 7 days always predict one day.")] = 365,
    seasonal_period: Annotated[int | None, Form(description="STL cycle length in intervals; omitted or zero defaults to one week. At least 2. Fewer than two cycles uses rolling-profile fallback.")] = None,
    trend_lookback_days: Annotated[int, Form(description="Recent days of the STL trend used for linear extrapolation; at least 7, limited to available history. Not used by rolling-profile fallback.")] = 90,
    annual_seasonality: Annotated[Literal["auto", "off"], Form(description="auto uses the daily model with annual seasonality and US holidays when history spans at least 365 days; off keeps the interval-level weekly STL.")] = "auto",
    target_seconds: Annotated[float, Form(gt=0, description="Answer-time target in seconds.")] = 20,
    target_service_level: Annotated[float, Form(ge=1, lt=100, description="Percent of calls answered within target_seconds, e.g. 80.")] = 80,
    shrinkage: Annotated[float, Form(ge=0, lt=100, description="Percent of paid time agents are unavailable, e.g. 30. 0, or between 1 and 99.")] = 30,
    max_occupancy: Annotated[float, Form(ge=1, le=100, description="Most of an agent's time that may go to calls, in percent. Default 85 (85-90 is typical); 100 = no cap.")] = 85,
    max_agents: Annotated[int, Form(ge=1, le=MAX_AGENT_COUNT)] = 1000,
    include_forecast_rows: Annotated[bool, Form()] = True,
    forecast_start: Annotated[str | None, Form(description="First day to forecast (YYYY-MM-DD), e.g. tomorrow for an upload that ends weeks ago. Used when later than the day after the history's last day; forecast_days then counts from it. At most 366 days after the history. Omitted: the day after the history.")] = None,
    horizon: Annotated[Literal["1w", "1m", "3m", "6m", "12m", "24m"] | None, Form(description="Forecast length preset: 7, 30, 91, 182, 365 or 730 days. Overrides forecast_days and makes it literal (365 means 365 days, never the automatic period). The recent-trend weights follow how far ahead each day is.")] = None,
    history_from: Annotated[str | None, Form(description="First day (YYYY-MM-DD) the records are complete for; earlier records are ignored.")] = None,
    history_to: Annotated[str | None, Form(description="Last day (YYYY-MM-DD, inclusive) the records are complete for. Days in the window with no records are days with no calls, not export gaps; later records are ignored.")] = None,
    as_of: Annotated[str | None, Form(description="The day the data was taken (YYYY-MM-DD): records on or after it are ignored (a live feed's partial last day). Same as history_to the day before.")] = None,
    trend_blend: Annotated[Literal["auto", "off"], Form(description="auto blends long-history seasonality with the last 3 months, month and week by how far ahead each day is (needs 28+ days); off keeps the original single recent-level calibration.")] = "auto",
    blend_by: Annotated[Literal["days_ahead", "requested_horizon"], Form(description="days_ahead: every day uses the weights for its own distance (a day gets the same number whichever horizon was asked). requested_horizon: one set of weights for the whole forecast_days.")] = "days_ahead",
) -> dict:
    _check_uploads(files)
    _check_percentages(shrinkage)
    window = _window_options(forecast_days, horizon, history_from, history_to, as_of)
    forecast_start = _check_forecast_start(forecast_start)

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths, filenames = await _save_all(files, Path(temp_dir))
            return await compute(
                build_forecast_response,
                file_paths=paths,
                filenames=filenames,
                interval_minutes=interval_minutes,
                seasonal_period=seasonal_period,
                trend_lookback_days=trend_lookback_days,
                annual_seasonality=annual_seasonality,
                target_seconds=target_seconds,
                target_service_level=target_service_level,
                shrinkage=shrinkage,
                max_occupancy=max_occupancy,
                max_agents=max_agents,
                include_forecast_rows=include_forecast_rows,
                forecast_start=forecast_start,
                trend_blend=trend_blend,
                blend_by=blend_by,
                **window,
            )
    except HTTPException:
        raise
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise _unexpected("STL forecast", exc) from exc

@router.post("/stl-forecast/async", summary="Submit a background forecast", description="Accept uploads and return a job ID. Poll /api/v1/jobs/{job_id} for the forecast result or processing errors.")
async def stl_forecast_async(
    files: Annotated[list[UploadFile], File(description="One or more CDR CSV files with at least one day of valid records")],
    interval_minutes: Annotated[int, Form()] = 30,
    forecast_days: Annotated[int, Form(description="365 selects automatic duration when neither forecast_start nor horizon is given: 1-6 historical days -> next day; 7-27 -> next 7 days; 28 days to under 12 months -> next calendar month; 12+ months -> next calendar year. Other values (and any value with forecast_start or horizon) are literal days, except histories under 7 days always predict one day.")] = 365,
    seasonal_period: Annotated[int | None, Form(description="STL cycle length in intervals; omitted or zero defaults to one week. At least 2. Fewer than two cycles uses rolling-profile fallback.")] = None,
    trend_lookback_days: Annotated[int, Form(description="Recent days of the STL trend used for linear extrapolation; at least 7, limited to available history. Not used by rolling-profile fallback.")] = 90,
    annual_seasonality: Annotated[Literal["auto", "off"], Form(description="auto uses the daily model with annual seasonality and US holidays when history spans at least 365 days; off keeps the interval-level weekly STL.")] = "auto",
    target_seconds: Annotated[float, Form(gt=0, description="Answer-time target in seconds.")] = 20,
    target_service_level: Annotated[float, Form(ge=1, lt=100, description="Percent of calls answered within target_seconds, e.g. 80.")] = 80,
    shrinkage: Annotated[float, Form(ge=0, lt=100, description="Percent of paid time agents are unavailable, e.g. 30. 0, or between 1 and 99.")] = 30,
    max_occupancy: Annotated[float, Form(ge=1, le=100, description="Most of an agent's time that may go to calls, in percent. Default 85 (85-90 is typical); 100 = no cap.")] = 85,
    max_agents: Annotated[int, Form(ge=1, le=MAX_AGENT_COUNT)] = 1000,
    include_forecast_rows: Annotated[bool, Form()] = True,
    forecast_start: Annotated[str | None, Form(description="First day to forecast (YYYY-MM-DD), e.g. tomorrow for an upload that ends weeks ago. Used when later than the day after the history's last day; forecast_days then counts from it. At most 366 days after the history. Omitted: the day after the history.")] = None,
    horizon: Annotated[Literal["1w", "1m", "3m", "6m", "12m", "24m"] | None, Form(description="Forecast length preset: 7, 30, 91, 182, 365 or 730 days. Overrides forecast_days and makes it literal (365 means 365 days, never the automatic period). The recent-trend weights follow how far ahead each day is.")] = None,
    history_from: Annotated[str | None, Form(description="First day (YYYY-MM-DD) the records are complete for; earlier records are ignored.")] = None,
    history_to: Annotated[str | None, Form(description="Last day (YYYY-MM-DD, inclusive) the records are complete for. Days in the window with no records are days with no calls, not export gaps; later records are ignored.")] = None,
    as_of: Annotated[str | None, Form(description="The day the data was taken (YYYY-MM-DD): records on or after it are ignored (a live feed's partial last day). Same as history_to the day before.")] = None,
    trend_blend: Annotated[Literal["auto", "off"], Form(description="auto blends long-history seasonality with the last 3 months, month and week by how far ahead each day is (needs 28+ days); off keeps the original single recent-level calibration.")] = "auto",
    blend_by: Annotated[Literal["days_ahead", "requested_horizon"], Form(description="days_ahead: every day uses the weights for its own distance (a day gets the same number whichever horizon was asked). requested_horizon: one set of weights for the whole forecast_days.")] = "days_ahead",
) -> dict:
    """
    Non-blocking Asynchronous Endpoint.
    Returns immediately with a job_id. Status can be polled at /api/v1/jobs/{job_id}
    or streamed via SSE at /api/v1/jobs/{job_id}/stream. Jobs live in this process only and are
    dropped an hour after they finish.
    """
    _check_uploads(files)
    _check_percentages(shrinkage)
    window = _window_options(forecast_days, horizon, history_from, history_to, as_of)
    forecast_start = _check_forecast_start(forecast_start)
    # The slot is held until the job finishes (released by the worker), so queued jobs are bounded too.
    if not reserve_slot():
        raise busy()

    temp_dir_path = Path(tempfile.mkdtemp(prefix="cdr_upload_"))
    try:
        paths, filenames = await _save_all(files, temp_dir_path)
        job_id = task_manager.create_job()
        task_manager.submit_task(
            job_id,
            run_stl_forecast_worker,
            temp_dir=temp_dir_path,
            file_paths=paths,
            filenames=filenames,
            interval_minutes=interval_minutes,
            seasonal_period=seasonal_period,
            trend_lookback_days=trend_lookback_days,
            annual_seasonality=annual_seasonality,
            target_seconds=target_seconds,
            target_service_level=target_service_level,
            shrinkage=shrinkage,
            max_occupancy=max_occupancy,
            max_agents=max_agents,
            include_forecast_rows=include_forecast_rows,
            forecast_start=forecast_start,
            trend_blend=trend_blend,
            blend_by=blend_by,
            **window,
        )
        return {
            "status": "queued",
            "job_id": job_id,
            "message": "Forecast processing started asynchronously.",
            "poll_url": f"/api/v1/jobs/{job_id}",
            "stream_url": f"/api/v1/jobs/{job_id}/stream",
        }
    except Exception:
        release_slot()
        import shutil
        if temp_dir_path.exists():
            shutil.rmtree(temp_dir_path, ignore_errors=True)
        raise

@router.post("/backtest", summary="Backtest the forecast against held-out data", description="Train on records before train_end, forecast the remaining days, and score predictions against actual call volumes, a weekly seasonal-naive baseline, and (with a year of training history) a yearly seasonal-naive baseline.")
async def backtest(
    files: Annotated[list[UploadFile], File(description="One or more CDR CSV files covering both the training and test periods")],
    train_end: Annotated[str | None, Form(description="First held-out date (YYYY-MM-DD). Defaults to 14 days after the first record, the minimum for STL to apply.")] = None,
    interval_minutes: Annotated[int, Form()] = 30,
    seasonal_period: Annotated[int | None, Form()] = None,
    trend_lookback_days: Annotated[int, Form()] = 90,
    annual_seasonality: Annotated[Literal["auto", "off"], Form(description="auto uses the daily model with annual seasonality and US holidays when history spans at least 365 days; off keeps the interval-level weekly STL.")] = "auto",
    target_seconds: Annotated[float, Form(gt=0, description="Answer-time target in seconds.")] = 20,
    target_service_level: Annotated[float, Form(ge=1, lt=100, description="Percent of calls answered within target_seconds, e.g. 80.")] = 80,
    shrinkage: Annotated[float, Form(ge=0, lt=100, description="Percent of paid time agents are unavailable, e.g. 30. 0, or between 1 and 99.")] = 30,
    max_occupancy: Annotated[float, Form(ge=1, le=100, description="Most of an agent's time that may go to calls, in percent. Default 85 (85-90 is typical); 100 = no cap.")] = 85,
    max_agents: Annotated[int, Form(ge=1, le=MAX_AGENT_COUNT)] = 1000,
) -> dict:
    _check_uploads(files)
    _check_percentages(shrinkage)

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths, filenames = await _save_all(files, Path(temp_dir))
            return await compute(
                run_backtest,
                file_paths=paths,
                filenames=filenames,
                train_end=train_end or None,
                interval_minutes=interval_minutes,
                seasonal_period=seasonal_period,
                trend_lookback_days=trend_lookback_days,
                annual_seasonality=annual_seasonality,
                target_seconds=target_seconds,
                target_service_level=target_service_level,
                shrinkage=shrinkage,
                max_occupancy=max_occupancy,
                max_agents=max_agents,
            )
    except HTTPException:
        raise
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise _unexpected("Backtest", exc) from exc
