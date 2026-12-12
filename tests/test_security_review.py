"""Regressions for the automated security review: credential leaks in errors/logs, and campaign-scope checks on
downloads and write handlers."""
from __future__ import annotations

import json
import logging
import re
import traceback
import zipfile
from urllib.parse import quote, quote_plus

import pytest
import requests

pytest.importorskip("flask")

from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
from vicikit.api import ApiBackend
from vicikit.core.actor import Actor
from vicikit.dashboard import create_app, load_settings
from vicikit.dashboard.demo import seed_demo
from vicikit.errors import ApiError, TransportError, UiError
from vicikit.mock.server import DEMO_PASS, DEMO_USER
from vicikit.modules.compliance import MODULE
from vicikit.modules.compliance.service import get_service
from vicikit.platform import PlatformContext

PW = "s3cr et&pw/1"
FORMS = (PW, quote(PW, safe=""), quote_plus(PW), "s3cr")


# --------------------------------------------------------------- 1. credentials never leave the transport
def chain_text(exc) -> str:
    """Everything a log, an audit record or a debugger would show for this exception."""
    out, seen, todo = ["".join(traceback.format_exception(type(exc), exc, exc.__traceback__))], set(), [exc]
    while todo:
        e = todo.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        out += [str(e), repr(e), str(getattr(e, "raw", "")), str(getattr(e, "details", ""))]
        req = getattr(e, "request", None)
        if req is not None:
            out += [str(req.url), str(req.body)]
        todo += [e.__cause__, e.__context__]
    return "\n".join(out)


def assert_clean(text: str):
    for f in FORMS:
        assert f not in text, f"credential form {f!r} leaked:\n{text}"


class Resp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status


class FakeSession:
    def __init__(self, reply):
        self.reply, self.verbs = reply, []

    def _do(self, verb, url, payload):
        self.verbs.append(verb)
        if isinstance(self.reply, Exception):
            raise self.reply
        return Resp(self.reply)

    def get(self, url, params=None, **kw):
        return self._do("GET", url, params)

    def post(self, url, data=None, **kw):
        return self._do("POST", url, data)

    def close(self):
        pass


@pytest.mark.parametrize("verb", ["GET", "POST"])
def test_connection_error_carries_no_credentials(verb, caplog):
    caplog.set_level(logging.DEBUG)
    b = ApiBackend("http://127.0.0.1:9", "6666", PW, method=verb, retries=0, timeout=2)
    with pytest.raises(TransportError) as ei:
        b.add_user("101", PW, "Name", 1, "AGENTS")
    assert_clean(chain_text(ei.value) + caplog.text)


@pytest.mark.parametrize("cls", [requests.exceptions.ChunkedEncodingError, requests.exceptions.TooManyRedirects])
def test_other_request_errors_are_redacted_transport_errors(cls):
    boom = cls(f"failed at /agc/api.php?user=6666&pass={quote_plus(PW)}&agent_pass={quote_plus(PW)}")
    b = ApiBackend("http://x.invalid", "6666", PW, session=FakeSession(boom))
    with pytest.raises(TransportError) as ei:
        b.pause_agent("101")
    assert_clean(chain_text(ei.value))


def test_url_userinfo_is_redacted():
    b = ApiBackend(f"http://admin:{quote(PW, safe='')}@127.0.0.1:9", "6666", "other-password", retries=0, timeout=2)
    with pytest.raises(TransportError) as ei:
        b.campaigns()
    assert_clean(chain_text(ei.value))


def test_server_echo_of_the_password_is_redacted(caplog):
    """Real VICIdial answers ``ERROR: Invalid Username/Password: |user|pass|reason|``."""
    caplog.set_level(logging.DEBUG)
    b = ApiBackend("http://x.invalid", "6666", PW, session=FakeSession(f"ERROR: Invalid Username/Password: |6666|{PW}|BAD|"))
    with pytest.raises(ApiError) as ei:
        b.campaigns()
    assert_clean(chain_text(ei.value) + caplog.text)
    assert "Invalid Username/Password" in str(ei.value)


def test_credentials_go_by_post_by_default(server):
    s = FakeSession("VERSION: 2.14|BUILD: 1")
    ApiBackend("http://x.invalid", "6666", PW, session=s).version()
    assert s.verbs == ["POST"]
    assert ApiBackend(server.url, DEMO_USER, DEMO_PASS).campaigns()


