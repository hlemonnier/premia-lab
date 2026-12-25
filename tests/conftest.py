"""Shared setup: ``requests`` is optional, and no test downloads anything."""
import importlib.util
import sys
import types

if importlib.util.find_spec("requests") is None:
    sys.modules["requests"] = types.ModuleType("requests")
