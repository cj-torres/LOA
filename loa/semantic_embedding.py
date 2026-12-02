"""Compatibility import for semantic_engine.semantic_embedding."""

import sys

from semantic_engine import semantic_embedding as _implementation

sys.modules[__name__] = _implementation
