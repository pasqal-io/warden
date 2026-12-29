import pytest

from tests.db_backend_config import build_database_config, config_backend_params
from tests.mock_qpu_api.app import create_app
from warden.lib.config.config import Config


@pytest.fixture(scope="session")
def make_config(tmp_path_factory):
    """Config factory reading config.yaml/.env from an empty dir, so that the
    local ones are ignored. Use it instead of Config(...) in tests."""
    config_dir = tmp_path_factory.mktemp("config")
    return lambda **kwargs: Config(config_dir=config_dir, **kwargs)


def pytest_addoption(parser):
    parser.addoption(
        "--require-munge",
        action="store_true",
        help="Fail the munge tests instead of skipping them when munge is missing.",
    )


@pytest.fixture(scope="session")
def mock_qpu_api_app():
    # Set shot duration to 0 for quick qpu api behavior
    yield create_app()


@pytest.fixture(scope="session", params=config_backend_params())
def db_backend_config(request):
    """Function-scoped DB config for tests."""
    return build_database_config(
        request.param,
    )


@pytest.fixture(scope="session")
def config_db(db_backend_config, make_config):
    yield make_config(database=db_backend_config)
