"""One screenshot of the integrated build -> docs/screenshots/integrated-01-modules.png (all five modules in one dashboard).

    .venv/bin/python scripts/screenshots_integrated.py
Synthetic data only, localhost. Passwords are generated per run and never written to disk."""
from __future__ import annotations

import os
import secrets
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from screenshots import OUT, driver, login, serve, shot  # noqa: E402


def main():
    from vicikit.core.actor import Actor
    from vicikit.dashboard.demo import build_demo
    from vicikit.platform import PlatformContext

    OUT.mkdir(parents=True, exist_ok=True)
    state = tempfile.mkdtemp(prefix="vicikit-ishots-")
    mods = {"compliance": {}, "industries": {}, "inbound": {"recordings_dir": str(Path(state) / "rec")},
            "speechqa": {"audio_dir": str(Path(state) / "audio")}, "crm": {"catch_up": False}}
    ctx = PlatformContext(state_dir=Path(state) / "platform", strict=True, modules=mods)
    crm = ctx.extensions["crm"]
    crm.seed_synthetic(Actor(name="demo", role="admin", kind="cli"), "solar", 60, seed=5)
    env = dict(os.environ, VICI_DASH_DEMO_ADMIN_PASS=secrets.token_urlsafe(9), VICI_DASH_DEMO_VIEWER_PASS=secrets.token_urlsafe(9))
    app, mock, _ = build_demo(state_dir=state, env=env, analytics=False, platform=ctx)
    srv, base = serve(app)
    d = driver()
    try:
        login(d, base, "demo-admin", env["VICI_DASH_DEMO_ADMIN_PASS"])
        import time
        for _ in range(40):
            if "/login" not in d.current_url:
                break
            time.sleep(0.25)
        d.get(base + "/m/crm/")
        shot(d, "integrated-01-modules")
    finally:
        d.quit()
        srv.shutdown()
        mock.__exit__(None, None, None)


if __name__ == "__main__":
    main()
