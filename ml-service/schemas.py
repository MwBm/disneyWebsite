from pydantic import BaseModel, ConfigDict
from datetime import datetime
from typing import List, Optional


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


class LagFeatures(BaseModel):
    """Per-ride, per-slot historical lag features for ML training and inference."""
    # NaN means the source wait is not available, rather than a real zero-minute
    # wait. XGBoost learns a native missing-value branch for these features.
    lag_7d_wait: float = float("nan")      # avg_wait at same (ride, hour) 7 days prior
    lag_14d_wait: float = float("nan")     # avg_wait at same (ride, hour) 14 days prior
    rolling_7d_mean: float = float("nan")  # mean avg_wait over prior 7 days at same hour
    rolling_7d_std: float = float("nan")   # std over same window; proxy for ride volatility
    pct_rides_open: float = 1.0   # fraction of park rides open at this time slot
    is_headliner_open: float = 1.0  # 1.0 if any configured headliner ride was open


class RideHistory(BaseModel):
    ride_id: int
    park_id: int = 16
    ride_name: str
    land_name: str
    wait_time: int
    is_open: bool
    recorded_at: datetime
    context: Optional["DateContext"] = None
    lag_features: Optional["LagFeatures"] = None


class RideForecast(BaseModel):
    ride_id: int
    park_id: int = 16
    predicted_wait: int
    confidence: float
