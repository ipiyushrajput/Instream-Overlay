"""Pydantic state + request/response models."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class OverlayType(str, Enum):
    LBAND = "lband"
    TOP_BAND = "top_band"
    BOTTOM_BAND = "bottom_band"
    PIP = "pip"
    LOGO = "logo"


class VariantInfo(BaseModel):
    index: int
    origin_uri: str
    inf_line: str
    codecs: str = ""
    resolution: Optional[str] = None
    frame_rate: Optional[str] = None
    bandwidth: Optional[int] = None
    # Derived video params used to match the overlay transcode to the variant.
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    profile: Optional[str] = None
    level: Optional[float] = None
    pix_fmt: str = "yuv420p"
    bitrate_kbps: Optional[int] = None
    has_audio: bool = True


class Channel(BaseModel):
    id: str
    name: str
    master_url: str
    variants: list[VariantInfo] = Field(default_factory=list)
    # Verbatim master-level lines (EXT-X-INDEPENDENT-SEGMENTS, etc.) preserved so
    # the output master mirrors the origin.
    master_other_lines: list[str] = Field(default_factory=list)
    # Audio/subtitle renditions (EXT-X-MEDIA): {idx, line, origin_uri}. Mirrored
    # through our /rendition endpoint with segments absolutized to origin.
    renditions: list[dict] = Field(default_factory=list)
    status: str = "active"   # "active" | "stopped"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class OverlayEvent(BaseModel):
    id: str
    channel_id: str
    overlay_type: OverlayType = OverlayType.LBAND
    image_filename: str
    # Active window expressed in wall-clock (matches EXT-X-PROGRAM-DATE-TIME).
    start_pdt: datetime
    end_pdt: datetime
    # Positioning (used by lband/custom; ignored by full_frame).
    x_frac: float = 0.0
    y_frac: float = 0.0
    scale_frac: float = 1.0
    enabled: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Type-specific options, e.g. a logo's {"corner", "size", "opacity"}.
    options: dict = Field(default_factory=dict)
    # Bumped whenever the window or art changes, so segments rendered for the old
    # version are never reused (they are keyed by it).
    rev: int = 0
    # The library image this overlay uses (None for overlays made before the library).
    asset_id: Optional[str] = None
    # Set when an automation rule created this occurrence.
    rule_id: Optional[str] = None

    def covers(self, pdt: datetime) -> bool:
        return self.enabled and self.start_pdt <= pdt < self.end_pdt


# --- request bodies --------------------------------------------------------

class IngestRequest(BaseModel):
    master_url: str
    name: Optional[str] = None


class UpdateChannelRequest(BaseModel):
    name: Optional[str] = None
    master_url: Optional[str] = None  # changing this re-probes the variants


class CreateOverlayRequest(BaseModel):
    """An overlay at an exact stream time. Either ``asset_id`` (a library image)
    or ``image_filename`` (an uploaded file) names the art; with neither, the
    type's default library image is used."""
    channel_id: str
    image_filename: Optional[str] = None
    asset_id: Optional[str] = None
    overlay_type: OverlayType = OverlayType.LBAND
    start_pdt: datetime
    end_pdt: datetime
    x_frac: float = 0.0
    y_frac: float = 0.0
    scale_frac: float = 1.0
    options: dict = Field(default_factory=dict)


class UpdateOverlayRequest(BaseModel):
    """Move, retime or re-art an overlay that has not started yet."""
    start_pdt: Optional[datetime] = None
    end_pdt: Optional[datetime] = None
    asset_id: Optional[str] = None
    image_filename: Optional[str] = None
    options: Optional[dict] = None
    enabled: Optional[bool] = None


class CreateOverlayRelativeRequest(BaseModel):
    """Convenience: start an overlay N seconds from 'now' for a given duration,
    resolved server-side against the live edge's program-date-time."""
    channel_id: str
    image_filename: Optional[str] = None
    asset_id: Optional[str] = None
    overlay_type: OverlayType = OverlayType.LBAND
    start_in_seconds: float = 12.0
    duration_seconds: float = 18.0
    x_frac: float = 0.0
    y_frac: float = 0.0
    scale_frac: float = 1.0
    options: dict = Field(default_factory=dict)
    # Below the earliest possible start: move it there (True, the historical
    # behaviour of this endpoint) or refuse with the earliest time (False).
    clamp: bool = True
