"""Screenshots of the industry presets pages -> docs/screenshots/industries-*.png (headless Chrome, synthetic data only).

    .venv/bin/python scripts/screenshots_industries.py
"""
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
    from vicikit.dashboard.demo import build_demo
    from vicikit.platform import PlatformContext

    OUT.mkdir(parents=True, exist_ok=True)
    state = tempfile.mkdtemp(prefix="vicikit-ishots-")
    ctx = PlatformContext(state_dir=Path(state) / "platform", strict=True, modules={"industries": {}})
    env = dict(os.environ, VICI_DASH_DEMO_ADMIN_PASS=secrets.token_urlsafe(9), VICI_DASH_DEMO_VIEWER_PASS=secrets.token_urlsafe(9))
    app, mock, _ = build_demo(state_dir=state, env=env, analytics=False, platform=ctx)
    srv, base = serve(app)
    d = driver()
    try:
        login(d, base, "demo-admin", env["VICI_DASH_DEMO_ADMIN_PASS"])
        for path, name in (("/m/industries/", "industries-01-presets"), ("/m/industries/solar", "industries-02-solar")):
            d.get(base + path)
            shot(d, name)
    finally:
        d.quit()
        srv.shutdown()
        mock.__exit__(None, None, None)


if __name__ == "__main__":
    main()
