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
    RBAND = "rband"
    DOUBLE_BOX = "double_box"
    LOGO = "logo"
    LOWER_THIRD = "lower_third"
    TICKER = "ticker"
    CLOCK = "clock"
    QR = "qr"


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
    # Never put an overlay on air inside an ad break; delay it until the break
    # ends plus ``ad_guard_seconds``.
    protect_ad_breaks: bool = True
    ad_guard_seconds: float = 10.0
    # Alerts (skips, overlays that never aired, failed transcodes) are POSTed here
    # as JSON when set.
    alert_webhook_url: Optional[str] = None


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
    occurrence: Optional[int] = None      # which repetition of the rule
    # Set when this overlay replays one that an ad break cut short.
    replay_of: Optional[str] = None
    # "dropped" when it never went on air by design (clash, cap, delay collision).
    outcome: Optional[str] = None
    # What happened to it: [{"at", "event", "reason", ...}] — delayed, ended early,
    # replayed, dropped. Shown in the console and the tracking dashboard.
    history: list = Field(default_factory=list)
    # The start it was scheduled for, before any ad-break delay moved it. Delays are
    # recomputed from here, so a break that ends early (CUE-IN) pulls it back.
    requested_start: Optional[datetime] = None
    # How long it was meant to run, kept when an ad break cuts it short.
    requested_seconds: Optional[float] = None

    def covers(self, pdt: datetime) -> bool:
        return self.enabled and self.start_pdt <= pdt < self.end_pdt


# --- request bodies --------------------------------------------------------

class IngestRequest(BaseModel):
    master_url: str
    name: Optional[str] = None


class UpdateChannelRequest(BaseModel):
    name: Optional[str] = None
    master_url: Optional[str] = None  # changing this re-probes the variants
    protect_ad_breaks: Optional[bool] = None
    ad_guard_seconds: Optional[float] = Field(default=None, ge=0, le=300)
    alert_webhook_url: Optional[str] = None   # "" clears it


class OverlayRule(BaseModel):
    """Automation: put an overlay on air repeatedly, e.g. every 5 minutes.

    Occurrences are created ahead of time as ordinary overlays (``rule_id`` set), so
    they get the same transcoding, readiness gate and ad-break protection as any
    other overlay. Day and time windows are evaluated in ``tz`` (the browser's time
    zone when the rule was made)."""
    id: str
    channel_id: str
    name: str = "Automation"
    overlay_type: OverlayType = OverlayType.LBAND
    asset_id: Optional[str] = None
    options: dict = Field(default_factory=dict)
    duration_s: float = Field(10.0, gt=0, le=3600)
    every_s: float = Field(300.0, ge=30, le=86400)
    anchor: datetime                     # first occurrence; later ones every every_s
    tz: str = "UTC"
    window_start: Optional[str] = None   # "HH:MM", local to tz; None = all day
    window_end: Optional[str] = None
    days: list = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])  # Mon=0
    active_from: Optional[datetime] = None
    active_until: Optional[datetime] = None
    max_per_hour: Optional[int] = Field(default=None, ge=1, le=120)
    enabled: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # What puts it on air: "cadence" (every every_s from anchor), "after_break"
    # (when each ad break ends), "epg" (at programme starts in an XMLTV guide) or
    # "manual" (only when fired through the API).
    trigger: str = "cadence"
    delay_s: float = Field(0.0, ge=0, le=3600)   # after the break end / programme start
    epg_url: Optional[str] = None
    epg_channel: Optional[str] = None
    epg_match: Optional[str] = None               # programme title contains this


class RuleRequest(BaseModel):
    channel_id: Optional[str] = None
    name: Optional[str] = None
    overlay_type: Optional[OverlayType] = None
    asset_id: Optional[str] = None
    options: Optional[dict] = None
    duration_s: Optional[float] = Field(default=None, gt=0, le=3600)
    every_s: Optional[float] = Field(default=None, ge=30, le=86400)
    anchor: Optional[datetime] = None
    tz: Optional[str] = None
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    days: Optional[list] = None
    active_from: Optional[datetime] = None
    active_until: Optional[datetime] = None
    max_per_hour: Optional[int] = Field(default=None, ge=1, le=120)
    enabled: Optional[bool] = None
    trigger: Optional[str] = None
    delay_s: Optional[float] = Field(default=None, ge=0, le=3600)
    epg_url: Optional[str] = None
    epg_channel: Optional[str] = None
    epg_match: Optional[str] = None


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
