"""Session reaper: revokes the sessions past their maximum lifetime."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden.lib.config import Config
from warden.lib.models import Session
from warden.lib.sessions import revoke_sessions

logger = logging.getLogger(__name__)


async def session_reaper(
    conf: Config, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Infinite loop, meant to run alongside the scheduler and cancellation
    worker. Returns at once if `session_max_lifetime_s` is negative."""
    max_lifetime = timedelta(seconds=conf.scheduler.session_max_lifetime_s)
    if max_lifetime < timedelta(0):
        return
    sleep_interval = conf.scheduler.db_polling_interval_s
    logger.info("Session reaper running.")
    while True:
        try:
            cutoff = datetime.now(timezone.utc) - max_lifetime
            async with session_factory() as db_session:
                revoked = await revoke_sessions(db_session, Session.created_at < cutoff)
            if revoked:
                logger.info("Revoked %d session(s) past their lifetime", len(revoked))
                logger.debug("Revoked sessions: %s", ", ".join(map(str, revoked)))
            else:
                logger.debug("No session to revoke, sleeping %ss", sleep_interval)
        except Exception:
            # A failed pass (e.g. the database is briefly unavailable) must
            # not stop the lifetime from being enforced on the next one.
            logger.exception("Session reaper pass failed")
        await asyncio.sleep(sleep_interval)
