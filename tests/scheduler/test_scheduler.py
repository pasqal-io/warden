"""Testing warden.scheduler.main.py"""

import asyncio
import contextlib
import json
import logging
import random
from datetime import datetime, timedelta

import pytest
import utils
from httpx2 import ConnectError, NetworkError, TimeoutException
from pytest_httpx2 import HTTPXMock
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from utils import build_conf

from warden.lib.config import Config, SchedulerStrategy
from warden.lib.models import Job
from warden.scheduler.main import run_scheduler
from warden.scheduler.types import JobUpdateQueue
from warden.scheduler.worker import TERMINAL_STATUSES, LocalQPUWorker

NOW = datetime.now()

SLURM_USER_ID = "1234"

QPU_PROGRAM_UID = 0

QPU_URI = "http://test_api:4300"
API_VERSION = "v1"
API_URI = f"{QPU_URI}/api/{API_VERSION}"

SYSTEM_OPERATIONAL_API = API_URI + "/system/operational"
JOB_API = API_URI + "/jobs"
SYSTEM_API = API_URI + "/system"
PROGRAM_API = API_URI + "/programs"

DUMMY_RESULTS = json.dumps([{"counter": {"0001": 1, "0010": 2, "0100": 3, "1000": 4}}])


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_nominal(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test that the scheduler is able to process
    a list of jobs when the QPU is up and running

    Test rationale:
    - Create N_JOBS dummy jobs to run
    - QPU API is mocked:
        - To return QPU status as "UP"
        - To accept job creation requests
        - To return "RUNNING" and then "DONE" status for each job
    - Run scheduler until:
        - All jobs have a "DONE" status is DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Check n (jobs with status "DONE") = N_JOBS
    - Check "DONE" jobs have the right results and non-empty logs
        - Check those jobs have `scheduled_at` set
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 10

    conf: Config = build_conf(strategy, QPU_URI)

    ##################
    ### TEST SETUP ###
    ##################

    # QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    for id in range(N_JOBS):
        return_create_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "PENDING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": None,
                "end_datetime": None,
            }
        }
        # Create Job
        httpx_mock.add_response(
            method="POST", status_code=200, url=JOB_API, json=return_create_json
        )
        return_running_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "RUNNING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": None,
            }
        }

        return_done_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "DONE",
                "result": DUMMY_RESULTS,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }
        # Job running
        for _ in range(3):
            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{id}",
                json=return_running_json,
            )
        # Job done
        httpx_mock.add_response(
            method="GET", status_code=200, url=JOB_API + f"/{id}", json=return_done_json
        )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(session, main_task, count=N_JOBS)

        stmt_all = select(Job).where(Job.status == "DONE")
        jobs_done = (await session.execute(stmt_all)).scalars().all()
        assert len(jobs_done) == N_JOBS
        for job in jobs_done:
            assert job.scheduled_at is not None
            assert job.results == DUMMY_RESULTS
            assert len(job.logs) > 0
            # Every user-visible log line is prefixed with the warden job ID
            for line in job.logs.splitlines():
                assert line.startswith(f"[QPU job ID: {job.id}] ")


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_resume_job(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test that the scheduler is able to resume
    execution of a job when Warden is restarted and a job is already running
    on the QPU

    Test rationale:
    - Create 3 dummy jobs with a backend_id already set:
        - One with a valid backend_id (BACKEND_ID)
        - One with a non-existing backend_id (NON_EXISTING_BACKEND_ID)
        - One with a valid backend_id whose execution is already "DONE" on the QPU
    - QPU API is mocked:
        - To return QPU status as "UP"
        - To return 400 for the non-existing backend_id job status request
        - To accept job creation request for the re-created job (NEW_BACKEND_ID)
        - To return "RUNNING" and then "DONE" status for BACKEND_ID and NEW_BACKEND_ID
        - To return "DONE" status for ALREADY_DONE_BACKEND_ID
    - Run scheduler until:
        - All jobs have a "DONE" status in DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Check n (jobs with status "DONE") = 3
    - Check "DONE" jobs have the right results and non-empty logs
    - Check those jobs have `scheduled_at` set
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    NORMAL_BACKEND_ID = "1"
    NON_EXISTING_BACKEND_ID = "9999"
    NEW_BACKEND_ID = "2"
    ALREADY_DONE_BACKEND_ID = "3"
    N_JOBS = 3

    conf: Config = build_conf(strategy, QPU_URI)

    ##################
    ### TEST SETUP ###
    ##################

    # QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    # Non-existing backend id
    httpx_mock.add_response(
        method="GET",
        url=JOB_API + f"/{NON_EXISTING_BACKEND_ID}",
        status_code=400,
        json={"message": "Bad request."},
    )
    # Creating a new job for non-existing backend
    return_create_json = {
        "data": {
            "uid": NEW_BACKEND_ID,
            "batch_id": SLURM_USER_ID,
            "status": "PENDING",
            "result": None,
            "program_id": QPU_PROGRAM_UID,
            "created_datetime": NOW.isoformat(),
            "start_datetime": None,
            "end_datetime": None,
        }
    }
    httpx_mock.add_response(
        method="POST", status_code=200, url=JOB_API, json=return_create_json
    )
    # Nominal running scenario
    for backend_id in [NORMAL_BACKEND_ID, NEW_BACKEND_ID]:
        return_running_json = {
            "data": {
                "uid": backend_id,
                "batch_id": SLURM_USER_ID,
                "status": "RUNNING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": None,
            }
        }

        return_done_json = {
            "data": {
                "uid": backend_id,
                "batch_id": SLURM_USER_ID,
                "status": "DONE",
                "result": DUMMY_RESULTS,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }
        # Job running
        for _ in range(2):
            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{backend_id}",
                json=return_running_json,
            )
        # Job done
        httpx_mock.add_response(
            method="GET",
            status_code=200,
            url=JOB_API + f"/{backend_id}",
            json=return_done_json,
        )
    # Job that was already done
    return_done_json = {
        "data": {
            "uid": ALREADY_DONE_BACKEND_ID,
            "batch_id": SLURM_USER_ID,
            "status": "DONE",
            "result": DUMMY_RESULTS,
            "program_id": QPU_PROGRAM_UID,
            "created_datetime": NOW.isoformat(),
            "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
            "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
        }
    }
    httpx_mock.add_response(
        method="GET",
        status_code=200,
        url=JOB_API + f"/{ALREADY_DONE_BACKEND_ID}",
        json=return_done_json,
        is_reusable=True,
    )

    # Populate DB with jobs to run
    await utils.create_n_jobs(
        db_session_maker,
        3,
        backend_ids=[
            NORMAL_BACKEND_ID,
            NON_EXISTING_BACKEND_ID,
            ALREADY_DONE_BACKEND_ID,
        ],
    )

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(session, main_task, count=N_JOBS)

        stmt_all = select(Job).where(Job.status == "DONE")
        jobs_done = (await session.execute(stmt_all)).scalars().all()
        assert len(jobs_done) == N_JOBS
        for job in jobs_done:
            assert job.scheduled_at is not None
            assert job.results == DUMMY_RESULTS
            assert len(job.logs) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_qpu_down(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test that the scheduler sets jobs to ERROR
    when the QPU is not responsive for a while

    Test rationale:
    - Set qpu_polling_timeout_s to a positive time
    - Create N_JOBS dummy jobs to run
    - QPU API is mocked:
        - To always return QPU status as "DOWN"
        - No need to mock jobs calls
    - Run scheduler until:
        - All jobs have an "ERROR" status
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Check n (jobs with status "ERROR") = N_JOBS
    - Check those jobs have non-empty logs
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 3

    EXPECTED_STATUS = "ERROR"

    conf: Config = build_conf(strategy, QPU_URI)
    conf.scheduler.qpu_polling_interval_s = 0.01  # <----- IMPORTANT TO THIS TEST
    conf.scheduler.qpu_polling_timeout_s = 0.03  # <----- IMPORTANT TO THIS TEST

    ##################
    ### TEST SETUP ###
    ##################

    httpx_mock.add_response(
        method="GET",
        status_code=200,
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "DOWN"}},
        is_reusable=True,
    )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=(EXPECTED_STATUS,)
        )

        stmt_all = select(Job).where(Job.status == EXPECTED_STATUS)
        all_jobs = (await session.execute(stmt_all)).scalars().all()
        assert len(all_jobs) == N_JOBS
        for job in all_jobs:
            assert "ERROR" in job.logs
            assert "Aborting" in job.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_job_timeout(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test scheduler behavior when jobs timeout

    Expected behavior: jobs that timeout are canceled on the QPU and
        return in "CANCELED" state.
    Except when we can't cancel the job because in this case the associated
        program has had time to finish. In which case it will return "DONE" state


    Test rationale:
    - Set job_polling_timout to 0, jobs not DONE after the first status request
      will be considered timedout.
    - Create N_JOBS dummy jobs to run
    - Select N_JOBS_TIMEOUT random job IDs that will timeout
        - Out of which, half will be canceled, half will return as done because
            job information was outdated and associated program was done when
            when we try to cancel it.
    - QPU API is mocked:
        - To return QPU status as "UP"
        - To accept job creation requests
        - To return "DONE" job status for each job not in JOB_TIMEOUT_IDS
        - For each ID in JOB_TIMEOUT_IDS:
            - To return "RUNNING" job status, which will trigger the job cancelation.
            - Mock the job canceling API calls
                - Jobs not in JOB_TIMEOUT_CANCELED_ID:
                    - Mock a 400 response to the /job/ID/cancel request
                    - Return a "DONE" job status in the subsequent job status
                      request
                - Jobs in JOB_TIMEOUT_CANCELED_ID:
                    - Mock a 200 response to the /job/ID/cancel request
    - Run scheduler until:
        - All jobs are either "DONE" or "CANCELED"
        - Test timout after TEST_TIMOUT_S
    - Check :
        - n(jobs !"PENDING") = N_JOBS
        - canceled_jobs_ids in JOB_TIMEOUT_CANCELED_ID
        - canceled_jobs have non-empty logs containing "Terminating"
        - canceled_jobs have `ended_at` set, even though the mocked cancel
          response never reports an end_datetime
        - done_jobs_ids not in JOB_TIMEOUT_CANCELED_ID
        - done_jobs_ids have non-empty logs
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 8
    N_JOBS_TIMEOUT = 4

    job_ids = range(1, N_JOBS + 1)

    rng = random.Random(0)
    JOB_TIMEOUT_IDS = rng.sample(job_ids, N_JOBS_TIMEOUT)
    JOB_TIMEOUT_CANCELED_ID = JOB_TIMEOUT_IDS[0::2]

    conf: Config = build_conf(strategy, QPU_URI)
    # Set job_polling_timeout_s to 0 to force timeout
    # if the first job status poll is not "DONE"
    conf.scheduler.job_polling_timeout_s = 0  # <----- IMPORTANT TO THIS TEST

    ##################
    ### TEST SETUP ###
    ##################

    # QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )

    # JOB creation and polling
    for job_uid in job_ids:
        return_create_json = {
            "data": {
                "uid": job_uid,
                "batch_id": SLURM_USER_ID,
                "status": "PENDING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": None,
                "end_datetime": None,
            }
        }
        return_running_json = {
            "data": {
                "uid": job_uid,
                "batch_id": SLURM_USER_ID,
                "status": "RUNNING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": None,
            }
        }
        return_done_json = {
            "data": {
                "uid": job_uid,
                "batch_id": SLURM_USER_ID,
                "status": "DONE",
                "result": DUMMY_RESULTS,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }
        # JOB creation
        httpx_mock.add_response(
            method="POST", status_code=200, url=JOB_API, json=return_create_json
        )
        # JOB polling
        # Check if job should timeout
        if job_uid in JOB_TIMEOUT_IDS:
            # Half the timeout jobs are actually done
            # before we try to cancel them

            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{job_uid}",
                json=return_running_json,
            )
            # Job cancellation requests
            return_cancelled_job_status = {
                "data": {
                    "uid": job_uid,
                    "batch_id": SLURM_USER_ID,
                    "status": "CANCELED",
                    "result": None,
                    "program_id": QPU_PROGRAM_UID,
                    # TODO: CHECK RETURN FIELDS HERE
                    "created_datetime": NOW.isoformat(),
                    "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                    "end_datetime": None,
                }
            }
            return_cannot_cancel_program = {
                "code": "ABCD3003",
                "data": {
                    "description": "Cannot cancel program.",
                    # Program status
                    "status": "DONE",
                },
                "message": "Bad request.",
                "status": "fail",
            }
            if job_uid in JOB_TIMEOUT_CANCELED_ID:
                # Job can be canceled
                httpx_mock.add_response(
                    method="PUT",
                    status_code=200,
                    url=JOB_API + f"/{job_uid}/cancel",
                    json=return_cancelled_job_status,
                )
            else:
                httpx_mock.add_response(
                    method="PUT",
                    status_code=400,
                    url=JOB_API + f"/{job_uid}/cancel",
                    json=return_cannot_cancel_program,
                )
                # Job can't be canceled
                # We just fetch the job status again
                httpx_mock.add_response(
                    method="GET",
                    status_code=200,
                    url=JOB_API + f"/{job_uid}",
                    json=return_done_json,
                )
        else:
            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{job_uid}",
                json=return_done_json,
            )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    stmt_done = select(Job).where(Job.status == "DONE")
    stmt_cancelled = select(Job).where(Job.status == "CANCELED")
    stmt_processed = select(func.count(Job.id)).where(
        Job.status.in_(["DONE", "CANCELED"])
    )

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=("DONE", "CANCELED")
        )

        n_processed = (await session.execute(stmt_processed)).scalar()
        assert n_processed == N_JOBS
        job_canceled_id = (await session.execute(stmt_cancelled)).scalars().all()
        for job in job_canceled_id:
            assert job.id in JOB_TIMEOUT_CANCELED_ID
            assert len(job.logs) > 0
            assert "Terminating" in job.logs
            # The mocked cancel response never reports an end_datetime; the
            # worker must still backfill `ended_at` for the canceled job.
            assert job.ended_at is not None
        job_done = (await session.execute(stmt_done)).scalars().all()
        for job in job_done:
            assert job.id not in JOB_TIMEOUT_CANCELED_ID
            assert len(job.logs) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_resume_job_timeout(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test that the scheduler is able to resume
    execution of a job that is supposed to be timedout

    Test rationale:
    - Create 1 dummy jobs with a backend_id and a created_at timestamp 120s ago
    - QPU API is mocked:
        - To return the status of the job as "RUNNING"
        - Accept the job's cancelation request
    - Run scheduler until:
        - All jobs have a "DONE" status in DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Check n (jobs with status "CANCELED") == 1
    - Check "CANCELED" jobs have the right results and non-empty logs
    - Check those jobs have `scheduled_at` set
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 1
    BACKEND_ID = "1"
    # Setting the job's created_at at a time that is already timedout
    JOB_CREATED_AT = NOW - timedelta(seconds=120)
    EXPECTED_JOB_STATUS = "CANCELED"

    conf: Config = build_conf(strategy, QPU_URI)
    # Setting the scheduler's config to a timeout shorter than the job's age
    conf.scheduler.job_polling_timeout_s = 60

    ##################
    ### TEST SETUP ###
    ##################

    # QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    # Initial job status probe
    return_running_json = {
        "data": {
            "uid": BACKEND_ID,
            "batch_id": SLURM_USER_ID,
            "status": "RUNNING",
            "result": None,
            "program_id": QPU_PROGRAM_UID,
            "created_datetime": JOB_CREATED_AT.isoformat(),
            "start_datetime": (JOB_CREATED_AT + timedelta(seconds=1)).isoformat(),
            "end_datetime": None,
        }
    }
    for _ in range(2):
        httpx_mock.add_response(
            method="GET",
            status_code=200,
            url=JOB_API + f"/{BACKEND_ID}",
            json=return_running_json,
        )
    # Job cancellation requests
    return_cancelled_job_status = {
        "data": {
            "uid": BACKEND_ID,
            "batch_id": SLURM_USER_ID,
            "status": "CANCELED",
            "result": None,
            "program_id": QPU_PROGRAM_UID,
            # TODO: CHECK RETURN FIELDS HERE
            "created_datetime": JOB_CREATED_AT.isoformat(),
            "start_datetime": (JOB_CREATED_AT + timedelta(seconds=1)).isoformat(),
            "end_datetime": None,
        }
    }
    httpx_mock.add_response(
        method="PUT",
        status_code=200,
        url=JOB_API + f"/{BACKEND_ID}/cancel",
        json=return_cancelled_job_status,
    )

    # Populate DB with jobs to run
    await utils.create_n_jobs(
        db_session_maker,
        n_jobs=1,
        backend_ids=[BACKEND_ID],
    )

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=(EXPECTED_JOB_STATUS,)
        )

        stmt_all = select(Job).where(Job.status == EXPECTED_JOB_STATUS)
        jobs_done = (await session.execute(stmt_all)).scalars().all()
        assert len(jobs_done) == N_JOBS
        for job in jobs_done:
            assert job.scheduled_at is not None
            assert job.results is None
            assert len(job.logs) > 0
            assert "CANCELED" in job.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_retry_transient_errors(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test that the scheduler is able to process
    a list of jobs when the QPU is up and running
    while handling various network and application
    transient errors

    Test rationale:
    - Create N_JOBS dummy jobs to run
    - QPU API is mocked:
        - For each requests to return a list of RETRYABLE transient errors
          before returning the actual response
        - To return QPU status as "UP"
        - To accept job creation requests
        - To return "RUNNING" and then "DONE" status for each job
    - Run scheduler until:
        - All jobs have a "DONE" status in DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Checks:
        - n (jobs with status "DONE") = N_JOBS
        - jobs have non-empty logs
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 1

    conf: Config = build_conf(strategy, QPU_URI)
    # Setting retr_sleep_s to 0 to speed up testing
    # max_try arbitrarily set to 10, must be more than the number of errors
    # the helper function '_add_transient_errors' adds
    conf.qpu.retry_max = 10
    conf.qpu.retry_sleep_s = 0

    ##################
    ### TEST SETUP ###
    ##################

    def _add_transient_errors(httpx_mock: HTTPXMock, url: str, method: str):
        httpx_mock.add_response(url=url, method=method, status_code=500)
        httpx_mock.add_response(url=url, method=method, status_code=502)
        httpx_mock.add_response(url=url, method=method, status_code=503)
        httpx_mock.add_response(url=url, method=method, status_code=504)
        httpx_mock.add_response(url=url, method=method, status_code=429)
        httpx_mock.add_exception(
            TimeoutException("Server took too long"), url=url, method=method
        )
        httpx_mock.add_exception(NetworkError("Network error"), url=url, method=method)

    # QPU status
    _add_transient_errors(httpx_mock, SYSTEM_OPERATIONAL_API, "GET")
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    for id in range(N_JOBS):
        return_create_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "PENDING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": None,
                "end_datetime": None,
            }
        }
        # Create Job
        _add_transient_errors(httpx_mock, JOB_API, "POST")
        httpx_mock.add_response(
            method="POST", status_code=200, url=JOB_API, json=return_create_json
        )
        return_running_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "RUNNING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": None,
            }
        }
        return_done_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "DONE",
                "result": DUMMY_RESULTS,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }
        # Job running
        local_job_id_url = JOB_API + f"/{id}"
        _add_transient_errors(httpx_mock, local_job_id_url, "GET")
        httpx_mock.add_response(
            method="GET",
            status_code=200,
            url=local_job_id_url,
            json=return_running_json,
        )
        # Job done
        _add_transient_errors(httpx_mock, local_job_id_url, "GET")
        httpx_mock.add_response(
            method="GET", status_code=200, url=local_job_id_url, json=return_done_json
        )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    stmt = select(Job).where(Job.status == "DONE")

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(session, main_task, count=N_JOBS)

        jobs_done = (await session.execute(stmt)).scalars().all()
        assert len(jobs_done) == N_JOBS
        for job in jobs_done:
            assert len(job.logs) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_qpu_api_unreachable(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test scheduler behavior when QPU API is unreachable.

    Expected behavior is that all jobs are set to "ERROR" status
    after retries fail.

    Test rationale:
    - Create a dummy jobs to run
    - QPU API is mocked:
        - To return QPU status as "Down"
    - Run scheduler until:
        - All jobs have a "ERROR" status is DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Checks
        - n(jobs with status "ERROR") = N_JOBS
        - All jobs have non-empty logs and an "ERROR" message
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 1
    EXPECTED_STATUS = "ERROR"

    conf: Config = build_conf(strategy, QPU_URI)

    ##################
    ### TEST SETUP ###
    ##################

    # Mock API down
    httpx_mock.add_exception(ConnectError("Connection refused"), is_reusable=True)

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    stmt = select(Job).where(Job.status == EXPECTED_STATUS)

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=(EXPECTED_STATUS,)
        )

        error_jobs = (await session.execute(stmt)).scalars().all()
        assert len(error_jobs) == N_JOBS
        for job in error_jobs:
            assert len(job.logs) > 0
            assert "ERROR" in job.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_job_creation_client_error(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test scheduler behavior when QPU API fails to create a job

    Expected behavior is that all jobs return as ERROR after the
    request fails after retries.

    Test rationale:
    - Create N_JOBS dummy jobs to run
    - QPU API is mocked:
        - To return QPU status as "UP"
        - Return exceptions when attempting to create a job
    - Run scheduler until:
        - All jobs have a "ERROR" status is DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Checks
        - n(jobs with status "ERROR") = N_JOBS
        - All jobs have non-empty logs and an "ERROR" message
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 3
    EXPECTED_STATUS = "ERROR"

    conf: Config = build_conf(strategy, QPU_URI)

    ##################
    ### TEST SETUP ###
    ##################

    # Mock QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )

    # Mock job creation error
    httpx_mock.add_response(
        status_code=500,
        url=JOB_API,
        method="POST",
        is_reusable=True,
    )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    stmt = select(Job).where(Job.status == EXPECTED_STATUS)

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=(EXPECTED_STATUS,)
        )

        jobs = (await session.execute(stmt)).scalars().all()
        assert len(jobs) == N_JOBS
        for job in jobs:
            assert len(job.logs) > 0
            assert "ERROR" in job.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_job_client_error_timeout(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test scheduler behavior when job timesout due to the requests
    to get the job status failing

    Expected behavior is that all jobs return with an ERROR status

    Test rationale:
    - Configure job timout to non-negative value to avoid
      infinite polling
    - Create N_JOBS dummy jobs to run
    - QPU API is mocked:
        - To return QPU status as "UP"
        - To accept job creation request
        - To return 500 errors when polling job status
        - To return 500 errors when trying to cancel job
          (it's the same backend request in QPU)
    - Run scheduler until:
        - All jobs have an "ERROR" status is DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Check n (jobs with status "ERROR") = N_JOBS
    - Check those jobs have `ended_at` set, even though the job was never
      reported as ended by the QPU: `to_error` must backfill it.
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 1
    EXPECTED_STATUS = "ERROR"

    conf: Config = build_conf(strategy, QPU_URI)
    # Set job_polling_timeout_s to a non-negative value to
    # avoid infinite job status polling
    conf.scheduler.job_polling_timeout_s = 0.5  # <----- IMPORTANT TO THIS TEST

    ##################
    ### TEST SETUP ###
    ##################

    # QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    for id in range(N_JOBS):
        return_create_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "PENDING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": None,
                "end_datetime": None,
            }
        }
        # Create Job
        httpx_mock.add_response(
            method="POST", status_code=200, url=JOB_API, json=return_create_json
        )
        # Unable to poll job status
        httpx_mock.add_response(
            method="GET", url=JOB_API + f"/{id}", status_code=500, is_reusable=True
        )
        # Job cancellation requests
        # Unable to cancel job
        httpx_mock.add_response(
            method="PUT",
            url=JOB_API + f"/{id}/cancel",
            status_code=500,
            is_reusable=True,
        )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    stmt = select(Job).where(Job.status == EXPECTED_STATUS)

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=(EXPECTED_STATUS,)
        )

        jobs = (await session.execute(stmt)).scalars().all()
        assert len(jobs) == N_JOBS
        for job in jobs:
            assert len(job.logs) > 0
            assert "ERROR" in job.logs
            assert "Job execution ended with status 'ERROR'" in job.logs
            assert job.ended_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_job_canceled_by_cancellation_worker(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Test that the scheduler is able to process
    a list of jobs where one of them is canceled by
    the cancellation worker

    Test rationale:
    - Create N_JOBS dummy jobs to run
    - QPU API is mocked:
        - To return QPU status as "UP"
        - To accept job creation requests
        - To return "RUNNING" and then "DONE" status for each job
        - For JOB_ID_CANCELED return "CANCELED" status
    - Run scheduler until:
        - All jobs have a "DONE" or "CANCELED" status in DB
        - Test timeout after utils.JOB_WAIT_TIMEOUT_S
    - Check n (jobs with status "DONE") = N_JOBS-1
    - Check "DONE" jobs have the right results and non-empty logs
    - Check n (jobs with status "CANCELED") = 1
    - Check "CANCELED" job has non-empty logs
    """

    ##################
    ### TEST CONF  ###
    ##################

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    N_JOBS = 10

    JOB_ID_CANCELED = 5

    conf: Config = build_conf(strategy, QPU_URI)

    ##################
    ### TEST SETUP ###
    ##################

    # QPU status
    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    for id in range(N_JOBS):
        return_create_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "PENDING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": None,
                "end_datetime": None,
            }
        }
        # Create Job
        httpx_mock.add_response(
            method="POST", status_code=200, url=JOB_API, json=return_create_json
        )
        return_running_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "RUNNING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": None,
            }
        }

        return_done_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "DONE",
                "result": DUMMY_RESULTS,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }

        return_canceled_json = {
            "data": {
                "uid": id,
                "batch_id": SLURM_USER_ID,
                "status": "CANCELED",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }
        # Job that was canceled by the cancellation worker
        if id == JOB_ID_CANCELED:
            # Job running
            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{id}",
                json=return_running_json,
            )
            # Job was canceled
            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{id}",
                json=return_canceled_json,
            )
            continue
        # Job running normally
        for _ in range(3):
            httpx_mock.add_response(
                method="GET",
                status_code=200,
                url=JOB_API + f"/{id}",
                json=return_running_json,
            )
        # Job done
        httpx_mock.add_response(
            method="GET", status_code=200, url=JOB_API + f"/{id}", json=return_done_json
        )

    # Populate DB with jobs to run
    await utils.create_n_jobs(db_session_maker, N_JOBS)

    ##################
    ### TEST RUN   ###
    ##################

    # RUN SCHEDULER
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    async with db_session_maker() as session:
        await utils.wait_until_jobs_settled(
            session, main_task, count=N_JOBS, statuses=("DONE", "CANCELED")
        )

        stmt_done = select(Job).where(Job.status == "DONE")
        jobs_done = (await session.execute(stmt_done)).scalars().all()
        assert len(jobs_done) == N_JOBS - 1
        for job in jobs_done:
            assert job.results == DUMMY_RESULTS
            assert len(job.logs) > 0

        stmt_canceled = select(Job).where(Job.status == "CANCELED")
        jobs_done = (await session.execute(stmt_canceled)).scalars().all()
        assert len(jobs_done) == 1
        for job in jobs_done:
            assert job.results is None
            assert len(job.logs) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_cancel_does_not_leak_db_commit_task(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    caplog,
):
    """Cancelling the scheduler mid-job must not leave its DB commit task alive.

    A leaked commiter can sit inside an open transaction and keep holding a
    write lock, which blocks any later access to the database.
    """

    caplog.set_level(logging.INFO, logger="warden")

    conf: Config = build_conf(strategy, QPU_URI)

    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    job_json = {
        "data": {
            "uid": 0,
            "batch_id": SLURM_USER_ID,
            "status": "RUNNING",
            "result": None,
            "program_id": QPU_PROGRAM_UID,
            "created_datetime": NOW.isoformat(),
            "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
            "end_datetime": None,
        }
    }
    httpx_mock.add_response(
        method="POST", status_code=200, url=JOB_API, json=job_json, is_reusable=True
    )
    # Job never leaves "RUNNING" so the scheduler is busy when we cancel it
    httpx_mock.add_response(
        method="GET",
        status_code=200,
        url=JOB_API + "/0",
        json=job_json,
        is_reusable=True,
    )

    await utils.create_n_jobs(db_session_maker, 1)

    tasks_before = set(asyncio.all_tasks())
    main_task = asyncio.create_task(run_scheduler(db_engine, conf))

    # Let the scheduler pick the job up and start its DB commit task
    async with db_session_maker() as session:
        await utils.wait_until_scalar_equals(
            session,
            select(func.count(Job.id)).where(Job.status == "RUNNING"),
            1,
            interval=0.01,
        )

    main_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await main_task

    leaked = [
        task
        for task in asyncio.all_tasks() - tasks_before
        if task is not asyncio.current_task() and not task.done()
    ]
    assert not leaked, f"Scheduler leaked tasks: {[t.get_name() for t in leaked]}"


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SchedulerStrategy))
async def test_run_worker_crash_commits_pending_update(
    strategy: SchedulerStrategy,
    db_engine: AsyncEngine,
    db_session_maker: async_sessionmaker,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    """A crashing worker must not take its pending DB update down with it.

    The queue is unbounded, so `put` never yields: the update queued by
    `create_job` is still waiting when the worker raises right after it. If the
    scheduler cancels its DB commit task before draining the queue, that update
    is lost - along with the `backend_id` that resuming the job relies on, which
    would make a later run re-submit the same sequence to the QPU.
    """

    caplog.set_level(logging.INFO, logger="warden")

    conf: Config = build_conf(strategy, QPU_URI)

    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
        is_reusable=True,
    )
    httpx_mock.add_response(
        method="POST",
        status_code=200,
        url=JOB_API,
        json={
            "data": {
                "uid": 0,
                "batch_id": SLURM_USER_ID,
                "status": "RUNNING",
                "result": None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": None,
            }
        },
    )

    # Crash the worker right after job creation, before it can yield to the
    # event loop and let the DB commit task pick the queued update up
    async def crash(*args, **kwargs):
        raise RuntimeError("QPU client exploded")

    monkeypatch.setattr(LocalQPUWorker, "await_job_execution", crash)

    await utils.create_n_jobs(db_session_maker, 1)

    with pytest.raises(RuntimeError, match="QPU client exploded"):
        await run_scheduler(db_engine, conf)

    async with db_session_maker() as session:
        job = (await session.execute(select(Job))).scalar_one()
        assert job.backend_id == "0"
        assert job.status == "RUNNING"


@pytest.mark.asyncio
@pytest.mark.parametrize("final_status", ["DONE", "ERROR"])
async def test_terminal_status_and_closing_log_are_committed_together(
    final_status: str,
    httpx_mock: HTTPXMock,
    caplog,
):
    """A job's terminal status must be queued together with its closing log line.

    One JobUpdate is one transaction, so pushing the status and the closing
    "Job execution ended with status '...'" line separately leaves a window
    where the DB holds a finished job whose logs are truncated. Anything that
    stops polling once the status is terminal - the API, and every test that
    waits on a status then asserts on logs - reads incomplete logs.

    This guards the invariant: keep the closing line in the same update as the
    terminal status, whether the job reaches it through `update_job` (DONE)
    or through `to_error` (ERROR, here triggered by a failing job creation).
    """

    # Enable warden logging for jobs 'logs' field to be populated
    caplog.set_level(logging.INFO, logger="warden")

    def job_json(status: str) -> dict:
        return {
            "data": {
                "uid": 0,
                "batch_id": SLURM_USER_ID,
                "status": status,
                "result": DUMMY_RESULTS if status == "DONE" else None,
                "program_id": QPU_PROGRAM_UID,
                "created_datetime": NOW.isoformat(),
                "start_datetime": (NOW + timedelta(seconds=1)).isoformat(),
                "end_datetime": (NOW + timedelta(seconds=2)).isoformat(),
            }
        }

    httpx_mock.add_response(
        method="GET",
        url=SYSTEM_OPERATIONAL_API,
        json={"data": {"operational_status": "UP"}},
    )
    if final_status == "ERROR":
        # Job creation fails outright -> create_job() catches
        # QPUClientRequestError and calls to_error() directly.
        # is_reusable=True: the QPU client retries on 500s before giving up.
        httpx_mock.add_response(
            method="POST", status_code=500, url=JOB_API, is_reusable=True
        )
    else:
        httpx_mock.add_response(
            method="POST", status_code=200, url=JOB_API, json=job_json("RUNNING")
        )
        httpx_mock.add_response(
            method="GET", status_code=200, url=JOB_API + "/0", json=job_json("RUNNING")
        )
        httpx_mock.add_response(
            method="GET", status_code=200, url=JOB_API + "/0", json=job_json("DONE")
        )

    queue: JobUpdateQueue = JobUpdateQueue()
    worker = LocalQPUWorker(conf=build_conf(SchedulerStrategy.FIFO, QPU_URI))
    await worker.execute_job(queue=queue, nb_run=100, sequence="{}")

    updates = [queue.get_nowait() for _ in range(queue.qsize())]
    first_terminal = next(u for u in updates if u.status in TERMINAL_STATUSES)
    assert (
        f"Job execution ended with status '{final_status}'" in first_terminal.new_logs
    )
