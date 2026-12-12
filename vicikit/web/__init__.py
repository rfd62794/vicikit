"""Selenium backend for VICIdial installs without API access.

Import is lazy-safe: ``selenium`` is only required when this backend is used.
"""
from .backend import SeleniumBackend
from .profile import load_profile

__all__ = ["SeleniumBackend", "load_profile"]
