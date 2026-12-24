"""Premia Lab v0.3 Institutional Study Runner.

Executes all three v0.3 research experiments and writes ``results/v3_study_summary.json``:
1. **Pillar 3A (AUM Capacity & Almgren–Chriss Impact)**:
   Real 180-stock US Equities across AUM ``$0 .. $1B`` (``Y = 0.5``) comparing
   ``legacy_n0``, ``premia_v2_full``, ``premia_v3_impact_aware``, ``premia_v3_full``,
   and ``gp_riccati``.
2. **Pillar 3C (Hybrid Fundamental + Latent Residual PCA Risk Model)**:
   ``latent_pca_factors in {0, 3, 5}`` on 180 US Equities, 50-year KF49, and
   5 fresh held-out synthetic seeds (``100..104``) across ``stationary_linear_factor``,
   ``crisis_high_cost``, and ``pure_null``, reporting BOTH portfolio metrics AND
   ex-ante volatility calibration (``vol_ratio``, ``mean_z2``, ``QLIKE``, ``VaR_5%``, ``VaR_1%``).
3. **Pillar 3B (Multi-Period Garleanu–Pedersen Riccati vs Single-Period Myopic QP)**:
   Head-to-head comparison of ``gp_riccati`` vs ``premia_v2_full`` across 1x/2x/3x
   spread costs on US Equities & KF49, plus 5 fresh synthetic seeds (``100..104``)
   across all 5 synthetic stress scenarios.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(SRC_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from benchmarks.capacity import (  # noqa: E402
    DEFAULT_AUM_GRID,
    _make_v3_policy,
    run_aum_capacity_sweep,
)
from benchmarks.data_loader import (  # noqa: E402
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
from benchmarks.run_benchmarks import _sample_monthly_equity  # noqa: E402
from benchmarks.summary import (  # noqa: E402
    V02_TRIALS,
    V03_SPECIFICATIONS,
    V03_TRIALS,
    clean_json,
    dsr_trials,
)
from benchmarks.synthetic import (  # noqa: E402
    SYNTHETIC_SCENARIOS,
    generate_legacy_toy_panel,
    generate_synthetic_scenario,
)
from premia_lab.backtest import run_backtest, slice_result  # noqa: E402
from premia_lab.metrics import paired_sharpe_bootstrap, summarize_backtest  # noqa: E402

EXPERIMENTS: tuple[str, ...] = ("capacity", "hybrid_risk", "gp_riccati", "readme_overlay")
FRESH_SYNTHETIC_SEEDS: tuple[int, ...] = (100, 101, 102, 103, 104)
V2_SYNTHETIC_SEEDS: tuple[int, ...] = (20260101, 20260102, 20260103)
LEGACY_TOY_SEEDS: tuple[int, ...] = (20261030,) + tuple(range(1, 20))


def _compact_metrics(m: dict[str, Any]) -> dict[str, Any]:
    keys = (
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
        "risk_calibration",
        "allocator",
    )
    out = {k: m[k] for k in keys if k in m}
    if "allocator" in out and isinstance(out["allocator"], dict):
        a = out["allocator"]
        out["allocator"] = {
            "calls": a["calls"],
            "fallbacks": a["fallbacks"],
            "mean_iters": round(float(a.get("mean_iters", 0.0)), 2),
        }
    return out


def _real_policy_worker(
    panel_name: str,
    pname: str,
    cost_multipliers: tuple[float, ...],
    sub_splits: tuple[str, ...] = ("dev_val", "oos", "all"),
) -> tuple[str, dict[str, dict[str, Any]], Optional[np.ndarray], Optional[np.ndarray]]:
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")

    if panel_name == "us_equities":
        panel = load_us_equities_panel()
        characteristics = build_equity_features(panel)
        costs = estimate_equity_costs(panel)
    elif panel_name == "kf49":
        panel = load_kf49_panel()
        characteristics = build_kf49_features(panel)
        costs = estimate_kf49_costs(panel)
    else:
        raise ValueError(f"Unknown panel {panel_name!r}")

    end_idx = panel.end_index_for_split("all")
    dev_start_idx = int(np.searchsorted(panel.dates, panel.splits["dev"][0], side="left"))
    start_day = max(252, dev_start_idx - 1)

    policy = _make_v3_policy(pname)
    if hasattr(policy, "reset") and callable(policy.reset):
        policy.reset()
    t0 = time.perf_counter()
    pre_fc = policy.forecast(panel.returns[:end_idx], characteristics[:end_idx])
    pre_fc_s = time.perf_counter() - t0

    by_cm: dict[str, dict[str, Any]] = {}
    net_1x: Optional[np.ndarray] = None
    dates_1x: Optional[np.ndarray] = None
    for cm in cost_multipliers:
        cm_key = f"{cm:g}x"
        res = run_backtest(
            returns=panel.returns,
            characteristics=characteristics,
            costs=costs,
            policy=policy,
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
            net_1x = res.net_returns.copy()
            dates_1x = res.scored_dates.copy()

        sp_out: dict[str, Any] = {}
        for sp in sub_splits:
            assert res.scored_dates is not None
            mask = panel.date_mask(res.scored_dates, sp)
            if int(mask.sum()) < 20:
                continue
            sub = slice_result(res, mask)
            facs = {k: v[sub.scored_indices] for k, v in panel.factors.items()}
            metrics = summarize_backtest(sub, n_trials=dsr_trials(pname), factors=facs)
            sp_out[sp] = _compact_metrics(metrics)
        by_cm[cm_key] = sp_out
    return pname, by_cm, net_1x, dates_1x


def _legacy_toy_v3_worker(
    seed: int,
    pname: str,
    days: int = 800,
    stocks: int = 64,
) -> tuple[str, int, dict[str, Any]]:
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")
    panel = generate_legacy_toy_panel(days=days, stocks=stocks, seed=seed)
    res = run_backtest(
        returns=panel.returns,
        characteristics=panel.characteristics,
        costs=panel.costs,
        policy=_make_v3_policy(pname),
        start_day=252,
        policy_name=pname,
        market_returns=panel.market_returns,
    )
    return pname, seed, _compact_metrics(summarize_backtest(res))


def _synthetic_v3_worker(
    scen: str,
    seed: int,
    pname: str,
    days: int = 2520,
    stocks: int = 100,
) -> tuple[str, str, int, dict[str, Any]]:
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")
    panel = generate_synthetic_scenario(scen, days=days, stocks=stocks, seed=seed)
    res = run_backtest(
        returns=panel.returns,
        characteristics=panel.characteristics,
        costs=panel.costs,
        policy=_make_v3_policy(pname),
        start_day=252,
        policy_name=pname,
        market_returns=panel.market_returns,
    )
    return scen, pname, seed, _compact_metrics(summarize_backtest(res))


def _aggregate_synthetic(
    rows_by_seed: list[dict[str, Any]],
) -> dict[str, Any]:
    scalar_fields = (
        "net_sharpe",
        "gross_sharpe",
        "ann_cost_bps",
        "max_drawdown_pct",
        "realized_beta",
        "crisis_beta",
        "daily_turnover",
        "mean_gross_exposure",
        "average_rebalance_ms",
    )
    out: dict[str, Any] = {}
    for f in scalar_fields:
        vals = np.array([r[f] for r in rows_by_seed], dtype=np.float64)
        out[f"{f}_mean"] = float(np.nanmean(vals))
        out[f"{f}_std"] = float(np.nanstd(vals, ddof=0))

    rc_rows = [r["risk_calibration"] for r in rows_by_seed if "risk_calibration" in r]
    if rc_rows:
        rc_agg: dict[str, float] = {}
        for rk in ("vol_ratio", "mean_z2", "qlike", "var_5pct_exceedance", "var_1pct_exceedance"):
            vals = np.array([rc[rk] for rc in rc_rows], dtype=np.float64)
            rc_agg[f"{rk}_mean"] = float(np.nanmean(vals))
        out["risk_calibration"] = rc_agg

    calls = sum(r["allocator"]["calls"] for r in rows_by_seed if "allocator" in r)
    fbs = sum(r["allocator"]["fallbacks"] for r in rows_by_seed if "allocator" in r)
    out["allocator_calls"] = int(calls)
    out["allocator_fallbacks"] = int(fbs)
    return out


def run_experiment_1_capacity(
    *,
    workers: int = 4,
    include_legacy: bool = True,
) -> dict[str, Any]:
    """Experiment 1 (Pillar 3A): Real US Equities AUM Capacity Study ($0..$1B, Y=0.5)."""
    pols = ["premia_v2_full", "premia_v3_impact_aware", "premia_v3_full", "gp_riccati"]
    if include_legacy:
        pols = ["legacy_n0"] + pols
    return run_aum_capacity_sweep(
        tuple(pols),
        aum_grid=DEFAULT_AUM_GRID,
        impact_coeff=0.5,
        split="all",
        workers=workers,
    )


def run_experiment_2_hybrid_risk(
    *,
    workers: int = 4,
    seeds: tuple[int, ...] = FRESH_SYNTHETIC_SEEDS,
) -> dict[str, Any]:
    """Experiment 2 (Pillar 3C): Hybrid Characteristic + Latent Residual PCA (k=0,3,5)."""
    pols = ("hybrid_pca_k0", "hybrid_pca_k3", "hybrid_pca_k5")
    syn_scens = ("stationary_linear_factor", "crisis_high_cost", "pure_null")

    out: dict[str, Any] = {"policies": list(pols), "fresh_synthetic_seeds": list(seeds)}

    # Real panels (US Equities + KF49 at 1x cost)
    for panel_name in ("us_equities", "kf49"):
        panel = load_us_equities_panel() if panel_name == "us_equities" else load_kf49_panel()
        runs_map: dict[str, dict[str, Any]] = {}
        net_1x_map: dict[str, np.ndarray] = {}
        dates_1x_map: dict[str, np.ndarray] = {}
        with ProcessPoolExecutor(max_workers=min(workers, len(pols))) as pool:
            futs = [pool.submit(_real_policy_worker, panel_name, p, (1.0,)) for p in pols]
            for fut in as_completed(futs):
                pname, by_cm, net1, dt1 = fut.result()
                runs_map[pname] = by_cm["1x"]
                if net1 is not None and dt1 is not None:
                    net_1x_map[pname] = net1
                    dates_1x_map[pname] = dt1

        boot: dict[str, Any] = {}
        ref_net = net_1x_map["hybrid_pca_k0"]
        ref_dates = dates_1x_map["hybrid_pca_k0"]
        for p in ("hybrid_pca_k3", "hybrid_pca_k5"):
            boot[f"{p}_vs_k0"] = {}
            for sp in ("dev_val", "oos", "all"):
                mask = panel.date_mask(ref_dates, sp)
                boot[f"{p}_vs_k0"][sp] = paired_sharpe_bootstrap(
                    net_1x_map[p][mask],
                    ref_net[mask],
                    block_length=21,
                    n_bootstrap=2000,
                    seed=20260101,
                )
        out[panel_name] = {
            "runs": {p: runs_map[p] for p in pols},
            "paired_bootstrap_vs_k0": boot,
        }

    # Fresh held-out synthetic seeds (100..104)
    syn_grid: dict[str, dict[str, dict[int, dict[str, Any]]]] = {
        sc: {p: {} for p in pols} for sc in syn_scens
    }
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(_synthetic_v3_worker, sc, s, p)
            for sc in syn_scens
            for s in seeds
            for p in pols
        ]
        for fut in as_completed(futs):
            sc, p, s, m = fut.result()
            syn_grid[sc][p][s] = m

    out["synthetic_fresh"] = {
        sc: {p: _aggregate_synthetic([syn_grid[sc][p][s] for s in seeds]) for p in pols}
        for sc in syn_scens
    }
    return out


def run_experiment_3_gp_riccati(
    *,
    workers: int = 4,
    seeds: tuple[int, ...] = FRESH_SYNTHETIC_SEEDS,
) -> dict[str, Any]:
    """Experiment 3 (Pillar 3B): Exact Multi-Period GP Riccati vs Single-Period Myopic QP."""
    pols = ("premia_v2_full", "gp_riccati")
    cost_mults = (1.0, 2.0, 3.0)
    out: dict[str, Any] = {
        "policies": list(pols),
        "cost_multipliers": list(cost_mults),
        "fresh_synthetic_seeds": list(seeds),
    }

    for panel_name in ("us_equities", "kf49"):
        panel = load_us_equities_panel() if panel_name == "us_equities" else load_kf49_panel()
        by_pol: dict[str, dict[str, Any]] = {}
        net_1x: dict[str, np.ndarray] = {}
        dates_1x: dict[str, np.ndarray] = {}
        with ProcessPoolExecutor(max_workers=min(workers, len(pols))) as pool:
            futs = [pool.submit(_real_policy_worker, panel_name, p, cost_mults) for p in pols]
            for fut in as_completed(futs):
                pname, by_cm, n1, d1 = fut.result()
                by_pol[pname] = by_cm
                if n1 is not None and d1 is not None:
                    net_1x[pname] = n1
                    dates_1x[pname] = d1

        boot: dict[str, Any] = {}
        for sp in ("dev_val", "oos", "all"):
            mask = panel.date_mask(dates_1x["gp_riccati"], sp)
            boot[sp] = paired_sharpe_bootstrap(
                net_1x["gp_riccati"][mask],
                net_1x["premia_v2_full"][mask],
                block_length=21,
                n_bootstrap=2000,
                seed=20260101,
            )
        out[panel_name] = {
            "runs": {f"{cm:g}x": {p: by_pol[p][f"{cm:g}x"] for p in pols} for cm in cost_mults},
            "paired_bootstrap_gp_vs_qp_1x": boot,
        }

    syn_grid: dict[str, dict[str, dict[int, dict[str, Any]]]] = {
        sc: {p: {} for p in pols} for sc in SYNTHETIC_SCENARIOS
    }
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(_synthetic_v3_worker, sc, s, p)
            for sc in SYNTHETIC_SCENARIOS
            for s in seeds
            for p in pols
        ]
        for fut in as_completed(futs):
            sc, p, s, m = fut.result()
            syn_grid[sc][p][s] = m

    out["synthetic_fresh"] = {
        sc: {p: _aggregate_synthetic([syn_grid[sc][p][s] for s in seeds]) for p in pols}
        for sc in SYNTHETIC_SCENARIOS
    }
    return out


def run_experiment_4_readme_overlay(
    *,
    workers: int = 4,
) -> dict[str, Any]:
    """Apples-to-apples KF49, US Equities, 3-seed Synthetic, and 20-seed Toy overlay for v0.3.

    Evaluates ``premia_v3_hybrid_risk`` (POET PCA k=5) and ``gp_riccati`` on the exact
    same splits, cost multipliers (1x/2x/3x), 3 synthetic seeds (20260101..20260103),
    and 20 legacy-toy seeds as ``results/benchmark_summary.json``, plus monthly equity curves.
    """
    pols = ("premia_v3_hybrid_risk", "gp_riccati")
    cost_mults = (1.0, 2.0, 3.0)
    all_splits = ("dev", "val", "dev_val", "oos", "all")

    out: dict[str, Any] = {
        "policies": list(pols),
        "v2_synthetic_seeds": list(V2_SYNTHETIC_SEEDS),
        "legacy_toy_n_seeds": len(LEGACY_TOY_SEEDS),
    }

    # 1. Real panels (KF49 + US Equities across 1x/2x/3x and all 5 splits + monthly equity)
    for panel_name, month_step in (("kf49", 2), ("us_equities", 1)):
        by_pol: dict[str, dict[str, Any]] = {}
        eq_dates: Optional[list[str]] = None
        eq_series: dict[str, list[float]] = {}
        with ProcessPoolExecutor(max_workers=min(workers, len(pols))) as pool:
            futs = [
                pool.submit(_real_policy_worker, panel_name, p, cost_mults, all_splits)
                for p in pols
            ]
            for fut in as_completed(futs):
                pname, by_cm, net1, dt1 = fut.result()
                by_pol[pname] = by_cm
                if net1 is not None and dt1 is not None:
                    d_list, e_list = _sample_monthly_equity(dt1, net1, month_step=month_step)
                    eq_dates = d_list
                    eq_series[pname] = e_list

        out[panel_name] = {
            "runs": {f"{cm:g}x": {p: by_pol[p][f"{cm:g}x"] for p in pols} for cm in cost_mults},
            "monthly_equity_1x": {
                "dates": eq_dates or [],
                "series": {p: eq_series[p] for p in pols if p in eq_series},
            },
        }

    # 2. Exact same 3 synthetic seeds as benchmark_summary.json across all 5 scenarios
    syn_grid: dict[str, dict[str, dict[int, dict[str, Any]]]] = {
        sc: {p: {} for p in pols} for sc in SYNTHETIC_SCENARIOS
    }
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(_synthetic_v3_worker, sc, s, p)
            for sc in SYNTHETIC_SCENARIOS
            for s in V2_SYNTHETIC_SEEDS
            for p in pols
        ]
        for fut in as_completed(futs):
            sc, p, s, m = fut.result()
            syn_grid[sc][p][s] = m

    out["synthetic_v2_seeds"] = {
        sc: {
            p: _aggregate_synthetic([syn_grid[sc][p][s] for s in V2_SYNTHETIC_SEEDS])
            for p in pols
        }
        for sc in SYNTHETIC_SCENARIOS
    }

    # 3. Exact same 20 Legacy Toy seeds (800 x 64) as benchmark_summary.json
    toy_grid: dict[str, dict[int, dict[str, Any]]] = {p: {} for p in pols}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(_legacy_toy_v3_worker, s, p)
            for s in LEGACY_TOY_SEEDS
            for p in pols
        ]
        for fut in as_completed(futs):
            p, s, m = fut.result()
            toy_grid[p][s] = m

    toy_out: dict[str, Any] = {}
    for p in pols:
        rows = [toy_grid[p][s] for s in LEGACY_TOY_SEEDS]
        srs = np.array([r["net_sharpe"] for r in rows], dtype=np.float64)
        gsrs = np.array([r["gross_sharpe"] for r in rows], dtype=np.float64)
        costs_bps = np.array([r["ann_cost_bps"] for r in rows], dtype=np.float64)
        tos = np.array([r["daily_turnover"] for r in rows], dtype=np.float64)
        betas = np.array([r["realized_beta"] for r in rows], dtype=np.float64)
        calls = sum(r["allocator"]["calls"] for r in rows if "allocator" in r)
        fbs = sum(r["allocator"]["fallbacks"] for r in rows if "allocator" in r)
        toy_out[p] = {
            "default_seed_20261030_net_sharpe": float(toy_grid[p][20261030]["net_sharpe"]),
            "net_sharpe_mean": float(np.mean(srs)),
            "net_sharpe_std": float(np.std(srs, ddof=0)),
            "net_sharpe_median": float(np.median(srs)),
            "net_sharpe_min": float(np.min(srs)),
            "net_sharpe_max": float(np.max(srs)),
            "pct_positive_sharpe": float(np.mean(srs > 0.0) * 100.0),
            "gross_sharpe_mean": float(np.mean(gsrs)),
            "ann_cost_bps_mean": float(np.mean(costs_bps)),
            "daily_turnover_mean": float(np.mean(tos)),
            "realized_beta_mean": float(np.mean(betas)),
            "allocator_calls": int(calls),
            "allocator_fallbacks": int(fbs),
        }
    out["legacy_toy"] = toy_out
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run Premia Lab v0.3 Institutional Study.")
    parser.add_argument(
        "--experiments",
        default=",".join(EXPERIMENTS),
        help=f"Comma-separated experiments: {','.join(EXPERIMENTS)}",
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--no-legacy", action="store_true")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Summary JSON (defaults to the published file for a complete study).",
    )
    args = parser.parse_args(argv)

    exps = [e.strip() for e in args.experiments.split(",") if e.strip()]
    unknown = [e for e in exps if e not in EXPERIMENTS]
    if unknown:
        raise SystemExit(f"Unknown experiments {unknown}; available: {list(EXPERIMENTS)}")
    output = args.output
    if output is None:
        output = REPO_ROOT / "results" / "v3_study_summary.json"
        if set(exps) != set(EXPERIMENTS) or args.no_legacy:
            raise SystemExit(f"A partial study would replace {output}: pass another --output.")

    panels = {"kf49": load_kf49_panel(), "us_equities": load_us_equities_panel()}
    data = {name: panel_data_record(panel) for name, panel in panels.items()}
    for name, panel in panels.items():
        print(describe_provenance(panel, data[name]))
    summary: dict[str, Any] = {
        "schema_version": 2,
        "version": "0.3.0",
        "evaluation_protocol": {
            "n_trials_dsr": V03_TRIALS,
            "n_trials_breakdown": (
                f"{V02_TRIALS} v0.2 trials + {len(V03_SPECIFICATIONS)} v0.3 specifications: "
                + ", ".join(V03_SPECIFICATIONS)
            ),
            "n_trials_dsr_v02_policies": V02_TRIALS,
        },
        "data": data,
        "experiments": {},
    }

    if "capacity" in exps:
        print("=== Running Experiment 1: AUM Capacity & Almgren-Chriss Impact ===")
        summary["experiments"]["capacity"] = run_experiment_1_capacity(
            workers=args.workers,
            include_legacy=not args.no_legacy,
        )
    if "hybrid_risk" in exps:
        print("=== Running Experiment 2: Hybrid Fundamental + Residual PCA Risk ===")
        summary["experiments"]["hybrid_risk"] = run_experiment_2_hybrid_risk(workers=args.workers)
    if "gp_riccati" in exps:
        print("=== Running Experiment 3: Multi-Period GP Riccati vs Myopic QP ===")
        summary["experiments"]["gp_riccati"] = run_experiment_3_gp_riccati(workers=args.workers)
    if "readme_overlay" in exps:
        print("=== Running Experiment 4: v0.3 README Overlay (KF49/US Eq/Synth/Toy) ===")
        summary["experiments"]["readme_overlay"] = run_experiment_4_readme_overlay(
            workers=args.workers
        )

    cleaned = clean_json(summary)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(cleaned, separators=(",", ":")) + "\n")
    print(f"Saved {output} ({output.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")
    raise SystemExit(main())
