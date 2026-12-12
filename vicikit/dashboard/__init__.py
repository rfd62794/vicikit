"""vicikit dashboard: a small local web app on top of the backend core.

Pages: live dashboard, dialer settings, strategy (beta), jobs, audit log.
Every change is a *plan* (a diff) that must be confirmed, is checked against
YAML guardrails on the server, and is written to an audit log. All dialer
reads and writes go through ``VicidialBackend`` -- no dialer logic lives here.
"""
from .app import create_app  # noqa: F401
from .settings import DashboardSettings, load_settings  # noqa: F401
