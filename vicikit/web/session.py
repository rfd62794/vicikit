"""WebDriver session wrapper: driver creation, auth, waits, retries, artifacts.

Page objects use this instead of raw WebDriver calls so the waiting/retry/
screenshot behaviour is consistent everywhere.
"""
from __future__ import annotations

import base64
import functools
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from ..errors import UiError
from ..redact import redact

log = logging.getLogger(__name__)

try:  # selenium is optional until this backend is used
    from selenium import webdriver
    from selenium.common.exceptions import (NoAlertPresentException, NoSuchElementException,
                                            StaleElementReferenceException, TimeoutException,
                                            WebDriverException)
    from selenium.webdriver.common.by import By
    from selenium.webdriver.remote.webelement import WebElement
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import Select, WebDriverWait
    HAVE_SELENIUM = True
except ImportError:  # pragma: no cover
    HAVE_SELENIUM = False
    WebElement = object  # type: ignore

RETRYABLE = ((TimeoutException, StaleElementReferenceException, NoSuchElementException)
             if HAVE_SELENIUM else ())

_PREFIX = {"css": "css selector", "xpath": "xpath", "name": "name", "id": "id",
           "link": "partial link text", "tag": "tag name"}


def _same_number(a: str, b: str) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return False


def _canon(header: str, cols: Dict[str, str]) -> str:
    """Upper-case + collapse whitespace; map "USER  SHOW ID  INFO" to "USER"
    when only a known label's prefix matches."""
    h = re.sub(r"\s+", " ", header or "").strip().upper()
    if h in cols:
        return h
    for k in sorted(cols, key=len, reverse=True):
        if h.startswith(k + " "):
            return k
    return h


def parse_text_table(text: str, columns: Dict[str, str], must_have_any: Sequence[str] = (),
                     min_matches: int = 2) -> List[Dict[str, str]]:
    """Parse the first ASCII pipe table whose header matches ``columns``."""
    cols = {k.upper(): v for k, v in columns.items()}
    lines = text.splitlines()
    for i, line in enumerate(lines):
        st = line.strip()
        if not st.startswith("|"):
            continue
        hdr = [_canon(c, cols) for c in st.strip("|").split("|")]
        if sum(1 for h in hdr if h in cols) < min_matches:
            continue
        if must_have_any and not any(h in [m.upper() for m in must_have_any] for h in hdr):
            continue
        out = []
        for row in lines[i + 1:]:
            r = row.strip()
            if r.startswith("+"):
                if out:
                    break
                continue
            if not r.startswith("|"):
                break
            cells = [c.strip() for c in r.strip("|").split("|")]
            rec = {cols.get(h, h.lower().replace(" ", "_")): v for h, v in zip(hdr, cells) if h}
            if any(rec.values()):
                out.append(rec)
        return out
    return []


def parse_locator(sel: str, **fmt) -> Tuple[str, str]:
    """``"name:phone"`` -> (By.NAME, "phone"). No prefix means CSS."""
    if fmt:
        sel = sel.format(**fmt)
    m = re.match(r"^(css|xpath|name|id|link|tag):(.*)$", sel, re.S)
    if m:
        return _PREFIX[m.group(1)], m.group(2).strip()
    return "css selector", sel


