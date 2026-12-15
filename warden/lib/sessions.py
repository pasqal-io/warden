"""Session revocation logic shared by the API and the scheduler."""

from datetime import datetime, timezone
from logging import getLogger
from typing import cast
from uuid import UUID

from sqlalchemy import ColumnElement, CursorResult, case, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from warden.lib.models import Job, Session

logger = getLogger(__name__)


async def cancel_unfinished_jobs(
    db_session: AsyncSession, job_filter: ColumnElement[bool]
) -> int:
    """Request cancellation of the unfinished jobs matching `job_filter`.

    Does not commit. Returns the number of jobs affected.
    """
    # Atomic claim: same pattern as `jobs.py::cancel_job`, the status
    # and cancelability guards are re-evaluated against the live row by
    # this single UPDATE, so there's no read-then-write gap for a
    # concurrent scheduler pickup.
    result = cast(
        CursorResult,
        await db_session.execute(
            update(Job)
            .where(
                job_filter,
                Job.status.not_in(("CANCELED", "DONE", "ERROR")),
                Job.canceled_at.is_(None),
            )
            .values(
                canceled_at=datetime.now(timezone.utc),
                status=case((Job.scheduled_at.is_(None), "CANCELED"), else_=Job.status),
            )
            .execution_options(synchronize_session=False)
        ),
    )
    if result.rowcount > 0:
        logger.info("Canceled %d job(s) of revoked session(s)", result.rowcount)
    return result.rowcount


async def revoke_sessions(
    db_session: AsyncSession, session_filter: ColumnElement[bool]
) -> list[UUID]:
    """Revoke the open sessions matching `session_filter` and cancel their
    unfinished jobs. Already revoked sessions keep their revocation time.

    `revoked_at` is committed before the jobs are canceled, and job creation
    re-reads it after committing a new job, so a job created while its
    session is being revoked is canceled by one side or the other.
    """
    session_ids = list(
        await db_session.scalars(
            select(Session.id).where(session_filter, Session.revoked_at.is_(None))
        )
    )
    if session_ids:
        await db_session.execute(
            update(Session)
            .where(Session.id.in_(session_ids))
            .values(revoked_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        await db_session.commit()
        await cancel_unfinished_jobs(db_session, Job.session_id.in_(session_ids))
        await db_session.commit()
    return session_ids
