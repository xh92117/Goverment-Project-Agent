"""Structured input exchanged through the saved plan's node records."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

InputField = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
NodeId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class PlanMissingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    field: InputField = Field(description="A stable identifier for the actual missing input, using lowercase letters and underscores.")
    question: str = Field(min_length=1, max_length=300, description="The exact information or resource needed to continue this node.")
    kind: Literal["user_input", "source", "permission", "upstream", "provider"] = "user_input"
    input_ref: str | None = Field(default=None, min_length=1, max_length=128, exclude_if=lambda value: value is None)
    gap_id: SkipJsonSchema[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None] = Field(default=None, exclude_if=lambda value: value is None)


class PlanInputRecipient(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    node_id: NodeId
    field: InputField


class PlanInputReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    gap_ids: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(min_length=1, max_length=16)
    input_ref: str = Field(min_length=1, max_length=128)
    recipient_fields: list[PlanInputRecipient] = Field(default_factory=list, max_length=12)
    disposition: Literal["ask", "available", "not_required"]
    reason: str = Field(min_length=1, max_length=1000)
    question: str | None = Field(default=None, min_length=1, max_length=300)
    known_source_ref: dict | None = None

    @model_validator(mode="after")
    def validate_review(self):
        if len(set(self.gap_ids)) != len(self.gap_ids):
            raise ValueError("A missing input may be reviewed only once")
        recipients = [(item.node_id, item.field) for item in self.recipient_fields]
        if len(set(recipients)) != len(recipients):
            raise ValueError("Input recipients must be unique")
        if self.disposition == "not_required":
            if recipients or self.question is not None or self.known_source_ref is not None:
                raise ValueError("An unnecessary input does not receive a question, source, or recipients")
        elif not recipients:
            raise ValueError("A required input must have recipients")
        if self.disposition == "ask" and (not self.question or self.known_source_ref is not None):
            raise ValueError("A question needs text and cannot claim an existing source")
        if self.disposition == "available" and (not self.known_source_ref or self.question is not None):
            raise ValueError("An available input requires a verifiable source reference")
        return self


class PlanResumeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    node_id: NodeId
    field: InputField
    value: str = Field(min_length=1, max_length=2000, description="The requested field, copied verbatim from the user's clarification reply.")
    source_message_id: SkipJsonSchema[Annotated[str, Field(min_length=1, max_length=128)] | None] = None
    review_id: SkipJsonSchema[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None] = Field(default=None, exclude_if=lambda value: value is None)
    question_call_id: SkipJsonSchema[Annotated[str, Field(min_length=1, max_length=128)] | None] = Field(default=None, exclude_if=lambda value: value is None)
    question_message_id: SkipJsonSchema[Annotated[str, Field(min_length=1, max_length=255)] | None] = Field(default=None, exclude_if=lambda value: value is None)
    question_revision: SkipJsonSchema[Annotated[int, Field(ge=1)] | None] = Field(default=None, exclude_if=lambda value: value is None)
    source_message_sha256: SkipJsonSchema[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None] = Field(default=None, exclude_if=lambda value: value is None)
    answered_at_revision: SkipJsonSchema[Annotated[int, Field(ge=1)] | None] = Field(default=None, exclude_if=lambda value: value is None)
