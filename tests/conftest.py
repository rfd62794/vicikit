import os
import shutil

import pytest

from vicikit.mock.server import DEMO_PASS, DEMO_USER, MockServer


@pytest.fixture(scope="session")
def mock():
    with MockServer() as srv:
        yield srv


@pytest.fixture
def server(mock):
    """Fresh mock data for every test."""
    mock.state.reset()
    return mock


@pytest.fixture
def api(server):
    from vicikit.api import ApiBackend
    b = ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest")
    yield b
    b.close()


def _chrome_available():
    try:
        import selenium  # noqa: F401
    except ImportError:
        return False
    return bool(shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
                or os.environ.get("VICI_CHROME_BINARY"))


CHROME = _chrome_available()
skip_no_chrome = pytest.mark.skipif(not CHROME, reason="Chrome/Chromium + selenium not installed; Selenium tests skipped")


@pytest.fixture(scope="session")
def _web_session_backend(mock, tmp_path_factory):
    if not CHROME:
        pytest.skip("Chrome/Chromium + selenium not installed")
    from vicikit.web import SeleniumBackend
    b = SeleniumBackend(mock.url, DEMO_USER, DEMO_PASS, headless=True, timeout=8, retries=1,
                        artifacts_dir=str(tmp_path_factory.mktemp("artifacts")),
                        chrome_binary=os.environ.get("VICI_CHROME_BINARY"))
    yield b
    b.close()


@pytest.fixture
def web(server, _web_session_backend):
    return _web_session_backend
