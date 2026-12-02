"""Compatibility import for semantic_engine.semantic_config."""

import sys

from semantic_engine import semantic_config as _implementation

sys.modules[__name__] = _implementation
