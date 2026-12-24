"""Causal cross-sectional feature transforms and shrinkage beta estimators.

All transformations are strictly cross-sectional at a single published date or
strictly trailing over rows ``< t``. No future information is accessed.
"""
from __future__ import annotations

import math
from functools import lru_cache

import numpy as np
from scipy.special import ndtri

from .config import PremiaConfig

# Days per batch when stacking cross-sections: temporaries stay in cache and memory stays bounded.
DAY_CHUNK = 32


@lru_cache(maxsize=256)
def _normal_scores(n: int, clip: float) -> np.ndarray:
    """Clipped scores ``Phi^{-1}(r / (n + 1))`` indexed by twice the average rank ``r``."""
    scores = np.clip(ndtri(np.arange(2 * n + 1) / 2.0 / (n + 1.0)), -clip, clip)
    scores.flags.writeable = False
    return scores


def _rank_gauss_rows(rows: np.ndarray, clip: float) -> np.ndarray:
    """Standardized normal scores of each row of a finite ``(m, n)`` array (average-rank ties).

    Every row is ranked, centered and scaled on its own, so its result does not depend on the
    other rows. Rows without dispersion map to zeros.
    """
    m, n = rows.shape
    scores = _normal_scores(n, clip)
    offsets = np.arange(0, m * n, n)[:, None]
    order = np.argsort(rows, axis=1) + offsets
    ordered = rows.ravel()[order]
    z = np.empty(m * n, dtype=np.float64)

    tied = ordered[:, 1:] == ordered[:, :-1]
    if tied.any():
        # A tie group spanning sorted positions first..last has average rank (first + last) / 2 + 1
        pos = np.arange(n)
        edge = np.ones((m, 1), dtype=bool)
        first = np.maximum.accumulate(np.where(np.hstack([edge, ~tied]), pos, 0), axis=1)
        last = np.where(np.hstack([~tied, edge]), pos, n - 1)
        last = np.minimum.accumulate(last[:, ::-1], axis=1)[:, ::-1]
        z[order] = scores[first + last + 2]
    else:
        z[order] = scores[2::2]

    z = z.reshape(m, n)
    z -= np.add.reduce(z, axis=1, keepdims=True) / n
    sd = np.sqrt(np.add.reduce(z * z, axis=1, keepdims=True) / n)
    z /= np.where(sd > 1e-12, sd, 1.0)
    z[ordered[:, -1] - ordered[:, 0] <= 1e-15] = 0.0
    return z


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
        out[finite] = _rank_gauss_rows(vals[None, :], clip)[0]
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


def _standardize_rows(rows: np.ndarray, method: str, clip: float) -> np.ndarray:
    """Apply :func:`standardize_vector` to each row of a C-contiguous ``(m, n)`` array."""
    m, n = rows.shape
    if method == "rank_gauss" and n > 1 and np.isfinite(rows).all():
        return _rank_gauss_rows(rows, clip)
    out = np.empty((m, n), dtype=np.float64)
    for i in range(m):
        out[i] = standardize_vector(rows[i], method=method, clip=clip)
    return out


def standardize_panel(
    panel: np.ndarray,
    *,
    method: str = "rank_gauss",
    clip: float = 4.0,
) -> np.ndarray:
    """Cross-sectionally standardize an ``(N, K)`` panel column-by-column.

    A ``(days, N, K)`` stack is also accepted; each day is standardized independently.
    """
    X = np.asarray(panel, dtype=np.float64)
    if X.ndim not in (2, 3) or X.shape[-2] < 1 or X.shape[-1] < 1:
        raise ValueError("panel must be a 2D array of shape (N, K) with N, K >= 1")
    columns = np.ascontiguousarray(np.swapaxes(X, -1, -2))
    z = _standardize_rows(columns.reshape(-1, X.shape[-2]), method, clip)
    return np.ascontiguousarray(np.swapaxes(z.reshape(columns.shape), -1, -2))


def build_basis(
    panel: np.ndarray,
    *,
    method: str = "rank_gauss",
    clip: float = 4.0,
    include_quadratic: bool = False,
) -> np.ndarray:
    """Construct standardized characteristic basis ``(N, K)`` or ``(N, 2*K)``.

    A ``(days, N, K)`` stack returns the stack of the daily bases.

    When ``include_quadratic=True``, appends normalized Hermite quadratic terms
    ``(z^2 - mean(z^2)) / std(z^2)`` (standardized to unit variance rather than
    assuming Gaussian kurtosis).
    """
    z = standardize_panel(panel, method=method, clip=clip)
    if not include_quadratic:
        return z
    s = z * z
    sc = s - s.mean(axis=-2, keepdims=True)
    sd = np.sqrt(np.mean(sc * sc, axis=-2, keepdims=True))
    # Use sqrt(2) fallback when column is near-constant so division never blows up.
    q = np.where(sd > 1e-12, sc / np.maximum(sd, 1e-12), sc / math.sqrt(2.0))
    return np.concatenate([z, q], axis=-1)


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