def test_selenium_url_credentials_error_is_redacted():
    pytest.importorskip("selenium")
    from selenium.common.exceptions import WebDriverException
    from vicikit.web.session import WebSession

    class Driver:
        def get(self, url):
            raise WebDriverException(f"unknown error: net::ERR_CONNECTION_REFUSED at {url}")

    s = WebSession.__new__(WebSession)
    s.user, s.password, s.base_url, s._authed = "6666", PW, "http://x.invalid/", False
    s.profile, s.driver = {"login": {"strategy": "url_credentials"}}, Driver()
    with pytest.raises(UiError) as ei:
        s.ensure_login()
    assert_clean(chain_text(ei.value))


# --------------------------------------------------------------- 2 + 3. campaign scope
SALES_ENV = dict(ENV, VICI_DASH_DEMO_SALES_PASS="sales-pw-test")


@pytest.fixture
def ctx(tmp_path):
    c = PlatformContext(state_dir=tmp_path / "p", strict=True,
                        modules={"compliance": {"sellers": {"SIMSALES": "sales_co", "INSURE": "other_co"}},
                                 "crm": {"catch_up": False}, "speechqa": {"engine": "script"}})
    get_service(c)
    return c


@pytest.fixture
def web(server, ctx, tmp_path):
    seed_demo(server.state.db)
    st = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), st, state_dir=str(tmp_path),
                     env=SALES_ENV, testing=True, platform=ctx)

    def client(user):
        c = app.test_client()
        c.tok = login(c, user, SALES_ENV[f"VICI_DASH_{user.replace('-', '_').upper()}_PASS"])
        c.send = lambda url, **data: c.post(url, data={"csrf_token": c.tok, **data})
        return c
    return client


def built_pack(client, ctx, **data):
    before = set(get_service(ctx).packs_dir.glob("*.zip"))
    r = client.send("/m/compliance/audit", mask="1", **data)
    assert r.status_code == 302, r.get_data(as_text=True)[:400]
    new = set(get_service(ctx).packs_dir.glob("*.zip")) - before
    return new.pop()


def download(client, path):
    return client.get(f"/m/compliance/audit/{path.stem}.zip")


def test_audit_download_requires_admin_and_campaign_scope(web, ctx):
    s = get_service(ctx)
    s.consent("3055550104", event="revoke", seller="sales_co")
    s.consent("3055550105", event="revoke", seller="other_co")
    everything = s.audit_pack(name="all-campaigns", actor="web:demo-admin")
    theirs = s.audit_pack(name="theirs", campaign="INSURE", actor="web:demo-admin")
    admin, sales, viewer = web("demo-admin"), web("demo-sales"), web("demo-viewer")
    from pathlib import Path
    everything, theirs = Path(everything["zip"]), Path(theirs["zip"])

    assert download(viewer, everything).status_code == 403
    assert download(sales, everything).status_code == 403
    assert download(sales, theirs).status_code == 403
    assert download(admin, everything).status_code == 200
    listing = sales.get("/m/compliance/audit").get_data(as_text=True)
    assert "all-campaigns.zip" not in listing and "theirs.zip" not in listing

    assert sales.send("/m/compliance/audit", mask="1").status_code == 403           # must name a campaign
    assert sales.send("/m/compliance/audit", mask="1", campaign="INSURE").status_code == 403
    mine = built_pack(sales, ctx, campaign="SIMSALES")
    assert download(sales, mine).status_code == 200
    z = zipfile.ZipFile(mine)
    man = json.loads(z.read("manifest.json"))
    assert man["campaign"] == "SIMSALES" and man["created_by"] == "web:demo-sales"
    ledger = z.read("consent_ledger.csv").decode()
    assert "sales_co" in ledger and "other_co" not in ledger
    assert "other_co" not in z.read("revocation_sla.csv").decode()


