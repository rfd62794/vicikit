"""Back-compat shim: the mock now lives in ``vicikit.mock.server`` so the
dashboard's demo mode can use it from an installed package."""
from vicikit.mock.server import *  # noqa: F401,F403
from vicikit.mock.server import DEMO_PASS, DEMO_USER, MockServer, MockState, create_app  # noqa: F401
