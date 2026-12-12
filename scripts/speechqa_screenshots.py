"""Regenerate docs/screenshots/speechqa-*.png: headless Chrome against the dashboard with the speechqa module.

    VICI_SPEECHQA_STATE=/path/to/platform-state .venv/bin/python scripts/speechqa_screenshots.py

The state dir must already hold a seeded demo (``vici -c CFG speechqa seed-demo`` or ``SpeechQA.seed_demo``).
Only synthetic TTS calls and fictional agents appear. Passwords are generated per run and never written to disk.
"""
from __future__ import annotations

import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

from selenium.webdriver.common.by import By

sys.path.insert(0, str(Path(__file__).resolve().parent))
import screenshots as S  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs" / "screenshots"


def main():
    state = os.environ.get("VICI_SPEECHQA_STATE")
    if not state:
        sys.exit("set VICI_SPEECHQA_STATE to a seeded platform state dir")
    work = tempfile.mkdtemp(prefix="sqa-shots-")
    shutil.copytree(state, work + "/platform")                      # never write into the real state while shooting
    from vicikit.dashboard.demo import build_demo
    from vicikit.platform import PlatformContext
    ctx = PlatformContext(state_dir=work + "/platform", modules={"speechqa": {}})
    env = dict(os.environ, VICI_DASH_DEMO_ADMIN_PASS=secrets.token_urlsafe(9), VICI_DASH_DEMO_VIEWER_PASS=secrets.token_urlsafe(9))
    app, mock, _ = build_demo(state_dir=work + "/dash", env=env, analytics=False, seed_history=False, platform=ctx)
    srv, base = S.serve(app)
    S.OUT = OUT
    d = S.driver(1366, 900)
    q = ctx.extensions["speechqa"]
    try:
        S.login(d, base, "demo-admin", env["VICI_DASH_DEMO_ADMIN_PASS"])
        from selenium.webdriver.support.ui import WebDriverWait
        WebDriverWait(d, 10).until(lambda x: "/login" not in x.current_url)
        pages = [("speechqa-01-overview", "/m/speechqa/"), ("speechqa-03-calls", "/m/speechqa/calls?order=worst"),
                 ("speechqa-05-agents", "/m/speechqa/agents"), ("speechqa-07-coaching", "/m/speechqa/coaching"),
                 ("speechqa-08-compliance", "/m/speechqa/compliance"), ("speechqa-09-accuracy", "/m/speechqa/quality"),
                 ("speechqa-10-scorecard", "/m/speechqa/scorecard")]
        bad = q.calls(flagged=True, order="worst", limit=1)
        good = q.calls(order="best", limit=1)
        agent = bad[0]["agent"] if bad else q.agents()[-1]["agent"]
        pages.insert(2, ("speechqa-04-call-flagged", f"/m/speechqa/calls/{bad[0]['call_id']}") if bad else ("speechqa-04-call", f"/m/speechqa/calls/{good[0]['call_id']}"))
        pages.insert(3, ("speechqa-04b-call-good", f"/m/speechqa/calls/{good[0]['call_id']}"))
        pages.insert(6, ("speechqa-06-agent", f"/m/speechqa/agents/{agent}"))
        for name, path in pages:
            d.get(base + path)
            S.shot(d, name)
    finally:
        d.quit()
        srv.shutdown()
        mock.__exit__(None, None, None)


if __name__ == "__main__":
    main()
