"""Initial version boundary; business and native contracts belong to later stages."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

SCHEMA_VERSION = "1.0.0"


class ContractHeader(BaseModel):
    """Require an explicitly supported schema version without accepting extra fields."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal["1.0.0"]
