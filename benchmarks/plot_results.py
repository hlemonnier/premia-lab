"""Generate publication-grade benchmark figures from ``results/benchmark_summary.json``.

Completely offline and deterministic: reads only the compact summary JSON
(including monthly-resampled equity curves) and writes 3 PNGs to ``docs/figures/``:

1. ``docs/figures/kf49_equity_and_ablation.png``
2. ``docs/figures/us_equities_oos_and_costs.png``
3. ``docs/figures/synthetic_stress_suite.png``
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUMMARY = REPO_ROOT / "results" / "benchmark_summary.json"
DEFAULT_V3_SUMMARY = REPO_ROOT / "results" / "v3_study_summary.json"
DEFAULT_OUT_DIR = REPO_ROOT / "docs" / "figures"

# Colorblind-safe institutional palette
COLORS = {
    "premia_v2_full": "#0B6E4F",  # deep emerald
    "premia_v3_hybrid_risk": "#0F4C81",  # deep navy (POET PCA k=5)
    "premia_v3_impact_aware": "#1B9E77",  # bright emerald
    "premia_v3_full": "#0F4C81",  # deep navy
    "gp_riccati": "#D95F02",  # burnt orange
    "hybrid_pca_k0": "#0B6E4F",
    "hybrid_pca_k3": "#2E86AB",
    "hybrid_pca_k5": "#0F4C81",
    "legacy_n0": "#C84B31",  # muted crimson
    "rank_ls": "#2B5B84",  # slate blue
    "baseline_ols": "#7F8C8D",  # cool gray
    "premia_v2_eb": "#2E86AB",  # teal blue
    "premia_v2_base": "#D48C2E",  # warm amber
    "premia_v2_quadratic": "#8E44AD",  # muted purple
    "premia_v2_with_residuals": "#16A085",  # sea green
    "premia_v2_no_condvol": "#5D6D7E",
    "premia_v2_no_beta_shrink": "#95A5A6",
    "ridge_diag": "#A93226",
    "equal_weight": "#BDC3C7",
}

LABELS = {
    "premia_v2_full": "Premia v2 Full",
    "premia_v3_hybrid_risk": "v3 POET PCA (v0.3)",
    "premia_v3_impact_aware": "Premia v3 (AC 3/2 Impact + 2% ADV)",
    "premia_v3_full": "Premia v3 Full (PCA + AC Impact)",
    "gp_riccati": "v3 GP Riccati (v0.3)",
    "hybrid_pca_k0": "Characteristic Only (k=0)",
    "hybrid_pca_k3": "Hybrid + 3 Latent PCA",
    "hybrid_pca_k5": "Hybrid + 5 Latent PCA",
    "legacy_n0": "Legacy N0 (v1)",
    "rank_ls": "Rank L/S (Neutral)",
    "baseline_ols": "Pooled OLS (Neutral)",
    "premia_v2_eb": "v2 + EB + CondVol",
    "premia_v2_base": "v2 Base (GLS+Risk)",
    "premia_v2_quadratic": "v2 + Quadratic",
    "premia_v2_with_residuals": "v2 + Residual AR",
    "premia_v2_no_condvol": "v2 (No CondVol)",
    "premia_v2_no_beta_shrink": "v2 (No Beta Shrink)",
    "ridge_diag": "Ridge + Diag Risk",
    "equal_weight": "Equal-Weight Market",
}


def _configure_style() -> None:
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "font.size": 9.5,
            "axes.titlesize": 11,
            "axes.titleweight": "bold",
            "axes.labelsize": 9.5,
            "axes.edgecolor": "#CCCCCC",
            "axes.linewidth": 0.8,
            "grid.color": "#E5E7EB",
            "grid.linewidth": 0.6,
            "xtick.color": "#374151",
            "ytick.color": "#374151",
            "legend.frameon": True,
            "legend.facecolor": "#FFFFFF",
            "legend.edgecolor": "#E5E7EB",
            "legend.fontsize": 8.5,
            "figure.facecolor": "#FFFFFF",
            "axes.facecolor": "#FFFFFF",
        }
    )


def _parse_dates(date_strs: list[str]) -> list[dt.datetime]:
    return [dt.datetime.strptime(s, "%Y-%m-%d") for s in date_strs]


def _shade_splits(
    ax: plt.Axes,
    val_start: str,
    oos_start: str,
    end_date: str,
) -> None:
    d_val = dt.datetime.strptime(val_start, "%Y-%m-%d")
    d_oos = dt.datetime.strptime(oos_start, "%Y-%m-%d")
    d_end = dt.datetime.strptime(end_date, "%Y-%m-%d")
    ax.axvspan(d_val, d_oos, color="#F3F4F6", alpha=0.85, zorder=0)
    ax.axvspan(d_oos, d_end, color="#FEF3C7", alpha=0.45, zorder=0)
    ax.axvline(d_val, color="#9CA3AF", linestyle="--", linewidth=0.9, zorder=1)
    ax.axvline(d_oos, color="#D97706", linestyle="--", linewidth=1.1, zorder=1)


def _get_overlay(v3_summary: dict[str, Any] | None) -> dict[str, Any] | None:
    if not v3_summary:
        return None
    return v3_summary.get("experiments", {}).get("readme_overlay")


def _merged_real_panel(
    panel_dict: dict[str, Any],
    overlay_panel: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Return merged runs_by_cm and monthly_equity_1x dicts without mutating inputs."""
    runs_by_cm: dict[str, dict[str, Any]] = {
        ck: dict(pmap) for ck, pmap in panel_dict["runs"].items()
    }
    eq_dates = list(panel_dict["monthly_equity_1x"]["dates"])
    eq_series = dict(panel_dict["monthly_equity_1x"]["series"])
    if overlay_panel:
        for ck, pmap in overlay_panel.get("runs", {}).items():
            runs_by_cm.setdefault(ck, {}).update(pmap)
        ov_eq = overlay_panel.get("monthly_equity_1x", {})
        if ov_eq.get("dates") == eq_dates:
            eq_series.update(ov_eq.get("series", {}))
    return runs_by_cm, {"dates": eq_dates, "series": eq_series}


