"""Unified precision-weighted Fama-MacBeth premia estimation with Empirical Bayes shrinkage.

Key upgrades over legacy N0:
- Single unified causal streaming estimator supporting ``gls`` (exact Woodbury
  precision with intercept profiling), ``wls`` (inverse specific variance), and
  ``ols`` (unweighted) modes for transparent ablations.
- Reuses the single-pass causal risk series (no redundant recomputation and no
  hardcoded ``13`` feature assumption).
- Fama-MacBeth sandwich covariance + multivariate James-Stein / Empirical Bayes
  SNR shrinkage, preventing noise trading under zero-signal regimes while
  preserving genuine cross-sectional premia.
- Tracks causal per-feature cross-sectional persistence ``phi_k`` for
  Garleanu-Pedersen (2013) cost-aware decay weighting at rebalance time.
- Smooth warmup ramp (no abrupt regime jumps at fixed magic dates).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import PremiaConfig
from .risk import RiskSeries
from .transforms import build_design_matrix


@dataclass
class PremiaSeries:
    """Strictly causal premia and persistence series aligned to forecast row ``t``."""

    expected_returns: np.ndarray     # (T, N): baseline expected returns D_t @ premia[t]
    premia: np.ndarray               # (T, P): causal estimated factor premia
    feature_persistence: np.ndarray  # (T, P): causal cross-sectional autocorrelation phi_k
    eb_shrinkage_factor: np.ndarray  # (T,): global James-Stein shrinkage factor (mean across hor.)
    wald_stat: np.ndarray            # (T,): robust Fama-MacBeth Wald statistic


def _solve_horizon(
    G_sum: np.ndarray,
    h_sum: np.ndarray,
    S_sum: np.ndarray,
    mass: float,
    mass2: float,
    cfg: PremiaConfig,
    *,
    is_ols: bool,
) -> tuple[np.ndarray, float, float]:
    """Solve regularized normal equations with optional Fama-MacBeth Empirical Bayes shrinkage."""
    P = G_sum.shape[0]
    if mass <= 0.0:
        return np.zeros(P, dtype=np.float64), 0.0, 0.0

    G_bar = 0.5 * (G_sum + G_sum.T) / mass
    h_bar = h_sum / mass
    t_eff = (mass * mass) / max(mass2, 1e-12)

    diag_g = np.diag(G_bar)
    scale_g = max(float(np.mean(diag_g)), 1e-12)
    floor_g = 1e-8 * scale_g

    if not cfg.eb_shrinkage:
        if is_ols:
            pen = cfg.ridge * np.eye(P, dtype=np.float64)
        else:
            pen = cfg.ridge * np.diag(np.maximum(diag_g, floor_g))
        G_reg = G_bar + pen + floor_g * np.eye(P, dtype=np.float64)
        theta = np.linalg.solve(G_reg, h_bar)
        return theta, 1.0, float("nan")

    # Sample-size-scaled stabilizing ridge (vanishes cleanly as t_eff grows)
    prior_scale = cfg.ridge / max(t_eff / 126.0, 1.0)
    if is_ols:
        pen = prior_scale * np.eye(P, dtype=np.float64)
    else:
        pen = prior_scale * np.diag(np.maximum(diag_g, floor_g))
    G_reg = G_bar + pen + floor_g * np.eye(P, dtype=np.float64)
    G_inv = np.linalg.inv(G_reg)
    theta = G_inv @ h_bar

    # Fama-MacBeth sandwich covariance of theta_hat (robust to omitted latent factors!)
    S_bar = 0.5 * (S_sum + S_sum.T) / mass - np.outer(h_bar, h_bar)
    ev_s, Q_s = np.linalg.eigh(0.5 * (S_bar + S_bar.T))
    S_psd = (Q_s * np.maximum(ev_s, 1e-16)) @ Q_s.T
    V_rob = (G_inv @ S_psd @ G_inv) / max(t_eff, 1.0)
    V_rob = 0.5 * (V_rob + V_rob.T)

    # Regularize V_rob lightly for Wald inversion stability
    v_diag = np.maximum(np.diag(V_rob), 1e-18)
    V_reg = V_rob + (1e-6 * float(np.mean(v_diag))) * np.eye(P, dtype=np.float64)
    try:
        wald = float(theta @ np.linalg.solve(V_reg, theta))
    except np.linalg.LinAlgError:
        wald = float(np.sum((theta * theta) / v_diag))
    wald = max(wald, 0.0)

    # Global multivariate James-Stein factor (crushes pure-null noise trading)
    if cfg.eb_strength > 0.0:
        c_global = max(0.0, 1.0 - (cfg.eb_strength * P) / max(wald, 1e-12))
    else:
        c_global = 1.0

    # Per-factor Empirical Bayes SNR shrinkage (suppresses noisy dead factors)
    if cfg.eb_elementwise_prior > 0.0:
        t2 = (theta * theta) / v_diag
        c_elem = t2 / (t2 + cfg.eb_elementwise_prior)
    else:
        c_elem = np.ones(P, dtype=np.float64)

    theta_eb = c_global * (c_elem * theta)
    return theta_eb, c_global, wald


def run_premia_model(
    returns: np.ndarray,
    characteristics: np.ndarray,
    betas: np.ndarray,
    market: np.ndarray,
    risk_series: RiskSeries,
    cfg: PremiaConfig,
    *,
    alpha_designs: list[np.ndarray] | None = None,
    risk_designs: list[np.ndarray] | None = None,
) -> PremiaSeries:
    """Run the strictly causal Fama-MacBeth premia estimator.

    Row ``t`` of the returned :class:`PremiaSeries` uses strictly observations
    ``< t`` (zero look-ahead).
    """
    R = np.where(np.isfinite(returns), np.asarray(returns, dtype=np.float64), 0.0)
    X = np.asarray(characteristics, dtype=np.float64)
    T, N = R.shape
    K = X.shape[2]
    P = (2 * K if cfg.include_quadratic else K) + (1 if cfg.include_beta_in_alpha else 0)
    M = risk_series.factor_cov_roots.shape[1]

    expected_returns = np.zeros((T, N), dtype=np.float64)
    premia = np.zeros((T, P), dtype=np.float64)
    feature_persistence = np.full((T, P), 0.95, dtype=np.float64)
    eb_shrinkage_factor = np.zeros(T, dtype=np.float64)
    wald_stat = np.zeros(T, dtype=np.float64)

    if T <= 2:
        return PremiaSeries(
            expected_returns=expected_returns,
            premia=premia,
            feature_persistence=feature_persistence,
            eb_shrinkage_factor=eb_shrinkage_factor,
            wald_stat=wald_stat,
        )

    decays = (
        2.0 ** (-1.0 / cfg.slow_half_life),
        2.0 ** (-1.0 / cfg.fast_half_life),
    )
    grams = [np.zeros((P, P), dtype=np.float64), np.zeros((P, P), dtype=np.float64)]
    moments = [np.zeros(P, dtype=np.float64), np.zeros(P, dtype=np.float64)]
    score_covs = [np.zeros((P, P), dtype=np.float64), np.zeros((P, P), dtype=np.float64)]
    masses = [0.0, 0.0]
    masses2 = [0.0, 0.0]

    # Causal feature persistence EWMA state
    a_phi = 2.0 ** (-1.0 / cfg.persistence_half_life)
    phi_num = np.zeros(P, dtype=np.float64)
    phi_den = 0.0
    D_prev_persist: np.ndarray | None = None

    ones = np.ones(N, dtype=np.float64)
    inv_fac_scale = 1.0 / np.sqrt(cfg.factor_risk_scale)
    eye_M = np.eye(M, dtype=np.float64)
    is_ols = cfg.estimator_mode == "ols"
    pairs = 0

    for t in range(2, T):
        u = t - 1
        # Training pair at label u uses design from u - 1 and causal beta[u] (all < u)
        if alpha_designs is not None:
            D_u = alpha_designs[u]
        else:
            D_u = build_design_matrix(
                X[u - 1], betas[u], cfg, include_beta=cfg.include_beta_in_alpha
            )

        # Update feature persistence causally between consecutive published panels
        if D_prev_persist is not None:
            n_prev = np.linalg.norm(D_prev_persist, axis=0)
            n_cur = np.linalg.norm(D_u, axis=0)
            denom_n = np.maximum(n_prev * n_cur, 1e-12)
            cs_corr = np.sum(D_prev_persist * D_u, axis=0) / denom_n
            phi_num = a_phi * phi_num + np.clip(cs_corr, 0.0, 0.999)
            phi_den = a_phi * phi_den + 1.0
        D_prev_persist = D_u
        phi_cur = np.clip(phi_num / phi_den, 0.0, 0.999) if phi_den > 0.0 else np.full(P, 0.95)
        feature_persistence[t] = phi_cur

        y_u = R[u] - betas[u] * market[u]

        # Build precision-weighted cross-sectional normal equations (G_u, h_u)
        # Risk model at index u uses strictly rows < u (strict causality!)
        if is_ols:
            D_c = D_u - D_u.mean(axis=0, keepdims=True)
            y_c = y_u - y_u.mean()
            G_u = (D_c.T @ D_c) / N
            h_u = (D_c.T @ y_c) / N
        else:
            d_u = np.maximum(risk_series.specific_var[u], cfg.variance_floor)
            V = np.column_stack([ones, D_u, y_u])
            Vi = V / d_u[:, None]

            if cfg.estimator_mode == "gls" and u >= 5:
                L_u = risk_series.factor_cov_roots[u] * inv_fac_scale
                if risk_designs is not None:
                    B_u = risk_designs[u]
                else:
                    B_u = build_design_matrix(
                        X[u - 1], betas[u], cfg, include_beta=cfg.include_beta_in_risk
                    )
                M_mat = B_u @ L_u
                Mi = M_mat / d_u[:, None]
                cap_mat = eye_M + M_mat.T @ Mi
                precision_V = Vi - Mi @ np.linalg.solve(cap_mat, M_mat.T @ Vi)
            else:
                # WLS mode (or earliest 4 days before factor covariance has rank)
                precision_V = Vi

            # Profile out an unpenalized intercept in the precision metric
            norm_int = float(np.sum(precision_V[:, 0]))
            if not np.isfinite(norm_int) or norm_int <= 0.0:
                precision_V = Vi
                norm_int = float(np.sum(precision_V[:, 0]))
            proj = precision_V[:, 1:] - precision_V[:, 0:1] * (
                np.sum(precision_V[:, 1:], axis=0, keepdims=True) / norm_int
            )
            G_u = D_u.T @ proj[:, :P]
            G_u = 0.5 * (G_u + G_u.T)
            h_u = D_u.T @ proj[:, P]

        pairs += 1
        h_outer = np.outer(h_u, h_u)
        for k, decay in enumerate(decays):
            grams[k] = decay * grams[k] + G_u
            moments[k] = decay * moments[k] + h_u
            score_covs[k] = decay * score_covs[k] + h_outer
            masses[k] = decay * masses[k] + 1.0
            masses2[k] = (decay * decay) * masses2[k] + 1.0

        if pairs < cfg.min_training_days:
            continue

        theta_slow, eb_s, wald_s = _solve_horizon(
            grams[0], moments[0], score_covs[0], masses[0], masses2[0], cfg, is_ols=is_ols
        )
        if cfg.fast_blend > 0.0:
            theta_fast, eb_f, wald_f = _solve_horizon(
                grams[1], moments[1], score_covs[1], masses[1], masses2[1], cfg, is_ols=is_ols
            )
            w_f = cfg.fast_blend
            combined = (1.0 - w_f) * theta_slow + w_f * theta_fast
            eb_avg = (1.0 - w_f) * eb_s + w_f * eb_f
            wald_avg = (1.0 - w_f) * wald_s + w_f * wald_f
        else:
            combined = theta_slow
            eb_avg = eb_s
            wald_avg = wald_s

        # Smooth warmup ramp to avoid discontinuous step jumps
        if cfg.warmup_ramp_days > 0:
            ramp = min(1.0, (pairs - cfg.min_training_days + 1) / cfg.warmup_ramp_days)
        else:
            ramp = 1.0

        premia[t] = ramp * combined
        eb_shrinkage_factor[t] = eb_avg
        wald_stat[t] = wald_avg

        # Predict row t using strictly X[t - 1] and betas[t]
        if alpha_designs is not None:
            D_pred = alpha_designs[t]
        else:
            D_pred = build_design_matrix(
                X[t - 1], betas[t], cfg, include_beta=cfg.include_beta_in_alpha
            )
        expected_returns[t] = D_pred @ premia[t]

    if not np.isfinite(expected_returns).all():
        raise RuntimeError("nonfinite premia expected returns")

    return PremiaSeries(
        expected_returns=expected_returns,
        premia=premia,
        feature_persistence=feature_persistence,
        eb_shrinkage_factor=eb_shrinkage_factor,
        wald_stat=wald_stat,
    )
