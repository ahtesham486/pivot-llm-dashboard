from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.audit import Audit
from app.schemas.inputs import RunView


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody


class AuditResponse(BaseModel):
    audit_id: str
    audit: Audit
    content_idea_ids: list[str]


class JobResponse(RunView):
    result: dict[str, Any] | None


class HealthResponse(BaseModel):
    status: Literal["ok", "ready"]
