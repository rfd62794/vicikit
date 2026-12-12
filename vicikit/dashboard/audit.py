"""Moved to vicikit.core.audit (one service layer shared by web, CLI, jobs and MCP)."""
import sys as _sys

from ..core import audit as _m

_sys.modules[__name__] = _m
