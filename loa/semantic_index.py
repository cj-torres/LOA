"""Compatibility import for semantic_engine.semantic_index."""

import sys

from semantic_engine import semantic_index as _implementation

sys.modules[__name__] = _implementation
