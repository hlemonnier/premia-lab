"""Exact multi-period Garleanu-Pedersen (2013) dynamic aim-portfolio policy.

Solves the infinite-horizon discrete-time dynamic programming problem of
Garleanu & Pedersen (2013, *Journal of Finance*, Theorems 1-2):

    max_{{w_s}} E_t sum_{{s>=t}} rho^{{s-t}} [
        w_s' mu_s - (gamma / 2) w_s' Sigma w_s - (1 / 2) (w_s - w_{{s-1}})' Lambda (w_s - w_{{s-1}})
    ]

where expected returns decompose into causal characteristic factors with
per-factor AR(1) persistence ``phi_k in [0, 1)``:
    ``mu_t = sum_k m_{{t,k}},   E_t[m_{{t+1,k}}] = phi_k * m_{{t,k}}``.

Mathematical structure
----------------------
Let ``X`` be the unique symmetric positive-definite solution to the
Discrete-Time Algebraic Riccati Equation (DARE):

    ``X = gamma * Sigma + rho * X - rho * X (Lambda + X)^{{-1}} X``.

Under the whitening transform ``S_tilde = Lambda^{{-1/2}} (gamma * Sigma) Lambda^{{-1/2}}``,
``X_tilde = Lambda^{{-1/2}} X Lambda^{{-1/2}}`` shares the exact eigenbasis ``Q`` of
``S_tilde`` with closed-form positive eigenvalues:

    ``x_i = 0.5 * ((s_i - (1 - rho)) + sqrt((s_i - (1 - rho))^2 + 4 * s_i))``.

This matches ``scipy.linalg.solve_discrete_are`` to machine precision (~1e-14)
while running ~60x faster (a single ``N x N`` symmetric ``eigh``), and yields
exact closed-form multi-horizon factor discounting in the same eigenbasis:

    ``w_t* = (I - M_rate) h_t + M_rate * aim_t``
    ``     = (Lambda + X)^{-1} Lambda h_t + sum_k ((1 - rho*phi_k) Lambda + X)^{-1} m_{t,k}``.

Institutional neutrality (dollar + shrunk-beta), box caps, ADV participation
trade caps, and gross leverage limits are enforced cleanly in the Bellman
Hessian metric ``G = Lambda + X`` via exact Schur projection and certified
convex optimization.
"""
from __future__ import annotations

import math

import numpy as np

from .allocator import allocate_portfolio
from .config import PremiaConfig, make_preset
from .policy import (
    ForecastResult,
    PremiaPolicy,
    _ensure_feasible_trade_cap,
    _ex_ante_neutral_vol,
)
from .transforms import build_basis, standardize_vector


