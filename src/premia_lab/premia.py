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
from .transforms import DAY_CHUNK, build_daily_designs, ewma_sums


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
    mass: np.ndarray,
    mass2: np.ndarray,
    cfg: PremiaConfig,
    *,
    is_ols: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Solve daily regularized normal equations with optional Fama-MacBeth EB shrinkage.

    Inputs are stacked over days (leading axis) and every day is solved independently.
    """
    n_days, P = h_sum.shape
    eye = np.eye(P, dtype=np.float64)
    m = mass[:, None, None]

    G_bar = 0.5 * (G_sum + G_sum.transpose(0, 2, 1)) / m
    h_bar = h_sum / mass[:, None]
    t_eff = (mass * mass) / np.maximum(mass2, 1e-12)

    diag_g = np.diagonal(G_bar, axis1=1, axis2=2)
    floor_g = 1e-8 * np.maximum(np.mean(diag_g, axis=1, keepdims=True), 1e-12)
    pen_diag = np.ones_like(diag_g) if is_ols else np.maximum(diag_g, floor_g)

    if not cfg.eb_shrinkage:
        pen = (cfg.ridge * pen_diag)[:, :, None] * eye
        G_reg = G_bar + pen + floor_g[:, :, None] * eye
        theta = np.linalg.solve(G_reg, h_bar[:, :, None])[:, :, 0]
        return theta, np.ones(n_days), np.full(n_days, np.nan)

    # Sample-size-scaled stabilizing ridge (vanishes cleanly as t_eff grows)
    prior_scale = cfg.ridge / np.maximum(t_eff / 126.0, 1.0)
    pen = (prior_scale[:, None] * pen_diag)[:, :, None] * eye
    G_reg = G_bar + pen + floor_g[:, :, None] * eye
    G_inv = np.linalg.inv(G_reg)
    theta = (G_inv @ h_bar[:, :, None])[:, :, 0]

    # Fama-MacBeth sandwich covariance of theta_hat (robust to omitted latent factors!)
    S_bar = 0.5 * (S_sum + S_sum.transpose(0, 2, 1)) / m - h_bar[:, :, None] * h_bar[:, None, :]
    ev_s, Q_s = np.linalg.eigh(0.5 * (S_bar + S_bar.transpose(0, 2, 1)))
    S_psd = (Q_s * np.maximum(ev_s, 1e-16)[:, None, :]) @ Q_s.transpose(0, 2, 1)
    V_rob = (G_inv @ S_psd @ G_inv) / np.maximum(t_eff, 1.0)[:, None, None]
    V_rob = 0.5 * (V_rob + V_rob.transpose(0, 2, 1))

    # Regularize V_rob lightly for Wald inversion stability
    v_diag = np.maximum(np.diagonal(V_rob, axis1=1, axis2=2), 1e-18)
    V_reg = V_rob + (1e-6 * np.mean(v_diag, axis=1))[:, None, None] * eye
    wald = np.empty(n_days, dtype=np.float64)
    try:
        wald[:] = (theta[:, None, :] @ np.linalg.solve(V_reg, theta[:, :, None]))[:, 0, 0]
    except np.linalg.LinAlgError:
        for i in range(n_days):
            try:
                wald[i] = theta[i] @ np.linalg.solve(V_reg[i], theta[i])
            except np.linalg.LinAlgError:
                wald[i] = np.sum((theta[i] * theta[i]) / v_diag[i])
    wald = np.maximum(wald, 0.0)

    # Global multivariate James-Stein factor (crushes pure-null noise trading). Characteristics
    # without any data so far cannot add to the Wald statistic, so they do not count in P.
    if cfg.eb_strength > 0.0:
        n_live = np.count_nonzero(diag_g > 0.0, axis=1)
        c_global = np.maximum(0.0, 1.0 - (cfg.eb_strength * n_live) / np.maximum(wald, 1e-12))
    else:
        c_global = np.ones(n_days, dtype=np.float64)

    # Per-factor Empirical Bayes SNR shrinkage (suppresses noisy dead factors)
    if cfg.eb_elementwise_prior > 0.0:
        t2 = (theta * theta) / v_diag
        c_elem = t2 / (t2 + cfg.eb_elementwise_prior)
    else:
        c_elem = np.ones_like(theta)

    return c_global[:, None] * (c_elem * theta), c_global, wald


def _normal_equations(
    D: np.ndarray,
    y: np.ndarray,
    d: np.ndarray | None,
    M_fac: np.ndarray | None,
) -> tuple[np.ndarray, np.ndarray]:
    """Daily intercept-free normal equations ``(G_u, h_u)`` of cross-sectional regressions.

    ``D (days, N, P)`` and ``y (days, N)`` are designs and labels, ``d`` the specific variances
    (``None`` for unweighted OLS) and ``M_fac`` the factor risk roots (``None`` for WLS).
    """
    n_days, N, P = D.shape
    if d is None:
        D_c = D - D.mean(axis=1, keepdims=True)
        y_c = y - y.mean(axis=1, keepdims=True)
        D_t = D_c.transpose(0, 2, 1)
        return (D_t @ D_c) / N, (D_t @ y_c[:, :, None])[:, :, 0] / N

    V = np.concatenate([np.ones((n_days, N, 1)), D, y[:, :, None]], axis=2)
    Vi = V / d[:, :, None]
    if M_fac is None:
        precision_V = Vi
    else:
        Mi = M_fac / d[:, :, None]
        M_t = M_fac.transpose(0, 2, 1)
        cap_mat = np.eye(M_fac.shape[2], dtype=np.float64) + M_t @ Mi
        precision_V = Vi - Mi @ np.linalg.solve(cap_mat, M_t @ Vi)

    # Profile out an unpenalized intercept in the precision metric
    norm_int = np.sum(precision_V[:, :, 0], axis=1)
    invalid = ~(np.isfinite(norm_int) & (norm_int > 0.0))
    if invalid.any():
        precision_V[invalid] = Vi[invalid]
        norm_int = np.sum(precision_V[:, :, 0], axis=1)
    proj = precision_V[:, :, 1:] - precision_V[:, :, 0:1] * (
        np.sum(precision_V[:, :, 1:], axis=1, keepdims=True) / norm_int[:, None, None]
    )
    D_t = D.transpose(0, 2, 1)
    G = D_t @ proj[:, :, :P]
    return 0.5 * (G + G.transpose(0, 2, 1)), (D_t @ proj[:, :, P:])[:, :, 0]


def _feature_persistence(designs: np.ndarray, cfg: PremiaConfig) -> np.ndarray:
    """Causal EWMA autocorrelation of each feature between consecutive published panels."""
    T, _, P = designs.shape
    phi = np.full((T, P), 0.95, dtype=np.float64)
    if T <= 3:
        return phi
    cs_corr = np.empty((T - 3, P), dtype=np.float64)
    for lo in range(1, T - 2, DAY_CHUNK):
        D = designs[lo : min(lo + DAY_CHUNK, T - 2) + 1]
        norms = np.linalg.norm(D, axis=1)
        denom = np.maximum(norms[:-1] * norms[1:], 1e-12)
        cs_corr[lo - 1 : lo + len(D) - 2] = np.sum(D[:-1] * D[1:], axis=1) / denom
    a_phi = 2.0 ** (-1.0 / cfg.persistence_half_life)
    num = ewma_sums(np.clip(cs_corr, 0.0, 0.999), a_phi, 0.0)
    den = ewma_sums(np.ones((T - 3, 1), dtype=np.float64), a_phi, 0.0)
    phi[3:] = np.clip(num / den, 0.0, 0.999)
    return phi


def run_premia_model(
    returns: np.ndarray,
    characteristics: np.ndarray,
    betas: np.ndarray,
    market: np.ndarray,
    risk_series: RiskSeries,
    cfg: PremiaConfig,
    *,
    alpha_designs: np.ndarray | None = None,
    risk_designs: np.ndarray | None = None,
) -> PremiaSeries:
    """Run the strictly causal Fama-MacBeth premia estimator.

    Row ``t`` of the returned :class:`PremiaSeries` uses strictly observations
    ``< t`` (zero look-ahead). Each day's regression uses the stocks with an observed return.
    """
    observed = np.isfinite(returns)
    R = np.where(observed, np.asarray(returns, dtype=np.float64), 0.0)
    X = np.asarray(characteristics, dtype=np.float64)
    T, N = R.shape
    K = X.shape[2]
    P = (2 * K if cfg.include_quadratic else K) + (1 if cfg.include_beta_in_alpha else 0)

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

    is_ols = cfg.estimator_mode == "ols"
    is_gls = cfg.estimator_mode == "gls"
    if alpha_designs is None:
        alpha_designs = build_daily_designs(X, betas, cfg, include_beta=cfg.include_beta_in_alpha)
    if risk_designs is None and is_gls:
        risk_designs = build_daily_designs(X, betas, cfg, include_beta=cfg.include_beta_in_risk)

    feature_persistence = _feature_persistence(alpha_designs, cfg)
    y = R - betas * market[:, None]
    inv_fac_scale = 1.0 / np.sqrt(cfg.factor_risk_scale)
    decays = (
        2.0 ** (-1.0 / cfg.slow_half_life),
        2.0 ** (-1.0 / cfg.fast_half_life),
    )
    horizons = decays if cfg.fast_blend > 0.0 else decays[:1]
    # Running sums per horizon: grams, moments, score covariances, masses, squared masses
    sums: list[list[np.ndarray | float]] = [[0.0] * 5 for _ in horizons]

    # Row t = u + 1 trains on labels up to day u, whose pair uses the design from u - 1 and the
    # causal beta[u] (all < u). The first 4 days come before the factor covariance has rank.
    u = 1
    while u < T - 1:
        stop = min(5 if u < 5 else u + DAY_CHUNK, T - 1)
        D_u = alpha_designs[u:stop]
        d_u: np.ndarray | None = None
        M_fac: np.ndarray | None = None
        if not is_ols:
            # Risk model at index u uses strictly rows < u (strict causality!)
            d_u = np.maximum(risk_series.specific_var[u:stop], cfg.variance_floor)
            if is_gls and u >= 5:
                roots = risk_series.factor_cov_roots[u:stop] * inv_fac_scale
                M_fac = risk_designs[u:stop] @ roots
        G_u, h_u = _normal_equations(D_u, y[u:stop], d_u, M_fac)
        for i in np.flatnonzero(~observed[u:stop].all(axis=1)):
            seen = np.flatnonzero(observed[u + i])
            if seen.size == 0:
                G_u[i], h_u[i] = 0.0, 0.0
                continue
            rows = np.ix_([i], seen)
            G_day, h_day = _normal_equations(
                D_u[rows],
                y[u:stop][rows],
                None if d_u is None else d_u[rows],
                None if M_fac is None else M_fac[rows],
            )
            G_u[i], h_u[i] = G_day[0], h_day[0]

        ones = np.ones(stop - u, dtype=np.float64)
        updates = (G_u, h_u, h_u[:, :, None] * h_u[:, None, :], ones, ones)
        ready = np.arange(u, stop) >= cfg.min_training_days
        solved = []
        for acc, decay in zip(sums, horizons, strict=True):
            rates = (decay, decay, decay, decay, decay * decay)
            paths = [ewma_sums(x, a, y0) for x, a, y0 in zip(updates, rates, acc, strict=True)]
            acc[:] = [path[-1] for path in paths]
            if ready.any():
                solved.append(_solve_horizon(*(path[ready] for path in paths), cfg, is_ols=is_ols))

        if ready.any():
            w_f = cfg.fast_blend
            combined, eb, wald = solved[0]
            if w_f > 0.0:
                combined, eb, wald = (
                    (1.0 - w_f) * slow + w_f * fast
                    for slow, fast in zip(solved[0], solved[1], strict=True)
                )

            # Smooth warmup ramp to avoid discontinuous step jumps
            rows = np.arange(u, stop)[ready] + 1
            if cfg.warmup_ramp_days > 0:
                elapsed = rows - cfg.min_training_days
                ramp = np.minimum(1.0, elapsed / cfg.warmup_ramp_days)[:, None]
            else:
                ramp = 1.0
            premia[rows] = ramp * combined
            eb_shrinkage_factor[rows] = eb
            wald_stat[rows] = wald

            # Predict row t using strictly X[t - 1] and betas[t]
            expected_returns[rows] = (alpha_designs[rows] @ premia[rows][:, :, None])[:, :, 0]
        u = stop

    if not np.isfinite(expected_returns).all():
        raise RuntimeError("nonfinite premia expected returns")

    return PremiaSeries(
        expected_returns=expected_returns,
        premia=premia,
        feature_persistence=feature_persistence,
        eb_shrinkage_factor=eb_shrinkage_factor,
        wald_stat=wald_stat,
    )
