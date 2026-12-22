from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class SnapshotResponse(BaseModel):
    name: str
    created_at: datetime


class TaskStorageResponse(BaseModel):
    task_id: int
    task_title: str
    is_owner: bool  # only the owner may change the limit
    share_path: str
    limit_mb: int
    used_mb: float
    available_mb: float
    percent_used: float
    level: Literal["ok", "warning", "critical"]
    snapshots: list[SnapshotResponse]


class StorageLimitUpdate(BaseModel):
    limit_mb: int = Field(ge=100, le=10240)  # 100MB up to 10GB per task
