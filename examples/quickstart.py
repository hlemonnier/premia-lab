"""Offline quickstart: end-to-end causal backtest of Premia v2 on synthetic data.

Runs with pure NumPy + SciPy (zero network calls, zero scikit-learn).
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(REPO_ROOT / "src"), str(REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from benchmarks.synthetic import generate_synthetic_scenario  # noqa: E402

from premia_lab import PremiaPolicy  # noqa: E402
from premia_lab.backtest import run_backtest  # noqa: E402
from premia_lab.metrics import summarize_backtest  # noqa: E402


def main() -> None:
    panel = generate_synthetic_scenario(
        "stationary_linear_factor",
        days=1260,
        stocks=80,
        seed=20260101,
    )
    policy = PremiaPolicy.from_preset("premia_v2_full")
    result = run_backtest(
        panel.returns,
        panel.characteristics,
        panel.costs,
        policy,
        start_day=252,
        market_returns=panel.market_returns,
        policy_name="premia_v2_full",
    )
    summary = summarize_backtest(result)
    alloc = result.metadata.get("allocator", {})

    print("Premia Lab — Offline Quickstart (stationary_linear_factor, 1260d x 80 stocks)")
    print(
        f"  Net Sharpe       : {summary['net_sharpe']:+.3f} "
        f"(Gross: {summary['gross_sharpe']:+.3f})"
    )
    print(
        f"  Realized Beta    : {summary['realized_beta']:+.4f} "
        f"(Crisis: {summary['crisis_beta']:+.4f})"
    )
    print(f"  Max Drawdown     : {summary['max_drawdown_pct']:.2f}%")
    print(f"  Daily Turnover   : {summary['daily_turnover']:.4f}")
    print(f"  Annual Fee Drag  : {summary['ann_cost_bps']:.1f} bps/yr")
    print(
        f"  Allocator Status : {alloc.get('calls', 0)} solves, "
        f"{alloc.get('fallbacks', 0)} fallbacks "
        f"(mean {alloc.get('mean_iters', 0.0):.2f} iters, {result.average_rebalance_ms:.2f} ms/day)"
    )


if __name__ == "__main__":
    main()
