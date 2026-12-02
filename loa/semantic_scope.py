"""Compatibility import for semantic_engine.semantic_scope."""

import sys

from semantic_engine import semantic_scope as _implementation

sys.modules[__name__] = _implementation