class WebSession:
    def __init__(self, base_url: str, user: str, password: str, profile: Dict, *,
                 headless: bool = True, timeout: float = 15, retries: int = 2,
                 artifacts_dir: str = "artifacts", browser: str = "chrome",
                 chrome_binary: Optional[str] = None, driver=None, window_size: str = "1400,1000",
                 page_load_timeout: float = 60):
        if not HAVE_SELENIUM:
            raise UiError("selenium is not installed: pip install 'vicikit[selenium]'")
        self.base_url = base_url.rstrip("/") + "/"
        self.user = user
        self.password = password
        self.profile = profile
        self.timeout = timeout
        self.retries = retries
        self.artifacts_dir = Path(artifacts_dir)
        self._owns_driver = driver is None
        self.driver = driver or self._make_driver(browser, headless, chrome_binary, window_size)
        self.driver.set_page_load_timeout(page_load_timeout)
        self._authed = False

    # ------------------------------------------------------------- driver
    @staticmethod
    def _make_driver(browser: str, headless: bool, binary: Optional[str], window_size: str):
        if browser == "firefox":
            opts = webdriver.FirefoxOptions()
            if headless:
                opts.add_argument("-headless")
            return webdriver.Firefox(options=opts)
        opts = webdriver.ChromeOptions()
        if headless:
            opts.add_argument("--headless=new")
        for a in ("--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", f"--window-size={window_size}"):
            opts.add_argument(a)
        if binary:
            opts.binary_location = binary
        return webdriver.Chrome(options=opts)

    def close(self):
        if self._owns_driver and self.driver:
            try:
                self.driver.quit()
            except Exception:  # pragma: no cover
                pass
        self.driver = None

    # --------------------------------------------------------------- auth
    def url(self, path: str, **fmt) -> str:
        if fmt:
            path = path.format(**{k: quote(str(v), safe="") for k, v in fmt.items()})
        return urljoin(self.base_url, path.lstrip("/"))

    def ensure_login(self):
        if self._authed:
            return
        cfg = self.profile.get("login", {})
        strategy = cfg.get("strategy", "basic_header")
        if strategy == "basic_header":
            token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            try:
                self.driver.execute_cdp_cmd("Network.enable", {})
                self.driver.execute_cdp_cmd("Network.setExtraHTTPHeaders",
                                            {"headers": {"Authorization": f"Basic {token}"}})
            except (AttributeError, WebDriverException) as e:
                raise UiError(f"basic_header login needs Chrome/Chromium (CDP): {e}")
            self.driver.get(self.url(cfg.get("check_url", "/vicidial/admin.php")))
        elif strategy == "url_credentials":
            parts = urlsplit(self.url(cfg.get("check_url", "/vicidial/admin.php")))
            netloc = f"{quote(self.user, safe='')}:{quote(self.password, safe='')}@{parts.netloc}"
            failure = None
            try:
                self.driver.get(urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment)))
            except WebDriverException as e:
                failure = redact(f"url_credentials login failed: {e.msg}", [self.password])
            if failure:      # outside the except block: the driver error quotes the URL with the password
                raise UiError(failure)
        elif strategy == "form":
            f = cfg["form"]
            self.driver.get(self.url(f["url"]))
            self.find(f["user"]).send_keys(self.user)
            self.find(f["password"]).send_keys(self.password)
            self.find(f["submit"]).click()
        else:
            raise UiError(f"unknown login strategy: {strategy}")
        marker = cfg.get("logged_in_marker")
        if marker:
            try:
                self.wait_for(marker)
            except TimeoutException:
                raise UiError("login failed or unexpected landing page", self.capture("login"))
        self._authed = True

    # ------------------------------------------------------------ finding
    def wait_for(self, sel: str, timeout: Optional[float] = None, visible: bool = False, **fmt) -> "WebElement":
        by, val = parse_locator(sel, **fmt)
        cond = EC.visibility_of_element_located if visible else EC.presence_of_element_located
        return WebDriverWait(self.driver, timeout or self.timeout).until(cond((by, val)))

    def find(self, sel: str, root=None, **fmt) -> "WebElement":
        by, val = parse_locator(sel, **fmt)
        return (root or self.driver).find_element(by, val)

    def find_all(self, sel: str, root=None, **fmt) -> List["WebElement"]:
        by, val = parse_locator(sel, **fmt)
        return (root or self.driver).find_elements(by, val)

    def exists(self, sel: str, **fmt) -> bool:
        return bool(self.find_all(sel, **fmt))

    def open(self, path: str, ready: Optional[str] = None, **fmt):
        self.ensure_login()
        self.driver.get(self.url(path, **fmt))
        if ready:
            self.wait_for(ready)

    def page_text(self) -> str:
        try:
            return self.driver.find_element(By.TAG_NAME, "body").text
        except NoSuchElementException:
            return self.driver.page_source

    # ------------------------------------------------------------- fields
    @staticmethod
    def set_value(el: "WebElement", value) -> None:
        tag = el.tag_name.lower()
        typ = (el.get_attribute("type") or "").lower()
        value = "" if value is None else str(value)
        if tag == "select":
            s = Select(el)
            try:
                s.select_by_value(value)
            except NoSuchElementException:
                try:
                    s.select_by_visible_text(value)
                except NoSuchElementException:
                    opts = [o.get_attribute("value") for o in s.options]
                    # numeric selects (auto_dial_level "3" vs option "3.0")
                    num = next((o for o in opts if _same_number(o, value)), None)
                    if num is not None:
                        s.select_by_value(num)
                        return
                    raise UiError(f"option '{value}' not in <select name={el.get_attribute('name')}> {opts}")
        elif typ in ("checkbox", "radio"):
            want = value.upper() in ("Y", "YES", "1", "TRUE", "ON")
            if el.is_selected() != want:
                el.click()
        else:
            el.clear()
            if value:
                el.send_keys(value)

    @staticmethod
    def get_value(el: "WebElement") -> str:
        tag = el.tag_name.lower()
        if tag == "select":
            sel = Select(el).all_selected_options
            return sel[0].get_attribute("value") if sel else ""
        if tag in ("input", "textarea"):
            typ = (el.get_attribute("type") or "").lower()
            if typ in ("checkbox", "radio"):
                return "Y" if el.is_selected() else "N"
            return el.get_attribute("value") or ""
        return el.text.strip()

    def submit_form_of(self, field_el: "WebElement", submit_sel):
        """Click the submit button inside the form that owns ``field_el``.

        VICIdial screens often carry several forms (and several submit buttons
        per form: the stock campaign page has an "ADD" dial-status button
        before the real SUBMIT), so scoping matters. ``submit_sel`` may be a
        list, tried in order; a selector starting with ``xpath:./`` is
        evaluated relative to the field itself (e.g. the button next to it).
        """
        try:
            form = field_el.find_element(By.XPATH, "./ancestor::form[1]")
        except NoSuchElementException:
            form = None
        sels = [submit_sel] if isinstance(submit_sel, str) else list(submit_sel or [])
        btns = []
        for sel in sels:
            if sel.startswith("xpath:./"):
                btns = self.find_all(sel, root=field_el)
            else:
                # Only fall back to a page-wide search when the field has no form;
                # otherwise we could click another form's button.
                btns = self.find_all(sel, root=form) if form is not None else self.find_all(sel)
            if btns:
                break
        if btns:
            self.click_and_wait(btns[0])
        elif form is not None:
            old = self.driver.find_element(By.TAG_NAME, "html")
            form.submit()
            self._wait_stale(old, "form submit")
        else:
            raise UiError("no submit button found", self.capture("submit"))

    def click_and_wait(self, el: "WebElement", accept_alert: bool = False) -> None:
        """Click something that navigates, then wait until the old page is gone.

        Without this, result checks can read the *previous* page (a classic
        flaky-Selenium bug). ``accept_alert`` handles JS confirm() dialogs.
        """
        old = self.driver.find_element(By.TAG_NAME, "html")
        el.click()
        if accept_alert:
            self.accept_alert()
        self._wait_stale(old, "navigation")

    def _wait_stale(self, old_el, what: str) -> None:
        try:
            WebDriverWait(self.driver, self.timeout).until(EC.staleness_of(old_el))
        except TimeoutException:
            raise UiError(f"{what}: page did not change (client-side validation or blocked submit?)",
                          self.capture(what.replace(" ", "_")))
        try:
            WebDriverWait(self.driver, self.timeout).until(
                lambda d: d.execute_script("return document.readyState") == "complete")
        except TimeoutException:  # pragma: no cover
            pass

    def accept_alert(self, timeout: float = 3) -> Optional[str]:
        try:
            WebDriverWait(self.driver, timeout).until(EC.alert_is_present())
            a = self.driver.switch_to.alert
            text = a.text
            a.accept()
            return text
        except (TimeoutException, NoAlertPresentException):
            return None

    # -------------------------------------------------------------- tables
    def read_table(self, columns: Dict[str, str], table_sel: str = "auto",
                   must_have_any: Sequence[str] = (), min_matches: int = 2) -> List[Dict[str, str]]:
        """Read an HTML table into dicts keyed by model field names.

        ``columns`` maps upper-cased header text to field names. With
        ``table_sel="auto"`` the best-matching innermost table is used.
        """
        cols = {k.upper(): v for k, v in columns.items()}
        if table_sel == "ascii":
            return self.read_text_table(columns, must_have_any, min_matches)
        if table_sel and table_sel != "auto":
            tables = self.find_all(table_sel)
        else:
            tables = self.driver.find_elements(By.XPATH, "//table[not(.//table)]")
        best, best_score, best_hdr = None, 0, []
        for t in tables:
            rows = t.find_elements(By.XPATH, ".//tr")
            if not rows:
                continue
            hdr = [_canon(c.text, cols) for c in rows[0].find_elements(By.XPATH, "./th|./td")]
            score = sum(1 for h in hdr if h in cols)
            if must_have_any and not any(h in [m.upper() for m in must_have_any] for h in hdr):
                continue
            if score > best_score:
                best, best_score, best_hdr = t, score, hdr
        if best is None or best_score < min_matches:
            return []
        out = []
        for r in best.find_elements(By.XPATH, ".//tr")[1:]:
            cells = r.find_elements(By.XPATH, "./td|./th")
            if not cells:
                continue
            rec = {}
            for h, c in zip(best_hdr, cells):
                key = cols.get(h, h.lower().replace(" ", "_"))
                link = c.find_elements(By.TAG_NAME, "a")
                rec[key] = c.text.strip()
                if link and key in ("location",):
                    rec[key] = link[0].get_attribute("href") or rec[key]
            if any(v for v in rec.values()):
                out.append(rec)
        return out

    def read_text_table(self, columns: Dict[str, str], must_have_any: Sequence[str] = (),
                        min_matches: int = 2) -> List[Dict[str, str]]:
        """Read an ASCII "+----+ | A | B |" table from the page text.

        Stock VICIdial renders several screens this way inside <pre>: the
        hopper list (AST_VICIDIAL_hopperlist.php) and the real-time agent grid
        (realtime_report.php / AST_timeonVDADall.php).
        """
        return parse_text_table(self.page_text(), columns, must_have_any, min_matches)

    # ----------------------------------------------------------- artifacts
    def capture(self, label: str) -> List[str]:
        """Save screenshot + HTML for post-mortem; returns the paths."""
        paths = []
        if not self.driver:
            return paths
        try:
            self.artifacts_dir.mkdir(parents=True, exist_ok=True)
            stem = self.artifacts_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{re.sub(r'[^A-Za-z0-9_-]', '_', label)}"
            png, html = f"{stem}.png", f"{stem}.html"
            self.driver.save_screenshot(png)
            paths.append(png)
            Path(html).write_text(self.driver.page_source, encoding="utf-8")
            paths.append(html)
        except Exception as e:  # pragma: no cover - best effort
            log.warning("artifact capture failed: %s", e)
        return paths

    def check_errors(self, label: str, success_text: str = "", ok_patterns: Sequence[str] = (),
                     error_patterns: Optional[Sequence[str]] = None) -> str:
        """Raise UiError if the page shows a configured error pattern.

        ``ok_patterns``: texts that mean "nothing to do" (e.g. DNC number
        already present) and so suppress the error check, mirroring how the
        API backend treats ALREADY EXISTS as idempotent success.
        """
        text = self.page_text()
        if any(p in text for p in ok_patterns):
            return text
        for pat in (error_patterns if error_patterns is not None else self.profile.get("error_patterns", [])):
            if re.search(re.escape(pat), text):
                line = next((l for l in text.splitlines() if pat in l), pat)
                raise UiError(f"{label}: page reported '{line.strip()}'", self.capture(label))
        if success_text and success_text.lower() not in text.lower():
            raise UiError(f"{label}: expected confirmation text '{success_text}' not found",
                          self.capture(label))
        return text