def test_scoped_admin_cannot_write_outside_scope(web, ctx):
    s = get_service(ctx)
    sales = web("demo-sales")
    for scope in ("*", "other_co", ""):
        assert sales.send("/m/compliance/lists", do="internal_dnc", phone="3055550142", scope=scope).status_code == 403
    assert s.store.internal_dnc_rows() == []
    assert sales.send("/m/compliance/lists", do="internal_dnc", phone="3055550142", scope="sales_co").status_code == 302
    assert [r["scope"] for r in s.store.internal_dnc_rows()] == ["sales_co"]
    assert sales.send("/m/compliance/lists", do="seed", leads="100").status_code == 403
    for c in ("INSURE", ""):
        assert sales.send("/m/compliance/abandon", campaign=c, drop30="0").status_code == 403
        assert sales.send("/m/compliance/abandon", do="simulate", campaign=c, limit="5").status_code == 403
    assert "INSURE" not in s.plane.abandon._manual
    assert sales.send("/m/compliance/abandon", campaign="SIMSALES", drop30="1").status_code == 302
    for seller in ("other_co", ""):
        r = sales.send("/m/compliance/consent", phone="3055550104", event="revoke", seller=seller)
        assert r.status_code == 403
    assert s.store.consent_events() == []
    assert sales.send("/m/compliance/consent", phone="3055550104", event="revoke", seller="sales_co").status_code == 302

    admin = web("demo-admin")
    assert admin.send("/m/compliance/lists", do="internal_dnc", phone="3055550143", scope="*").status_code == 302


def test_mcp_tools_enforce_scope(ctx, tmp_path):
    tools = {t.name: t.fn for t in MODULE.mcp_tools(ctx)}
    scoped = Actor("sales", role="admin", kind="mcp", campaigns=["SIMSALES"])
    src = tmp_path / "l.csv"
    src.write_text("phone_number\n3055550104\n")
    for call in (lambda: tools["add_internal_dnc"](scoped, "3055550142"),
                 lambda: tools["add_internal_dnc"](scoped, "3055550142", scope="other_co"),
                 lambda: tools["record_revocation"](scoped, "3055550142", seller="other_co"),
                 lambda: tools["audit_pack"](scoped),
                 lambda: tools["report"](scoped),
                 lambda: tools["scrub_list"](scoped, str(src), "")):
        with pytest.raises(PermissionError):
            call()
    assert tools["add_internal_dnc"](scoped, "3055550142", scope="sales_co")["preview"]
    assert tools["audit_pack"](scoped, campaign="SIMSALES")["pack"]


def test_crm_writes_stay_inside_scope(ctx):
    crm = ctx.extensions["crm"]
    boss = Actor("rob", role="admin", kind="cli")
    scoped = Actor("sales", role="admin", kind="web", campaigns=["SIMSALES"])

    def mk(actor, campaign, phone):
        return crm.create_lead(actor, campaign=campaign, contact=dict(first_name="A", last_name="B", phones=[phone]))

    other = mk(boss, "INSURE", "3125550101")
    mine = mk(scoped, "SIMSALES", "3125550102")
    cb = crm.schedule_callback(boss, other["id"], crm.now() + 3600)
    n = crm.store.counts()
    for call in (lambda: mk(scoped, "INSURE", "3125550103"), lambda: mk(scoped, None, "3125550104"),
                 lambda: crm.update_lead(scoped, mine["id"], campaign="INSURE"),
                 lambda: crm.complete_callback(scoped, cb["id"]),
                 lambda: crm.cancel_callback(scoped, cb["id"])):
        with pytest.raises(PermissionError):
            call()
    assert crm.store.counts() == n
    assert crm.callback(cb["id"])["status"] == "pending" and crm.lead(mine["id"])["campaign"] == "SIMSALES"


def test_speech_qa_recordings_are_campaign_scoped(web, ctx, tmp_path):
    from vicikit.modules.speechqa import engine as eng
    q = eng.get(ctx)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    with q.store.tx() as db:
        for cid, camp in (("sim:MINE", "SIMSALES"), ("sim:THEIRS", "INSURE")):
            db.execute("INSERT INTO qa_calls(call_id, campaign_id, audio_path, agent, started_at, duration, score, passed, "
                       "auto_failed, card_json, transcript_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (cid, camp, str(wav), "a1", "2026-12-01T10:00:00", 1, 90, 1, 0, "{}", '{"utterances": []}'))
    sales = web("demo-sales")
    assert sales.get("/m/speechqa/audio/sim:THEIRS").status_code == 404
    assert sales.get("/m/speechqa/calls/sim:THEIRS").status_code == 404
    assert sales.get("/m/speechqa/audio/sim:MINE").status_code == 200
    listing = sales.get("/m/speechqa/calls").get_data(as_text=True)
    assert "sim:MINE" in listing and "sim:THEIRS" not in listing
    assert web("demo-admin").get("/m/speechqa/audio/sim:THEIRS").status_code == 200
