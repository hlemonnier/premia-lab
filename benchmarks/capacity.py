"""Almgren–Chriss AUM capacity sweep utilities for Premia Lab v0.3."""

from __future__ import annotations

import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Any, Callable

import numpy as np

from benchmarks.baselines import make_legacy_n0_baseline
from benchmarks.data_loader import (
    MarketPanel,
    compute_causal_adv,
    compute_causal_vol,
    load_us_equities_panel,
)
from benchmarks.features import build_equity_features, estimate_equity_costs
from benchmarks.summary import dsr_trials
from premia_lab.backtest import run_backtest, slice_result
from premia_lab.metrics import capacity_summary, summarize_backtest

DEFAULT_AUM_GRID: tuple[float, ...] = (
    0.0,
    1e6,
    10e6,
    25e6,
    50e6,
    100e6,
    250e6,
    500e6,
    1e9,
)


def adv_liquidity_stats(panel: MarketPanel, adv: np.ndarray) -> dict[str, dict[str, float]]:
    """Summarize cross-sectional stock-median daily dollar ADV ($M/day) by split."""
    out: dict[str, dict[str, float]] = {}
    for label, start_date in (("2010_2025", "2010-01-01"), ("2022_2025_oos", "2022-01-01")):
        mask = panel.dates >= start_date
        sub = adv[mask] / 1e6
        med_by_stock = np.median(sub, axis=0)
        out[label] = {
            "p10_millions": float(np.percentile(med_by_stock, 10)),
            "median_millions": float(np.median(med_by_stock)),
            "p90_millions": float(np.percentile(med_by_stock, 90)),
            "min_millions": float(np.min(med_by_stock)),
            "max_millions": float(np.max(med_by_stock)),
        }
    return out


def _make_v3_policy(pname: str) -> Any:
    """Instantiate a named policy cleanly inside main or spawned worker processes."""
    if pname == "legacy_n0":
        return make_legacy_n0_baseline()

    from premia_lab import PremiaPolicy, make_preset

    if pname == "gp_riccati":
        from premia_lab import GarleanuPedersenPolicy

        # impact_aware=True is a no-op at aum=0 (bit-exact with premia_v2_full)
        # and enforces the institutional 2% ADV cap when aum > 0.
        return GarleanuPedersenPolicy(make_preset("premia_v3_impact_aware"))
    if pname == "gp_riccati_impact":
        from premia_lab import GarleanuPedersenPolicy

        return GarleanuPedersenPolicy(make_preset("premia_v3_impact_aware"))
    if pname.startswith("hybrid_pca_k"):
        k = int(pname.split("_k")[1])
        return PremiaPolicy(make_preset("premia_v2_full", latent_pca_factors=k))
    return PremiaPolicy.from_preset(pname)


def _capacity_policy_worker(
    pname: str,
    aum_grid: tuple[float, ...],
    impact_coeff: float,
    split: str,
) -> tuple[str, dict[str, Any]]:
    """Worker: run one policy across the entire AUM grid, computing forecast once."""
    for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_k, "1")

    panel = load_us_equities_panel()
    characteristics = build_equity_features(panel)
    costs = estimate_equity_costs(panel)
    adv = compute_causal_adv(panel)
    sigma = compute_causal_vol(panel)

    end_idx = panel.end_index_for_split(split)
    dev_start_idx = int(np.searchsorted(panel.dates, panel.splits["dev"][0], side="left"))
    start_day = max(252, dev_start_idx - 1)

    policy = _make_v3_policy(pname)
    pre_fc = None
    pre_fc_s = 0.0
    if pname != "legacy_n0" and hasattr(policy, "forecast") and callable(policy.forecast):
        if hasattr(policy, "reset") and callable(policy.reset):
            policy.reset()
        t0 = time.perf_counter()
        pre_fc = policy.forecast(panel.returns[:end_idx], characteristics[:end_idx])
        pre_fc_s = time.perf_counter() - t0

    pts_all: list[tuple[float, dict[str, Any]]] = []
    pts_oos: list[tuple[float, dict[str, Any]]] = []
    alloc_totals = {"calls": 0, "fallbacks": 0}

    for aum in aum_grid:
        p_inst = _make_v3_policy(pname) if pname == "legacy_n0" else policy
        res = run_backtest(
            returns=panel.returns,
            characteristics=characteristics,
            costs=costs,
            policy=p_inst,
            start_day=start_day,
            end_day=end_idx,
            dates=panel.dates,
            policy_name=pname,
            market_returns=panel.market_returns,
            precomputed_forecast=pre_fc,
            precomputed_forecast_seconds=pre_fc_s,
            aum=float(aum),
            adv=adv if aum > 0.0 else None,
            sigma=sigma if aum > 0.0 else None,
            impact_coeff=impact_coeff,
        )
        if "allocator" in res.metadata:
            alloc_totals["calls"] += int(res.metadata["allocator"]["calls"])
            alloc_totals["fallbacks"] += int(res.metadata["allocator"]["fallbacks"])

        facs_all = {k: v[res.scored_indices] for k, v in panel.factors.items()}
        m_all = summarize_backtest(res, n_trials=dsr_trials(pname), factors=facs_all)
        pts_all.append((float(aum), m_all))

        if res.scored_dates is not None:
            mask_oos = panel.date_mask(res.scored_dates, "oos")
            if int(mask_oos.sum()) >= 30:
                sub_oos = slice_result(res, mask_oos)
                facs_oos = {k: v[sub_oos.scored_indices] for k, v in panel.factors.items()}
                m_oos = summarize_backtest(sub_oos, n_trials=dsr_trials(pname), factors=facs_oos)
                pts_oos.append((float(aum), m_oos))

    result_obj: dict[str, Any] = {
        "policy": pname,
        "all": capacity_summary(pts_all),
        "allocator_totals": alloc_totals,
    }
    if pts_oos:
        result_obj["oos"] = capacity_summary(pts_oos)
    return pname, result_obj


def run_aum_capacity_sweep(
    policy_names: tuple[str, ...],
    *,
    aum_grid: tuple[float, ...] = DEFAULT_AUM_GRID,
    impact_coeff: float = 0.5,
    split: str = "all",
    workers: int = 1,
    policy_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Run Almgren–Chriss AUM capacity sweep on US Equities across ``policy_names``."""
    panel = load_us_equities_panel()
    adv = compute_causal_adv(panel)

    results_by_policy: dict[str, dict[str, Any]] = {}
    if workers > 1 and policy_factory is None:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_capacity_policy_worker, pname, aum_grid, impact_coeff, split)
                for pname in policy_names
            ]
            for fut in as_completed(futs):
                pname, res = fut.result()
                results_by_policy[pname] = res
    else:
        for pname in policy_names:
            _, res = _capacity_policy_worker(pname, aum_grid, impact_coeff, split)
            results_by_policy[pname] = res

    return {
        "panel": panel.name,
        "impact_coeff": float(impact_coeff),
        "aum_grid_millions": [float(a / 1e6) for a in aum_grid],
        "adv_stats": adv_liquidity_stats(panel, adv),
        "policies": {p: results_by_policy[p] for p in policy_names},
    }
