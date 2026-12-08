"""Realistic multi-regime synthetic market generator with known ground truth.

Replaces the toy homoskedastic demo generator with 5 named stress scenarios
that exercise every component of a cross-sectional quant pipeline:

1. ``stationary_linear_factor``: correlated features with mixed persistence,
   heterogeneous betas [0.4, 2.0], 8 latent sector/style factors (~25–30% of
   residual variance), GARCH(1,1) factor vol, Student-t(5) fat tails,
   liquidity-linked costs, constant moderate linear premia.
2. ``regime_flip``: same risk/cost structure with periodic sign-flipping
   characteristic premia (tests adaptive estimation vs estimation noise).
3. ``nonlinear_residual_ar``: adds concave quadratic curvature on 3 features
   plus cross-sectional idiosyncratic AR(1) mean-reversion (tests whether
   quadratic & residual overlays work when true signal is present).
4. ``pure_null``: identical risk, fat tails, betas, and costs, with **zero**
   true alpha (tests false-positive / overtrading control under the null).
5. ``crisis_high_cost``: linear+factor premia + two severe crisis/vol-spike
   regimes (-35% market drawdowns, 3x vol) + 3x higher trading costs
   (tests drawdown control, crisis beta neutrality, solvency & cost discipline).

Also provides ``generate_legacy_toy_panel`` reproducing the exact original
``examples/synthetic_demo.py`` DGP for multi-seed apples-to-apples comparisons.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

SYNTHETIC_SCENARIOS: tuple[str, ...] = (
    "stationary_linear_factor",
    "regime_flip",
    "nonlinear_residual_ar",
    "pure_null",
    "crisis_high_cost",
)


@dataclass(frozen=True)
class SyntheticPanel:
    """Synthetic market panel with exact ground-truth diagnostics."""

    name: str
    seed: int
    returns: np.ndarray  # (T, N)
    characteristics: np.ndarray  # (T, N, K)
    costs: np.ndarray  # (N,)
    market_returns: np.ndarray  # (T,)
    true_betas: np.ndarray  # (N,)
    true_alpha: np.ndarray  # (T, N), ground-truth conditional expected idiosyncratic return
    metadata: dict[str, Any] = field(default_factory=dict)


def _cross_standardize_day(mat: np.ndarray) -> np.ndarray:
    """Standardize (N, K) cross-section to zero mean, unit variance."""
    mu = mat.mean(axis=0, keepdims=True)
    sd = np.maximum(mat.std(axis=0, keepdims=True), 1e-12)
    return (mat - mu) / sd


def _generate_correlated_features(
    rng: np.random.Generator,
    days: int,
    stocks: int,
    n_features: int = 13,
) -> np.ndarray:
    """Correlated AR(1) cross-sectional characteristics with mixed half-lives."""
    # Block-correlated innovation covariance (pairwise correlations ~0.35 within blocks)
    corr = np.eye(n_features, dtype=np.float64)
    blocks = [(0, 4), (4, 10), (10, n_features)]
    for lo, hi in blocks:
        for i in range(lo, hi):
            for j in range(lo, hi):
                if i != j:
                    corr[i, j] = 0.35
    chol = np.linalg.cholesky(corr)

    # Mixed persistence: fast (hl ~ 5d), medium (hl ~ 30d), slow (hl ~ 250d)
    phis = np.linspace(0.87, 0.997, n_features)
    innov_sd = np.sqrt(1.0 - phis * phis)

    x = np.empty((days, stocks, n_features), dtype=np.float64)
    z0 = rng.normal(size=(stocks, n_features)) @ chol.T
    x[0] = _cross_standardize_day(z0)
    for t in range(1, days):
        eps = rng.normal(size=(stocks, n_features)) @ chol.T
        raw = phis[None, :] * x[t - 1] + innov_sd[None, :] * eps
        x[t] = _cross_standardize_day(raw)
    return x


def _simulate_garch_vol(
    rng: np.random.Generator,
    days: int,
    base_daily_vol: float,
    omega_frac: float = 0.04,
    alpha: float = 0.08,
    beta: float = 0.88,
    df: float = 6.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Simulate a GARCH(1,1) volatility path and Student-t standardized shocks."""
    base_var = base_daily_vol**2
    omega = omega_frac * base_var
    h = np.empty(days, dtype=np.float64)
    shocks = rng.standard_t(df=df, size=days) / np.sqrt(df / (df - 2.0))
    shocks = np.clip(shocks, -8.0, 8.0)
    h[0] = base_var
    for t in range(1, days):
        h[t] = omega + alpha * (h[t - 1] * shocks[t - 1] ** 2) + beta * h[t - 1]
        h[t] = min(h[t], 16.0 * base_var)
    return np.sqrt(h), shocks


