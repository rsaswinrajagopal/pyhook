"""Request and response bodies for the API."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

DeliveryStatus = Literal["pending", "queued", "succeeded", "dead"]
EndpointStatus = Literal["active", "disabled"]


class EndpointCreate(BaseModel):
    url: str = Field(max_length=2048)
    event_types: list[str] = Field(min_length=1)


class EndpointOut(BaseModel):
    id: UUID
    url: str
    event_types: list[str]
    status: EndpointStatus
    consecutive_failures: int
    created_at: datetime


class EndpointCreated(BaseModel):
    endpoint: EndpointOut
    secret: str  # returned once, here; never again


class EventCreate(BaseModel):
    event_type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]


class EventAccepted(BaseModel):
    event_id: UUID
    deliveries_created: int


class DeliveryOut(BaseModel):
    id: UUID
    event_id: UUID
    endpoint_id: UUID
    status: DeliveryStatus
    attempt_count: int
    next_attempt_at: datetime
    created_at: datetime
    updated_at: datetime


class DeliveryPage(BaseModel):
    deliveries: list[DeliveryOut]
    next_cursor: str | None  # pass back as ?before= to get the next page


class AttemptOut(BaseModel):
    attempt_no: int
    started_at: datetime
    duration_ms: int | None
    status_code: int | None
    error: str | None
    response_snippet: str | None


class DeliveryDetail(BaseModel):
    delivery: DeliveryOut
    attempts: list[AttemptOut]
