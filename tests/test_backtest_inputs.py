"""Public backtest entry point. Invalid inputs must never produce a scored ledger."""

from __future__ import annotations

import numpy as np
import pytest

from premia_lab import PremiaPolicy
from premia_lab.backtest import run_backtest


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("start_day", -1),
        ("start_day", 1.5),
        ("end_day", 6.5),
        ("aum", np.nan),
        ("impact_coeff", np.inf),
        ("quad_impact", np.nan),
        ("cost_multiplier", np.inf),
        ("market_returns", np.array([0.0] * 6 + [np.nan, 0.0])),
    ],
)
def test_invalid_replay_inputs_are_named_before_scoring(field: str, value: object) -> None:
    rng = np.random.default_rng(42)
    options = {"start_day": 2, field: value}
    with pytest.raises(ValueError, match=field):
        run_backtest(
            rng.normal(0.0, 0.01, (8, 6)),
            rng.normal(size=(8, 6, 2)),
            np.full(6, 0.0005),
            PremiaPolicy.from_preset("premia_v2_full"),
            **options,
        )


def test_truncated_replay_ignores_benchmark_data_after_its_end() -> None:
    market = np.array([0.0] * 7 + [np.nan])
    result = run_backtest(
        np.zeros((8, 6)),
        np.zeros((8, 6, 2)),
        np.zeros(6),
        PremiaPolicy.from_preset("premia_v2_full"),
        start_day=np.int64(2),
        end_day=np.int64(7),
        market_returns=market,
    )
    assert np.isfinite(result.market_returns).all()
