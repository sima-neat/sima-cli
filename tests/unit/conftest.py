import os

import pytest


@pytest.fixture(autouse=True)
def _portal_environment_is_restored():
    """`cloudex --environment staging` sets USE_STAGING_DEV_PORTAL for its process.

    Under CliRunner that process is the test run, so the variable and the portal
    endpoints it selects are put back after every test rather than leaking into
    the next one.
    """
    before = os.environ.get("USE_STAGING_DEV_PORTAL")
    yield
    if before is None:
        os.environ.pop("USE_STAGING_DEV_PORTAL", None)
    else:
        os.environ["USE_STAGING_DEV_PORTAL"] = before
    from sima_cli.auth import devportal
    devportal.configure_portal_environment()
