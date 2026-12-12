"""Moved to vicikit.core.service (one service layer shared by web, CLI, jobs and MCP)."""
import sys as _sys

from ..core import service as _m

_sys.modules[__name__] = _m
