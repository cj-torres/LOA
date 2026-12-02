"""Compatibility import for semantic_engine.semantic_pdf."""

import sys

from semantic_engine import semantic_pdf as _implementation

sys.modules[__name__] = _implementation
