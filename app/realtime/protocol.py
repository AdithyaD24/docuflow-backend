"""Client → server messages (spec §9, versioned `v: 1`). Server → client messages use the same
`{v, type, data}` envelope as the events published to Redis (`app.realtime.events`).

Client messages:
  {"type": "join",  "document_id": "…"}                 → joined {document_id, presence[]}
  {"type": "leave", "document_id": "…"}                 → left {document_id, reason}
  {"type": "presence.update", "document_id": "…", "page": 3, "cursor": {"x": 10, "y": 20}}
  {"type": "job.watch" | "job.unwatch", "job_id": "…"}  → watching {job_id}
  {"type": "ping"} → pong; {"type": "pong"} answers the server's heartbeat ping.
Errors come back as {type: "error", data: {code, message, ref?}}; the socket stays open.
"""

from __future__ import annotations

import math
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

MAX_MESSAGE_BYTES = 4096
MAX_COORD = 100_000.0
MAX_PAGE = 100_000


class _Msg(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    v: Literal[1] = 1


class Join(_Msg):
    type: Literal["join"]
    document_id: uuid.UUID


class Leave(_Msg):
    type: Literal["leave"]
    document_id: uuid.UUID


class Cursor(BaseModel):
    """A pointer position on `page`, in PDF points (the same space as annotations)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    x: float
    y: float

    @field_validator("x", "y")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(v) or abs(v) > MAX_COORD:
            raise ValueError("coordinate out of range")
        return v


class PresenceUpdate(_Msg):
    type: Literal["presence.update"]
    document_id: uuid.UUID
    page: int | None = Field(default=None, ge=0, le=MAX_PAGE)
    cursor: Cursor | None = None


class JobWatch(_Msg):
    type: Literal["job.watch", "job.unwatch"]
    job_id: uuid.UUID


class Ping(_Msg):
    type: Literal["ping", "pong"]


ClientMessage = Annotated[
    Join | Leave | PresenceUpdate | JobWatch | Ping, Field(discriminator="type")
]
client_message: TypeAdapter[Join | Leave | PresenceUpdate | JobWatch | Ping] = TypeAdapter(
    ClientMessage
)
