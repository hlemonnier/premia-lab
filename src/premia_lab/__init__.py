"""premia_lab: causal cross-sectional risk-premia estimation & convex portfolio allocation."""
from __future__ import annotations

from .allocator import allocate_portfolio
from .config import PremiaConfig, make_preset
from .policy import ForecastResult, PremiaPolicy

__all__ = [
    "ForecastResult",
    "PremiaConfig",
    "PremiaPolicy",
    "allocate_portfolio",
    "make_preset",
]
