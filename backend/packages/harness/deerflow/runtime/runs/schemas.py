"""Run lifecycle and verified NDT outcomes."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class RunStatus(StrEnum):
    """Lifecycle status of a single run."""

    pending = "pending"
    running = "running"
    success = "success"
    error = "error"
    timeout = "timeout"
    interrupted = "interrupted"
    waiting_approval = "waiting_approval"


class DisconnectMode(StrEnum):
    """Behaviour when the SSE consumer disconnects."""

    cancel = "cancel"
    continue_ = "continue"


class NdtGoalOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    status: Literal["completed", "partial", "gap"]


class NdtBusinessOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed", "partial", "blocked", "waiting_approval", "waiting_input"]
    goals: list[NdtGoalOutcome]


NDT_BUSINESS_OUTCOME_KEY = "ndt_business_outcome"


def ndt_business_outcome(delivery: dict) -> dict | None:
    rows = delivery.get("goals")
    if not isinstance(rows, list) or not rows or any(
        not isinstance(row, dict) or not isinstance(row.get("goal_id"), str)
        or row.get("status") not in ("completed", "partial", "gap") for row in rows
    ):
        return None
    states = {row["status"] for row in rows}
    status = "completed" if states == {"completed"} else "blocked" if states == {"gap"} else "partial"
    return NdtBusinessOutcome(status=status, goals=[
        NdtGoalOutcome(goal_id=row["goal_id"], status=row["status"]) for row in rows
    ]).model_dump()
