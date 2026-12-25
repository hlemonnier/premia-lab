"""Fabricated market panel shared by the test files."""
from __future__ import annotations

import datetime as dt

import numpy as np


def stub_panel(name: str, *, ohlcv: bool, seed: int = 7):
    """One-factor returns over 330 days and 6 names, with split dates and optional OHLCV."""
    from benchmarks.data_loader import MarketPanel

    rng = np.random.default_rng(seed)
    days = [dt.date(2020, 1, 1) + dt.timedelta(days=i) for i in range(330)]
    dates = np.array([d.isoformat() for d in days], dtype="U10")
    T, N = len(days), 6
    market = rng.normal(3e-4, 0.010, T)
    returns = np.outer(market, 1.0 + 0.2 * rng.standard_normal(N)) + rng.normal(0, 0.01, (T, N))
    bounds = {"dev": (260, 274), "val": (275, 289), "oos": (290, 329)}
    bounds |= {"dev_val": (260, 289), "all": (260, 329)}
    extra = {}
    if ohlcv:
        close = 100.0 * np.cumprod(1.0 + returns, axis=0)
        extra = {
            "high": 1.01 * close,
            "low": 0.99 * close,
            "close": close,
            "adj_close": close,
            "volume": np.exp(rng.normal(15.0, 0.5, (T, N))),
        }
    return MarketPanel(
        name=name,
        dates=dates,
        tickers=[f"S{i}" for i in range(N)],
        returns=returns,
        factors={"Mkt-RF": market, "SMB": rng.normal(0.0, 0.005, T)},
        rf=np.full(T, 1e-4),
        market_returns=returns.mean(axis=1),
        splits={k: (str(dates[a]), str(dates[b])) for k, (a, b) in bounds.items()},
        **extra,
    )
