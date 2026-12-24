"""Reproducible benchmark runner with strict Dev/Val vs Locked OOS split enforcement.

Default behavior evaluates ONLY ``dev_val`` (plus synthetic stress scenarios),
physically excluding Locked OOS rows from all policy inputs. Passing
``--split oos`` or ``--split all`` requires an explicit ``--allow-oos`` guard.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(SRC_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from benchmarks.baselines import (  # noqa: E402
    EqualWeightMarketBaseline,
    RankLongShortBaseline,
    RidgeDiagBaseline,
    make_legacy_n0_baseline,
)
from benchmarks.data_loader import (  # noqa: E402
    MarketPanel,
    describe_provenance,
    load_kf49_panel,
    load_us_equities_panel,
    panel_data_record,
)
from benchmarks.features import (  # noqa: E402
    build_equity_features,
    build_kf49_features,
    estimate_equity_costs,
    estimate_kf49_costs,
)
from benchmarks.summary import compact_report  # noqa: E402
from benchmarks.synthetic import (  # noqa: E402
    SYNTHETIC_SCENARIOS,
    generate_legacy_toy_panel,
    generate_synthetic_scenario,
)
from premia_lab import PremiaPolicy, make_preset  # noqa: E402
from premia_lab.backtest import run_backtest, slice_result  # noqa: E402
from premia_lab.metrics import paired_sharpe_bootstrap, summarize_backtest  # noqa: E402


def _policy_factories(
    include_v2: bool = True, include_legacy: bool = True
) -> dict[str, Callable[[], Any]]:
    """Build ordered registry of available policy factories."""
    factories: dict[str, Callable[[], Any]] = {
        "equal_weight": EqualWeightMarketBaseline,
        "rank_ls": RankLongShortBaseline,
        "ridge_diag": RidgeDiagBaseline,
    }
    if include_legacy:
        try:
            make_legacy_n0_baseline()
        except ImportError as exc:
            raise SystemExit(
                f"legacy_n0 is unavailable ({exc}). Install the 'legacy' extra, or pass "
                "--no-legacy to leave it out of the results."
            ) from exc
        factories["legacy_n0"] = make_legacy_n0_baseline

    if include_v2:
        v2_presets = (
            "baseline_ols",
            "premia_v2_base",
            "premia_v2_eb",
            "premia_v2_full",
            "premia_v2_with_residuals",
            "premia_v2_quadratic",
        )
        for preset_name in v2_presets:
            factories[preset_name] = lambda p=preset_name: PremiaPolicy.from_preset(p)
        factories["premia_v2_no_condvol"] = lambda: PremiaPolicy(
            make_preset("premia_v2_full", conditional_vol_scaling=False)
        )
        factories["premia_v2_no_beta_shrink"] = lambda: PremiaPolicy(
            make_preset("premia_v2_full", beta_shrinkage=False)
        )
    return factories


def _align_factors(
    panel: MarketPanel, scored_indices: np.ndarray
) -> tuple[dict[str, np.ndarray], np.ndarray]:
    facs = {k: v[scored_indices] for k, v in panel.factors.items()}
    rf = panel.rf[scored_indices]
    return facs, rf


def _sample_monthly_equity(
    dates: np.ndarray,
    net_returns: np.ndarray,
    *,
    month_step: int = 1,
) -> tuple[list[str], list[float]]:
    """Resample cumulative equity curve to month-end dates for plot_results."""
    eq = np.cumprod(1.0 + np.asarray(net_returns, dtype=np.float64))
    d_str = [str(d) for d in dates]
    me = [0] + [i for i in range(len(d_str) - 1) if d_str[i][:7] != d_str[i + 1][:7]]
    if month_step > 1:
        me = me[::month_step]
    if me[-1] != len(d_str) - 1:
        me.append(len(d_str) - 1)
    return [d_str[i] for i in me], [round(float(eq[i]), 4) for i in me]


def _run_real_policy_all_costs(
    panel_name: str,
    split: str,
    pname: str,
    cost_multipliers: tuple[float, ...],
    n_trials: int,
    include_legacy: bool,
) -> tuple[str, dict[str, dict[str, Any]], Optional[np.ndarray], Optional[np.ndarray]]:
    """Worker: run one policy across all cost multipliers, computing forecast once."""
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")

    if panel_name == "us_equities":
        panel = load_us_equities_panel()
        characteristics = build_equity_features(panel)
        costs = estimate_equity_costs(panel)
    elif panel_name == "kf49_industries":
        panel = load_kf49_panel()
        characteristics = build_kf49_features(panel)
        costs = estimate_kf49_costs(panel)
    else:
        raise ValueError(f"Unknown panel_name {panel_name!r}")

    end_idx = panel.end_index_for_split(split)
    dev_start_idx = int(np.searchsorted(panel.dates, panel.splits["dev"][0], side="left"))
    start_day = max(252, dev_start_idx - 1)
    if split == "dev_val":
        sub_splits: tuple[str, ...] = ("dev", "val", "dev_val")
    elif split == "oos":
        sub_splits = ("oos",)
    elif split == "all":
        sub_splits = ("dev", "val", "dev_val", "oos", "all")
    else:
        sub_splits = (split,)

    factories = _policy_factories(include_v2=True, include_legacy=include_legacy)
    policy = factories[pname]()

    pre_fc = None
    pre_fc_s = 0.0
    if pname != "legacy_n0" and hasattr(policy, "forecast") and callable(policy.forecast):
        if hasattr(policy, "reset") and callable(policy.reset):
            policy.reset()
        t0 = time.perf_counter()
        pre_fc = policy.forecast(panel.returns[:end_idx], characteristics[:end_idx])
        pre_fc_s = time.perf_counter() - t0

    by_cm: dict[str, dict[str, Any]] = {}
    net_1x: Optional[np.ndarray] = None
    dates_1x: Optional[np.ndarray] = None

    for cm in cost_multipliers:
        if pname == "equal_weight" and cm != 1.0:
            continue
        cm_key = f"{cm:g}x"
        p_inst = factories[pname]() if pname == "legacy_n0" else policy
        res = run_backtest(
            returns=panel.returns,
            characteristics=characteristics,
            costs=costs,
            policy=p_inst,
            start_day=start_day,
            end_day=end_idx,
            cost_multiplier=cm,
            dates=panel.dates,
            policy_name=pname,
            market_returns=panel.market_returns,
            precomputed_forecast=pre_fc,
            precomputed_forecast_seconds=pre_fc_s,
        )
        if cm == 1.0:
            net_1x = res.net_returns.copy()
            dates_1x = res.scored_dates.copy() if res.scored_dates is not None else None

        split_metrics: dict[str, Any] = {}
        for sp in sub_splits:
            assert res.scored_dates is not None
            mask = panel.date_mask(res.scored_dates, sp)
            if int(mask.sum()) < 10:
                continue
            sub_res = slice_result(res, mask)
            facs, rf = _align_factors(panel, sub_res.scored_indices)
            rf_arg = rf if pname == "equal_weight" else None
            split_metrics[sp] = summarize_backtest(
                sub_res,
                n_trials=n_trials,
                factors=facs,
                rf=rf_arg,
            )
        by_cm[cm_key] = split_metrics

    return pname, by_cm, net_1x, dates_1x


def _run_synthetic_job(
    scen: str,
    seed: int,
    days: int,
    stocks: int,
    pname: str,
    include_legacy: bool,
) -> tuple[str, str, int, dict[str, Any], float, float, float]:
    """Worker: run one (scenario, seed, policy) synthetic backtest."""
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")
    panel = generate_synthetic_scenario(scen, days=days, stocks=stocks, seed=seed)
    factories = _policy_factories(include_v2=True, include_legacy=include_legacy)
    res = run_backtest(
        returns=panel.returns,
        characteristics=panel.characteristics,
        costs=panel.costs,
        policy=factories[pname](),
        start_day=252,
        policy_name=pname,
        market_returns=panel.market_returns,
    )
    return (
        scen,
        pname,
        seed,
        summarize_backtest(res),
        float(panel.metadata["oracle_gross_sharpe"]),
        float(panel.metadata["true_mean_ic"]),
        float(panel.metadata["cost_bps_median"]),
    )


def _run_legacy_toy_job(
    seed: int,
    days: int,
    stocks: int,
    pname: str,
    include_legacy: bool,
) -> tuple[str, int, dict[str, Any]]:
    """Worker: run one (seed, policy) legacy toy backtest."""
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")
    panel = generate_legacy_toy_panel(days=days, stocks=stocks, seed=seed)
    factories = _policy_factories(include_v2=True, include_legacy=include_legacy)
    res = run_backtest(
        returns=panel.returns,
        characteristics=panel.characteristics,
        costs=panel.costs,
        policy=factories[pname](),
        start_day=252,
        policy_name=pname,
        market_returns=panel.market_returns,
    )
    return pname, seed, summarize_backtest(res)


def evaluate_real_panel(
    panel: MarketPanel,
    characteristics: np.ndarray,
    costs: np.ndarray,
    policies: dict[str, Callable[[], Any]],
    *,
    split: str = "dev_val",
    cost_multipliers: tuple[float, ...] = (1.0, 2.0, 3.0),
    n_trials: int = 1,
    bootstrap_ref: str = "legacy_n0",
    workers: int = 1,
    include_legacy: bool = True,
) -> dict[str, Any]:
    """Run all policies on a real market panel under strict chronological slicing."""
    end_idx = panel.end_index_for_split(split)
    dev_start_date = panel.splits["dev"][0]
    dev_start_idx = int(np.searchsorted(panel.dates, dev_start_date, side="left"))
    start_day = max(252, dev_start_idx - 1)

    if split == "dev_val":
        sub_splits: tuple[str, ...] = ("dev", "val", "dev_val")
    elif split == "oos":
        sub_splits = ("oos",)
    elif split == "all":
        sub_splits = ("dev", "val", "dev_val", "oos", "all")
    else:
        sub_splits = (split,)

    panel_report: dict[str, Any] = {
        "panel": panel.name,
        "split_mode": split,
        "input_date_range": [str(panel.dates[0]), str(panel.dates[end_idx - 1])],
        "start_day": int(start_day),
        "end_idx": int(end_idx),
        "splits": {k: list(v) for k, v in panel.splits.items()},
        "n_assets": int(panel.returns.shape[1]),
        "data": panel_data_record(panel),
        "cost_bps_stats": {
            "min": float(costs[:end_idx].min() * 1e4),
            "median": float(np.median(costs[:end_idx]) * 1e4),
            "max": float(costs[:end_idx].max() * 1e4),
        },
        "metadata": {
            k: v
            for k, v in panel.metadata.items()
            if k not in ("tickers", "sectors", "dropped_tickers")
        },
        "runs": {f"{cm:g}x": {} for cm in cost_multipliers},
        "paired_bootstrap_vs_ref": {},
    }

    stored_1x_net: dict[str, np.ndarray] = {}
    stored_1x_dates: dict[str, np.ndarray] = {}

    if workers > 1 and panel.name in ("us_equities", "kf49_industries"):
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    _run_real_policy_all_costs,
                    panel.name,
                    split,
                    pname,
                    cost_multipliers,
                    n_trials,
                    include_legacy,
                )
                for pname in policies
            ]
            by_policy: dict[str, dict[str, dict[str, Any]]] = {}
            for fut in as_completed(futs):
                pname, by_cm, net_1x, dates_1x = fut.result()
                by_policy[pname] = by_cm
                if net_1x is not None and dates_1x is not None:
                    stored_1x_net[pname] = net_1x
                    stored_1x_dates[pname] = dates_1x
        for pname in policies:
            for cm_key, sp_dict in by_policy[pname].items():
                panel_report["runs"][cm_key][pname] = sp_dict
    else:
        for pname, factory in policies.items():
            policy = factory()
            pre_fc = None
            pre_fc_s = 0.0
            if pname != "legacy_n0" and hasattr(policy, "forecast") and callable(policy.forecast):
                if hasattr(policy, "reset") and callable(policy.reset):
                    policy.reset()
                t0 = time.perf_counter()
                pre_fc = policy.forecast(panel.returns[:end_idx], characteristics[:end_idx])
                pre_fc_s = time.perf_counter() - t0

            for cm in cost_multipliers:
                if pname == "equal_weight" and cm != 1.0:
                    continue
                cm_key = f"{cm:g}x"
                p_inst = factory() if pname == "legacy_n0" else policy
                res = run_backtest(
                    returns=panel.returns,
                    characteristics=characteristics,
                    costs=costs,
                    policy=p_inst,
                    start_day=start_day,
                    end_day=end_idx,
                    cost_multiplier=cm,
                    dates=panel.dates,
                    policy_name=pname,
                    market_returns=panel.market_returns,
                    precomputed_forecast=pre_fc,
                    precomputed_forecast_seconds=pre_fc_s,
                )
                if cm == 1.0 and res.scored_dates is not None:
                    stored_1x_net[pname] = res.net_returns
                    stored_1x_dates[pname] = res.scored_dates

                split_metrics: dict[str, Any] = {}
                for sp in sub_splits:
                    assert res.scored_dates is not None
                    mask = panel.date_mask(res.scored_dates, sp)
                    if int(mask.sum()) < 10:
                        continue
                    sub_res = slice_result(res, mask)
                    facs, rf = _align_factors(panel, sub_res.scored_indices)
                    rf_arg = rf if pname == "equal_weight" else None
                    split_metrics[sp] = summarize_backtest(
                        sub_res,
                        n_trials=n_trials,
                        factors=facs,
                        rf=rf_arg,
                    )
                panel_report["runs"][cm_key][pname] = split_metrics

    # Monthly equity curves consumed by benchmarks.plot_results (every other month for 50y KF49)
    month_step = 2 if panel.name == "kf49_industries" else 1
    equity: dict[str, Any] = {"dates": [], "series": {}}
    for pname in policies:
        if pname in stored_1x_net:
            equity["dates"], equity["series"][pname] = _sample_monthly_equity(
                stored_1x_dates[pname], stored_1x_net[pname], month_step=month_step
            )
    panel_report["monthly_equity_1x"] = equity

    ref_candidates = [bootstrap_ref, "rank_ls"]
    seen_refs: list[str] = []
    for rname in ref_candidates:
        if rname in stored_1x_net and rname not in seen_refs:
            seen_refs.append(rname)
    if not seen_refs and "ridge_diag" in stored_1x_net:
        seen_refs.append("ridge_diag")

    for ref_name in seen_refs:
        ref_net = stored_1x_net[ref_name]
        for pname in policies:
            if pname not in stored_1x_net or pname == ref_name or pname == "equal_weight":
                continue
            net_p = stored_1x_net[pname]
            dates_p = stored_1x_dates[pname]
            key = f"{pname}_vs_{ref_name}"
            panel_report["paired_bootstrap_vs_ref"][key] = {}
            for sp in sub_splits:
                mask = panel.date_mask(dates_p, sp)
                if int(mask.sum()) < 30:
                    continue
                panel_report["paired_bootstrap_vs_ref"][key][sp] = paired_sharpe_bootstrap(
                    net_p[mask],
                    ref_net[mask],
                    block_length=21,
                    n_bootstrap=2000,
                    seed=20260101,
                )

    return panel_report


def evaluate_synthetic_suite(
    policies: dict[str, Callable[[], Any]],
    *,
    scenarios: tuple[str, ...] = SYNTHETIC_SCENARIOS,
    seeds: tuple[int, ...] = (20260101, 20260102, 20260103),
    days: int = 2520,
    stocks: int = 100,
    workers: int = 1,
    include_legacy: bool = True,
) -> dict[str, Any]:
    """Run all policies across the 5 realistic synthetic ground-truth scenarios."""
    out: dict[str, Any] = {"days": days, "stocks": stocks, "seeds": list(seeds), "scenarios": {}}

    scen_runs: dict[str, dict[str, dict[int, dict[str, Any]]]] = {
        sc: {p: {} for p in policies} for sc in scenarios
    }
    scen_meta: dict[str, dict[int, tuple[float, float, float]]] = {sc: {} for sc in scenarios}

    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_run_synthetic_job, sc, seed, days, stocks, pname, include_legacy)
                for sc in scenarios
                for seed in seeds
                for pname in policies
            ]
            for fut in as_completed(futs):
                sc, pname, seed, summ, ora, ic, cmed = fut.result()
                scen_runs[sc][pname][seed] = summ
                scen_meta[sc][seed] = (ora, ic, cmed)
    else:
        for sc in scenarios:
            for seed in seeds:
                panel = generate_synthetic_scenario(sc, days=days, stocks=stocks, seed=seed)
                scen_meta[sc][seed] = (
                    float(panel.metadata["oracle_gross_sharpe"]),
                    float(panel.metadata["true_mean_ic"]),
                    float(panel.metadata["cost_bps_median"]),
                )
                for pname, factory in policies.items():
                    res = run_backtest(
                        returns=panel.returns,
                        characteristics=panel.characteristics,
                        costs=panel.costs,
                        policy=factory(),
                        start_day=252,
                        policy_name=pname,
                        market_returns=panel.market_returns,
                    )
                    scen_runs[sc][pname][seed] = summarize_backtest(res)

    key_fields = (
        "net_sharpe",
        "gross_sharpe",
        "ann_net_return_pct",
        "ann_vol_pct",
        "ann_cost_bps",
        "max_drawdown_pct",
        "realized_beta",
        "crisis_beta",
        "daily_turnover",
        "mean_gross_exposure",
        "mean_net_exposure",
        "average_rebalance_ms",
    )
    for sc in scenarios:
        summary_by_policy: dict[str, Any] = {}
        for pname in policies:
            rows = [scen_runs[sc][pname][s] for s in seeds]
            agg: dict[str, Any] = {"per_seed": rows}
            for f in key_fields:
                vals = np.array([r[f] for r in rows], dtype=np.float64)
                agg[f"{f}_mean"] = float(np.nanmean(vals))
                agg[f"{f}_std"] = float(np.nanstd(vals, ddof=0))
            summary_by_policy[pname] = agg

        metas = [scen_meta[sc][s] for s in seeds]
        out["scenarios"][sc] = {
            "oracle_gross_sharpe_mean": float(np.mean([m[0] for m in metas])),
            "true_mean_ic": float(np.mean([m[1] for m in metas])),
            "median_cost_bps": float(np.mean([m[2] for m in metas])),
            "policies": summary_by_policy,
        }
    return out


def evaluate_legacy_toy_multiseed(
    policies: dict[str, Callable[[], Any]],
    *,
    n_seeds: int = 20,
    days: int = 800,
    stocks: int = 64,
    workers: int = 1,
    include_legacy: bool = True,
) -> dict[str, Any]:
    """20-seed comparison on the original toy synthetic_demo generator."""
    seeds = [20261030] + list(range(1, n_seeds))
    per_policy_map: dict[str, dict[int, dict[str, Any]]] = {p: {} for p in policies}

    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_run_legacy_toy_job, s, days, stocks, pname, include_legacy)
                for s in seeds
                for pname in policies
            ]
            for fut in as_completed(futs):
                pname, s, summ = fut.result()
                per_policy_map[pname][s] = summ
    else:
        for s in seeds:
            panel = generate_legacy_toy_panel(days=days, stocks=stocks, seed=s)
            for pname, factory in policies.items():
                res = run_backtest(
                    returns=panel.returns,
                    characteristics=panel.characteristics,
                    costs=panel.costs,
                    policy=factory(),
                    start_day=252,
                    policy_name=pname,
                    market_returns=panel.market_returns,
                )
                per_policy_map[pname][s] = summarize_backtest(res)

    summary: dict[str, Any] = {
        "days": days,
        "stocks": stocks,
        "n_seeds": len(seeds),
        "policies": {},
    }
    for pname in policies:
        rows = [per_policy_map[pname][s] for s in seeds]
        srs = np.array([r["net_sharpe"] for r in rows], dtype=np.float64)
        gsrs = np.array([r["gross_sharpe"] for r in rows], dtype=np.float64)
        costs_bps = np.array([r["ann_cost_bps"] for r in rows], dtype=np.float64)
        tos = np.array([r["daily_turnover"] for r in rows], dtype=np.float64)
        betas = np.array([r["realized_beta"] for r in rows], dtype=np.float64)
        summary["policies"][pname] = {
            "default_seed_20261030_net_sharpe": float(srs[0]),
            "net_sharpe_mean": float(np.nanmean(srs)),
            "net_sharpe_std": float(np.nanstd(srs, ddof=0)),
            "net_sharpe_median": float(np.nanmedian(srs)),
            "net_sharpe_min": float(np.nanmin(srs)),
            "net_sharpe_max": float(np.nanmax(srs)),
            "pct_positive_sharpe": float(100.0 * np.mean(srs > 0.0)),
            "gross_sharpe_mean": float(np.nanmean(gsrs)),
            "ann_cost_bps_mean": float(np.nanmean(costs_bps)),
            "daily_turnover_mean": float(np.nanmean(tos)),
            "realized_beta_mean": float(np.nanmean(betas)),
        }
    return summary


def _fmt_real_table(panel_report: dict[str, Any], split_name: str, cm_key: str = "1x") -> str:
    rows = panel_report["runs"].get(cm_key, {})
    hdr = (
        "| Policy | Net SR | Gross SR | Lo t | FF6 α% (t) | Ann Ret% | Vol% "
        "| MaxDD% | Beta | Crisis β | TO/d | Fee bps | Gross |"
    )
    lines = [
        f"\n### {panel_report['panel']} [{split_name}, {cm_key} cost]",
        hdr,
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for pname, sp_dict in rows.items():
        m = sp_dict.get(split_name)
        if not m:
            continue
        ff_a = m.get("ff_alpha_ann_pct", float("nan"))
        ff_t = m.get("ff_alpha_t_nw", float("nan"))
        lines.append(
            f"| {pname} | {m['net_sharpe']:+.3f} | {m['gross_sharpe']:+.3f} "
            f"| {m['lo_t_stat']:+.2f} | {ff_a:+.2f} ({ff_t:+.2f}) "
            f"| {m['ann_net_return_pct']:+.2f} | {m['ann_vol_pct']:.2f} "
            f"| {m['max_drawdown_pct']:.2f} | {m['realized_beta']:+.3f} "
            f"| {m['crisis_beta']:+.3f} | {m['daily_turnover']:.3f} "
            f"| {m['ann_cost_bps']:.1f} | {m['mean_gross_exposure']:.2f} |"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run Premia Lab reproducible benchmarks.")
    parser.add_argument(
        "--split",
        choices=("dev_val", "dev", "val", "oos", "all"),
        default="dev_val",
        help="Chronological split (defaults to dev_val; oos/all require --allow-oos).",
    )
    parser.add_argument(
        "--allow-oos",
        action="store_true",
        help="Explicit opt-in guard required before touching Locked OOS test periods.",
    )
    parser.add_argument(
        "--panels",
        default="us_equities,kf49,synthetic,legacy_toy",
        help="Comma-separated panels to run: us_equities,kf49,synthetic,legacy_toy",
    )
    parser.add_argument(
        "--policies",
        default="baselines",
        help="'baselines', 'all', or comma-separated policy names.",
    )
    parser.add_argument(
        "--cost-multipliers",
        default="1.0,2.0,3.0",
        help="Comma-separated cost multipliers for real-panel sweeps.",
    )
    parser.add_argument(
        "--synthetic-seeds", type=int, default=3, help="Number of seeds per synthetic scenario."
    )
    parser.add_argument(
        "--legacy-seeds", type=int, default=20, help="Number of seeds for legacy toy comparison."
    )
    parser.add_argument(
        "--output", type=Path, default=None, help="Write the published summary JSON here."
    )
    parser.add_argument(
        "--raw-output", type=Path, default=None, help="Write every computed metric here."
    )
    parser.add_argument("--no-legacy", action="store_true", help="Skip optional legacy_n0 policy.")
    parser.add_argument("--workers", type=int, default=1, help="Parallel worker processes.")
    parser.add_argument(
        "--n-trials",
        type=int,
        default=None,
        help="Cumulative trial count for Deflated Sharpe Ratio (defaults to len(selected)).",
    )
    args = parser.parse_args(argv)

    if args.split in ("oos", "all") and not args.allow_oos:
        raise SystemExit(
            f"Refusing to evaluate Locked OOS split {args.split!r} without --allow-oos flag."
        )

    include_v2 = args.policies != "baselines"
    all_factories = _policy_factories(include_v2=include_v2, include_legacy=not args.no_legacy)
    if args.policies in ("baselines", "all"):
        selected = all_factories
    else:
        wanted = [p.strip() for p in args.policies.split(",") if p.strip()]
        missing = [w for w in wanted if w not in all_factories]
        if missing:
            raise SystemExit(
                f"Unknown/unavailable policies {missing}; available: {list(all_factories)}"
            )
        selected = {w: all_factories[w] for w in wanted}

    panels_wanted = [p.strip() for p in args.panels.split(",") if p.strip()]
    cost_mults = tuple(float(x.strip()) for x in args.cost_multipliers.split(",") if x.strip())
    n_trials_eff = int(args.n_trials) if args.n_trials is not None else len(selected)

    report: dict[str, Any] = {
        "split": args.split,
        "policies": list(selected.keys()),
        "cost_multipliers": list(cost_mults),
        "n_trials_dsr": n_trials_eff,
        "results": {},
    }

    if "us_equities" in panels_wanted:
        eq_panel = load_us_equities_panel()
        eq_x = build_equity_features(eq_panel)
        eq_c = estimate_equity_costs(eq_panel)
        eq_res = evaluate_real_panel(
            eq_panel,
            eq_x,
            eq_c,
            selected,
            split=args.split,
            cost_multipliers=cost_mults,
            n_trials=n_trials_eff,
            workers=args.workers,
            include_legacy=not args.no_legacy,
        )
        report["results"]["us_equities"] = eq_res
        print(describe_provenance(eq_panel, eq_res["data"]))
        for sp in ("dev", "val", "dev_val", "oos"):
            if any(sp in v for v in eq_res["runs"].get("1x", {}).values()):
                print(_fmt_real_table(eq_res, sp, "1x"))

    if "kf49" in panels_wanted:
        kf_panel = load_kf49_panel()
        kf_x = build_kf49_features(kf_panel)
        kf_c = estimate_kf49_costs(kf_panel)
        kf_res = evaluate_real_panel(
            kf_panel,
            kf_x,
            kf_c,
            selected,
            split=args.split,
            cost_multipliers=cost_mults,
            n_trials=n_trials_eff,
            workers=args.workers,
            include_legacy=not args.no_legacy,
        )
        report["results"]["kf49"] = kf_res
        print(describe_provenance(kf_panel, kf_res["data"]))
        for sp in ("dev", "val", "dev_val", "oos"):
            if any(sp in v for v in kf_res["runs"].get("1x", {}).values()):
                print(_fmt_real_table(kf_res, sp, "1x"))

    if "synthetic" in panels_wanted:
        seeds = tuple(20260101 + i for i in range(args.synthetic_seeds))
        syn_res = evaluate_synthetic_suite(
            selected,
            seeds=seeds,
            workers=args.workers,
            include_legacy=not args.no_legacy,
        )
        report["results"]["synthetic"] = syn_res
        print("\n### Synthetic 5-Scenario Stress Suite (mean +/- std across seeds)")
        print(
            "| Scenario | Oracle Gross SR | Policy | Net SR | Gross SR "
            "| Fee bps | MaxDD% | Beta | Crisis β | TO/d | Gross |"
        )
        print("|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for scen, sdata in syn_res["scenarios"].items():
            ora = sdata["oracle_gross_sharpe_mean"]
            for pname, pm in sdata["policies"].items():
                print(
                    f"| {scen} | {ora:.2f} | {pname} "
                    f"| {pm['net_sharpe_mean']:+.3f} ± {pm['net_sharpe_std']:.2f} "
                    f"| {pm['gross_sharpe_mean']:+.3f} | {pm['ann_cost_bps_mean']:.1f} "
                    f"| {pm['max_drawdown_pct_mean']:.2f} | {pm['realized_beta_mean']:+.3f} "
                    f"| {pm['crisis_beta_mean']:+.3f} | {pm['daily_turnover_mean']:.3f} "
                    f"| {pm['mean_gross_exposure_mean']:.2f} |"
                )

    if "legacy_toy" in panels_wanted:
        toy_res = evaluate_legacy_toy_multiseed(
            selected,
            n_seeds=args.legacy_seeds,
            workers=args.workers,
            include_legacy=not args.no_legacy,
        )
        report["results"]["legacy_toy"] = toy_res
        n_seeds, days_n, stocks_n = toy_res["n_seeds"], toy_res["days"], toy_res["stocks"]
        print(f"\n### Legacy Toy Demo ({n_seeds} seeds, {days_n}x{stocks_n})")
        print(
            "| Policy | Seed 20261030 SR | Mean Net SR ± Std | Median SR "
            "| % Pos | Gross SR | Fee bps | TO/d | Beta |"
        )
        print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for pname, pm in toy_res["policies"].items():
            print(
                f"| {pname} | {pm['default_seed_20261030_net_sharpe']:+.3f} "
                f"| {pm['net_sharpe_mean']:+.3f} ± {pm['net_sharpe_std']:.3f} "
                f"| {pm['net_sharpe_median']:+.3f} | {pm['pct_positive_sharpe']:.0f}% "
                f"| {pm['gross_sharpe_mean']:+.3f} | {pm['ann_cost_bps_mean']:.1f} "
                f"| {pm['daily_turnover_mean']:.3f} | {pm['realized_beta_mean']:+.3f} |"
            )

    if args.raw_output is not None:
        args.raw_output.parent.mkdir(parents=True, exist_ok=True)
        args.raw_output.write_text(json.dumps(report, indent=2, default=str))
        print(f"\nSaved raw benchmark report to {args.raw_output}")

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        summary = compact_report(report)
        args.output.write_text(json.dumps(summary, separators=(",", ":"), allow_nan=False) + "\n")
        print(f"\nSaved benchmark summary to {args.output}")

    return 0


if __name__ == "__main__":
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")
    raise SystemExit(main())
