"""Testing session revocation by lifetime (warden.lib.sessions, session reaper)"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from warden.lib.config import Config, SchedulerConfig
from warden.lib.models import Job, Session
from warden.lib.sessions import revoke_sessions
from warden.scheduler.session_reaper import session_reaper

NOW = datetime.now(timezone.utc)
TWO_HOURS_AGO = NOW - timedelta(hours=2)
ONE_HOUR_AGO = NOW - timedelta(hours=1)


def new_job(session: Session, **kwargs) -> Job:
    return Job(sequence="{}", shots=100, session=session, **kwargs)


async def add_all(db_session_maker: async_sessionmaker, *records) -> None:
    async with db_session_maker() as db_session:
        db_session.add_all(records)
        await db_session.commit()


async def revoke_older_than_one_hour(db_session_maker: async_sessionmaker) -> None:
    async with db_session_maker() as db_session:
        await revoke_sessions(db_session, Session.created_at < ONE_HOUR_AGO)


@pytest.mark.asyncio
async def test_expired_session_is_revoked_and_its_jobs_canceled(
    db_session_maker: async_sessionmaker,
):
    """Past its lifetime, a session is revoked whatever its activity: a job not
    yet scheduled is canceled, a scheduled one is left to the cancellation
    worker, a finished one is untouched."""
    expired = Session(user_id="1234", slurm_job_id="1", created_at=TWO_HOURS_AGO)
    pending = new_job(expired)
    scheduled = new_job(expired, status="RUNNING", scheduled_at=NOW, started_at=NOW)
    done = new_job(expired, status="DONE", scheduled_at=NOW, ended_at=NOW)
    await add_all(db_session_maker, expired, pending, scheduled, done)

    await revoke_older_than_one_hour(db_session_maker)

    async with db_session_maker() as db_session:
        assert (await db_session.get(Session, expired.id)).revoked_at is not None
        pending = await db_session.get(Job, pending.id)
        scheduled = await db_session.get(Job, scheduled.id)
        done = await db_session.get(Job, done.id)
    assert (pending.status, pending.canceled_at is not None) == ("CANCELED", True)
    assert (scheduled.status, scheduled.canceled_at is not None) == ("RUNNING", True)
    assert (done.status, done.canceled_at) == ("DONE", None)


@pytest.mark.asyncio
async def test_session_within_lifetime_is_kept_even_when_idle(
    db_session_maker: async_sessionmaker,
):
    """Only age counts: a recent session with an old job, or no job, is kept."""
    with_old_job = Session(user_id="1234", slurm_job_id="1", created_at=NOW)
    old_job = new_job(with_old_job, created_at=TWO_HOURS_AGO)
    no_job = Session(user_id="1234", slurm_job_id="2", created_at=NOW)
    await add_all(db_session_maker, with_old_job, old_job, no_job)

    await revoke_older_than_one_hour(db_session_maker)

    async with db_session_maker() as db_session:
        assert (await db_session.get(Session, with_old_job.id)).revoked_at is None
        assert (await db_session.get(Session, no_job.id)).revoked_at is None
        assert (await db_session.get(Job, old_job.id)).status == "PENDING"


@pytest.mark.asyncio
async def test_reaper_does_not_run_when_lifetime_negative(
    db_session_maker: async_sessionmaker,
):
    """session_max_lifetime_s = -1: the reaper returns instead of looping."""
    conf = Config(scheduler=SchedulerConfig(session_max_lifetime_s=-1))
    await asyncio.wait_for(session_reaper(conf, db_session_maker), timeout=1)