def build_daily_designs(
    characteristics: np.ndarray,
    betas: np.ndarray,
    cfg: PremiaConfig,
    *,
    include_beta: bool,
) -> np.ndarray:
    """Stack :func:`build_design_matrix` over days into a ``(T, N, M)`` array.

    Index ``t`` (for ``1 <= t < T``) corresponds to published panel ``X[t - 1]``
    and causal ``betas[t]`` (estimated strictly from ``returns[:t]``). Index 0 is unused.
    """
    T, N, K = characteristics.shape
    width = 2 * K if cfg.include_quadratic else K
    designs = np.zeros((T, N, width + (1 if include_beta else 0)), dtype=np.float64)
    for lo in range(1, T, DAY_CHUNK):
        hi = min(lo + DAY_CHUNK, T)
        designs[lo:hi, :, :width] = build_basis(
            characteristics[lo - 1 : hi - 1],
            method=cfg.standardization,
            clip=cfg.feature_clip,
            include_quadratic=cfg.include_quadratic,
        )
    if include_beta and T > 1:
        designs[1:, :, width] = _standardize_rows(
            np.ascontiguousarray(betas[1:]), cfg.standardization, cfg.feature_clip
        )
    return designs


def ewma_sums(x: np.ndarray, decay: np.ndarray | float, start: np.ndarray | float) -> np.ndarray:
    """Return the running sums ``y[i] = decay * y[i - 1] + x[i]`` with ``y[-1] = start``."""
    out = np.empty((x.shape[0], *np.broadcast_shapes(np.shape(decay), x.shape[1:])))
    acc = start
    for i in range(x.shape[0]):
        acc = decay * acc + x[i]
        out[i] = acc
    return out


def median(x: np.ndarray) -> float:
    """``np.median`` of a 1D array through a full sort, which is faster on short vectors."""
    ordered = np.sort(x)
    half = ordered.size // 2
    if np.isnan(ordered[-1]):
        return float("nan")
    if ordered.size % 2:
        return float(ordered[half])
    return float((ordered[half - 1] + ordered[half]) / 2.0)


