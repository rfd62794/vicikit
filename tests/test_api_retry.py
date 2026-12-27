"""Retry policy of ApiBackend._get: reads retry, writes are never replayed once sent."""
from __future__ import annotations

import pytest
import requests
from urllib3.exceptions import NewConnectionError, ProtocolError

from vicikit.api import ApiBackend
from vicikit.api import backend as api_backend
from vicikit.errors import TransportError, WriteOutcomeUnknown
from vicikit.models import Lead


class _Resp:
    status_code = 200

    def __init__(self, text):
        self.text = text


class FlakySession:
    """Raises the queued exceptions in order, then answers ``ok_text``. Records each call."""

    def __init__(self, failures, ok_text="SUCCESS: add_lead LEAD HAS BEEN ADDED - 5550101|101|777|1"):
        self.failures = list(failures)
        self.ok_text = ok_text
        self.calls = []

    def get(self, url, params=None, **kw):
        self.calls.append(dict(params or {}))
        if self.failures:
            raise self.failures.pop(0)
        return _Resp(self.ok_text)

    post = get


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(api_backend.time, "sleep", lambda s: None)


def _backend(session, retries=2):
    return ApiBackend("http://127.0.0.1:8099", "u", "p", retries=retries, session=session)


def _refused():
    inner = NewConnectionError(None, "Failed to establish a new connection: [Errno 111] Connection refused")
    return requests.ConnectionError(inner)


def _lead():
    return Lead(phone_number="3125550101", list_id="101", first_name="Synth", last_name="Lead")


def test_write_read_timeout_is_not_retried():
    s = FlakySession([requests.ReadTimeout("read timed out")])
    with pytest.raises(WriteOutcomeUnknown) as ei:
        _backend(s).add_lead(_lead())
    assert len(s.calls) == 1, "a write that may have reached the server must not be replayed"
    assert ei.value.function == "add_lead"
    assert isinstance(ei.value, TransportError)       # existing TransportError handlers still catch it


def test_write_dropped_connection_is_not_retried():
    s = FlakySession([requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))])
    with pytest.raises(WriteOutcomeUnknown):
        _backend(s).agent("external_dial", "1000", value="3125550101", phone_code="1", search="YES")
    assert len(s.calls) == 1


def test_write_connect_timeout_is_retried():
    s = FlakySession([requests.ConnectTimeout("connect timed out")])
    r = _backend(s).add_lead(_lead())
    assert r.ok and len(s.calls) == 2


def test_write_connection_refused_is_retried():
    s = FlakySession([_refused(), _refused()])
    assert _backend(s).add_lead(_lead()).ok
    assert len(s.calls) == 3


def test_read_timeout_on_read_is_retried():
    s = FlakySession([requests.ReadTimeout("slow")], ok_text="VERSION: 2.14-969a|BUILD: 251102-1|DATE: x|EPOCH: 1")
    _backend(s).version()
    assert len(s.calls) == 2


@pytest.mark.parametrize("exc", [requests.ReadTimeout, requests.exceptions.ChunkedEncodingError])
def test_unknown_write_outcome_carries_no_credentials(exc, caplog):
    """The two fixes together: no replay, and the requests exception (it quotes the URL and body) is not chained."""
    s = FlakySession([exc("lost at /vicidial/non_agent_api.php?user=u&pass=s3cret-pw")])
    b = ApiBackend("http://127.0.0.1:8099", "u", "s3cret-pw", session=s)
    with caplog.at_level("DEBUG"), pytest.raises(WriteOutcomeUnknown) as ei:
        b.add_lead(_lead())
    assert len(s.calls) == 1
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    assert "s3cret-pw" not in str(ei.value) + caplog.text


def test_retries_are_capped():
    s = FlakySession([requests.ReadTimeout("slow")] * 5, ok_text="VERSION: x")
    with pytest.raises(TransportError) as ei:
        _backend(s, retries=2).version()
    assert not isinstance(ei.value, WriteOutcomeUnknown)
    assert len(s.calls) == 3


@pytest.mark.parametrize("fn", ["call_status_stats", "agent_stats_export"])
def test_the_api_collectors_reports_are_reads(fn):
    s = FlakySession([requests.ReadTimeout("slow")], ok_text="x")
    _backend(s).non_agent(fn)
    assert len(s.calls) == 2