def plot_kf49_equity_and_ablation(
    summary: dict[str, Any],
    out_path: Path,
    v3_summary: dict[str, Any] | None = None,
) -> None:
    """Figure 1: 50-yr KF49 cumulative log-equity + component ablation bars (with v0.3 overlay)."""
    kf = summary["results"]["kf49"]
    overlay = _get_overlay(v3_summary)
    runs_by_cm, eq_curves = _merged_real_panel(kf, overlay.get("kf49") if overlay else None)
    dates = _parse_dates(eq_curves["dates"])

    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(14.0, 5.2), gridspec_kw={"width_ratios": [1.25, 1]}
    )

    _shade_splits(ax1, "2006-01-01", "2016-01-01", eq_curves["dates"][-1])

    order = [
        "premia_v2_full",
        "premia_v3_hybrid_risk",
        "gp_riccati",
        "legacy_n0",
        "rank_ls",
        "baseline_ols",
    ]
    runs_1x = runs_by_cm["1x"]
    max_curve_val = 1.0
    for pname in order:
        if pname not in eq_curves["series"]:
            continue
        vals = np.asarray(eq_curves["series"][pname], dtype=np.float64)
        max_curve_val = max(max_curve_val, float(np.max(vals)))
        all_sr = runs_1x[pname]["all"]["net_sharpe"]
        oos_sr = runs_1x[pname]["oos"]["net_sharpe"]
        if pname == "premia_v2_full":
            lw, ls, zo = 2.3, "-", 5
        elif pname == "premia_v3_hybrid_risk":
            lw, ls, zo = 1.85, "-.", 6
        elif pname == "gp_riccati":
            lw, ls, zo = 1.9, "-", 5
        elif pname == "legacy_n0":
            lw, ls, zo = 1.5, "-", 3
        elif pname == "rank_ls":
            lw, ls, zo = 1.15, "--", 2
        else:
            lw, ls, zo = 1.1, ":", 2
        ax1.plot(
            dates,
            vals,
            label=f"{LABELS[pname]} (All {all_sr:+.2f} | OOS {oos_sr:+.2f})",
            color=COLORS[pname],
            linewidth=lw,
            linestyle=ls,
            zorder=zo,
        )

    ax1.set_yscale("log")
    y_hi = max(2.65, max_curve_val * 1.22)
    ax1.set_ylim(0.88, y_hi)
    yticks = [v for v in (1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0) if v <= y_hi * 1.01]
    ax1.set_yticks(yticks)
    ax1.get_yaxis().set_major_formatter(matplotlib.ticker.FormatStrFormatter("%.2fx"))
    ax1.yaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
    ax1.set_title("A. Survivorship-Free Ken French 49 Industries (1975–2025, 1x Cost)")
    ax1.set_ylabel("Cumulative Net Equity ($1 start, log scale)")
    ax1.grid(True, which="major", alpha=0.8)
    ax1.xaxis.set_major_locator(mdates.YearLocator(10))
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    # Clean region annotations in upper headroom (clear of curves)
    y_top = y_hi * 0.965
    ax1.text(
        dt.datetime(1990, 6, 1),
        y_top,
        "Dev (1975–2005)",
        ha="center",
        va="top",
        fontsize=8,
        color="#4B5563",
    )
    ax1.text(
        dt.datetime(2011, 1, 1),
        y_top,
        "Val\n(06–15)",
        ha="center",
        va="top",
        fontsize=7.8,
        color="#4B5563",
    )
    ax1.text(
        dt.datetime(2021, 1, 1),
        y_top,
        "Locked OOS\n(16–25)",
        ha="center",
        va="top",
        fontsize=7.8,
        fontweight="bold",
        color="#B45309",
    )
    ax1.legend(loc="lower right", fontsize=7.3, framealpha=0.95)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)

    # Panel B: Component ablation on KF49 (Dev+Val vs Locked OOS Net Sharpe)
    ablation_order = [
        "premia_v2_full",
        "premia_v3_hybrid_risk",
        "gp_riccati",
        "premia_v2_with_residuals",
        "premia_v2_no_condvol",
        "premia_v2_no_beta_shrink",
        "premia_v2_eb",
        "premia_v2_base",
        "premia_v2_quadratic",
        "baseline_ols",
        "legacy_n0",
        "rank_ls",
    ]
    ablation_order = [p for p in ablation_order if p in runs_1x]
    y_pos = np.arange(len(ablation_order))
    dv_srs = [runs_1x[p]["dev_val"]["net_sharpe"] for p in ablation_order]
    oos_srs = [runs_1x[p]["oos"]["net_sharpe"] for p in ablation_order]
    h = 0.36

    ax2.barh(
        y_pos - h / 2,
        dv_srs,
        height=h,
        color="#0B6E4F",
        alpha=0.88,
        label="Dev+Val (1975–2015)",
    )
    ax2.barh(
        y_pos + h / 2,
        oos_srs,
        height=h,
        color="#D97706",
        alpha=0.88,
        label="Locked OOS (2016–2025)",
    )
    ax2.axvline(0.0, color="#374151", linewidth=0.9)
    ax2.set_yticks(y_pos)
    ax2.set_yticklabels([LABELS[p] for p in ablation_order], fontsize=8.0)
    ax2.invert_yaxis()
    ax2.set_xlabel("Annualized Net Sharpe Ratio (1x Cost)")
    ax2.set_title("B. Component Ablation & v0.3 Extensions: Dev+Val vs OOS")
    ax2.grid(True, axis="x", alpha=0.8)
    ax2.legend(loc="lower right", fontsize=8.0, framealpha=0.95)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def plot_us_equities_oos_and_costs(
    summary: dict[str, Any],
    out_path: Path,
    v3_summary: dict[str, Any] | None = None,
) -> None:
    """Figure 2: US Equities Dev/Val/OOS equity curves + 1x/2x/3x fee sensitivity (v0.3 overlay)."""
    eq = summary["results"]["us_equities"]
    kf = summary["results"]["kf49"]
    overlay = _get_overlay(v3_summary)
    eq_runs, eq_curves = _merged_real_panel(eq, overlay.get("us_equities") if overlay else None)
    kf_runs, _ = _merged_real_panel(kf, overlay.get("kf49") if overlay else None)
    dates = _parse_dates(eq_curves["dates"])

    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(14.0, 5.2), gridspec_kw={"width_ratios": [1.18, 1]}
    )

    _shade_splits(ax1, "2019-01-01", "2022-01-01", eq_curves["dates"][-1])

    order = [
        "premia_v2_full",
        "premia_v3_hybrid_risk",
        "gp_riccati",
        "legacy_n0",
        "rank_ls",
        "baseline_ols",
    ]
    runs_1x = eq_runs["1x"]
    for pname in order:
        if pname not in eq_curves["series"]:
            continue
        vals = np.asarray(eq_curves["series"][pname], dtype=np.float64)
        all_sr = runs_1x[pname]["all"]["net_sharpe"]
        oos_sr = runs_1x[pname]["oos"]["net_sharpe"]
        beta = runs_1x[pname]["all"]["realized_beta"]
        if pname == "premia_v2_full":
            lw, ls, zo = 2.2, "-", 5
        elif pname == "premia_v3_hybrid_risk":
            lw, ls, zo = 1.85, "-.", 6
        elif pname == "gp_riccati":
            lw, ls, zo = 1.9, "-", 5
        elif pname == "legacy_n0":
            lw, ls, zo = 1.6, "-", 3
        elif pname == "rank_ls":
            lw, ls, zo = 1.15, "--", 2
        else:
            lw, ls, zo = 1.1, ":", 2
        ax1.plot(
            dates,
            vals,
            label=f"{LABELS[pname]} (All {all_sr:+.2f} | OOS {oos_sr:+.2f} | β={beta:+.3f})",
            color=COLORS[pname],
            linewidth=lw,
            linestyle=ls,
            zorder=zo,
        )

    ax1.set_title("A. Liquid US Large-Cap Equities (180 Stocks, 2010–2025, 1x Cost)")
    ax1.set_ylabel("Cumulative Net Equity ($1 start)")
    ax1.grid(True, alpha=0.8)
    ax1.xaxis.set_major_locator(mdates.YearLocator(2))
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    ymin, ymax = ax1.get_ylim()
    ax1.set_ylim(ymin, ymax + 0.14 * (ymax - ymin))
    _, ymax2 = ax1.get_ylim()
    y_lbl = ymax2 - 0.02 * (ymax2 - ymin)
    ax1.text(
        dt.datetime(2016, 6, 1),
        ymin + 0.025 * (ymax2 - ymin),
        "Dev (10–18)",
        ha="center",
        va="bottom",
        fontsize=8,
        color="#4B5563",
    )
    ax1.text(
        dt.datetime(2020, 6, 1),
        y_lbl,
        "Val\n(19–21)",
        ha="center",
        va="top",
        fontsize=7.8,
        color="#4B5563",
    )
    ax1.text(
        dt.datetime(2024, 1, 1),
        y_lbl,
        "Locked OOS\n(22–25)",
        ha="center",
        va="top",
        fontsize=7.8,
        fontweight="bold",
        color="#B45309",
    )
    ax1.legend(loc="upper left", fontsize=7.0, framealpha=0.95)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)

    # Panel B: Fee-stress curve (1x, 2x, 3x) on BOTH real panels (full history)
    xs = [1.0, 2.0, 3.0]
    cm_keys = ["1x", "2x", "3x"]
    short_lbl = {
        "premia_v2_full": "v2 Full",
        "premia_v3_hybrid_risk": "v3 PCA",
        "gp_riccati": "v3 GP",
        "legacy_n0": "Legacy N0",
        "rank_ls": "Rank L/S",
    }
    stress_pols = (
        "premia_v2_full",
        "premia_v3_hybrid_risk",
        "gp_riccati",
        "legacy_n0",
        "rank_ls",
    )
    # Plot KF49 first (circles) then US Eq (squares) so ncol=2 forms 2 clean columns
    v3_set = ("premia_v3_hybrid_risk", "gp_riccati")
    for pname in stress_pols:
        if pname in kf_runs["1x"]:
            ys_kf = [kf_runs[ck][pname]["all"]["net_sharpe"] for ck in cm_keys]
            lw = 2.1 if pname == "premia_v2_full" else (1.7 if pname in v3_set else 1.35)
            ls = "-." if pname == "premia_v3_hybrid_risk" else "-"
            ax2.plot(
                xs,
                ys_kf,
                marker="o",
                markersize=4.5,
                linewidth=lw,
                linestyle=ls,
                color=COLORS[pname],
                label=f"{short_lbl[pname]} — KF49 (50y)",
            )
    for pname in stress_pols:
        if pname in eq_runs["1x"]:
            ys_eq = [eq_runs[ck][pname]["all"]["net_sharpe"] for ck in cm_keys]
            lw = 1.9 if pname == "premia_v2_full" else (1.6 if pname in v3_set else 1.25)
            ax2.plot(
                xs,
                ys_eq,
                marker="s",
                markersize=4.2,
                linewidth=lw,
                linestyle="--",
                color=COLORS[pname],
                alpha=0.88,
                label=f"{short_lbl[pname]} — US Eq (16y)",
            )

    ax2.axhline(0.0, color="#374151", linewidth=0.9, linestyle=":")
    ax2.set_xticks(xs)
    ax2.set_xticklabels(["1x (Base)", "2x Stress", "3x Stress"])
    ax2.set_ylim(-0.68, 1.12)
    ax2.set_xlabel("Transaction-Cost Multiplier (Proportional Spread)")
    ax2.set_ylabel("Annualized Net Sharpe Ratio (Full History)")
    ax2.set_title("B. Cost-Stress Resilience (1x / 2x / 3x One-Way Costs)")
    ax2.grid(True, alpha=0.8)
    ax2.legend(loc="lower left", fontsize=6.9, ncol=2, columnspacing=0.9, framealpha=0.95)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def plot_synthetic_stress_suite(
    summary: dict[str, Any],
    out_path: Path,
    v3_summary: dict[str, Any] | None = None,
) -> None:
    """Figure 3: 5-Scenario synthetic Sharpe + pure_null fee-burn control (with v0.3 overlay)."""
    syn = {
        sc: {"policies": dict(sdata["policies"])}
        for sc, sdata in summary["results"]["synthetic"]["scenarios"].items()
    }
    toy = dict(summary["results"]["legacy_toy"]["policies"])
    overlay = _get_overlay(v3_summary)
    if overlay:
        for sc, pmap in overlay.get("synthetic_v2_seeds", {}).items():
            if sc in syn:
                syn[sc]["policies"].update(pmap)
        toy.update(overlay.get("legacy_toy", {}))

    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(14.0, 5.2), gridspec_kw={"width_ratios": [1.38, 1]}
    )

    scen_keys = [
        ("stationary_linear_factor", "Stationary\nLinear+Factor"),
        ("regime_flip", "Regime\nFlip"),
        ("nonlinear_residual_ar", "Nonlinear +\nResid AR"),
        ("crisis_high_cost", "Crisis +\n3x Cost"),
        ("legacy_toy", "Legacy Toy\n(20 seeds)"),
    ]
    pols = [
        p
        for p in (
            "premia_v2_full",
            "premia_v3_hybrid_risk",
            "gp_riccati",
            "legacy_n0",
            "rank_ls",
            "baseline_ols",
        )
        if p in toy
    ]
    x = np.arange(len(scen_keys))
    w = 0.80 / len(pols)

    for j, pname in enumerate(pols):
        means = []
        stds = []
        for sk, _ in scen_keys:
            if sk == "legacy_toy":
                means.append(toy[pname]["net_sharpe_mean"])
                stds.append(toy[pname]["net_sharpe_std"])
            else:
                pm = syn[sk]["policies"][pname]
                means.append(pm["net_sharpe_mean"])
                stds.append(pm["net_sharpe_std"])
        offset = (j - (len(pols) - 1) / 2.0) * w
        ax1.bar(
            x + offset,
            means,
            width=w,
            yerr=stds,
            capsize=2.0,
            color=COLORS[pname],
            alpha=0.9,
            label=LABELS[pname],
            error_kw={"elinewidth": 0.8, "ecolor": "#374151"},
        )

    ax1.axhline(0.0, color="#374151", linewidth=0.9)
    ax1.set_xticks(x)
    ax1.set_xticklabels([lbl for _, lbl in scen_keys], fontsize=8.4)
    ax1.set_ylim(-0.15, 3.05)
    ax1.set_ylabel("Annualized Net Sharpe Ratio (mean ± 1 SD)")
    ax1.set_title("A. Multi-Regime Synthetic Stress Suite & 20-Seed Legacy Toy")
    ax1.grid(True, axis="y", alpha=0.8)
    ax1.legend(loc="upper right", fontsize=7.4, ncol=2, framealpha=0.95)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)

    # Panel B: pure_null zero-signal control — Fee Burn (bps/yr) & Max Drawdown (%)
    null_pols = [
        "premia_v2_full",
        "premia_v3_hybrid_risk",
        "gp_riccati",
        "premia_v2_eb",
        "legacy_n0",
        "baseline_ols",
        "rank_ls",
        "premia_v2_base",
        "ridge_diag",
    ]
    null_data = syn["pure_null"]["policies"]
    null_pols = [p for p in null_pols if p in null_data]
    y = np.arange(len(null_pols))
    fees = [null_data[p]["ann_cost_bps_mean"] for p in null_pols]
    dds = [abs(null_data[p]["max_drawdown_pct_mean"]) for p in null_pols]

    bars = ax2.barh(
        y,
        fees,
        height=0.60,
        color=[COLORS[p] for p in null_pols],
        alpha=0.9,
    )
    for bar, fee, dd in zip(bars, fees, dds):
        ax2.text(
            fee + max(fees) * 0.02,
            bar.get_y() + bar.get_height() / 2.0,
            f"{fee:.1f} bp | MaxDD -{dd:.1f}%",
            va="center",
            fontsize=7.7,
            color="#1F2937",
        )
    ax2.set_yticks(y)
    ax2.set_yticklabels([LABELS[p] for p in null_pols], fontsize=8.0)
    ax2.invert_yaxis()
    ax2.set_xlim(0.0, max(fees) * 1.44)
    ax2.set_xlabel("Annualized Fee Drag Under Pure White-Noise Null (bps / yr)")
    ax2.set_title("B. Zero-Signal Null Control (Lower Is Better)")
    ax2.grid(True, axis="x", alpha=0.8)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def plot_capacity_curve_and_impact(v3_summary: dict[str, Any], out_path: Path) -> None:
    """Figure 4 (v0.3): Real US Equities Net Sharpe vs AUM & Dollar P&L / Cost breakdown."""
    cap = v3_summary["experiments"]["capacity"]
    pols = cap["policies"]
    order = [
        p
        for p in (
            "premia_v3_impact_aware",
            "premia_v3_full",
            "gp_riccati",
            "premia_v2_full",
            "legacy_n0",
        )
        if p in pols
    ]
    cap_labels = {
        "premia_v3_impact_aware": "Premia v3 (AC 3/2 + 2% ADV)",
        "premia_v3_full": "Premia v3 Full (PCA + AC)",
        "gp_riccati": "GP (2013) Multi-Period Riccati",
        "premia_v2_full": "Premia v2 (Impact-Naive QP)",
        "legacy_n0": "Legacy N0 (v1, Impact-Naive)",
    }
    cap_colors = {
        "premia_v3_impact_aware": "#0B6E4F",
        "premia_v3_full": "#0F4C81",
        "gp_riccati": "#D95F02",
        "premia_v2_full": "#64748B",
        "legacy_n0": "#C84B31",
    }

    def _fmt_aum(aum_m: float) -> str:
        return f"${aum_m / 1000.0:g}B" if aum_m >= 1000.0 else f"${aum_m:.0f}M"

    with plt.rc_context({"text.parse_math": False}):
        fig, (ax1, ax2) = plt.subplots(
            1, 2, figsize=(13.8, 5.1), gridspec_kw={"width_ratios": [1.12, 1.0]}
        )

        # Panel A: Net Sharpe vs AUM (log scale, $1M..$1B)
        for pname in order:
            curve = pols[pname]["all"]["curve"]
            nz = [pt for pt in curve if pt["aum_millions"] >= 1.0]
            xs = [pt["aum_millions"] for pt in nz]
            ys = [pt["net_sharpe"] for pt in nz]
            sr0 = pols[pname]["all"]["zero_aum_net_sharpe"]
            a50 = pols[pname]["all"]["aum_50pct_sr_millions"]
            a50_str = f"A50={_fmt_aum(a50)}" if a50 is not None else "A50>$1B"
            is_v3 = pname in ("premia_v3_impact_aware", "premia_v3_full", "gp_riccati")
            lw = 2.3 if is_v3 else 1.7
            ls = "-" if is_v3 else "--"
            ax1.plot(
                xs,
                ys,
                marker="o",
                markersize=4.5,
                linewidth=lw,
                linestyle=ls,
                color=cap_colors[pname],
                label=f"{cap_labels[pname]} (SR0 {sr0:+.2f}, {a50_str})",
            )

        ax1.axhline(0.0, color="#374151", linewidth=0.9, linestyle=":")
        ax1.set_xscale("log")
        ax1.set_xticks([1, 10, 25, 50, 100, 250, 500, 1000])
        ax1.get_xaxis().set_major_formatter(
            matplotlib.ticker.FuncFormatter(lambda v, _: f"${int(v)}M" if v < 1000 else "$1B")
        )
        ax1.set_ylim(-0.07, 0.98)
        ax1.set_xlabel("Assets Under Management (USD, log scale; Almgren-Chriss Y = 0.5)")
        ax1.set_ylabel("Annualized Net Sharpe Ratio (2010–2025)")
        ax1.set_title("A. Almgren–Chriss Capacity Curve (180 US Equities, 2010–2025)")
        ax1.grid(True, which="major", alpha=0.8)
        ax1.legend(loc="lower left", fontsize=7.6, framealpha=0.95)
        ax1.spines["top"].set_visible(False)
        ax1.spines["right"].set_visible(False)

        # Panel B: Annual Net Dollar P&L ($M/yr) vs AUM
        for pname in order:
            curve = pols[pname]["all"]["curve"]
            nz = [pt for pt in curve if pt["aum_millions"] >= 1.0]
            xs = [pt["aum_millions"] for pt in nz]
            pnls = [pt["ann_dollar_pnl_millions"] for pt in nz]
            peak_m = pols[pname]["all"]["peak_ann_dollar_pnl_millions"]
            peak_a = pols[pname]["all"]["peak_pnl_aum_millions"]
            is_v3 = pname in ("premia_v3_impact_aware", "premia_v3_full", "gp_riccati")
            lw = 2.3 if is_v3 else 1.7
            ls = "-" if is_v3 else "--"
            ax2.plot(
                xs,
                pnls,
                marker="s",
                markersize=4.5,
                linewidth=lw,
                linestyle=ls,
                color=cap_colors[pname],
                label=f"{cap_labels[pname]} (Peak ${peak_m:.2f}M/yr @ {_fmt_aum(peak_a)})",
            )

        ax2.axhline(0.0, color="#374151", linewidth=0.9, linestyle=":")
        ax2.set_xscale("log")
        ax2.set_xticks([1, 10, 25, 50, 100, 250, 500, 1000])
        ax2.get_xaxis().set_major_formatter(
            matplotlib.ticker.FuncFormatter(lambda v, _: f"${int(v)}M" if v < 1000 else "$1B")
        )
        ax2.set_ylim(-0.8, 10.7)
        ax2.set_xlabel("Assets Under Management (USD, log scale)")
        ax2.set_ylabel("Annualized Net Dollar P&L ($M / year)")
        ax2.set_title("B. Dollar Capacity Envelope (Net P&L After Spread + Impact)")
        ax2.grid(True, which="major", alpha=0.8)
        ax2.legend(loc="upper left", fontsize=7.5, framealpha=0.95)
        ax2.spines["top"].set_visible(False)
        ax2.spines["right"].set_visible(False)

        fig.tight_layout()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=130, bbox_inches="tight")
        plt.close(fig)


