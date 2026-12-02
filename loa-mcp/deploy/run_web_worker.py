"""Independent, ordinary-user HTTP worker; permission is retained before dispatch."""

from pathlib import Path
import ctypes
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == "__main__":
    if os.geteuid() == 0:
        raise SystemExit("Use the ordinary user, without sudo.")
    if ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:
        raise SystemExit("Could not set no-new-privileges.")
    from loa.family.app import Family

    app = Family(sys.argv[1], modules=["web"], worker=True)
    try:
        app.adapter("web").execute(sys.argv[2])
    finally:
        app.close()
