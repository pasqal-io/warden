import logging
import os
import shutil
import subprocess

import pytest
from fastapi import HTTPException

from warden.api.routes.dependencies.auth import munge_identity
from warden.api.utils.munge import (
    MungeCredentialError,
    MungeUnauthorizedError,
    decode_munge,
)


# Skip the munge tests if munge cli is unavailable
# Fails if `--require-munge` is passed to pytest
@pytest.fixture(autouse=True)
def munge_available(request):
    if shutil.which("munge") is None:
        if request.config.getoption("--require-munge"):
            pytest.fail("--require-munge is set but the munge CLI is not reachable")
        pytest.skip("Needs the munge CLI and a running munged")


def mint(*args: str) -> bytes:
    return subprocess.run(
        ["munge", *args], check=True, capture_output=True
    ).stdout.strip()


def test_decode_valid_credential():
    payload, uid = decode_munge(mint("-n"))
    assert (payload, uid) == (b"", os.getuid())


def test_decode_valid_credential_with_payload():
    payload, uid = decode_munge(mint("-s", "PAYLOAD"))
    assert (payload, uid) == (b"PAYLOAD", os.getuid())


def test_decode_credential_restricted_to_another_uid():
    with pytest.raises(MungeUnauthorizedError, match="Unauthorized credential"):
        decode_munge(mint("-n", "--restrict-uid", str(os.getuid() + 1)))


def test_decode_malformed_credential():
    with pytest.raises(MungeCredentialError):
        decode_munge(b"MUNGE:not-a-credential:")


@pytest.mark.asyncio
async def test_unauthorized_credential_gets_dedicated_401_and_is_logged(caplog):
    caplog.set_level(logging.INFO, logger="warden")
    with pytest.raises(HTTPException) as exc:
        await munge_identity(
            mint("-n", "--restrict-uid", str(os.getuid() + 1)).decode()
        )
    assert exc.value.status_code == 401
    assert exc.value.detail == (
        "MUNGE credential is restricted to another user than Warden's"
    )
    assert "Unauthorized credential for client UID" in caplog.text


@pytest.mark.asyncio
async def test_invalid_credential_hides_munge_reason_from_client(caplog):
    caplog.set_level(logging.INFO, logger="warden")
    with pytest.raises(HTTPException) as exc:
        await munge_identity("MUNGE:not-a-credential:")
    assert exc.value.status_code == 401
    assert exc.value.detail == "Invalid MUNGE credential"
    assert "MUNGE credential rejected:" in caplog.text