def test_unknown_function_counts_as_write():
    s = FlakySession([requests.ReadTimeout("slow")])
    with pytest.raises(WriteOutcomeUnknown):
        _backend(s).non_agent("some_future_function", value="x")
    assert len(s.calls) == 1


def test_never_sent_classifier():
    assert api_backend._never_sent(requests.ConnectTimeout())
    assert api_backend._never_sent(_refused())
    assert not api_backend._never_sent(requests.ReadTimeout())
    assert not api_backend._never_sent(requests.ConnectionError("Connection aborted."))


# ---------------------------------------------------------------- Selenium ui_step
class _Sess:
    retries = 2

    def capture(self, label):
        return {}


class _Step:
    """Stand-in backend: each call fails with a retryable error until ``fail`` runs out."""

    def __init__(self, fail):
        self.session = _Sess()
        self.fail = fail
        self.calls = 0

    def _run(self):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            from vicikit.web.session import RETRYABLE
            exc = RETRYABLE[0] if RETRYABLE else None
            if exc is None:
                pytest.skip("selenium not installed")
            raise exc("transient")
        return "ok"


def _ui_steps():
    from vicikit.web.session import ui_step

    class B(_Step):
        @ui_step("update_list", retry=lambda a, kw: not kw.get("reset_list"))
        def update_list(self, list_id, reset_list=False):
            return self._run()
    return B


def test_ui_step_retries_plain_update(monkeypatch):
    from vicikit.web import session as sess_mod
    monkeypatch.setattr(sess_mod.time, "sleep", lambda s: None)
    b = _ui_steps()(fail=1)
    assert b.update_list("150") == "ok" and b.calls == 2


def test_ui_step_does_not_replay_one_shot(monkeypatch):
    from vicikit.errors import UiError
    from vicikit.web import session as sess_mod
    monkeypatch.setattr(sess_mod.time, "sleep", lambda s: None)
    b = _ui_steps()(fail=1)
    with pytest.raises(UiError):
        b.update_list("150", reset_list=True)
    assert b.calls == 1


@pytest.mark.parametrize("reset,sent", [(False, 2), (True, 1)])
def test_router_does_not_replay_one_shot_after_a_session_error(reset, sent):
    """Chrome puts "(Session info: ...)" in its timeouts, which reads like an expired login."""
    from types import SimpleNamespace as N
    from vicikit.errors import UiError
    from vicikit.logins import RoutedBackend
    from vicikit.web.session import ui_step
    calls, recycled = [], []

    class Ui:
        session = N(retries=0, capture=lambda label: [])

        @ui_step("update_list", retry=lambda a, kw: not kw.get("reset_list"))
        def update_list(self, lid, reset_list=False):
            calls.append(lid)
            raise UiError("timeout: page load (Session info: chrome=131.0)")

    router = RoutedBackend(N(backend=lambda spec, kind=None: Ui(), recycle=recycled.append))
    with pytest.raises(UiError):
        router._call(N(name="a", ui_fallback=True, backend="selenium"), "update_list", "",
                     lambda b: b.update_list("150", reset_list=reset))
    assert len(calls) == sent and len(recycled) == 1


def _tls_error(cls, *args):
    from urllib3.exceptions import MaxRetryError, SSLError
    cause = SSLError(cls(*args))
    return requests.exceptions.SSLError(MaxRetryError(None, "/vicidial/non_agent_api.php?pass=s3cret-pw", cause))


def test_tls_failures_on_a_write():
    """ssl.SSLError.reason is a string. It used to be followed as if it were an exception."""
    import ssl
    other = ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")
    other.reason = "WRONG_VERSION_NUMBER"
    s = FlakySession([_tls_error(lambda: other)])
    with pytest.raises(WriteOutcomeUnknown) as ei:
        _backend(s).add_lead(_lead())
    assert len(s.calls) == 1 and ei.value.__context__ is None            # no URL, so no password, in the traceback
    bad_cert = _tls_error(ssl.SSLCertVerificationError, 1, "certificate verify failed: self-signed certificate")
    assert api_backend._never_sent(bad_cert)                              # refused before the request went out


def test_never_sent_ignores_an_unrelated_earlier_error():
    try:
        try:
            raise _refused()
        except requests.ConnectionError:
            raise requests.ConnectionError("Connection aborted.")
    except requests.ConnectionError as e:
        assert not api_backend._never_sent(e)
