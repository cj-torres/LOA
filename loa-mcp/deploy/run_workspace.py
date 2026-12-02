"""Stable installed launcher: family tools plus retained personal aliases."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == "__main__":
    from loa.cli import main

    sys.argv.insert(1, "serve")
    sys.argv.append("--compatibility")
    main()
