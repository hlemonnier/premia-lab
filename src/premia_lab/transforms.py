"""Causal cross-sectional feature transforms and shrinkage beta estimators.

All transformations are strictly cross-sectional at a single published date or
strictly trailing over rows ``< t``. No future information is accessed.
"""
from __future__ import annotations

import math

import numpy as np
from scipy.special import ndtri
from scipy.stats import rankdata

from .config import PremiaConfig


def _clean_vector(v: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return float64 copy and finite mask for a 1D cross-sectional vector."""
    arr = np.asarray(v, dtype=np.float64)
    finite = np.isfinite(arr)
    return arr, finite


def standardize_vector(
    v: np.ndarray,
    *,
    method: str = "rank_gauss",
    clip: float = 4.0,
) -> np.ndarray:
    """Standardize a 1D cross-sectional vector safely (NaN-safe, zero-mean).

    - ``rank_gauss``: van der Waerden normal scores ``Phi^{-1}(rank / (n_valid + 1))``
      with average-rank tie handling, re-centered and clipped to ``[-clip, clip]``.
      Missing (NaN/inf) entries map to ``0.0`` (cross-sectional neutral).
    - ``winsorized_z``: robust MAD-winsorized z-score (clips outliers at
      ``median +/- clip * 1.4826 * MAD`` *before* mean/std normalization so a
      single extreme outlier cannot collapse the cross-section).
    """
    arr, finite = _clean_vector(v)
    n = arr.size
    out = np.zeros(n, dtype=np.float64)
    n_valid = int(np.count_nonzero(finite))
    if n_valid <= 1:
        return out

    vals = arr[finite]
    if float(np.ptp(vals)) <= 1e-15:
        return out

    if method == "rank_gauss":
        ranks = rankdata(vals, method="average")
        u = ranks / (n_valid + 1.0)
        z = ndtri(u)
        z = np.clip(z, -clip, clip)
        z = z - z.mean()
        sd = float(np.sqrt(np.mean(z * z)))
        if sd > 1e-12:
            z = z / sd
        out[finite] = z
        return out

    if method == "winsorized_z":
        med = float(np.median(vals))
        mad = float(np.median(np.abs(vals - med)))
        robust_scale = 1.4826 * mad
        if robust_scale > 1e-12:
            vals = np.clip(vals, med - clip * robust_scale, med + clip * robust_scale)
        c = vals - vals.mean()
        sd = float(np.sqrt(np.mean(c * c)))
        if sd <= 1e-12:
            return out
        z = np.clip(c / sd, -clip, clip)
        z = z - z.mean()
        sd2 = float(np.sqrt(np.mean(z * z)))
        if sd2 > 1e-12:
            z = z / sd2
        out[finite] = z
        return out

    raise ValueError(f"unknown standardization method: {method!r}")


def standardize_panel(
    panel: np.ndarray,
    *,
    method: str = "rank_gauss",
    clip: float = 4.0,
) -> np.ndarray:
    """Cross-sectionally standardize an ``(N, K)`` panel column-by-column."""
    X = np.ascontiguousarray(panel, dtype=np.float64)
    if X.ndim != 2 or X.shape[0] < 1 or X.shape[1] < 1:
        raise ValueError("panel must be a 2D array of shape (N, K) with N, K >= 1")
    N, K = X.shape

    if method == "rank_gauss" and np.isfinite(X).all() and N > 1:
        # Vectorized column-wise van der Waerden normal scores (exact average-rank ties)
        ptp = np.ptp(X, axis=0)
        active = ptp > 1e-15
        out = np.zeros((N, K), dtype=np.float64)
        if np.any(active):
            ranks = rankdata(X[:, active], method="average", axis=0)
            z = np.clip(ndtri(ranks / (N + 1.0)), -clip, clip)
            z -= z.mean(axis=0, keepdims=True)
            sd = np.sqrt(np.mean(z * z, axis=0, keepdims=True))
            z = np.where(sd > 1e-12, z / np.maximum(sd, 1e-12), z)
            out[:, active] = z
        return out

    out = np.zeros((N, K), dtype=np.float64)
    for j in range(K):
        out[:, j] = standardize_vector(X[:, j], method=method, clip=clip)
    return out


def build_basis(
    panel: np.ndarray,
    *,
    method: str = "rank_gauss",
    clip: float = 4.0,
    include_quadratic: bool = False,
) -> np.ndarray:
    """Construct standardized characteristic basis ``(N, K)`` or ``(N, 2*K)``.

    When ``include_quadratic=True``, appends normalized Hermite quadratic terms
    ``(z^2 - mean(z^2)) / std(z^2)`` (standardized to unit variance rather than
    assuming Gaussian kurtosis).
    """
    z = standardize_panel(panel, method=method, clip=clip)
    if not include_quadratic:
        return z
    s = z * z
    sc = s - s.mean(axis=0, keepdims=True)
    sd = np.sqrt(np.mean(sc * sc, axis=0, keepdims=True))
    # Use sqrt(2) fallback when column is near-constant so division never blows up.
    q = np.where(sd > 1e-12, sc / np.maximum(sd, 1e-12), sc / math.sqrt(2.0))
    return np.hstack([z, q])


def build_design_matrix(
    panel: np.ndarray,
    beta: np.ndarray,
    cfg: PremiaConfig,
    *,
    include_beta: bool,
) -> np.ndarray:
    """Build cross-sectional design/loading matrix from published panel and causal beta."""
    B = build_basis(
        panel,
        method=cfg.standardization,
        clip=cfg.feature_clip,
        include_quadratic=cfg.include_quadratic,
    )
    if not include_beta:
        return B
    zb = standardize_vector(beta, method=cfg.standardization, clip=cfg.feature_clip)
    return np.hstack([B, zb[:, None]])


def _fill_missing_returns(R: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return zero-filled returns and the equal-weighted market over observed names only."""
    observed = np.isfinite(R)
    filled = np.where(observed, R, 0.0)
    market = filled.sum(axis=1) / np.maximum(observed.sum(axis=1), 1)
    return filled, market


def window_ols_beta_and_var(
    R_window: np.ndarray,
    *,
    min_days: int = 20,
) -> tuple[np.ndarray, np.ndarray]:
    """Two-pass centered OLS betas and sampling variances on a trailing window.

    Uses centered window deviations (eliminating prefix-sum catastrophic
    cancellation). Missing returns (NaN) are safely handled via zero-fill after
    market mean computation over finite entries.

    Returns
    -------
    beta : (N,)
        OLS market betas (ones when fewer than ``min_days`` rows or zero market var).
    var_beta : (N,)
        Sampling variance ``sigma_eps_i^2 / sum((m - m_bar)^2)`` of each OLS beta.
    """
    W = np.asarray(R_window, dtype=np.float64)
    if W.ndim != 2 or W.shape[1] < 1:
        raise ValueError("R_window must be 2D with positive stock count")
    n_days, N = W.shape
    if n_days < min_days:
        return np.ones(N, dtype=np.float64), np.zeros(N, dtype=np.float64)

    W, m = _fill_missing_returns(W)
    mc = m - m.mean()
    s_mm = float(mc @ mc)
    if s_mm <= 1e-12 * n_days:
        return np.ones(N, dtype=np.float64), np.zeros(N, dtype=np.float64)

    rc = W - W.mean(axis=0, keepdims=True)
    beta = (mc @ rc) / s_mm
    resid = rc - np.outer(mc, beta)
    dof = max(n_days - 2, 1)
    sigma_e2 = np.sum(resid * resid, axis=0) / dof
    var_beta = sigma_e2 / s_mm
    return beta, var_beta


def vasicek_shrink_beta(beta: np.ndarray, var_beta: np.ndarray) -> np.ndarray:
    """Empirical Bayes Vasicek (1973) cross-sectional beta shrinkage.

    Shrinks each stock's OLS beta toward the cross-sectional mean ``bar_beta``
    in proportion to its estimation variance ``var_beta_i`` relative to the
    moment-matched cross-sectional prior variance ``tau^2 = max(Var(beta) - mean(var_beta), 0)``.
    """
    b = np.asarray(beta, dtype=np.float64)
    v = np.maximum(np.asarray(var_beta, dtype=np.float64), 0.0)
    if b.size <= 1:
        return b.copy()
    mean_b = float(np.mean(b))
    cs_var = float(np.var(b))
    mean_v = float(np.mean(v))
    tau2 = max(cs_var - mean_v, 0.0)
    if tau2 <= 1e-8 * max(mean_v, 1e-12):
        return np.full_like(b, mean_b)
    denom = tau2 + v
    weight = np.where(denom > 0.0, tau2 / denom, 0.0)
    return weight * b + (1.0 - weight) * mean_b


def compute_causal_betas(
    returns: np.ndarray,
    cfg: PremiaConfig,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute strictly causal betas and equal-weighted market returns.

    Row ``t`` uses **strictly** ``returns[max(0, t - beta_window) : t]`` (zero
    look-ahead). Uses exact two-pass centered OLS on every window.

    Returns
    -------
    betas : (T, N)
        Final causal betas (shrunk if ``cfg.beta_shrinkage=True``).
    raw_betas : (T, N)
        Unshrunk two-pass OLS betas.
    market : (T,)
        Equal-weighted market return per day over names with an observed return.
    """
    R = np.ascontiguousarray(returns, dtype=np.float64)
    if R.ndim != 2 or R.shape[0] < 1 or R.shape[1] < 1:
        raise ValueError("returns must be 2D (T, N) with T, N >= 1")
    T, N = R.shape
    _, market = _fill_missing_returns(R)

    raw_betas = np.ones((T, N), dtype=np.float64)
    betas = np.ones((T, N), dtype=np.float64)

    win = cfg.beta_window
    min_days = cfg.beta_min_days
    use_shrink = cfg.beta_shrinkage and cfg.beta_shrinkage_method != "none"
    method = cfg.beta_shrinkage_method

    # Blume (1975) causal tracker state (fixed zero-div guard + eta clipped in [0, 1])
    next_s = win
    blume_slopes: list[float] = []

    for t in range(min_days, T):
        lo = max(0, t - win)
        b_raw, v_raw = window_ols_beta_and_var(R[lo:t], min_days=min_days)
        raw_betas[t] = b_raw

        if not use_shrink:
            betas[t] = b_raw
        elif method == "vasicek":
            betas[t] = vasicek_shrink_beta(b_raw, v_raw)
        elif method == "blume":
            while next_s + win <= t:
                pre, _ = window_ols_beta_and_var(R[next_s - win : next_s], min_days=min_days)
                post, _ = window_ols_beta_and_var(R[next_s : next_s + win], min_days=min_days)
                x = pre - pre.mean()
                denom = float(x @ x)
                if denom > 1e-12:
                    slope = float(x @ (post - post.mean()) / denom)
                    if np.isfinite(slope):
                        blume_slopes.append(slope)
                next_s += cfg.beta_shrink_step
            eta = float(np.clip(1.0 - np.mean(blume_slopes), 0.0, 1.0)) if blume_slopes else 0.0
            betas[t] = (1.0 - eta) * b_raw + eta * float(b_raw.mean())
        else:
            raise ValueError(f"unsupported beta shrinkage method: {method!r}")

    return betas, raw_betas, market