def _fill_missing_returns(R: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return zero-filled returns, the equal-weighted market over observed names, and the mask."""
    observed = np.isfinite(R)
    filled = np.where(observed, R, 0.0)
    market = filled.sum(axis=1) / np.maximum(observed.sum(axis=1), 1)
    return filled, market, observed


def window_ols_beta_and_var(
    R_window: np.ndarray,
    *,
    min_days: int = 20,
) -> tuple[np.ndarray, np.ndarray]:
    """Two-pass centered OLS betas and sampling variances on a trailing window.

    Uses centered window deviations (eliminating prefix-sum catastrophic
    cancellation). A stock with missing returns (NaN) is regressed on the days it was
    observed, against the market average of the names observed that day.

    Returns
    -------
    beta : (N,)
        OLS market betas (ones when fewer than ``min_days`` rows or zero market var).
        A stock observed on fewer than ``min_days`` rows also gets one.
    var_beta : (N,)
        Sampling variance ``sigma_eps_i^2 / sum((m - m_bar)^2)`` of each OLS beta
        (infinite for a stock with too few observed days, whose beta is unknown).
    """
    W = np.asarray(R_window, dtype=np.float64)
    if W.ndim != 2 or W.shape[1] < 1:
        raise ValueError("R_window must be 2D with positive stock count")
    return _window_ols(*_fill_missing_returns(W), min_days=min_days)


def _window_ols(
    filled: np.ndarray, market: np.ndarray, observed: np.ndarray, *, min_days: int
) -> tuple[np.ndarray, np.ndarray]:
    """:func:`window_ols_beta_and_var` on the output of :func:`_fill_missing_returns`."""
    n_days, N = filled.shape
    if n_days < min_days:
        return np.ones(N, dtype=np.float64), np.zeros(N, dtype=np.float64)

    mc = market - market.mean()
    s_mm = float(mc @ mc)
    if s_mm <= 1e-12 * n_days:
        return np.ones(N, dtype=np.float64), np.zeros(N, dtype=np.float64)

    rc = filled - np.add.reduce(filled, axis=0) / n_days
    beta = (mc @ rc) / s_mm
    resid = np.multiply.outer(mc, beta)
    np.subtract(rc, resid, out=resid)
    resid *= resid
    dof = max(n_days - 2, 1)
    var_beta = np.add.reduce(resid, axis=0) / dof / s_mm

    if not observed.all():
        gaps = np.flatnonzero(~observed.all(axis=0))
        beta[gaps], var_beta[gaps] = _observed_days_ols(
            filled[:, gaps], market, observed[:, gaps], min_days=min_days
        )
    return beta, var_beta


def _observed_days_ols(
    filled: np.ndarray, market: np.ndarray, observed: np.ndarray, *, min_days: int
) -> tuple[np.ndarray, np.ndarray]:
    """OLS betas and sampling variances of stocks that each miss some days of the window."""
    w = observed.astype(np.float64)
    n_obs = w.sum(axis=0)
    safe_n = np.maximum(n_obs, 1.0)
    mc = w * (market[:, None] - (market @ w) / safe_n)
    rc = w * (filled - filled.sum(axis=0) / safe_n)
    s_mm = np.sum(mc * mc, axis=0)
    known = (n_obs >= min_days) & (s_mm > 1e-12 * n_obs)
    safe_mm = np.where(known, s_mm, 1.0)
    beta = np.sum(mc * rc, axis=0) / safe_mm
    resid = rc - mc * beta
    var_beta = np.sum(resid * resid, axis=0) / np.maximum(n_obs - 2.0, 1.0) / safe_mm
    return np.where(known, beta, 1.0), np.where(known, var_beta, np.inf)


def vasicek_shrink_beta(beta: np.ndarray, var_beta: np.ndarray) -> np.ndarray:
    """Empirical Bayes Vasicek (1973) cross-sectional beta shrinkage.

    Shrinks each stock's OLS beta toward the cross-sectional mean ``bar_beta``
    in proportion to its estimation variance ``var_beta_i`` relative to the
    moment-matched cross-sectional prior variance ``tau^2 = max(Var(beta) - mean(var_beta), 0)``.
    Arrays of shape ``(days, N)`` are shrunk day by day. A stock with infinite sampling variance
    has no estimate of its own: it gets the mean of the others and does not affect them.
    """
    b = np.asarray(beta, dtype=np.float64)
    v = np.maximum(np.asarray(var_beta, dtype=np.float64), 0.0)
    if b.shape[-1] <= 1:
        return b.copy()
    known = np.isfinite(v)
    if not known.all():
        out = b.copy()
        for day in np.ndindex(b.shape[:-1]):
            k = known[day]
            if k.any():
                row = np.full(k.size, float(np.mean(b[day][k])))
                row[k] = vasicek_shrink_beta(b[day][k], v[day][k])
                out[day] = row
        return out
    mean_b = np.mean(b, axis=-1, keepdims=True)
    cs_var = np.var(b, axis=-1, keepdims=True)
    mean_v = np.mean(v, axis=-1, keepdims=True)
    tau2 = np.maximum(cs_var - mean_v, 0.0)
    pooled = tau2 <= 1e-8 * np.maximum(mean_v, 1e-12)
    denom = tau2 + v
    weight = np.divide(tau2, denom, out=np.zeros_like(b), where=denom > 0.0)
    return np.where(pooled, mean_b, weight * b + (1.0 - weight) * mean_b)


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
    filled, market, observed = _fill_missing_returns(R)

    raw_betas = np.ones((T, N), dtype=np.float64)
    raw_vars = np.zeros((T, N), dtype=np.float64)

    win = cfg.beta_window
    min_days = cfg.beta_min_days
    use_shrink = cfg.beta_shrinkage and cfg.beta_shrinkage_method != "none"
    method = cfg.beta_shrinkage_method

    for t in range(min_days, T):
        lo = max(0, t - win)
        raw_betas[t], raw_vars[t] = _window_ols(
            filled[lo:t], market[lo:t], observed[lo:t], min_days=min_days
        )

    if not use_shrink or T <= min_days:
        return raw_betas.copy(), raw_betas, market
    if method == "vasicek":
        betas = np.ones((T, N), dtype=np.float64)
        betas[min_days:] = vasicek_shrink_beta(raw_betas[min_days:], raw_vars[min_days:])
        return betas, raw_betas, market
    if method != "blume":
        raise ValueError(f"unsupported beta shrinkage method: {method!r}")

    # Blume (1975) causal tracker state (fixed zero-div guard + eta clipped in [0, 1])
    betas = np.ones((T, N), dtype=np.float64)
    next_s = win
    blume_slopes: list[float] = []

    def segment_betas(lo: int) -> np.ndarray:
        rows = slice(lo, lo + win)
        return _window_ols(filled[rows], market[rows], observed[rows], min_days=min_days)[0]

    for t in range(min_days, T):
        while next_s + win <= t:
            pre, post = segment_betas(next_s - win), segment_betas(next_s)
            x = pre - pre.mean()
            denom = float(x @ x)
            if denom > 1e-12:
                slope = float(x @ (post - post.mean()) / denom)
                if np.isfinite(slope):
                    blume_slopes.append(slope)
            next_s += cfg.beta_shrink_step
        eta = float(np.clip(1.0 - np.mean(blume_slopes), 0.0, 1.0)) if blume_slopes else 0.0
        b_raw = raw_betas[t]
        betas[t] = (1.0 - eta) * b_raw + eta * float(b_raw.mean())

    return betas, raw_betas, market
