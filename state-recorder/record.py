#!/usr/bin/env python3
"""Compatibility entry point for the native LOA state recorder."""

import os
from pathlib import Path
import sys


def main():
    directory = Path(__file__).resolve().parent
    native = directory / "loa-state-recorder"
    if native.is_file():
        os.execv(native, [str(native), *sys.argv[1:]])
    os.execvp("cargo", [
        "cargo", "run", "--quiet", "--release", "--locked",
        "--manifest-path", str(directory / "Cargo.toml"), "--", *sys.argv[1:],
    ])


if __name__ == "__main__":
    main()
