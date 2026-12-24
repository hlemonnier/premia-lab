"""Single-pass causal factor & idiosyncratic risk engine.

Key upgrades over legacy N0:
- Single streaming pass O(T * (N*M + M^2)) with safe T >= 1 warmup (no 0/0 NaNs).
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
from .transforms import build_design_matrix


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

    def loss(wv: np.ndarray) -> float:
        eta = np.clip(Z @ wv, -5.0, 5.0)
        return float(np.mean(y_safe * np.exp(-eta) + eta) + 0.5 * float(pen @ (wv * wv)))

    cur_loss = loss(w)
    # Near the optimum the predicted decrease is below the rounding error of the loss, so the
    # line search allows for that error instead of rejecting good Newton steps.
    rounding = 8.0 * np.finfo(np.float64).eps
    for _ in range(max_iter):
        eta = np.clip(Z @ w, -5.0, 5.0)
        r = y_safe * np.exp(-eta)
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
            c_loss = loss(cand)
            slack = rounding * max(1.0, abs(cur_loss))
            if np.isfinite(c_loss) and c_loss <= cur_loss + 1e-4 * t_step * slope + slack:
                w = cand
                cur_loss = c_loss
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
    x_arr = np.asarray(x, dtype=np.float64)
    eta = np.clip(w[0] + x_arr @ w[1:], -4.0, 4.0)
    pred = np.exp(eta)
    return np.clip(pred, lo, hi)


def _oas_correlation_shrinkage(
    F: np.ndarray, t_eff: float, cfg: PremiaConfig
) -> tuple[np.ndarray, float]:
    """Shrink factor covariance toward diagonal variances using OAS / Ledoit-Wolf.

    Applying Oracle Approximating Shrinkage (Chen et al., 2010) on the factor
    correlation matrix preserves heterogeneous factor variances while
    regularizing noisy off-diagonal correlations according to ``t_eff``.
    """
    M = F.shape[0]
    F_sym = 0.5 * (F + F.T)
    if M <= 1 or cfg.factor_cov_shrinkage == "none":
        return F_sym, 0.0

    diag = np.maximum(np.diag(F_sym), 1e-16)
    std = np.sqrt(diag)
    inv_std = 1.0 / std
    corr = F_sym * np.outer(inv_std, inv_std)
    corr = np.clip(corr, -1.0, 1.0)
    np.fill_diagonal(corr, 1.0)

    if cfg.factor_cov_shrinkage == "fixed":
        delta = float(np.clip(cfg.factor_cov_fixed_shrinkage, 0.0, 1.0))
    else:
        tr_r2 = float(np.sum(corr * corr))
        num = (1.0 - 2.0 / M) * tr_r2 + float(M * M)
        den = (max(t_eff, 1.0) + 1.0 - 2.0 / M) * max(tr_r2 - M, 1e-12)
        delta = float(np.clip(num / den, 0.0, 1.0))

    corr_shrunk = (1.0 - delta) * corr + delta * np.eye(M, dtype=np.float64)
    F_shrunk = corr_shrunk * np.outer(std, std)
    return 0.5 * (F_shrunk + F_shrunk.T), delta


def _psd_square_root(F: np.ndarray, scale: float = 1.0) -> np.ndarray:
    """Return symmetric-eigenvalue square root ``L`` with ``L @ L.T = scale * PSD(F)``."""
    ev, Q = np.linalg.eigh(0.5 * (F + F.T))
    return Q * np.sqrt(np.maximum(ev, 0.0) * scale)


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


def run_risk_model(
    returns: np.ndarray,
    characteristics: np.ndarray,
    betas: np.ndarray,
    market: np.ndarray,
    cfg: PremiaConfig,
    *,
    risk_designs: list[np.ndarray] | None = None,
) -> RiskSeries:
    """Run the single-pass strictly causal factor + specific risk model.

    Row ``t`` of the returned :class:`RiskSeries` uses strictly observations
    ``< t`` (zero look-ahead). Safe for any ``T >= 1`` and arbitrary ``K >= 1``.
    """
    R = np.where(np.isfinite(returns), np.asarray(returns, dtype=np.float64), 0.0)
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
            pca_factors=pca_factors,
        )

    # Slow EWMA accumulators
    aF = 2.0 ** (-1.0 / cfg.factor_half_life)
    aS = 2.0 ** (-1.0 / cfg.specific_half_life)
    S2 = np.zeros((M, M), dtype=np.float64)
    mF = np.zeros(M, dtype=np.float64)
    wF = 0.0
    wF2 = 0.0

    E_noise = np.zeros((M, M), dtype=np.float64)
    wE = 0.0

    U2 = np.zeros(N, dtype=np.float64)
    wS = 0.0
    d_slow = np.full(N, cfg.variance_floor, dtype=np.float64)
    fv_slow = np.full(M, 1e-12, dtype=np.float64)

    # Fast HAR variance-ratio trackers
    ah = 2.0 ** (-1.0 / np.asarray(cfg.vol_fast_half_lives, dtype=np.float64))
    n_h = ah.size
    fast_u = np.zeros((n_h, N), dtype=np.float64)
    fast_f = np.zeros((n_h, M), dtype=np.float64)
    mass_fast = np.zeros(n_h, dtype=np.float64)

    cx = np.zeros((T, n_h), dtype=np.float64)
    cy = np.ones(T, dtype=np.float64)
    fx = np.zeros((T, M, n_h), dtype=np.float64)
    fy = np.ones((T, M), dtype=np.float64)

    w_qlike_c = np.zeros(n_h + 1, dtype=np.float64)
    w_qlike_f = np.zeros(n_h + 1, dtype=np.float64)
    has_qlike_fit = False
    vol_warmup = 63

    # Causal residual PCA / POET state (strictly zero-cost when latent_pca_factors == 0)
    use_pca = k_pca > 0
    if use_pca:
        aP = 2.0 ** (-1.0 / cfg.pca_half_life)
        S_pca = np.zeros((N, N), dtype=np.float64)
        m_pca = np.zeros(N, dtype=np.float64)
        wP = 0.0
        wP2 = 0.0
        U_corr_cur = np.zeros((N, k_pca), dtype=np.float64)
        r_diag_cur = np.zeros(N, dtype=np.float64)
        pca_warmup = 21

    # At row t = 1, only R[0] exists (no (X[s-1], R[s]) pair yet);
    # initialize specific variance causally from R[0] dispersion if available.
    r0_var = float(np.var(R[0]))
    if r0_var > cfg.variance_floor:
        specific_var[1] = r0_var

    # Forecast row t >= 2 absorbs source day s = t - 1 (returns[s] paired with X[s - 1]).
    for t in range(2, T):
        s = t - 1
        if risk_designs is not None:
            B = risk_designs[s]
        else:
            B = build_design_matrix(X[s - 1], betas[s], cfg, include_beta=cfg.include_beta_in_risk)

        e_s = R[s] - betas[s] * market[s]

        # Causal WLS cross-sectional factor return with explicit weighted intercept
        if s == 1:
            inv_d = np.ones(N, dtype=np.float64)
        else:
            inv_d = 1.0 / np.maximum(d_slow, cfg.variance_floor)
        sum_w = float(np.sum(inv_d))
        e_bar = float((inv_d @ e_s) / sum_w)
        B_bar = (inv_d @ B) / sum_w
        e_c = e_s - e_bar
        B_c = B - B_bar[None, :]

        A = B_c.T @ (B_c * inv_d[:, None])
        rhs = B_c.T @ (inv_d * e_c)
        tr_avg = max(float(np.trace(A)) / max(M, 1), 1e-12)
        A_reg = A + (1e-6 * tr_avg) * np.eye(M, dtype=np.float64)
        f_s = np.linalg.solve(A_reg, rhs)
        u_s = e_c - B_c @ f_s

        factor_returns[s] = f_s
        residuals[s] = u_s

        # Record matured variance-ratio labels BEFORE updating slow denominators (strict causality)
        u2_s = u_s * u_s
        f2_s = f_s * f_s
        if s >= 2:
            cy[s] = float(np.mean(u2_s / np.maximum(d_slow, cfg.variance_floor)))
            fy[s] = f2_s / np.maximum(fv_slow, 1e-12)
            if use_pca:
                # Standardize residual using strictly causal d_slow (< s) before updating d_slow
                z_u = np.clip(u_s / np.sqrt(np.maximum(d_slow, cfg.variance_floor)), -6.0, 6.0)
                S_pca = aP * S_pca + np.outer(z_u, z_u)
                m_pca = aP * m_pca + z_u
                wP = aP * wP + 1.0
                wP2 = (aP * aP) * wP2 + 1.0
                if s >= pca_warmup and (s - pca_warmup) % cfg.pca_refit_step == 0:
                    mean_p = m_pca / wP
                    denom_p = wP - (wP2 / wP)
                    if denom_p > 1e-9:
                        C_pca = (S_pca - wP * np.outer(mean_p, mean_p)) / denom_p
                    else:
                        C_pca = S_pca / wP
                    C_pca = 0.5 * (C_pca + C_pca.T)
                    diag_p = np.maximum(np.diag(C_pca), 1e-12)
                    inv_sd_p = 1.0 / np.sqrt(diag_p)
                    R_pca = C_pca * np.outer(inv_sd_p, inv_sd_p)
                    R_pca = np.clip(R_pca, -1.0, 1.0)
                    np.fill_diagonal(R_pca, 1.0)
                    t_eff_p = (wP * wP) / max(wP2, 1e-12)
                    n_active_fac = int(np.count_nonzero(np.diag(A) > (1e-10 * max(sum_w, 1e-12))))
                    U_raw, r_raw = _extract_poet_pca(
                        R_pca, k_pca, t_eff_p, dof_used=n_active_fac + 2
                    )
                    pca_ramp = min(1.0, (s - pca_warmup + 1) / 42.0)
                    U_corr_cur = U_raw * math.sqrt(pca_ramp)
                    r_diag_cur = r_raw * pca_ramp

        # Update slow EWMA factor & specific accumulators
        S2 = aF * S2 + np.outer(f_s, f_s)
        mF = aF * mF + f_s
        wF = aF * wF + 1.0
        wF2 = (aF * aF) * wF2 + 1.0

        if s >= 2 and cfg.estimation_error_debias:
            # Exact regularized WLS sandwich covariance of f_s = A_reg^{-1} B_c' D^{-1} e_c
            # is A_reg^{-1} A A_reg^{-1}. Restrict to active (non-warmup) columns so
            # all-zero warmup features contribute 0.0 instead of blowing up via 1 / reg_eps.
            active = np.diag(A) > (1e-10 * max(sum_w, 1e-12))
            est_cov = np.zeros((M, M), dtype=np.float64)
            if np.any(active):
                idx = np.flatnonzero(active)
                A_sub = A[np.ix_(idx, idx)]
                A_reg_sub = A_reg[np.ix_(idx, idx)]
                try:
                    tmp = np.linalg.solve(A_reg_sub, A_sub)
                    sub_cov = np.linalg.solve(A_reg_sub, tmp.T)
                    est_cov[np.ix_(idx, idx)] = 0.5 * (sub_cov + sub_cov.T)
                except np.linalg.LinAlgError:
                    pass
            E_noise = aF * E_noise + est_cov
            wE = aF * wE + 1.0

        U2 = aS * U2 + u2_s
        wS = aS * wS + 1.0
        raw_d = U2 / wS
        sh = cfg.specific_shrinkage
        d_slow = np.maximum((1.0 - sh) * raw_d + sh * float(np.median(raw_d)), cfg.variance_floor)

        # Demeaned factor covariance with EWMA Bessel correction
        mean_f = mF / wF
        denom_bessel = wF - (wF2 / wF)
        if s >= 3 and denom_bessel > 1e-9:
            F_raw = (S2 - wF * np.outer(mean_f, mean_f)) / denom_bessel
        else:
            F_raw = S2 / wF
        F_raw = 0.5 * (F_raw + F_raw.T)
        fv_slow = np.maximum(np.diag(F_raw), 1e-12)

        # Update fast HAR trackers and store predictors indexed at source day s
        fast_u = ah[:, None] * fast_u + u2_s[None, :]
        fast_f = ah[:, None] * fast_f + f2_s[None, :]
        mass_fast = ah * mass_fast + 1.0

        common_ratios = np.mean((fast_u / mass_fast[:, None]) / d_slow[None, :], axis=1)
        cx[s] = np.log(np.clip(common_ratios, 0.25, 4.0))
        fac_ratios = (fast_f / mass_fast[:, None]) / fv_slow[None, :]
        fx[s] = np.log(np.clip(fac_ratios, 0.25, 4.0)).T

        # Estimation-error debiasing on raw factor covariance BEFORE correlation shrinkage
        if cfg.estimation_error_debias and wE > 0.0 and s >= 5:
            E_bar = E_noise / wE
            F_debiased = 0.5 * ((F_raw - E_bar) + (F_raw - E_bar).T)
            # Project gently onto PSD cone while preserving minimum variance floor
            ev_s, Q_s = np.linalg.eigh(F_debiased)
            ev_raw = np.linalg.eigvalsh(F_raw)
            floor_ev = 0.10 * np.maximum(ev_raw, 0.0)
            F_clean = (Q_s * np.maximum(ev_s, floor_ev)) @ Q_s.T
            F_clean = 0.5 * (F_clean + F_clean.T)
        else:
            F_clean = F_raw

        # Factor covariance correlation shrinkage (OAS / Ledoit-Wolf)
        t_eff_f = (wF * wF) / max(wF2, 1e-12)
        F_final, delta = _oas_correlation_shrinkage(F_clean, t_eff_f, cfg)
        shrinkage_intensity[t] = delta

        # Symmetric causal QLIKE HAR conditional volatility scaling (all daily observations)
        m_spec = 1.0
        m_fac = np.ones(M, dtype=np.float64)
        if cfg.conditional_vol_scaling and s >= vol_warmup + 21:
            if (not has_qlike_fit) or ((s - (vol_warmup + 21)) % cfg.vol_refit_step == 0):
                lo_idx = max(vol_warmup, t - cfg.vol_refit_window)
                # Label at date d uses predictor at date d - 1; max(d) = s = t - 1
                dates = np.arange(lo_idx, t)
                if dates.size >= 21:
                    w_qlike_c = _fit_qlike_har(
                        cx[dates - 1],
                        cy[dates],
                        ridge=cfg.vol_qlike_ridge,
                    )
                    w_qlike_f = _fit_qlike_har(
                        fx[dates - 1].reshape(-1, n_h),
                        fy[dates].ravel(),
                        ridge=cfg.vol_qlike_ridge,
                    )
                    has_qlike_fit = True
            if has_qlike_fit:
                # Smooth ramp over first 63 days after fit begins to avoid step jumps
                ramp = min(1.0, (s - (vol_warmup + 21) + 1) / 63.0)
                pred_c = _predict_qlike(w_qlike_c, cx[s], cfg.vol_scale_min, cfg.vol_scale_max)
                raw_c = float(pred_c)
                raw_f = _predict_qlike(w_qlike_f, fx[s], cfg.vol_scale_min, cfg.vol_scale_max)
                m_spec = 1.0 + ramp * (raw_c - 1.0)
                m_fac = 1.0 + ramp * (raw_f - 1.0)

        vol_scale_common[t] = m_spec
        vol_scale_factor[t] = m_fac

        # Congruence scaling preserves factor correlations while adjusting marginal variances
        L_base = _psd_square_root(F_final, scale=cfg.factor_risk_scale)
        factor_cov_roots[t] = np.sqrt(m_fac)[:, None] * L_base
        spec_total = np.maximum(m_spec * d_slow, cfg.variance_floor)
        if use_pca and pca_factors is not None:
            pca_factors[t] = np.sqrt(spec_total)[:, None] * U_corr_cur
            specific_var[t] = np.maximum(spec_total * (1.0 - r_diag_cur), cfg.variance_floor)
        else:
            specific_var[t] = spec_total

    return RiskSeries(
        factor_cov_roots=factor_cov_roots,
        specific_var=specific_var,
        factor_returns=factor_returns,
        residuals=residuals,
        vol_scale_common=vol_scale_common,
        vol_scale_factor=vol_scale_factor,
        shrinkage_intensity=shrinkage_intensity,
        pca_factors=pca_factors,
    )