def generate_synthetic_scenario(
    scenario: str,
    *,
    days: int = 2520,
    stocks: int = 100,
    n_features: int = 13,
    n_factors: int = 8,
    seed: int = 20260101,
) -> SyntheticPanel:
    """Generate a realistic multi-regime synthetic market panel for ``scenario``."""
    if scenario not in SYNTHETIC_SCENARIOS:
        raise ValueError(f"Unknown scenario {scenario!r}; valid: {SYNTHETIC_SCENARIOS}")
    if days < 400 or stocks < 10:
        raise ValueError("Require days >= 400 and stocks >= 10.")

    rng = np.random.default_rng(seed)
    x = _generate_correlated_features(rng, days, stocks, n_features=n_features)

    # Heterogeneous market betas spanning [0.4, 2.0] with cross-sectional mean 1.0
    raw_betas = rng.lognormal(mean=0.0, sigma=0.32, size=stocks)
    true_betas = np.clip(raw_betas, 0.4, 2.0)
    true_betas = true_betas / true_betas.mean()

    # Latent sector/style factor loadings (8 factors explaining ~25–30% of non-market variance)
    # Mix sparse sector assignments with continuous style loadings
    loadings = rng.normal(0.0, 0.35, size=(stocks, n_factors))
    sector_ids = np.arange(stocks) % n_factors
    for i in range(stocks):
        loadings[i, sector_ids[i]] += 0.9
    # Orthogonalize loadings to true_betas so factor risk is strictly residual to market
    proj = (true_betas @ loadings) / float(true_betas @ true_betas)
    loadings = loadings - np.outer(true_betas, proj)
    # Normalize each stock's factor loading energy
    loadings = loadings / np.maximum(np.linalg.norm(loadings, axis=1, keepdims=True), 1e-8)

    # Cross-sectionally heterogeneous base idiosyncratic vols (~18% to ~42% ann, median ~27%)
    stock_idio_vol = rng.uniform(0.011, 0.026, size=stocks)
    # Liquidity-linked one-way costs correlated with vol (2–15 bps; 3x in crisis_high_cost)
    cost_noise = rng.uniform(-1.5, 1.5, size=stocks)
    base_cost_bps = np.clip(2.0 + 480.0 * (stock_idio_vol - 0.009) + cost_noise, 2.0, 15.0)
    if scenario == "crisis_high_cost":
        base_cost_bps = base_cost_bps * 3.0  # 6–45 bps stress
    costs = (base_cost_bps * 1e-4).astype(np.float64)

    # Market return with GARCH(1,1) vol (~15% annualized base) + fat tails
    mkt_vol, mkt_z = _simulate_garch_vol(rng, days, base_daily_vol=0.0095, df=6.0)
    mkt_drift = np.full(days, 0.00032, dtype=np.float64)  # ~8% ann equity premium
    vol_regime_mult = np.ones(days, dtype=np.float64)

    if scenario == "crisis_high_cost":
        # Two sharp market crashes + 3x vol regimes (e.g. days 900..1020 and 1900..2020)
        for c_start in (int(days * 0.36), int(days * 0.75)):
            c_end = min(days, c_start + 100)
            mkt_drift[c_start:c_end] = -0.0040  # severe drawdown
            vol_regime_mult[c_start:c_end] = 2.8

    market = mkt_drift + (mkt_vol * vol_regime_mult) * mkt_z

    # Latent factor returns with GARCH vol (~0.0085 daily per factor -> ~25-30% residual var share)
    fac_rets = np.empty((days, n_factors), dtype=np.float64)
    for f in range(n_factors):
        fv, fz = _simulate_garch_vol(rng, days, base_daily_vol=0.0095, df=6.0)
        fac_rets[:, f] = (fv * vol_regime_mult) * fz

    # Student-t(5) idiosyncratic shocks
    t_scale = np.sqrt(5.0 / 3.0)
    idio_z = rng.standard_t(df=5.0, size=(days, stocks)) / t_scale
    idio_z = np.clip(idio_z, -9.0, 9.0)
    idio = idio_z * (stock_idio_vol[None, :] * vol_regime_mult[:, None])

    # Ground-truth conditional expected return alpha[t] predicted by x[t-1] (and lagged idio)
    true_alpha = np.zeros((days, stocks), dtype=np.float64)

    # Base linear slope vector: realistic cross-sectional IC (~0.025–0.035 combined)
    # Zero on 5 nuisance features, moderate signal on 8 features
    base_theta = np.array(
        [
            0.00020,
            -0.00018,
            0.00016,
            -0.00014,
            0.00000,
            0.00000,
            0.00000,
            0.00000,
            0.00000,
            0.00015,
            -0.00022,
            0.00017,
            -0.00019,
        ][:n_features],
        dtype=np.float64,
    )
    if n_features > len(base_theta):
        base_theta = np.pad(base_theta, (0, n_features - len(base_theta)))

    returns = np.empty((days, stocks), dtype=np.float64)
    prev_idio = np.zeros(stocks, dtype=np.float64)

    for t in range(days):
        alpha_t = np.zeros(stocks, dtype=np.float64)
        if t >= 1:
            xm1 = x[t - 1]
            if scenario == "stationary_linear_factor":
                alpha_t = xm1 @ base_theta
            elif scenario == "crisis_high_cost":
                # Stronger signal before costs so 3x cost discipline separates policies
                alpha_t = xm1 @ (1.15 * base_theta)
            elif scenario == "regime_flip":
                # Slow core stays stable; fast/medium sleeves flip sign every ~600 days
                phase = np.cos(2.0 * np.pi * t / 1200.0)
                theta_t = base_theta.copy()
                theta_t[:4] *= phase
                theta_t[9:] *= 0.6 + 0.6 * np.sin(2.0 * np.pi * t / 900.0)
                alpha_t = xm1 @ theta_t
            elif scenario == "nonlinear_residual_ar":
                # Linear premia + concave quadratic curvature + cross-sectional residual AR(1)
                lin = xm1 @ (0.75 * base_theta)
                quad_cols = xm1[:, -3:]
                quad_centered = (
                    quad_cols * quad_cols - np.mean(quad_cols * quad_cols, axis=0, keepdims=True)
                ) / np.sqrt(2.0)
                curv = quad_centered @ np.array([-0.00028, -0.00020, -0.00018], dtype=np.float64)
                ar_rev = -0.065 * prev_idio
                alpha_t = lin + curv + ar_rev
            elif scenario == "pure_null":
                alpha_t = np.zeros(stocks, dtype=np.float64)

        # Center alpha_t cross-sectionally so alpha is purely cross-sectional stock selection
        alpha_t = alpha_t - alpha_t.mean()
        true_alpha[t] = alpha_t

        sys_ret = true_betas * market[t] + loadings @ fac_rets[t]
        idio_t = idio[t]
        returns[t] = np.clip(alpha_t + sys_ret + idio_t, -0.60, 0.80)
        prev_idio = idio_t

    # Compute exact oracle diagnostics (gross cross-sectional IC & signal R^2)
    alpha_flat = true_alpha[1:]
    ret_flat = returns[1:]
    if scenario == "pure_null":
        mean_ic = 0.0
        sig_r2 = 0.0
        oracle_gross_sr = 0.0
    else:
        ics = [
            float(np.corrcoef(alpha_flat[t], ret_flat[t])[0, 1])
            for t in range(len(alpha_flat))
            if np.std(alpha_flat[t]) > 1e-12
        ]
        mean_ic = float(np.mean(ics))
        sig_r2 = float(np.var(alpha_flat) / max(np.var(ret_flat), 1e-12))
        # Theoretical zero-cost dollar/beta-neutral oracle gross Sharpe (w ~ alpha / var)
        oracle_rets = []
        inv_v = 1.0 / (stock_idio_vol**2)
        for t in range(253, days - 1):
            w = true_alpha[t] * inv_v
            # Project orthogonal to [1, true_betas]
            A = np.column_stack([np.ones(stocks), true_betas])
            w = w - A @ np.linalg.lstsq(A, w, rcond=None)[0]
            gross_w = float(np.abs(w).sum())
            if gross_w > 1e-12:
                w = w / gross_w
            oracle_rets.append(float(w @ returns[t]))
        ora = np.asarray(oracle_rets, dtype=np.float64)
        oracle_gross_sr = float(np.sqrt(252.0) * ora.mean() / max(ora.std(ddof=0), 1e-12))

    # Equal-weight panel market
    ew_market = returns.mean(axis=1)
    return SyntheticPanel(
        name=scenario,
        seed=seed,
        returns=returns,
        characteristics=x,
        costs=costs,
        market_returns=ew_market,
        true_betas=true_betas,
        true_alpha=true_alpha,
        metadata={
            "scenario": scenario,
            "seed": seed,
            "days": days,
            "stocks": stocks,
            "n_features": n_features,
            "n_factors": n_factors,
            "true_beta_min": float(true_betas.min()),
            "true_beta_max": float(true_betas.max()),
            "cost_bps_min": float(costs.min() * 1e4),
            "cost_bps_median": float(np.median(costs) * 1e4),
            "cost_bps_max": float(costs.max() * 1e4),
            "true_mean_ic": mean_ic,
            "true_signal_r2": sig_r2,
            "oracle_gross_sharpe": oracle_gross_sr,
        },
    )


