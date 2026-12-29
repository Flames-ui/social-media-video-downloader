"""Request/response models shared by the v1 API."""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: Optional[str] = None
    details: dict = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    success: Literal[False] = False
    error: ErrorBody
    request_id: Optional[str] = None


class Envelope(BaseModel):
    success: Literal[True] = True
    data: Any
    request_id: Optional[str] = None


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(..., max_length=2048, examples=["https://www.youtube.com/watch?v=jNQXAC9IVRw"])


class DownloadRequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(..., max_length=2048)
    mode: Literal["video", "audio", "thumbnail"] = "video"
    quality: str = Field("best", description="best, 2160, 1440, 1080, 720, 480, 360 or 240")
    audio_format: Literal["mp3", "m4a", "opus", "wav", "flac"] = "mp3"
    format_id: Optional[str] = Field(None, max_length=81, description="A format_id returned by /media/analyze (advanced)")


class OutputLink(BaseModel):
    name: str
    filename: str
    mime: str
    label: str
    size_bytes: int
    download_url: str
    expires_at: int
    model_config = ConfigDict(extra="allow")


class JobView(BaseModel):
    job_id: str
    kind: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "expired"]
    stage: Optional[str] = None
    progress: Optional[float] = Field(None, description="0..1 when measurable; null when the total is unknown")
    bytes_done: Optional[int] = None
    bytes_total: Optional[int] = None
    created_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    expires_at: float
    outputs: list[OutputLink] = Field(default_factory=list)
    meta: dict = Field(default_factory=dict)
    error: Optional[ErrorBody] = None
    status_url: str
