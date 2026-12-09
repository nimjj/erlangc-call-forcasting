from __future__ import annotations
from pydantic import BaseModel, Field, field_validator
from app.config import MAX_FORECAST_ROWS, MAX_AGENT_COUNT

class MonthlyScheduleRequest(BaseModel):
    forecast: list[dict] = Field(min_length=1, max_length=MAX_FORECAST_ROWS)
    year: int
    month: int = Field(ge=1, le=12)
    agent_count: int | None = Field(default=None, gt=0, le=MAX_AGENT_COUNT)
    shift_start_times: list[str] | None = Field(
        default=None, min_length=3, max_length=3,
        description="Three HH:MM start times in shift order, exactly 8 hours apart. Defaults: 00:00, 08:00, 16:00. Overnight shifts belong to their start date. Use shift_start / shift_hours / shift_count instead for other layouts; do not send both.",
        examples=[["06:00", "14:00", "22:00"]],
    )
    shift_start: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[03]0$",
        description="When the first shift starts, HH:00 or HH:30. Later shifts follow back to back. Default 00:00.",
        examples=["06:00"],
    )
    shift_hours: float | None = Field(
        default=None, ge=1, le=24,
        description="Length of each shift in hours, from 1 to 24 in steps of 0.5. Default 8. Without shift_count it must divide 24.",
        examples=[6],
    )
    shift_count: int | None = Field(
        default=None, ge=1, le=24,
        description="Shifts per day. shift_count x shift_hours must be 24 or less (shifts do not overlap); below 24 leaves closed hours that are not staffed. Default: enough shifts to fill the day (3 with the default 8 hours).",
        examples=[4],
    )
    coverage_percent: float | None = Field(
        default=80, ge=50, le=99,
        description="Share of shifts that should be fully covered. Each shift is sized to the busiest interval it is likely to see (simulated from call_volume and aht_seconds). null uses the largest scheduled_agents in the shift instead.",
    )
    night_minimum_agents: int = Field(
        default=3, ge=0, le=MAX_AGENT_COUNT,
        description="Minimum agents on the night shift, even when no calls are forecast. 0 turns it off.",
    )
    weekend_minimum_agents: int = Field(
        default=3, ge=0, le=MAX_AGENT_COUNT,
        description="Minimum agents on Saturday and Sunday day shifts. 0 turns it off.",
    )
    target_seconds: float = Field(default=20, gt=0, description="Answer-time target for the simulated shifts; use the value the forecast was made with.")
    target_service_level: float = Field(default=80, ge=1, lt=100, description="Service-level target (percent) for the simulated shifts.")
    shrinkage: float = Field(default=30, ge=0, lt=100, description="Shrinkage (percent) for the simulated shifts.")
    max_occupancy: float = Field(
        default=85, ge=1, le=100,
        description="Most of an agent's time that may go to calls (percent), for the simulated shifts; use the value the forecast was made with. 100 = no cap.",
    )

    @field_validator("shift_hours")
    @classmethod
    def shift_hours_in_half_hours(cls, value: float | None) -> float | None:
        if value is not None and (value * 2) % 1:
            raise ValueError("shift_hours must be a whole or half number of hours (for example 6 or 7.5).")
        return value

    @field_validator("shrinkage")
    @classmethod
    def shrinkage_is_a_whole_percentage(cls, value: float) -> float:
        # Between 0 and 1 the core would read it as a fraction (0.5 -> 50%).
        if 0 < value < 1:
            raise ValueError("shrinkage is a percentage: use 0, or a value from 1 to 99 (e.g. 30 for 30%).")
        return value
