"""Compatibility import for semantic_engine.semantic_ingest."""

import sys

from semantic_engine import semantic_ingest as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main(prog="loa-semantic"))

sys.modules[__name__] = _implementation