def generate_legacy_toy_panel(
    days: int = 800,
    stocks: int = 64,
    seed: int = 20261030,
) -> SyntheticPanel:
    """Exact replica of the original ``examples/synthetic_demo.py`` generator."""
    if days < 254 or stocks < 2:
        raise ValueError("Use at least 254 days and 2 stocks.")
    rng = np.random.default_rng(seed)
    x = np.empty((days, stocks, 13), dtype=np.float64)
    x[0] = rng.normal(size=(stocks, 13))
    for t in range(1, days):
        x[t] = 0.985 * x[t - 1] + np.sqrt(1.0 - 0.985**2) * rng.normal(size=(stocks, 13))
    coefficients = np.linspace(-0.00008, 0.00008, 13)
    market = rng.normal(0.00005, 0.004, size=(days, 1))
    errors = rng.normal(0.0, 0.008, size=(days, stocks))
    returns = market + errors
    true_alpha = np.zeros((days, stocks), dtype=np.float64)
    for t in range(1, days):
        true_alpha[t] = x[t - 1] @ coefficients
        returns[t] += true_alpha[t]
    costs = np.linspace(0.0002, 0.0008, stocks)
    return SyntheticPanel(
        name="legacy_toy",
        seed=seed,
        returns=returns,
        characteristics=x,
        costs=costs,
        market_returns=returns.mean(axis=1),
        true_betas=np.ones(stocks, dtype=np.float64),
        true_alpha=true_alpha,
        metadata={"scenario": "legacy_toy", "seed": seed, "days": days, "stocks": stocks},
    )
