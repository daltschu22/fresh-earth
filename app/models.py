from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Location(BaseModel):
    lat: float = Field(ge=-80, le=84, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    label: str = Field(default="Selected location", max_length=500)


class SearchRequest(Location):
    area_km: float = Field(default=5, ge=0.5, le=20, allow_inf_nan=False)
    days: int = Field(default=90, ge=1, le=180)
    max_cloud: float = Field(default=20, ge=0, le=100, allow_inf_nan=False)
    min_coverage: float = Field(default=95, ge=80, le=100, allow_inf_nan=False)


class Scene(BaseModel):
    id: str
    acquired_at: datetime
    tile_cloud_percent: float | None = None
    source: str = "Sentinel-2 L2A"
    provider: str = "copernicus"
    resolution_m: float = 10
    price: float = 0
    currency: str = "USD"


class Quality(BaseModel):
    cloud_percent: float | None
    shadow_percent: float | None
    coverage_percent: float
    snow_percent: float | None

    def usable(self, request: SearchRequest) -> bool:
        return (
            self.coverage_percent >= request.min_coverage
            and self.cloud_percent is not None
            and self.shadow_percent is not None
            and self.cloud_percent + self.shadow_percent <= request.max_cloud
        )


class Acquisition(BaseModel):
    scene: Scene
    status: Literal["unchecked", "checking", "clear", "rejected", "error"] = "unchecked"
    quality: Quality | None = None
    image_id: str | None = None
    reason: str | None = None


class SearchJob(BaseModel):
    id: str
    request: SearchRequest
    bbox: list[float]
    created_at: datetime
    status: Literal["searching", "checking", "complete", "error"] = "searching"
    message: str = "Searching Copernicus acquisitions…"
    acquisitions: list[Acquisition] = Field(default_factory=list)
    selected_index: int | None = None
    checked_count: int = 0