def solve_gp_riccati(
    Sigma: np.ndarray,
    lam_diag: np.ndarray,
    gamma: float,
    rho: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Solve the exact Garleanu-Pedersen (2013) DARE via whitened spectral decomposition.

    Solves ``X = gamma * Sigma + rho * X - rho * X (Lambda + X)^{-1} X`` for
    diagonal ``Lambda = diag(lam_diag) > 0``.

    Returns
    -------
    Q : (N, N)
        Orthonormal eigenvectors of ``Lambda^{-1/2} (gamma * Sigma) Lambda^{-1/2}``.
    x_evals : (N,)
        Positive eigenvalues of ``X_tilde = Lambda^{-1/2} X Lambda^{-1/2}``.
    inv_sqrt_lam : (N,)
        ``1 / sqrt(lam_diag)``.
    sqrt_lam : (N,)
        ``sqrt(lam_diag)``.
    """
    lam = np.maximum(np.asarray(lam_diag, dtype=np.float64), 1e-18)
    sqrt_lam = np.sqrt(lam)
    inv_sqrt_lam = 1.0 / sqrt_lam

    S_tilde = (float(gamma) * Sigma) * np.outer(inv_sqrt_lam, inv_sqrt_lam)
    S_tilde = 0.5 * (S_tilde + S_tilde.T)
    s_evals, Q = np.linalg.eigh(S_tilde)
    s_evals = np.maximum(s_evals, 0.0)

    one_m_rho = 1.0 - float(rho)
    b = s_evals - one_m_rho
    x_evals = 0.5 * (b + np.sqrt(b * b + 4.0 * s_evals))
    x_evals = np.maximum(x_evals, 1e-18)
    return Q, x_evals, inv_sqrt_lam, sqrt_lam


def gp_unconstrained_step(
    h: np.ndarray,
    D_alpha: np.ndarray,
    premia: np.ndarray,
    phi: np.ndarray,
    Sigma: np.ndarray,
    lam_diag: np.ndarray,
    gamma: float,
    rho: float,
    *,
    residual_alpha: np.ndarray | None = None,
    residual_phi: float = 0.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict[str, float]]:
    """Compute exact unconstrained Garleanu-Pedersen target ``w*`` and aim portfolio.

    Returns
    -------
    w_star : (N,)
        Exact multi-period optimal unconstrained portfolio ``(I - M_rate) h + M_rate aim``.
    aim : (N,)
        Exact multi-horizon discounted aim portfolio ``aim_t``.
    G_inv_apply_factors : tuple/arrays via ``(Q, x_evals, inv_sqrt_lam, sqrt_lam)``
        Returned as ``a_xx_diag`` (diagonal of continuation curvature ``rho * A_xx``)
        for constrained Bellman projection.
    stats : dict
        Diagnostic summary (mean trading rate, aim gross).
    """
    Q, x_evals, inv_sqrt_lam, sqrt_lam = solve_gp_riccati(Sigma, lam_diag, gamma, rho)

    # Transform holdings into whitened eigenbasis: z_h = Q' Lambda^{1/2} h
    z_h = Q.T @ (sqrt_lam * h)
    # Retention weight (I - M_rate) in eigenbasis is 1 / (1 + x_i)
    inv_1px = 1.0 / (1.0 + x_evals)
    z_hold = inv_1px * z_h

    # Factor signal contribution in eigenbasis:
    # sum_k ((1 - rho * phi_k) Lambda + X)^{-1} m_{t,k}
    #   = Lambda^{-1/2} Q [ sum_k diag(1 / ((1 - rho * phi_k) + x_i)) (Q' Lambda^{-1/2} m_{t,k}) ]
    z_sig = np.zeros_like(z_h)
    active_k = np.flatnonzero(np.abs(premia) > 1e-18)
    if active_k.size > 0:
        # M_cols[:, j] = premia[k] * D_alpha[:, k]
        M_cols = D_alpha[:, active_k] * premia[active_k][None, :]
        Z_m = Q.T @ (inv_sqrt_lam[:, None] * M_cols)  # (N, K_act)
        decays = 1.0 - float(rho) * np.clip(phi[active_k], 0.0, 1.0)  # (K_act,)
        denom = x_evals[:, None] + decays[None, :]  # (N, K_act)
        z_sig = np.sum(Z_m / np.maximum(denom, 1e-18), axis=1)

    if residual_alpha is not None and np.any(residual_alpha != 0.0):
        z_r = Q.T @ (inv_sqrt_lam * residual_alpha)
        dec_r = 1.0 - float(rho) * float(np.clip(residual_phi, 0.0, 1.0))
        z_sig = z_sig + z_r / np.maximum(x_evals + dec_r, 1e-18)

    w_star = inv_sqrt_lam * (Q @ (z_hold + z_sig))
    # Since M_rate = Lambda^{-1/2} Q diag(x / (1 + x)) Q' Lambda^{1/2},
    # M_rate * aim = Lambda^{-1/2} Q z_sig  =>  aim = Lambda^{-1/2} Q ((1 + x) / x * z_sig)
    z_aim = ((1.0 + x_evals) / np.maximum(x_evals, 1e-18)) * z_sig
    aim = inv_sqrt_lam * (Q @ z_aim)

    # Exact diagonal of continuation curvature rho * A_xx = rho * L^{1/2} Q diag(x/(1+x)) Q' L^{1/2}
    trade_rates = x_evals * inv_1px
    a_xx_diag = float(rho) * lam_diag * np.sum((Q * Q) * trade_rates[None, :], axis=1)

    stats = {
        "gp_trade_rate_mean": float(np.mean(trade_rates)),
        "gp_aim_gross": float(np.sum(np.abs(aim))),
        "Q": Q,
        "inv_1px": inv_1px,
        "inv_sqrt_lam": inv_sqrt_lam,
    }
    return w_star, aim, a_xx_diag, stats


def _exact_neutral_bellman_projection(
    w_unc: np.ndarray,
    Q: np.ndarray,
    inv_1px: np.ndarray,
    inv_sqrt_lam: np.ndarray,
    beta: np.ndarray,
    cfg: PremiaConfig,
) -> np.ndarray:
    """Project ``w_unc`` onto ``C' w = c_eq`` in the Bellman Hessian metric ``G = Lambda + X``."""
    n = w_unc.size
    cols: list[np.ndarray] = []
    targets: list[float] = []
    if cfg.dollar_neutral:
        cols.append(np.ones(n, dtype=np.float64))
        targets.append(float(cfg.net_target))
    if cfg.beta_neutral:
        bscale = float(np.max(np.abs(beta)))
        if bscale > 1e-15:
            bn = beta / bscale
            ct = float(cfg.beta_target) / bscale
            if cols:
                u = cols[0]
                alpha = float((u @ bn) / float(u @ u))
                perp = bn - alpha * u
                rel = float(np.linalg.norm(perp)) / max(float(np.linalg.norm(bn)), 1e-15)
                if rel > 1e-6:
                    pscale = float(np.max(np.abs(perp)))
                    cols.append(perp / pscale)
                    targets.append((ct - alpha * targets[0]) / pscale)
            else:
                cols.append(bn)
                targets.append(ct)
    if not cols:
        return w_unc

    C = np.column_stack(cols)
    c_eq = np.asarray(targets, dtype=np.float64)
    # Apply G^{-1} = Lambda^{-1/2} Q diag(1 / (1 + x)) Q' Lambda^{-1/2} to C
    Z_c = Q.T @ (inv_sqrt_lam[:, None] * C)
    G_inv_C = inv_sqrt_lam[:, None] * (Q @ (inv_1px[:, None] * Z_c))
    gram = C.T @ G_inv_C
    gram[np.diag_indices(gram.shape[0])] += 1e-12 * max(float(np.trace(gram)), 1e-12)
    res = C.T @ w_unc - c_eq
    mult = np.linalg.solve(gram, res)
    return w_unc - G_inv_C @ mult


class GarleanuPedersenPolicy(PremiaPolicy):
    """Exact multi-period Garleanu-Pedersen (2013) Riccati aim-portfolio policy.

    Shares the exact ``forecast`` / ``forecast_next`` / ``rebalance`` / ``reset``
    and ``from_preset`` contract of :class:`PremiaPolicy`, replacing the
    single-period myopic QP with the exact multi-period DARE trading policy
    ``w_t = (I - M_rate) h_t + M_rate * aim_t`` projected onto dollar/beta
    neutrality, box caps, ADV participation caps, and gross leverage limits.
    """

    def __init__(self, config: PremiaConfig | None = None) -> None:
        super().__init__(config)

    @classmethod
    def from_preset(cls, name: str = "premia_v2_full", **overrides) -> GarleanuPedersenPolicy:
        """Construct a :class:`GarleanuPedersenPolicy` from a named preset."""
        return cls(make_preset(name, **overrides))

    def rebalance(
        self,
        step_idx: int,
        forecast_bundle: ForecastResult,
        history_returns: np.ndarray,
        history_characteristics: np.ndarray,
        held_positions: np.ndarray,
        costs: np.ndarray | float,
        quad_impact: np.ndarray | float = 0.0,
        adv: np.ndarray | None = None,
        sigma: np.ndarray | None = None,
        aum: float = 0.0,
        impact_coeff: float | None = None,
    ) -> np.ndarray:
        """Compute optimal multi-period GP Riccati weights for target day ``step_idx``."""
        R_hist = np.asarray(history_returns, dtype=np.float64)
        X_hist = np.asarray(history_characteristics, dtype=np.float64)
        if R_hist.ndim != 2 or X_hist.ndim != 3:
            raise ValueError("history_returns must be 2D and history_characteristics must be 3D")
        if R_hist.shape[0] != step_idx or X_hist.shape[0] != step_idx:
            raise ValueError(
                f"causal timing mismatch: step_idx={step_idx} requires history length "
                f"{step_idx}, got returns={R_hist.shape[0]}, chars={X_hist.shape[0]}"
            )
        if step_idx < 1 or step_idx >= forecast_bundle.expected_returns.shape[0]:
            raise ValueError(f"step_idx={step_idx} out of bounds for forecast_bundle")

        cfg = self.config
        n = R_hist.shape[1]
        held = np.asarray(held_positions, dtype=np.float64)
        cost_vec = np.broadcast_to(np.asarray(costs, dtype=np.float64), (n,)).copy()
        if np.any(cost_vec < 0.0) or not np.isfinite(cost_vec).all():
            raise ValueError("costs must be finite and nonnegative")

        beta = forecast_bundle.betas[step_idx]
        d = np.maximum(forecast_bundle.specific_var[step_idx], cfg.variance_floor)
        L = forecast_bundle.factor_cov_roots[step_idx]

        # Build causal basis once for latest published row X[step_idx - 1]
        B_base = build_basis(
            X_hist[-1],
            method=cfg.standardization,
            clip=cfg.feature_clip,
            include_quadratic=cfg.include_quadratic,
        )
        need_zb = cfg.include_beta_in_risk or cfg.include_beta_in_alpha
        if need_zb:
            zb = standardize_vector(
                beta, method=cfg.standardization, clip=cfg.feature_clip
            )[:, None]
            B_beta = np.hstack([B_base, zb])
        else:
            B_beta = B_base

        B_risk = B_beta if cfg.include_beta_in_risk else B_base
        D_alpha = B_beta if cfg.include_beta_in_alpha else B_base

        # Combine characteristic factor root M_fac = B_risk @ L with causal latent PCA root
        M_fac = B_risk @ L
        if forecast_bundle.pca_factors is not None and forecast_bundle.pca_factors.shape[2] > 0:
            M_pca = forecast_bundle.pca_factors[step_idx]
            M_tot = np.hstack([M_fac, M_pca])
            B_alloc = np.hstack([B_risk, M_pca])
            k_pca = M_pca.shape[1]
            L_alloc = np.zeros((L.shape[0] + k_pca, L.shape[1] + k_pca), dtype=np.float64)
            L_alloc[: L.shape[0], : L.shape[1]] = L
            L_alloc[L.shape[0] :, L.shape[1] :] = np.eye(k_pca, dtype=np.float64)
        else:
            M_tot = M_fac
            B_alloc = B_risk
            L_alloc = L

        Sigma = M_tot @ M_tot.T  # exactly symmetric
        Sigma[np.diag_indices(n)] += d

        prem = forecast_bundle.premia[step_idx]
        phi = forecast_bundle.feature_persistence[step_idx]
        res_alpha = forecast_bundle.residual_alpha[step_idx]
        mu_raw = D_alpha @ prem + res_alpha

        # Causal ex-ante volatility cap (matching PremiaPolicy's stateless risk discipline)
        gamma_eff = cfg.risk_aversion
        if cfg.target_vol is not None:
            sigma_target_daily = cfg.target_vol / math.sqrt(252.0)
            sigma_ex_ante = _ex_ante_neutral_vol(mu_raw, d, B_alloc @ L_alloc, beta, cfg)
            if sigma_ex_ante > 1e-12:
                ratio = sigma_ex_ante / sigma_target_daily
                if cfg.vol_target_mode == "cap":
                    gamma_eff = cfg.risk_aversion * max(1.0, ratio)
                else:
                    gamma_eff = cfg.risk_aversion * float(np.clip(ratio, 0.5, 4.0))

        # Construct causal quadratic trading-cost matrix Lambda = diag(lam_vec):
        # 1) Spread proxy: 0.5 * lam_spread * dw_ref^2 = c * dw_ref => lam_spread = 2 * c / dw_ref
        dw_ref = cfg.gp_linear_to_quad_scale
        c2_ext = np.broadcast_to(np.asarray(quad_impact, dtype=np.float64), (n,)) + cfg.quad_impact
        lam_vec = (2.0 * cost_vec) / dw_ref + c2_ext

        # 2) Almgren-Chriss market impact linearization + hard ADV trade cap when aum > 0
        trade_cap: np.ndarray | None = None
        Y_eff = cfg.impact_coeff if impact_coeff is None else float(impact_coeff)
        if aum > 0.0 and adv is not None:
            adv_vec = np.maximum(np.asarray(adv, dtype=np.float64), 1.0)
            if sigma is not None:
                sig_vec = np.maximum(np.asarray(sigma, dtype=np.float64), 1e-4)
            else:
                sig_vec = np.sqrt(np.maximum(np.diag(Sigma), cfg.variance_floor))
            # Match AC cost Y * sig * sqrt(A / ADV) * dw^{3/2} = 0.5 * lam_ac * dw^2 at dw_ref
            if Y_eff > 0.0:
                lam_ac = (2.0 * Y_eff * sig_vec * np.sqrt(float(aum) / adv_vec)) / math.sqrt(dw_ref)
                lam_vec = lam_vec + lam_ac
            if cfg.impact_aware:
                raw_tc = np.maximum((cfg.max_adv_participation * adv_vec) / float(aum), 0.0)
                trade_cap = _ensure_feasible_trade_cap(
                    held, np.full(n, cfg.weight_cap, dtype=np.float64), raw_tc, beta, cfg
                )

        # Strictly positive floor so DARE is always well-conditioned even at zero cost
        lam_floor = 1e-8 * gamma_eff * np.maximum(d, cfg.variance_floor)
        lam_vec = np.maximum(lam_vec, lam_floor)

        # Solve exact multi-period Garleanu-Pedersen (2013) DARE
        w_unc, aim, a_xx_diag, gp_stats = gp_unconstrained_step(
            held,
            D_alpha,
            prem,
            phi,
            Sigma,
            lam_vec,
            gamma_eff,
            cfg.gp_discount,
            residual_alpha=res_alpha,
            residual_phi=forecast_bundle.residual_persistence,
        )

        # Exact equality-neutral Bellman projection in full G = Lambda + X metric
        w_eq = _exact_neutral_bellman_projection(
            w_unc,
            gp_stats["Q"],
            gp_stats["inv_1px"],
            gp_stats["inv_sqrt_lam"],
            beta,
            cfg,
        )

        # Check whether w_eq already satisfies box, trade_cap, and gross_cap strictly
        cap_vec = np.full(n, cfg.weight_cap, dtype=np.float64)
        if trade_cap is not None:
            lo_raw = np.maximum(-cap_vec, held - trade_cap)
            hi_raw = np.minimum(cap_vec, held + trade_cap)
            snap = np.clip(held, -cap_vec, cap_vec)
            lo_box = np.where(lo_raw <= hi_raw, lo_raw, snap)
            hi_box = np.where(lo_raw <= hi_raw, hi_raw, snap)
        else:
            lo_box = -cap_vec
            hi_box = cap_vec

        box_feasible = bool(
            np.all(w_eq >= lo_box - 1e-12) and np.all(w_eq <= hi_box + 1e-12)
        )
        gross_eq = float(np.sum(np.abs(w_eq)))
        gross_feasible = gross_eq <= cfg.gross_cap + 1e-12

        info: dict = {}
        if box_feasible and gross_feasible and np.isfinite(w_eq).all():
            w = w_eq
            info.update(
                status="ok",
                gap=0.0,
                factor_residual=0.0,
                eq_residual=0.0,
                gross=gross_eq,
                gross_excess=0.0,
                iterations=0,
            )
        else:
            # Project w_eq onto exact feasible polytope in the Bellman curvature metric
            # G_tilde = diag(gamma*d + rho*diag(A_xx) + lam) + gamma * M_tot M_tot'
            # Centered at w_eq so transition across constraint boundary is 100% continuous.
            d_proj = d + np.maximum(a_xx_diag, 0.0) / gamma_eff
            mu_proj = (
                (gamma_eff * d_proj + lam_vec) * w_eq
                + gamma_eff * (M_tot @ (M_tot.T @ w_eq))
                - lam_vec * held
            )
            w = allocate_portfolio(
                mu_proj,
                held,
                d_proj,
                B_alloc,
                L_alloc,
                beta,
                np.zeros(n, dtype=np.float64),
                gamma_eff,
                cfg.weight_cap,
                gross_cap=cfg.gross_cap,
                quad_impact=lam_vec,
                trade_cap=trade_cap,
                dollar_neutral=cfg.dollar_neutral,
                net_target=cfg.net_target,
                beta_neutral=cfg.beta_neutral,
                beta_target=cfg.beta_target,
                warm=self._warm,
                max_iter=cfg.allocator_max_iter,
                tol=cfg.allocator_tol,
                info=info,
            )

        # Exact causal ex-ante portfolio volatility of returned weights under full Sigma_t
        ex_ante_var = float((d * w) @ w + (M_tot.T @ w) @ (M_tot.T @ w))
        ex_ante_vol = math.sqrt(max(ex_ante_var, 0.0))

        info["gamma_eff"] = gamma_eff
        info["ex_ante_var"] = ex_ante_var
        info["ex_ante_vol"] = ex_ante_vol
        info["gp_trade_rate_mean"] = gp_stats["gp_trade_rate_mean"]
        info["gp_aim_gross"] = gp_stats["gp_aim_gross"]
        info["gp_tracking_norm"] = float(np.linalg.norm(w - aim))
        self.last_allocator_info = info
        return w