def plot_hybrid_risk_and_gp_riccati(v3_summary: dict[str, Any], out_path: Path) -> None:
    """Figure 5 (v0.3): Hybrid PCA Risk Calibration + Multi-Period GP Riccati vs Myopic QP."""
    hyb = v3_summary["experiments"]["hybrid_risk"]
    gp = v3_summary["experiments"]["gp_riccati"]

    with plt.rc_context({"text.parse_math": False}):
        fig, (ax1, ax2) = plt.subplots(
            1, 2, figsize=(13.8, 5.1), gridspec_kw={"width_ratios": [1.0, 1.18]}
        )

        # Panel A: Ex-Ante Volatility Calibration (Realized/Predicted Vol Ratio, ideal = 1.0)
        k_pols = ["hybrid_pca_k0", "hybrid_pca_k3", "hybrid_pca_k5"]
        groups = [
            (
                "US Eq\n(16y)",
                lambda p: hyb["us_equities"]["runs"][p]["all"]["risk_calibration"]["vol_ratio"],
            ),
            (
                "US Eq\n(OOS)",
                lambda p: hyb["us_equities"]["runs"][p]["oos"]["risk_calibration"]["vol_ratio"],
            ),
            (
                "KF49\n(50y)",
                lambda p: hyb["kf49"]["runs"][p]["all"]["risk_calibration"]["vol_ratio"],
            ),
            (
                "Synth:\nLinear",
                lambda p: hyb["synthetic_fresh"]["stationary_linear_factor"][p]["risk_calibration"][
                    "vol_ratio_mean"
                ],
            ),
            (
                "Synth:\nNull",
                lambda p: hyb["synthetic_fresh"]["pure_null"][p]["risk_calibration"][
                    "vol_ratio_mean"
                ],
            ),
        ]
        x = np.arange(len(groups))
        w = 0.25
        for j, kp in enumerate(k_pols):
            vals = [fn(kp) for _, fn in groups]
            offset = (j - 1) * w
            bars = ax1.bar(
                x + offset,
                vals,
                width=w,
                color=COLORS.get(kp, "#333333"),
                alpha=0.92,
                label=LABELS.get(kp, kp),
            )
            for bar, v in zip(bars, vals):
                if v is not None:
                    ax1.text(
                        bar.get_x() + bar.get_width() / 2.0,
                        v + 0.003,
                        f"{v:.2f}",
                        ha="center",
                        va="bottom",
                        fontsize=7.2,
                        color="#1F2937",
                    )

        ax1.axhline(
            1.0,
            color="#B45309",
            linewidth=1.3,
            linestyle="--",
            zorder=5,
            label="Ideal Calibration (1.00)",
        )
        ax1.set_xticks(x)
        ax1.set_xticklabels([g for g, _ in groups], fontsize=8.4)
        ax1.set_ylabel("Realized / Ex-Ante Volatility Ratio  std(r / sigma_hat)")
        ax1.set_title("A. Hybrid Fundamental + Residual PCA Risk Calibration")
        ax1.set_ylim(0.85, 1.15)
        ax1.grid(True, axis="y", alpha=0.8)
        ax1.legend(loc="upper right", fontsize=7.5, framealpha=0.95)
        ax1.spines["top"].set_visible(False)
        ax1.spines["right"].set_visible(False)

        # Panel B: Multi-Period GP Riccati vs Myopic L1 Convex QP (1x & 3x spread costs + Synth)
        comp_labels = [
            "US Eq\n(16y 1x)",
            "US Eq\n(16y 3x)",
            "KF49\n(50y 1x)",
            "KF49\n(50y 3x)",
            "Synth\nLinear",
            "Synth\nCrisis 3x",
        ]
        qp_vals = [
            gp["us_equities"]["runs"]["1x"]["premia_v2_full"]["all"]["net_sharpe"],
            gp["us_equities"]["runs"]["3x"]["premia_v2_full"]["all"]["net_sharpe"],
            gp["kf49"]["runs"]["1x"]["premia_v2_full"]["all"]["net_sharpe"],
            gp["kf49"]["runs"]["3x"]["premia_v2_full"]["all"]["net_sharpe"],
            gp["synthetic_fresh"]["stationary_linear_factor"]["premia_v2_full"]["net_sharpe_mean"],
            gp["synthetic_fresh"]["crisis_high_cost"]["premia_v2_full"]["net_sharpe_mean"],
        ]
        gp_vals = [
            gp["us_equities"]["runs"]["1x"]["gp_riccati"]["all"]["net_sharpe"],
            gp["us_equities"]["runs"]["3x"]["gp_riccati"]["all"]["net_sharpe"],
            gp["kf49"]["runs"]["1x"]["gp_riccati"]["all"]["net_sharpe"],
            gp["kf49"]["runs"]["3x"]["gp_riccati"]["all"]["net_sharpe"],
            gp["synthetic_fresh"]["stationary_linear_factor"]["gp_riccati"]["net_sharpe_mean"],
            gp["synthetic_fresh"]["crisis_high_cost"]["gp_riccati"]["net_sharpe_mean"],
        ]
        x2 = np.arange(len(comp_labels))
        w2 = 0.35
        b1 = ax2.bar(
            x2 - w2 / 2,
            qp_vals,
            width=w2,
            color=COLORS["premia_v2_full"],
            alpha=0.92,
            label="Myopic L1 QP + H_eff(t) (v2 Full)",
        )
        b2 = ax2.bar(
            x2 + w2 / 2,
            gp_vals,
            width=w2,
            color=COLORS["gp_riccati"],
            alpha=0.92,
            label="Exact Multi-Period GP (2013) Riccati",
        )
        for bars in (b1, b2):
            for bar in bars:
                h = bar.get_height()
                ax2.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    h + 0.04,
                    f"{h:.2f}",
                    ha="center",
                    va="bottom",
                    fontsize=7.3,
                    color="#1F2937",
                )
        ax2.axhline(0.0, color="#374151", linewidth=0.9)
        ax2.set_xticks(x2)
        ax2.set_xticklabels(comp_labels, fontsize=8.3)
        ax2.set_ylim(0.0, max(max(qp_vals), max(gp_vals)) * 1.15)
        ax2.set_ylabel("Annualized Net Sharpe Ratio (Proportional Spread Costs)")
        ax2.set_title("B. Multi-Period GP Riccati vs Single-Period L1 Convex QP")
        ax2.grid(True, axis="y", alpha=0.8)
        ax2.legend(loc="upper left", fontsize=7.8, framealpha=0.95)
        ax2.spines["top"].set_visible(False)
        ax2.spines["right"].set_visible(False)

        fig.tight_layout()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=130, bbox_inches="tight")
        plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Premia Lab benchmark figures.")
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    parser.add_argument("--v3-summary", type=Path, default=DEFAULT_V3_SUMMARY)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)

    summary = json.loads(args.summary.read_text())
    v3_summary: dict[str, Any] | None = None
    if args.v3_summary is not None and args.v3_summary.exists():
        v3_summary = json.loads(args.v3_summary.read_text())
    _configure_style()

    p1 = args.out_dir / "kf49_equity_and_ablation.png"
    p2 = args.out_dir / "us_equities_oos_and_costs.png"
    p3 = args.out_dir / "synthetic_stress_suite.png"

    plot_kf49_equity_and_ablation(summary, p1, v3_summary=v3_summary)
    plot_us_equities_oos_and_costs(summary, p2, v3_summary=v3_summary)
    plot_synthetic_stress_suite(summary, p3, v3_summary=v3_summary)
    generated = [p1, p2, p3]

    if v3_summary is not None:
        p4 = args.out_dir / "capacity_curve_and_impact.png"
        p5 = args.out_dir / "hybrid_risk_and_gp_riccati.png"
        plot_capacity_curve_and_impact(v3_summary, p4)
        plot_hybrid_risk_and_gp_riccati(v3_summary, p5)
        generated.extend([p4, p5])

    print("Generated figures:\n" + "\n".join(f"  {p}" for p in generated))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
