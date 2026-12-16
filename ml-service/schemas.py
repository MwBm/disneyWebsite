from pydantic import BaseModel, ConfigDict
from typing import Optional


class DateContext(BaseModel):
    """What is known about one park date; None means unknown, and the feature is NaN.

    Holiday and school-break flags are derived from the date (calendar_dates),
    and rain from precip_mm, so they are not fields. extra="forbid" makes a
    caller still passing a removed field fail loudly instead of being ignored.
    """
    model_config = ConfigDict(extra="forbid")

    tier: Optional[int] = None              # ticket tier 0–5, from ThemeParks.wiki
    has_special_event: Optional[bool] = None  # a ticketed event; known False only when the schedule was read
    temp_high: Optional[float] = None       # °F
    temp_low: Optional[float] = None        # °F
    precip_mm: Optional[float] = None       # total precipitation


class RideForecast(BaseModel):
    ride_id: int
    park_id: int = 16
    predicted_wait: int
    confidence: float
