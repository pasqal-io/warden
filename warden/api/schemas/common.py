"""Common definitions"""

from typing import TypeAlias
from uuid import UUID

from pydantic import BaseModel, computed_field

SessionID: TypeAlias = UUID
UserID: TypeAlias = str
JobID: TypeAlias = int


class SchedulerJob(BaseModel):
    """Base for responses about a session, carrying the scheduler job that opened it."""

    scheduler_job_id: str

    @computed_field(
        description="Deprecated, use scheduler_job_id.",
        json_schema_extra={"deprecated": True},
    )
    @property
    def slurm_job_id(self) -> str:
        """Return the scheduler job ID under its pre-rename name."""
        return self.scheduler_job_id
