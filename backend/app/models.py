from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Phase = Literal[
    "waiting",
    "round_1_discussion",
    "round_1_voting",
    "round_2_discussion",
    "round_2_voting",
    "results",
]


class SessionState(BaseModel):
    """Fields stored on a session for phase and WebSocket synchronization."""

    phase: Phase = "waiting"
    phase_deadline_at: datetime | None = None
    revision: int = Field(default=0, ge=0, strict=True)