def ui_step(label: str, retry=True):
    """Decorator for backend methods: retries transient Selenium errors with
    backoff, and on final failure captures artifacts and raises UiError.

    Use ``retry=False`` for non-idempotent steps (e.g. adding a lead) so a
    half-finished attempt is never repeated. ``retry`` may also be a callable
    ``(args, kwargs) -> bool`` for steps that are idempotent only for some
    arguments (an update that also fires a one-shot action such as a list reset).
    """
    def deco(fn: Callable):
        @functools.wraps(fn)
        def wrapper(self, *a, **kw):
            sess: WebSession = self.session
            may_retry = retry(a, kw) if callable(retry) else retry
            attempts = (sess.retries + 1) if may_retry else 1
            last = None
            for i in range(1, attempts + 1):
                try:
                    return fn(self, *a, **kw)
                except UiError as e:
                    e.repeatable = e.repeatable and bool(may_retry)
                    raise
                except RETRYABLE + ((WebDriverException,) if HAVE_SELENIUM else ()) as e:
                    last = e
                    log.warning("%s attempt %s/%s failed: %s", label, i, attempts, e.__class__.__name__)
                    if i < attempts:
                        time.sleep(0.5 * i)
            raise UiError(f"{label} failed after {attempts} attempt(s): {last.__class__.__name__}: "
                          f"{getattr(last, 'msg', '') or last}", sess.capture(label), repeatable=bool(may_retry))
        return wrapper
    return deco
