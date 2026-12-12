"""``python -m vicikit.modules.inbound serve [--config X.yaml] [--credentials F]`` - the bridge process (run in the pod)."""
from __future__ import annotations

import argparse
import asyncio
import logging

from ...config import load_config
from ...platform import PlatformContext
from .runtime import InboundRuntime, load_credentials


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vicikit.modules.inbound")
    ap.add_argument("cmd", choices=["serve"])
    ap.add_argument("--config", required=True)
    ap.add_argument("--credentials", default="/workspace/inbound-ivr-lab/credentials.env")
    ap.add_argument("--no-login", action="store_true", help="do not log the simulated agents into the queues")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(a.config)
    ctx = PlatformContext.from_config(cfg, cached=False)
    rt = InboundRuntime(ctx, env=load_credentials(a.credentials))
    asyncio.run(rt.serve(login=not a.no_login))


if __name__ == "__main__":
    main()
