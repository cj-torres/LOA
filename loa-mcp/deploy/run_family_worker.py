"""Independent ordinary-user operation worker. Arguments are durable operation IDs."""

from pathlib import Path
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == "__main__":
    from loa.family.app import Family

    if os.geteuid() == 0:
        raise SystemExit("LOA runs as the ordinary user.")
    # Prevent setuid privilege gains by any child utility.
    import ctypes

    if ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:
        raise SystemExit("Could not establish no-new-privileges.")
    app = Family(sys.argv[1], worker=True)
    try:
        app.execute_operation(sys.argv[2])
    finally:
        app.close()
