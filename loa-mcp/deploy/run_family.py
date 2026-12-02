"""Isolated Python package-path launcher for the LOA family."""

from pathlib import Path
import argparse
import asyncio
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == "__main__":
    from loa.family import PROFILES
    from loa.family.app import serve

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", required=True)
    p.add_argument("--module", action="append")
    p.add_argument(
        "--profile", choices=PROFILES, default="desktop"
    )
    p.add_argument("--compatibility", action="store_true")
    p.add_argument("--system-proxy", action="store_true")
    a = p.parse_args()
    modules = a.module or PROFILES[a.profile]
    asyncio.run(serve(a.config, modules, a.compatibility, a.system_proxy))
