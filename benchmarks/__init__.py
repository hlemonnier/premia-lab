"""Market-level reproducible benchmark suite for Premia Lab.

Synthetic generators are pure NumPy and import with zero optional dependencies.
Public-market loaders and feature builders are resolved lazily so offline
workflows (such as ``examples/quickstart.py``) never require ``requests``.
"""

from __future__ import annotations

import importlib
from typing import Any

from .synthetic import (
    SYNTHETIC_SCENARIOS,
    SyntheticPanel,
    generate_legacy_toy_panel,
    generate_synthetic_scenario,
)

_LAZY_EXPORTS: dict[str, str] = {
    "KF49_SPLITS": ".data_loader",
    "US_EQUITIES_SPLITS": ".data_loader",
    "MarketPanel": ".data_loader",
    "load_ff_factors": ".data_loader",
    "load_kf49_panel": ".data_loader",
    "load_us_equities_panel": ".data_loader",
    "EQUITY_FEATURE_NAMES": ".features",
    "KF49_FEATURE_NAMES": ".features",
    "build_equity_features": ".features",
    "build_kf49_features": ".features",
    "estimate_equity_costs": ".features",
    "estimate_kf49_costs": ".features",
}

__all__ = [
    "KF49_SPLITS",
    "US_EQUITIES_SPLITS",
    "MarketPanel",
    "load_ff_factors",
    "load_kf49_panel",
    "load_us_equities_panel",
    "EQUITY_FEATURE_NAMES",
    "KF49_FEATURE_NAMES",
    "build_equity_features",
    "build_kf49_features",
    "estimate_equity_costs",
    "estimate_kf49_costs",
    "SYNTHETIC_SCENARIOS",
    "SyntheticPanel",
    "generate_legacy_toy_panel",
    "generate_synthetic_scenario",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name], __name__)
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
