from datetime import datetime

from pydantic import AliasChoices, BaseModel, Field

from warden.api.schemas.common import SessionID, UserID
from warden.lib.models.sessions import Session


class CreateSession(BaseModel):
    user_id: str
    # slurm_job_id is still accepted from QRMI clients released before the rename
    scheduler_job_id: str = Field(
        validation_alias=AliasChoices("scheduler_job_id", "slurm_job_id")
    )


class SessionResponse(BaseModel):
    id: SessionID
    user_id: UserID
    created_at: datetime
    revoked_at: datetime | None

    @classmethod
    def from_model(cls, session: Session) -> "SessionResponse":
        return cls(
            id=session.id,
            user_id=session.user_id,
            created_at=session.created_at,
            revoked_at=session.revoked_at,
        )
