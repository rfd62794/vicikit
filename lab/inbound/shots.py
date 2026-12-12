#!/usr/bin/env python
"""Headless-Chrome screenshots of the inbound dashboard pages. Logs in with the lab admin account (password read from the
mode-600 credentials file, typed into the field, never printed; the login page itself is not captured)."""
import argparse
import os
import sys
import time
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By

PAGES = [("01-wallboard", "/m/inbound/?window={w}"), ("02-calls", "/m/inbound/calls?window={w}"),
         ("03-ivr-funnel", "/m/inbound/ivr?window={w}"), ("04-agents", "/m/inbound/agents?window={w}"),
         ("05-lab-topology", "/m/inbound/settings")]


def creds(path):
    env = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k] = v
    return env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8190")
    ap.add_argument("--out", default="docs/screenshots/inbound")
    ap.add_argument("--credentials", default="/workspace/inbound-ivr-lab/credentials.env")
    ap.add_argument("--window", default="all")
    ap.add_argument("--prefix", default="")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--extra", nargs="*", default=[], help="name=/path pairs")
    a = ap.parse_args()
    env = creds(a.credentials)
    o = Options()
    for f in ("--headless=new", "--no-sandbox", "--disable-gpu", "--window-size=1440,1000", "--hide-scrollbars"):
        o.add_argument(f)
    d = webdriver.Chrome(options=o)
    try:
        d.get(a.base + "/login")
        d.find_element(By.NAME, "username").send_keys("admin")
        d.find_element(By.NAME, "password").send_keys(env["IVR_DASH_ADMIN_PASS"])
        d.find_element(By.CSS_SELECTOR, "form button, form input[type=submit]").click()
        time.sleep(1)
        Path(a.out).mkdir(parents=True, exist_ok=True)
        pages = PAGES + [tuple(x.split("=", 1)) for x in a.extra]
        for name, path in pages:
            if a.only and not any(name.startswith(x) for x in a.only):
                continue
            d.get(a.base + path.format(w=a.window))
            time.sleep(1.2)
            h = d.execute_script("return Math.max(document.body.scrollHeight, 700)")
            d.set_window_size(1440, min(h + 40, 2400))
            time.sleep(0.3)
            fn = Path(a.out) / f"{a.prefix}{name}.png"
            d.save_screenshot(str(fn))
            print(fn)
    finally:
        d.quit()


if __name__ == "__main__":
    main()
