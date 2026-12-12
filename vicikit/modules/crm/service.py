"""CrmService: the one object the dashboard, CLI, MCP tools and event handlers all call.

Built from small mixins so each concern stays readable:
``CrmCore`` (presets, contacts, accounts) · ``CrmLeads`` (leads, history, dispositions, pipelines) ·
``CrmDialing`` (callbacks, compliance-gated click-to-dial, screen-pop) · ``CrmEvents`` (bus -> lead history) ·
``CrmReports`` (stats, work queue, health).
"""
from __future__ import annotations

from .dialing import CrmDialing
from .events import CrmEvents
from .leads import CrmLeads
from .reports import CrmReports
from .service_base import CrmCore, CrmError, norm_phone  # noqa: F401


class CrmService(CrmReports, CrmEvents, CrmDialing, CrmLeads, CrmCore):
    pass
