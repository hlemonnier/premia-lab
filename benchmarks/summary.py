"""Condense raw benchmark reports into the JSON published under ``results/``.

``run_benchmarks`` keeps every metric in its raw report. The published file holds the
fields the README tables and figures use, rounded to four decimals, together with the
evaluation protocol and a fingerprint of the input data.
"""

from __future__ import annotations

import math
from typing import Any

FROZEN_MODEL = "premia_v2_full"

# Specifications evaluated before the v0.2 Locked OOS split was first opened.
V02_TRIALS = 14
# Specifications added by the v0.3 study; ``premia_v3_hybrid_risk`` is ``hybrid_pca_k5``.
V03_SPECIFICATIONS = (
    "hybrid_pca_k3",
    "hybrid_pca_k5",
    "premia_v3_impact_aware",
    "premia_v3_full",
    "gp_riccati",
)
V03_TRIALS = V02_TRIALS + len(V03_SPECIFICATIONS)
_V03_POLICIES = frozenset(V03_SPECIFICATIONS) | {"premia_v3_hybrid_risk", "gp_riccati_impact"}

_BASE_COST_FIELDS = (
    "n_days",
    "net_sharpe",
    "gross_sharpe",
    "lo_t_stat",
    "dsr",
    "ann_net_return_pct",
    "ann_vol_pct",
    "ann_cost_bps",
    "max_drawdown_pct",
    "realized_beta",
    "crisis_beta",
    "daily_turnover",
    "mean_gross_exposure",
    "breakeven_cost_mult_static",
    "ff_alpha_ann_pct",
    "ff_alpha_t_nw",
    "forecast_seconds",
    "average_rebalance_ms",
)
_STRESS_COST_FIELDS = (
    "net_sharpe",
    "gross_sharpe",
    "ann_net_return_pct",
    "ann_cost_bps",
    "max_drawdown_pct",
    "realized_beta",
    "daily_turnover",
    "ff_alpha_ann_pct",
    "ff_alpha_t_nw",
)
_SYNTHETIC_FIELDS = (
    "net_sharpe_mean",
    "net_sharpe_std",
    "gross_sharpe_mean",
    "ann_cost_bps_mean",
    "max_drawdown_pct_mean",
    "realized_beta_mean",
    "crisis_beta_mean",
    "daily_turnover_mean",
    "mean_gross_exposure_mean",
)
_BOOTSTRAP_POLICIES = ("premia_v2_eb", "premia_v2_full", "premia_v2_quadratic")
_BOOTSTRAP_FIELDS = ("diff", "ci_low", "ci_high", "p_value_two_sided")
_EQUITY_POLICIES = ("premia_v2_full", "legacy_n0", "rank_ls", "baseline_ols")


def dsr_trials(policy_name: str) -> int:
    """Deflated Sharpe trial count: v0.3 specifications also count each other."""
    return V03_TRIALS if policy_name in _V03_POLICIES else V02_TRIALS


def clean_json(value: Any, digits: int = 4) -> Any:
    """Round floats and replace NaN/inf with ``None`` so the output is valid JSON."""
    if isinstance(value, float):
        return round(value, digits) if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: clean_json(v, digits) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v, digits) for v in value]
    return value


def _pick(source: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: source[k] for k in fields if k in source}


def _allocator_row(stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "calls": int(stats["calls"]),
        "fallbacks": int(stats["fallbacks"]),
        "mean_iters": round(float(stats["mean_iters"]), 2),
    }


def _year_range(start: str, end: str) -> str:
    return start[:4] if start[:4] == end[:4] else f"{start[:4]}-{end[:4]}"


def _split_years(panel: dict[str, Any]) -> dict[str, str]:
    splits = panel["splits"]
    last_warmup_year = str(int(splits["dev"][0][:4]) - 1)
    years = {"warmup": _year_range(panel["input_date_range"][0], last_warmup_year)}
    for name, key in (("dev", "dev"), ("val", "val"), ("locked_oos", "oos")):
        years[name] = _year_range(*splits[key])
    return years


def _compact_real_panel(panel: dict[str, Any]) -> dict[str, Any]:
    # Allocator counters cover the whole backtest, so every split of a run repeats them.
    allocator = {
        policy: _allocator_row(next(iter(by_split.values()))["allocator"])
        for policy, by_split in panel["runs"].get("1x", {}).items()
        if by_split and "allocator" in next(iter(by_split.values()))
    }
    equity = panel["monthly_equity_1x"]
    return {
        **_pick(panel, ("panel", "input_date_range", "n_assets", "cost_bps_stats", "data")),
        "survivorship_bias": panel["metadata"].get("survivorship_bias"),
        "allocator_summary_1x": allocator,
        "runs": {
            cost: {
                policy: {
                    split: _pick(m, _BASE_COST_FIELDS if cost == "1x" else _STRESS_COST_FIELDS)
                    for split, m in by_split.items()
                }
                for policy, by_split in runs.items()
            }
            for cost, runs in panel["runs"].items()
        },
        "paired_bootstrap_vs_ref": {
            key: {
                split: _pick(stats, _BOOTSTRAP_FIELDS)
                for split, stats in by_split.items()
                if split in ("dev_val", "oos", "all")
            }
            for key, by_split in panel["paired_bootstrap_vs_ref"].items()
            if key.split("_vs_")[0] in _BOOTSTRAP_POLICIES
        },
        "monthly_equity_1x": {
            "dates": equity["dates"],
            "series": _pick(equity["series"], _EQUITY_POLICIES),
        },
    }


def _compact_synthetic(suite: dict[str, Any]) -> dict[str, Any]:
    scenarios: dict[str, Any] = {}
    for name, scenario in suite["scenarios"].items():
        policies: dict[str, Any] = {}
        for policy, row in scenario["policies"].items():
            policies[policy] = _pick(row, _SYNTHETIC_FIELDS)
            counters = [seed["allocator"] for seed in row["per_seed"] if "allocator" in seed]
            if counters:
                policies[policy]["allocator_calls"] = sum(int(c["calls"]) for c in counters)
                policies[policy]["allocator_fallbacks"] = sum(
                    int(c["fallbacks"]) for c in counters
                )
        scenarios[name] = {**scenario, "policies": policies}
    return {**suite, "scenarios": scenarios}


def compact_report(report: dict[str, Any]) -> dict[str, Any]:
    """Return the published form of a raw ``run_benchmarks`` report."""
    raw = report["results"]
    protocol: dict[str, Any] = {
        "model_frozen_before_first_oos_evaluation": True,
        "n_trials_dsr": report["n_trials_dsr"],
    }
    if report["n_trials_dsr"] == V02_TRIALS:
        protocol["n_trials_breakdown"] = (
            "10 Phase 2B ablations/baselines + 4 Phase 2C GP calibration specs (Dev+Val only)"
        )
    results: dict[str, Any] = {}
    for name in ("kf49", "us_equities"):
        if name in raw:
            protocol[f"{name}_splits"] = _split_years(raw[name])
            results[name] = _compact_real_panel(raw[name])
    if "synthetic" in raw:
        results["synthetic"] = _compact_synthetic(raw["synthetic"])
    if "legacy_toy" in raw:
        results["legacy_toy"] = raw["legacy_toy"]
    return clean_json(
        {
            "schema_version": 2,
            "frozen_model": FROZEN_MODEL,
            "evaluation_protocol": protocol,
            "results": results,
        }
    )
