"""vicikit platform core: one admin system, many modules.

* ``events``    - the shared call-event schema (``vicikit.event/1``)
* ``bus``       - pub/sub + durable multi-process event log + synchronous gates (compliance hooks)
* ``manifest``  - ``ModuleManifest`` / ``NavItem`` / ``ToolSpec``: the module plugin contract
* ``registry``  - discovery and wiring into the dashboard, MCP server and CLI
* ``warehouse`` - shared Parquet + DuckDB analytics store
* ``context``   - ``PlatformContext`` handed to every module hook

See docs/ARCHITECTURE.md.
"""
from .bus import Decision, EventBus, EventLog  # noqa: F401
from .context import PlatformContext  # noqa: F401
from .events import SCHEMA, TYPES, Event, call_id  # noqa: F401
from .manifest import ModuleManifest, NavItem, ToolSpec  # noqa: F401
from .registry import ModuleRegistry, available  # noqa: F401
from .warehouse import Warehouse  # noqa: F401
