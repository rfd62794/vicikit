"""vicikit - backend-agnostic VICIdial automation.

    from vicikit import connect
    with connect("config/acme.yaml") as vici:
        vici.set_dial_level("TESTCAMP", 2.5)
"""
from .backend import VicidialBackend
from .config import ClientConfig, load_config, make_backend
from .errors import ApiError, ConfigError, NotSupported, TransportError, UiError, VicidialError
from .models import (AgentStatus, BulkResult, CallLogEntry, Campaign, HopperEntry, Lead, LeadSearchResult,
                     ListInfo, OpResult, Recording)

__version__ = "0.5.0"


def connect(config_path, backend=None) -> VicidialBackend:
    """Load a client YAML and return a ready backend (use as a context manager)."""
    return make_backend(load_config(config_path), backend)


__all__ = [n for n in dir() if not n.startswith("_")]
