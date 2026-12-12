"""Reassigned Numbers Database (RND) clients.

The real FCC RND answers one question: *has this number been permanently
disconnected since date X?* -> ``yes`` / ``no`` / ``no_data``. A caller that
asks (with X = the date it got consent) and gets ``no`` has a safe harbor if
the number turns out to be reassigned anyway; a ``yes`` means the consent
belonged to a previous subscriber.

The lab ONLY ships :class:`MockRnd` (synthetic disconnect dates in the
compliance store). :class:`RealRndAdapter` documents the shape of a real
integration and refuses to run: it needs an FCC RND account and a paid
subscription, which are out of scope for the lab.
"""
from __future__ import annotations

from typing import Optional, Protocol

from .store import ComplianceStore


class RndClient(Protocol):
    name: str

    def query(self, phone: str, as_of: str) -> str:   # yes | no | no_data
        ...


class MockRnd:
    name = "mock-rnd"

    def __init__(self, store: ComplianceStore, *, known_npas: Optional[set] = None):
        self.store = store
        self.known_npas = known_npas

    def query(self, phone: str, as_of: str) -> str:
        if self.known_npas is not None and phone[:3] not in self.known_npas:
            return "no_data"
        d = self.store.rnd_disconnect(phone)
        if d is None:
            return "no"
        return "yes" if d >= as_of[:10] else "no"


class RealRndAdapter:   # pragma: no cover - deliberately not implemented in the lab
    name = "fcc-rnd"

    def __init__(self, *_, **__):
        raise NotImplementedError("Real RND queries need an FCC RND account/subscription; the lab uses MockRnd only.")

    def query(self, phone: str, as_of: str) -> str:
        raise NotImplementedError
