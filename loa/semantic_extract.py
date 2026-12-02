"""Compatibility import for semantic_engine.semantic_extract."""

import sys

from semantic_engine import semantic_extract as _implementation

sys.modules[__name__] = _implementation
