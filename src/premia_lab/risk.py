"""Single-pass causal factor & idiosyncratic risk engine.

Key upgrades over legacy N0:
- Single causal pass O(T * (N*M + M^2)) with safe T >= 1 warmup (no 0/0 NaNs). Only the
  specific-variance recursion runs day by day; everything else is stacked over days.
- Causal WLS cross-sectional factor returns with explicit intercept.
- Demeaned EWMA factor covariance with analytical OAS/Ledoit-Wolf correlation
  shrinkage and cross-sectional estimation-error debiasing (no arbitrary 0.3 discount).
- Explicit inclusion of the causal shrunk-beta factor inside the risk loadings.
- Symmetric causal QLIKE / HAR-EWMA conditional volatility scaling applied to
  BOTH factor variances (congruence scaling preserving correlations) AND
  cross-sectional specific variance, using all daily observations via damped
  4x4 Newton-Raphson (pure NumPy, zero scikit-learn, zero ConvergenceWarning).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.linalg import eigh as scipy_eigh

from .config import PremiaConfig
from .transforms import DAY_CHUNK, build_daily_designs, ewma_sums, median


@dataclass
class RiskSeries:
    """Strictly causal risk model outputs aligned to forecast row ``t`` (data ``< t``)."""

    factor_cov_roots: np.ndarray  # (T, M, M): L_t such that F_t = L_t @ L_t.T
    specific_var: np.ndarray      # (T, N): calibrated specific variance d_t
    factor_returns: np.ndarray    # (T, M): realized cross-sectional WLS factor returns f_s
    residuals: np.ndarray         # (T, N): realized cross-sectional residuals u_s
    vol_scale_common: np.ndarray  # (T,): conditional specific variance multiplier
    vol_scale_factor: np.ndarray  # (T, M): conditional factor variance multipliers
    shrinkage_intensity: np.ndarray  # (T,): OAS/LW shrinkage delta_t
    market_var: np.ndarray        # (T,): EWMA variance of the equal-weighted market
    pca_factors: np.ndarray | None = None  # (T, N, k_pca): causal latent residual factor roots


def _fit_qlike_har(
    X: np.ndarray,
    y: np.ndarray,
    *,
    ridge: float = 0.5,
    max_iter: int = 25,
    tol: float = 1e-10,
) -> np.ndarray:
    """Fit strictly convex penalized QLIKE log-variance model via 4x4 damped Newton.

    Minimizes over ``w = [w0, w1, w2, w3]``:
        ``mean(y * exp(-eta) + eta) + 0.5 * ridge * ||w[1:]||_2^2``
    where ``eta = w0 + X @ w[1:]``. QLIKE is Patton's (2011) strictly consistent
    variance loss and is proportional to Gamma GLM log-link deviance.
    """
    n = X.shape[0]
    p = X.shape[1]
    if n < 10:
        return np.zeros(p + 1, dtype=np.float64)

    y_safe = np.clip(np.asarray(y, dtype=np.float64), 1e-6, 50.0)
    Z = np.column_stack([np.ones(n, dtype=np.float64), np.asarray(X, dtype=np.float64)])
    pen = np.zeros(p + 1, dtype=np.float64)
    pen[1:] = float(ridge)

    w = np.zeros(p + 1, dtype=np.float64)
    w[0] = float(np.log(np.clip(np.mean(y_safe), 0.25, 4.0)))

    def loss_and_ratio(wv: np.ndarray) -> tuple[float, np.ndarray]:
        eta = np.clip(Z @ wv, -5.0, 5.0)
        ratio = y_safe * np.exp(-eta)
        return float(np.mean(ratio + eta) + 0.5 * float(pen @ (wv * wv))), ratio

    cur_loss, r = loss_and_ratio(w)
    # Near the optimum the predicted decrease is below the rounding error of the loss, so the
    # line search allows for that error instead of rejecting good Newton steps.
    rounding = 8.0 * np.finfo(np.float64).eps
    for _ in range(max_iter):
        grad = (Z.T @ (1.0 - r)) / n + pen * w
        if float(np.max(np.abs(grad))) <= tol:
            break
        H = (Z.T @ (Z * r[:, None])) / n + np.diag(pen)
        H[np.diag_indices(p + 1)] += 1e-8
        try:
            step = -np.linalg.solve(H, grad)
        except np.linalg.LinAlgError:
            break
        slope = float(grad @ step)
        if not np.isfinite(slope) or slope >= 0.0:
            break
        t_step = 1.0
        accepted = False
        for _ in range(20):
            cand = w + t_step * step
            c_loss, c_ratio = loss_and_ratio(cand)
            slack = rounding * max(1.0, abs(cur_loss))
            if np.isfinite(c_loss) and c_loss <= cur_loss + 1e-4 * t_step * slope + slack:
                w = cand
                cur_loss, r = c_loss, c_ratio
                accepted = True
                break
            t_step *= 0.5
        if not accepted:
            break

    if not np.isfinite(w).all():
        return np.zeros(p + 1, dtype=np.float64)
    return w


def _predict_qlike(w: np.ndarray, x: np.ndarray, lo: float, hi: float) -> np.ndarray:
    """Predict bounded conditional variance multipliers from fitted QLIKE weights."""
    eta = np.clip(w[0] + x @ w[1:], -4.0, 4.0)
    pred = np.exp(eta)
    return np.clip(pred, lo, hi)


def _symmetrized(F: np.ndarray) -> np.ndarray:
    """Return ``(F + F') / 2`` for each matrix of a ``(days, M, M)`` stack."""
    return 0.5 * (F + F.transpose(0, 2, 1))


def _diagonals(F: np.ndarray) -> np.ndarray:
    """Return the ``(days, M)`` diagonals of a ``(days, M, M)`` stack."""
    return np.diagonal(F, axis1=1, axis2=2)


def _outer(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Return the daily outer products ``x_t y_t'`` of two ``(days, M)`` arrays."""
    return x[:, :, None] * y[:, None, :]


def _oas_correlation_shrinkage(
    F: np.ndarray, t_eff: np.ndarray, cfg: PremiaConfig
) -> tuple[np.ndarray, np.ndarray]:
    """Shrink daily factor covariances toward diagonal variances using OAS / Ledoit-Wolf.

    Applying Oracle Approximating Shrinkage (Chen et al., 2010) on the factor
    correlation matrix preserves heterogeneous factor variances while
    regularizing noisy off-diagonal correlations according to ``t_eff``.
    """
    n_days, M = F.shape[:2]
    F_sym = _symmetrized(F)
    if M <= 1 or cfg.factor_cov_shrinkage == "none":
        return F_sym, np.zeros(n_days, dtype=np.float64)

    std = np.sqrt(np.maximum(_diagonals(F_sym), 1e-16))
    inv_std = 1.0 / std
    corr = np.clip(F_sym * _outer(inv_std, inv_std), -1.0, 1.0)
    diag_idx = np.arange(M)
    corr[:, diag_idx, diag_idx] = 1.0

    if cfg.factor_cov_shrinkage == "fixed":
        delta = np.full(n_days, np.clip(cfg.factor_cov_fixed_shrinkage, 0.0, 1.0))
    else:
        tr_r2 = np.sum((corr * corr).reshape(n_days, M * M), axis=1)
        num = (1.0 - 2.0 / M) * tr_r2 + float(M * M)
        den = (np.maximum(t_eff, 1.0) + 1.0 - 2.0 / M) * np.maximum(tr_r2 - M, 1e-12)
        delta = np.clip(num / den, 0.0, 1.0)

    d = delta[:, None, None]
    corr_shrunk = (1.0 - d) * corr + d * np.eye(M, dtype=np.float64)
    return _symmetrized(corr_shrunk * _outer(std, std)), delta


def _psd_square_root(F: np.ndarray, scale: float = 1.0) -> np.ndarray:
    """Return daily symmetric-eigenvalue roots ``L`` with ``L @ L.T = scale * PSD(F)``."""
    ev, Q = np.linalg.eigh(_symmetrized(F))
    return Q * np.sqrt(np.maximum(ev, 0.0) * scale)[:, None, :]


def _factor_return_noise(A: np.ndarray, A_reg: np.ndarray, active: np.ndarray) -> np.ndarray:
    """Daily sampling covariances ``A_reg^{-1} A A_reg^{-1}`` of the WLS factor returns.

    This is the exact regularized WLS sandwich covariance of ``f = A_reg^{-1} B_c' D^{-1} e_c``.
    It is restricted to ``active`` (non-warmup) columns so all-zero warmup features contribute
    0.0 instead of blowing up via 1 / reg_eps. Days with a singular ``A_reg`` contribute 0.0.
    """
    est_cov = np.zeros_like(A)
    for pattern in np.unique(active, axis=0):
        cols = np.flatnonzero(pattern)
        if cols.size == 0:
            continue
        block = np.ix_(np.flatnonzero((active == pattern).all(axis=1)), cols, cols)
        try:
            half = np.linalg.solve(A_reg[block], A[block])
            est_cov[block] = _symmetrized(np.linalg.solve(A_reg[block], half.transpose(0, 2, 1)))
        except np.linalg.LinAlgError:
            if len(A) > 1:
                for i in block[0].ravel():
                    day = slice(i, i + 1)
                    est_cov[day] = _factor_return_noise(A[day], A_reg[day], active[day])
    return est_cov


def _extract_poet_pca(
    R_corr: np.ndarray,
    k: int,
    t_eff: float,
    dof_used: int = 1,
) -> tuple[np.ndarray, np.ndarray]:
    """Extract top-``k`` Marchenko-Pastur / Donoho-Gavish-Johnstone shrunken latent factors.

    Accounts for the ``dof_used`` cross-sectional degrees of freedom projected out
    by the intercept + characteristic factor regression (so nonzero white-noise
    residual eigenvalues have mean ``s_dof = N / N_eff`` rather than 1.0) and uses
    the Johnstone (2001) Tracy-Widom finite-sample guard above the Marchenko-Pastur
    bulk edge before applying continuous BBP/DGJ optimal shrinkage.

    Returns
    -------
    U_corr : (N, k)
        Standardized latent factor root (``C_pca = U_corr @ U_corr.T``).
    r_diag : (N,)
        Per-stock variance fraction explained by ``C_pca`` (bounded in ``[0, 0.90]``).
    """
    N = R_corr.shape[0]
    n_eff = max(N - dof_used, 1)
    if k <= 0 or N <= 2 or t_eff <= 2.0 or n_eff <= 1:
        return np.zeros((N, k), dtype=np.float64), np.zeros(N, dtype=np.float64)

    R_sym = 0.5 * (R_corr + R_corr.T)
    try:
        evals, evecs = scipy_eigh(R_sym, subset_by_index=[N - k, N - 1])
    except Exception:
        return np.zeros((N, k), dtype=np.float64), np.zeros(N, dtype=np.float64)

    # Descending order
    evals = evals[::-1]
    evecs = evecs[:, ::-1]

    s_dof = float(N) / float(n_eff)
    q = float(n_eff) / max(float(t_eff), 1.0)
    sqrt_q = math.sqrt(q)
    mp_edge = (1.0 + sqrt_q) ** 2
    # Johnstone (2001) Tracy-Widom scaling of top Wishart noise eigenvalue
    tw_sd = (1.0 + sqrt_q) * ((1.0 + 1.0 / max(sqrt_q, 1e-6)) ** (1.0 / 3.0)) * (
        max(float(t_eff), 1.0) ** (-2.0 / 3.0)
    )
    mp_thr = mp_edge + 2.0 * tw_sd

    ell_opt = np.zeros(k, dtype=np.float64)
    for j in range(k):
        lam_norm = float(evals[j]) / s_dof
        if lam_norm <= mp_thr:
            continue
        # Shift excess continuously from mp_thr so shrinkage hits 0 smoothly at threshold
        lam_eff = mp_edge + (lam_norm - mp_thr)
        delta = lam_eff - (1.0 + q)
        disc = max(delta * delta - 4.0 * q, 0.0)
        theta = 0.5 * (delta + math.sqrt(disc))
        if theta <= 1e-12:
            continue
        cos2 = max(1.0 - q / (theta * theta), 0.0) / (1.0 + q / theta)
        ell_opt[j] = max(s_dof * theta * cos2, 0.0)

    if not np.any(ell_opt > 0.0):
        return np.zeros((N, k), dtype=np.float64), np.zeros(N, dtype=np.float64)

    U_corr = evecs * np.sqrt(ell_opt)[None, :]
    r_diag = np.sum(U_corr * U_corr, axis=1)
    max_r = float(np.max(r_diag))
    if max_r > 0.90:
        scale = 0.90 / max_r
        U_corr = U_corr * math.sqrt(scale)
        r_diag = r_diag * scale
    return U_corr, r_diag


def _latent_pca_paths(
    z: np.ndarray, dof_used: np.ndarray, k: int, cfg: PremiaConfig
) -> tuple[np.ndarray, np.ndarray]:
    """Causal residual PCA / POET roots ``(days, N, k)`` and explained shares ``(days, N)``.

    ``z[s]`` holds the residuals of day ``s`` standardized by causal specific risk (days ``< 2``
    are unused); row ``s`` of the outputs uses ``z[: s + 1]``.
    """
    n_days, N = z.shape
    warmup = 21
    aP = 2.0 ** (-1.0 / cfg.pca_half_life)
    S = np.zeros((N, N), dtype=np.float64)
    m = np.zeros(N, dtype=np.float64)
    w = 0.0
    w2 = 0.0
    roots = np.zeros((n_days, N, k), dtype=np.float64)
    shares = np.zeros((n_days, N), dtype=np.float64)

    for s in range(2, n_days):
        S *= aP
        S += np.multiply.outer(z[s], z[s])
        m = aP * m + z[s]
        w = aP * w + 1.0
        w2 = (aP * aP) * w2 + 1.0
        if s < warmup or (s - warmup) % cfg.pca_refit_step != 0:
            roots[s] = roots[s - 1]
            shares[s] = shares[s - 1]
            continue
        mean = m / w
        denom = w - (w2 / w)
        C = (S - w * np.outer(mean, mean)) / denom if denom > 1e-9 else S / w
        C = 0.5 * (C + C.T)
        inv_sd = 1.0 / np.sqrt(np.maximum(np.diag(C), 1e-12))
        corr = np.clip(C * np.outer(inv_sd, inv_sd), -1.0, 1.0)
        np.fill_diagonal(corr, 1.0)
        t_eff = (w * w) / max(w2, 1e-12)
        U, r = _extract_poet_pca(corr, k, t_eff, dof_used=int(dof_used[s]))
        ramp = min(1.0, (s - warmup + 1) / 42.0)
        roots[s] = U * math.sqrt(ramp)
        shares[s] = r * ramp
    return roots, shares


def _conditional_vol_scales(
    cx: np.ndarray, cy: np.ndarray, fx: np.ndarray, fy: np.ndarray, cfg: PremiaConfig
) -> tuple[np.ndarray, np.ndarray]:
    """Causal QLIKE HAR variance multipliers of specific and factor risk, by source day.

    Row ``s`` uses predictors and matured labels of days ``<= s``. Weights are refitted every
    ``cfg.vol_refit_step`` days on all daily observations of the trailing window.
    """
    n_days, M, n_h = fx.shape
    scale_c = np.ones(n_days, dtype=np.float64)
    scale_f = np.ones((n_days, M), dtype=np.float64)
    warmup = 63
    first = warmup + 21
    if cfg.vol_refit_window < 21:
        return scale_c, scale_f

    lo, hi = cfg.vol_scale_min, cfg.vol_scale_max
    for s in range(first, n_days, cfg.vol_refit_step):
        # Label at date d uses predictor at date d - 1; max(d) = s
        labels = slice(max(warmup, s + 1 - cfg.vol_refit_window), s + 1)
        inputs = slice(labels.start - 1, s)
        w_c = _fit_qlike_har(cx[inputs], cy[labels], ridge=cfg.vol_qlike_ridge)
        w_f = _fit_qlike_har(
            fx[inputs].reshape(-1, n_h), fy[labels].ravel(), ridge=cfg.vol_qlike_ridge
        )
        # Smooth ramp over first 63 days after fit begins to avoid step jumps
        days = np.arange(s, min(s + cfg.vol_refit_step, n_days))
        ramp = np.minimum(1.0, (days - first + 1) / 63.0)[:, None]
        # One matrix-vector product per day, so a day's result does not depend on later rows
        raw_c = _predict_qlike(w_c, cx[days][:, None, :], lo, hi)
        raw_f = _predict_qlike(w_f, fx[days], lo, hi)
        scale_c[days] = (1.0 + ramp * (raw_c - 1.0))[:, 0]
        scale_f[days] = 1.0 + ramp * (raw_f - 1.0)
    return scale_c, scale_f


def _market_variance(market: np.ndarray, half_life: float) -> np.ndarray:
    """Causal demeaned EWMA variance of the market return: row ``t`` uses ``market[:t]``."""
    T = market.size
    out = np.zeros(T, dtype=np.float64)
    a = 2.0 ** (-1.0 / half_life)
    ones = np.ones(T - 1, dtype=np.float64)
    w, w2 = ewma_sums(ones, a, 0.0), ewma_sums(ones, a * a, 0.0)
    m1, m2 = ewma_sums(market[:-1], a, 0.0), ewma_sums(market[:-1] ** 2, a, 0.0)
    # Bessel denominator is zero for the single observation behind row 1
    out[2:] = np.maximum(m2 - m1 * m1 / w, 0.0)[1:] / (w - w2 / w)[1:]
    return out


def run_risk_model(
    returns: np.ndarray,
    characteristics: np.ndarray,
    betas: np.ndarray,
    market: np.ndarray,
    cfg: PremiaConfig,
    *,
    risk_designs: np.ndarray | None = None,
) -> RiskSeries:
    """Run the single-pass strictly causal factor + specific risk model.

    Row ``t`` of the returned :class:`RiskSeries` uses strictly observations
    ``< t`` (zero look-ahead). Safe for any ``T >= 1`` and arbitrary ``K >= 1``.

    A missing (NaN) return leaves its stock out of that day's regression and variance update. A
    stock with fewer than ``cfg.beta_min_days`` observations gets the median specific variance.
    """
    observed = np.isfinite(returns)
    R = np.where(observed, np.asarray(returns, dtype=np.float64), 0.0)
    X = np.asarray(characteristics, dtype=np.float64)
    T, N = R.shape
    K = X.shape[2]
    M = (2 * K if cfg.include_quadratic else K) + (1 if cfg.include_beta_in_risk else 0)

    factor_cov_roots = np.zeros((T, M, M), dtype=np.float64)
    specific_var = np.full((T, N), cfg.variance_floor, dtype=np.float64)
    factor_returns = np.zeros((T, M), dtype=np.float64)
    residuals = np.zeros((T, N), dtype=np.float64)
    vol_scale_common = np.ones(T, dtype=np.float64)
    vol_scale_factor = np.ones((T, M), dtype=np.float64)
    shrinkage_intensity = np.zeros(T, dtype=np.float64)
    k_pca = min(cfg.latent_pca_factors, max(N - 1, 0)) if cfg.latent_pca_factors > 0 else 0
    pca_factors: np.ndarray | None = (
        np.zeros((T, N, k_pca), dtype=np.float64) if cfg.latent_pca_factors > 0 else None
    )

    if T <= 1:
        return RiskSeries(
            factor_cov_roots=factor_cov_roots,
            specific_var=specific_var,
            factor_returns=factor_returns,
            residuals=residuals,
            vol_scale_common=vol_scale_common,
            vol_scale_factor=vol_scale_factor,
            shrinkage_intensity=shrinkage_intensity,
            market_var=np.zeros(T, dtype=np.float64),
            pca_factors=pca_factors,
        )

    # At row t = 1, only R[0] exists (no (X[s-1], R[s]) pair yet);
    # initialize specific variance causally from R[0] dispersion if available.
    r0_var = float(np.var(R[0]))
    if r0_var > cfg.variance_floor:
        specific_var[1] = r0_var

    if risk_designs is None:
        risk_designs = build_daily_designs(X, betas, cfg, include_beta=cfg.include_beta_in_risk)

    # Forecast row t >= 2 absorbs source day s = t - 1 (returns[s] paired with X[s - 1]).
    # Arrays below are indexed by source day s; day 0 has no pair and stays at its initial value.
    S = T - 1
    aF = 2.0 ** (-1.0 / cfg.factor_half_life)
    aS = 2.0 ** (-1.0 / cfg.specific_half_life)
    eye_M = np.eye(M, dtype=np.float64)
    sh = cfg.specific_shrinkage
    excess = np.where(observed, R - betas * market[:, None], 0.0)
    complete = observed.all(axis=1)
    n_obs = np.zeros(N, dtype=np.int64)

    # 1. Day-by-day recursion: WLS factor returns f_s weighted by the specific variances d_{s-1}
    A = np.zeros((S, M, M), dtype=np.float64)
    ridge = np.zeros(S, dtype=np.float64)
    sum_w = np.zeros(S, dtype=np.float64)
    d_slow = np.full((S, N), cfg.variance_floor, dtype=np.float64)
    inv_d = np.ones(N, dtype=np.float64)
    U2 = np.zeros(N, dtype=np.float64)
    wS = np.zeros(N, dtype=np.float64)
    for s in range(1, S):
        if not complete[s]:
            inv_d = np.where(observed[s], inv_d, 0.0)
            if not observed[s].any():
                d_slow[s] = d_slow[s - 1] if s > 1 else specific_var[1]
                inv_d = 1.0 / d_slow[s]
                continue
        # Causal WLS cross-sectional factor return with explicit weighted intercept
        B = risk_designs[s]
        e_s = excess[s]
        sum_w[s] = w_tot = float(np.add.reduce(inv_d))
        e_c = e_s - float((inv_d @ e_s) / w_tot)
        B_c = B - (inv_d @ B) / w_tot

        A[s] = A_s = B_c.T @ (B_c * inv_d[:, None])
        rhs = B_c.T @ (inv_d * e_c)
        ridge[s] = 1e-6 * max(float(A_s.trace()) / max(M, 1), 1e-12)
        f_s = np.linalg.solve(A_s + ridge[s] * eye_M, rhs)
        u_s = e_c - B_c @ f_s
        if not complete[s]:
            u_s[~observed[s]] = 0.0
        factor_returns[s] = f_s
        residuals[s] = u_s

        U2 = aS * U2 + u_s * u_s
        wS = aS * wS + observed[s]
        raw_d = U2 / np.maximum(wS, 1e-300)
        n_obs += observed[s]
        short = n_obs < min(cfg.beta_min_days, n_obs.max())
        if short.any():
            raw_d[short] = median(raw_d[~short])
        d_slow[s] = d_s = np.maximum((1.0 - sh) * raw_d + sh * median(raw_d), cfg.variance_floor)
        inv_d = 1.0 / d_s

    u2 = residuals[:S] * residuals[:S]
    f2 = factor_returns[:S] * factor_returns[:S]
    for s in np.flatnonzero(~complete[1:S]) + 1:
        # Volatility ratios average over all stocks: give a missing one the observed average
        d_ref, seen = d_slow[max(s - 1, 1)], observed[s]
        ratio = float(np.mean(u2[s, seen] / d_ref[seen])) if seen.any() else 1.0
        u2[s, ~seen] = ratio * d_ref[~seen]
    active = _diagonals(A) > (1e-10 * np.maximum(sum_w, 1e-12))[:, None]

    # 2. Slow EWMA factor covariance and fast HAR variance-ratio predictors, stacked over days
    ah = 2.0 ** (-1.0 / np.asarray(cfg.vol_fast_half_lives, dtype=np.float64))
    n_h = ah.size
    ones = np.ones(S, dtype=np.float64)
    ones[0] = 0.0
    wF = ewma_sums(ones, aF, 0.0)
    wF2 = ewma_sums(ones, aF * aF, 0.0)
    mass_fast = ewma_sums(ones[:, None], ah, 0.0)
    noise_days = np.where(np.arange(S) >= 2, 1.0, 0.0)
    wE = ewma_sums(noise_days, aF, 0.0)
    mF = ewma_sums(factor_returns[:S], aF, 0.0)

    fv_slow = np.full((S, M), 1e-12, dtype=np.float64)
    cx = np.zeros((S, n_h), dtype=np.float64)
    fx = np.zeros((S, M, n_h), dtype=np.float64)
    S2: np.ndarray | float = 0.0
    E_noise: np.ndarray | float = 0.0
    fast_u: np.ndarray | float = 0.0
    fast_f: np.ndarray | float = 0.0
    for lo in range(1, S, DAY_CHUNK):
        days = np.arange(lo, min(lo + DAY_CHUNK, S))
        f = factor_returns[days]
        wF_c = wF[days, None, None]

        # Demeaned factor covariance with EWMA Bessel correction
        S2_c = ewma_sums(_outer(f, f), aF, S2)
        S2 = S2_c[-1]
        mean_f = mF[days] / wF[days, None]
        bessel = wF[days] - (wF2[days] / wF[days])
        F_raw = S2_c / wF_c
        ok = (days >= 3) & (bessel > 1e-9)
        demeaned = S2_c[ok] - wF_c[ok] * _outer(mean_f[ok], mean_f[ok])
        F_raw[ok] = demeaned / bessel[ok, None, None]
        F_raw = _symmetrized(F_raw)
        fv_slow[days] = np.maximum(_diagonals(F_raw), 1e-12)

        # HAR predictors: fast EWMA variances relative to the slow ones
        fast_u_c = ewma_sums(u2[days][:, None, :], ah[:, None], fast_u)
        fast_f_c = ewma_sums(f2[days][:, None, :], ah[:, None], fast_f)
        fast_u, fast_f = fast_u_c[-1], fast_f_c[-1]
        mass = mass_fast[days][:, :, None]
        common_ratios = np.mean((fast_u_c / mass) / d_slow[days][:, None, :], axis=2)
        cx[days] = np.log(np.clip(common_ratios, 0.25, 4.0))
        fac_ratios = (fast_f_c / mass) / fv_slow[days][:, None, :]
        fx[days] = np.log(np.clip(fac_ratios, 0.25, 4.0)).transpose(0, 2, 1)

        # Estimation-error debiasing on raw factor covariance BEFORE correlation shrinkage
        F_clean = F_raw
        if cfg.estimation_error_debias:
            A_reg = A[days] + ridge[days, None, None] * eye_M
            est_cov = _factor_return_noise(A[days], A_reg, active[days])
            est_cov[days < 2] = 0.0
            E_c = ewma_sums(est_cov, aF, E_noise)
            E_noise = E_c[-1]
            late = days >= 5
            if late.any():
                F_l = F_raw[late]
                F_debiased = _symmetrized(F_l - E_c[late] / wE[days][late, None, None])
                # Project gently onto PSD cone while preserving minimum variance floor
                ev, Q = np.linalg.eigh(F_debiased)
                ev = np.maximum(ev, 0.10 * np.maximum(np.linalg.eigvalsh(F_l), 0.0))
                F_clean = F_raw.copy()
                F_clean[late] = _symmetrized((Q * ev[:, None, :]) @ Q.transpose(0, 2, 1))

        # Factor covariance correlation shrinkage (OAS / Ledoit-Wolf)
        t_eff = (wF[days] * wF[days]) / np.maximum(wF2[days], 1e-12)
        F_final, shrinkage_intensity[days + 1] = _oas_correlation_shrinkage(F_clean, t_eff, cfg)
        factor_cov_roots[days + 1] = _psd_square_root(F_final, scale=cfg.factor_risk_scale)

    # 3. Symmetric causal QLIKE HAR conditional volatility scaling. The matured variance-ratio
    #    label of day s is measured against the slow variances known before s (strict causality).
    if cfg.conditional_vol_scaling:
        cy = np.ones(S, dtype=np.float64)
        fy = np.ones((S, M), dtype=np.float64)
        cy[2:] = np.mean(u2[2:] / d_slow[1:-1], axis=1)
        fy[2:] = f2[2:] / fv_slow[1:-1]
        scale_c, scale_f = _conditional_vol_scales(cx, cy, fx, fy, cfg)
        vol_scale_common[1:] = scale_c
        vol_scale_factor[1:] = scale_f

    # Congruence scaling preserves factor correlations while adjusting marginal variances
    factor_cov_roots[2:] *= np.sqrt(vol_scale_factor[2:])[:, :, None]
    specific_var[2:] = np.maximum(vol_scale_common[2:, None] * d_slow[1:], cfg.variance_floor)

    # 4. Causal residual PCA / POET factors (strictly zero-cost when latent_pca_factors == 0)
    if k_pca > 0 and pca_factors is not None:
        z_u = np.zeros((S, N), dtype=np.float64)
        z_u[2:] = np.clip(residuals[2:S] / np.sqrt(d_slow[1:-1]), -6.0, 6.0)
        roots, shares = _latent_pca_paths(z_u, active.sum(axis=1) + 2, k_pca, cfg)
        pca_factors[2:] = np.sqrt(specific_var[2:])[:, :, None] * roots[1:]
        specific_var[2:] = np.maximum(specific_var[2:] * (1.0 - shares[1:]), cfg.variance_floor)

    return RiskSeries(
        factor_cov_roots=factor_cov_roots,
        specific_var=specific_var,
        factor_returns=factor_returns,
        residuals=residuals,
        vol_scale_common=vol_scale_common,
        vol_scale_factor=vol_scale_factor,
        shrinkage_intensity=shrinkage_intensity,
        market_var=_market_variance(market, cfg.factor_half_life),
        pca_factors=pca_factors,
    )
