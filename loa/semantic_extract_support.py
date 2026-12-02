"""Compatibility import for semantic_engine.semantic_extract_support."""

import sys

from semantic_engine import semantic_extract_support as _implementation

sys.modules[__name__] = _implementation
