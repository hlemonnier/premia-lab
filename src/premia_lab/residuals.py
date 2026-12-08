"""Pooled cross-sectional idiosyncratic residual mean-reversion model.

Replaces legacy N0's O(W N^2) per-stock hard-thresholding correlation scan
(``|rho| > 3/sqrt(504)``) with a clean O(T N) pooled cross-sectional AR(1) /
Avellaneda-Lee style residual z-score estimator:
- Reuses causal residuals ``u`` and lagged specific variances ``d`` from
  :mod:`premia_lab.risk` (zero redundant recomputation).
- Pools cross-sectional ``(x_{s-1}, z_s)`` pairs across all ``N`` stocks to
  achieve high statistical power on realistic equity short-term reversal ICs
  (``-0.02`` to ``-0.05``) while controlling false positives via Fama-MacBeth
  robust SE Empirical Bayes shrinkage.
- Projects predicted residual alpha orthogonally to ``[1, B_{t-1}]`` so it
  never double-counts factor premia, and reports its own fast persistence
  ``phi_res`` for cost-aware gating at rebalance time.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import PremiaConfig
from .risk import RiskSeries
from .transforms import build_design_matrix


@dataclass
class ResidualSeries:
    """Strictly causal pooled idiosyncratic residual overlay aligned to row ``t``."""

    residual_alpha: np.ndarray  # (T, N): orthogonalized residual alpha in return units
    pooled_slope: np.ndarray    # (T,): shrunk pooled AR(1) slope on EWMA residual z-score
    pooled_tstat: np.ndarray    # (T,): causal Fama-MacBeth t-stat of pooled slope
    persistence: float          # Theoretical EWMA decay persistence 2^(-1/hl)


def run_residual_model(
    characteristics: np.ndarray,
    betas: np.ndarray,
    risk_series: RiskSeries,
    baseline_alpha: np.ndarray,
    cfg: PremiaConfig,
    *,
    alpha_designs: list[np.ndarray] | None = None,
) -> ResidualSeries:
    """Compute strictly causal pooled cross-sectional residual alpha.

    Row ``t`` uses strictly observations ``< t``. Returns zeros when
    ``cfg.use_residual_alpha=False``.
    """
    u = risk_series.residuals
    d = risk_series.specific_var
    T, N = u.shape
    persistence = float(2.0 ** (-1.0 / cfg.residual_half_life))

    res_alpha = np.zeros((T, N), dtype=np.float64)
    pooled_slope = np.zeros(T, dtype=np.float64)
    pooled_tstat = np.zeros(T, dtype=np.float64)

    if (not cfg.use_residual_alpha) or T <= 3:
        return ResidualSeries(
            residual_alpha=res_alpha,
            pooled_slope=pooled_slope,
            pooled_tstat=pooled_tstat,
            persistence=persistence,
        )

    X = np.asarray(characteristics, dtype=np.float64)

    # Causal standardized residuals: u[s] standardized by specific_var[s] (computed from < s!)
    z = np.zeros((T, N), dtype=np.float64)
    z[1:] = np.clip(u[1:] / np.sqrt(np.maximum(d[1:], cfg.variance_floor)), -5.0, 5.0)
    z[1:] -= z[1:].mean(axis=1, keepdims=True)

    # Fast EWMA of standardized residuals (O(T N))
    ew_decay = persistence
    x_ew = np.zeros((T, N), dtype=np.float64)
    val = np.zeros(N, dtype=np.float64)
    ew_mass = 0.0
    for s in range(1, T - 1):
        val = ew_decay * val + z[s]
        ew_mass = ew_decay * ew_mass + 1.0
        lvl = val / ew_mass
        x_ew[s] = lvl - lvl.mean()

    # Pooled Fama-MacBeth cross-sectional slope EWMA (strictly causal)
    a_sl = 2.0 ** (-1.0 / cfg.residual_slope_half_life)
    b_sum = 0.0
    b2_sum = 0.0
    w_sl = 0.0
    w_sl2 = 0.0
    pairs = 0
    ones = np.ones(N, dtype=np.float64)

    for t in range(3, T):
        # Matured training pair: predictor x_ew[t - 2] -> realized z[t - 1]
        xp = x_ew[t - 2]
        yp = z[t - 1]
        sxx = float(xp @ xp)
        if sxx > 1e-12:
            b_day = float((xp @ yp) / sxx)
            b_sum = a_sl * b_sum + b_day
            b2_sum = a_sl * b2_sum + b_day * b_day
            w_sl = a_sl * w_sl + 1.0
            w_sl2 = (a_sl * a_sl) * w_sl2 + 1.0
            pairs += 1

        if pairs < cfg.residual_min_days or w_sl <= 0.0:
            continue

        b_mean = b_sum / w_sl
        b_var = max(b2_sum / w_sl - b_mean * b_mean, 1e-12)
        t_eff = (w_sl * w_sl) / max(w_sl2, 1e-12)
        se = np.sqrt(b_var / max(t_eff, 1.0))
        t_stat = b_mean / max(se, 1e-12)
        pooled_tstat[t] = t_stat

        # Empirical Bayes shrinkage on pooled slope (high power on real reversal, flat on null)
        shrink = max(0.0, 1.0 - (cfg.residual_eb_strength / max(t_stat * t_stat, 1e-12)))
        slope = float(np.clip(shrink * b_mean, -cfg.residual_slope_cap, cfg.residual_slope_cap))
        pooled_slope[t] = slope
        if abs(slope) <= 1e-15:
            continue

        # Predict row t using x_ew[t - 1] and causal specific_var[t] (both strictly < t)
        extra = np.sqrt(np.maximum(d[t], cfg.variance_floor)) * (slope * x_ew[t - 1])

        # Project orthogonally to [1, alpha_design(t)] so factor premia are not double-counted
        if alpha_designs is not None:
            D_t = alpha_designs[t]
        else:
            D_t = build_design_matrix(
                X[t - 1], betas[t], cfg, include_beta=cfg.include_beta_in_alpha
            )
        P_cols = D_t.shape[1]
        if N > P_cols + 4:
            D_aug = np.column_stack([ones, D_t])
            G = (D_aug.T @ D_aug) / N + 1e-8 * np.eye(P_cols + 1, dtype=np.float64)
            extra = extra - D_aug @ np.linalg.solve(G, (D_aug.T @ extra) / N)
        else:
            extra = extra - extra.mean()

        # Soft RMS cap relative to baseline when baseline is active (or bounded standalone)
        base_rms = float(np.sqrt(np.mean(baseline_alpha[t] ** 2)))
        extra_rms = float(np.sqrt(np.mean(extra ** 2)))
        if base_rms > 1e-12 and extra_rms > 1e-30:
            limit = cfg.residual_rms_cap_ratio * base_rms
            if extra_rms > limit:
                extra = extra * (limit / extra_rms)

        res_alpha[t] = extra

    return ResidualSeries(
        residual_alpha=res_alpha,
        pooled_slope=pooled_slope,
        pooled_tstat=pooled_tstat,
        persistence=persistence,
    )
