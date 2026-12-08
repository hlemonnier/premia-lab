"""Composable, strictly causal quantitative equity policy (premia_lab v2).

Replaces legacy N0's 4-level inheritance stack, shadow books, hardcoded 5%
market sleeve, and risk-payload smuggling with a clean, flat pipeline:
    transforms -> risk -> premia -> residuals -> convex allocator.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .allocator import allocate_portfolio
from .config import PremiaConfig, make_preset
from .premia import run_premia_model
from .residuals import run_residual_model
from .risk import run_risk_model
from .transforms import build_basis, compute_causal_betas, standardize_vector


@dataclass
class ForecastResult:
    """Strictly causal forecast and risk bundle.

    Row ``s`` predicts return ``R[s]`` using strictly ``returns[:s]`` and
    ``characteristics[:s]``. Mutating inputs at rows ``>= s`` leaves rows
    ``<= s`` bit-for-bit identical.
    """

    expected_returns: np.ndarray     # (T, N): baseline alpha + residual alpha
    betas: np.ndarray                # (T, N): causal shrunk market betas
    raw_betas: np.ndarray            # (T, N): causal unshrunk OLS betas
    specific_var: np.ndarray         # (T, N): calibrated idiosyncratic variances
    factor_cov_roots: np.ndarray     # (T, M, M): factor covariance roots L (F = L L')
    premia: np.ndarray               # (T, P): causal estimated factor premia
    feature_persistence: np.ndarray  # (T, P): causal cross-sectional autocorrelation phi_k
    residual_alpha: np.ndarray       # (T, N): causal orthogonalized pooled residual alpha
    residual_persistence: float      # EWMA persistence of residual signal
    diagnostics: dict = field(default_factory=dict)

    def risk_loadings_at(
        self,
        step_idx: int,
        characteristics_row: np.ndarray,
        cfg: PremiaConfig,
    ) -> np.ndarray:
        """Build causal risk loading matrix ``B`` for target return row ``step_idx``."""
        B = build_basis(
            characteristics_row,
            method=cfg.standardization,
            clip=cfg.feature_clip,
            include_quadratic=cfg.include_quadratic,
        )
        if not cfg.include_beta_in_risk:
            return B
        zb = standardize_vector(
            self.betas[step_idx], method=cfg.standardization, clip=cfg.feature_clip
        )
        return np.hstack([B, zb[:, None]])


def _precompute_designs(
    characteristics: np.ndarray,
    betas: np.ndarray,
    cfg: PremiaConfig,
) -> tuple[list[np.ndarray | None], list[np.ndarray | None]]:
    """Build causal design matrices once per published day to avoid redundant work.

    Index ``t`` (for ``1 <= t < T``) corresponds to published panel ``X[t - 1]``
    and causal ``betas[t]`` (estimated strictly from ``returns[:t]``).
    """
    T = characteristics.shape[0]
    risk_designs: list[np.ndarray | None] = [None] * T
    alpha_designs: list[np.ndarray | None] = [None] * T
    need_zbeta = cfg.include_beta_in_risk or cfg.include_beta_in_alpha

    for t in range(1, T):
        B_base = build_basis(
            characteristics[t - 1],
            method=cfg.standardization,
            clip=cfg.feature_clip,
            include_quadratic=cfg.include_quadratic,
        )
        if need_zbeta:
            zb = standardize_vector(
                betas[t], method=cfg.standardization, clip=cfg.feature_clip
            )[:, None]
            B_with_beta = np.hstack([B_base, zb])
        else:
            B_with_beta = B_base

        risk_designs[t] = B_with_beta if cfg.include_beta_in_risk else B_base
        alpha_designs[t] = B_with_beta if cfg.include_beta_in_alpha else B_base

    return risk_designs, alpha_designs


def _ex_ante_neutral_vol(
    mu: np.ndarray,
    d: np.ndarray,
    B: np.ndarray,
    L: np.ndarray,
    beta: np.ndarray,
    cfg: PremiaConfig,
) -> float:
    """Compute unconstrained neutral ex-ante daily volatility at base ``risk_aversion``.

    Uses fast Woodbury inversion of ``Sigma = diag(d) + (B L)(B L)'`` projected
    onto the equality-neutral subspace ``C' w = 0``. Completely stateless (no
    shadow virtual portfolio).
    """
    n = mu.size
    if float(np.linalg.norm(mu)) <= 1e-15:
        return 0.0

    inv_d = 1.0 / np.maximum(d, cfg.variance_floor)
    M = B @ L

    def solve_sigma(rhs: np.ndarray) -> np.ndarray:
        # rhs can be (n,) or (n, k)
        if rhs.ndim == 1:
            vi = rhs * inv_d
            if M.shape[1] == 0:
                return vi
            Mi = M * inv_d[:, None]
            cap = np.eye(M.shape[1], dtype=np.float64) + M.T @ Mi
            return vi - Mi @ np.linalg.solve(cap, M.T @ vi)
        vi = rhs * inv_d[:, None]
        if M.shape[1] == 0:
            return vi
        Mi = M * inv_d[:, None]
        cap = np.eye(M.shape[1], dtype=np.float64) + M.T @ Mi
        return vi - Mi @ np.linalg.solve(cap, M.T @ vi)

    w0 = solve_sigma(mu)

    # Project onto C' w = 0 in the Sigma^{-1} metric
    cols: list[np.ndarray] = []
    if cfg.dollar_neutral:
        cols.append(np.ones(n, dtype=np.float64))
    if cfg.beta_neutral:
        bscale = float(np.max(np.abs(beta)))
        if bscale > 1e-15:
            bn = beta / bscale
            if cols:
                u = cols[0]
                perp = bn - (float(u @ bn) / float(u @ u)) * u
                rel_perp = float(np.linalg.norm(perp)) / max(float(np.linalg.norm(bn)), 1e-15)
                if rel_perp > 1e-6:
                    cols.append(perp / float(np.max(np.abs(perp))))
            else:
                cols.append(bn)

    if cols:
        C = np.column_stack(cols)
        SC = solve_sigma(C)
        gram = C.T @ SC
        gram[np.diag_indices(gram.shape[0])] += 1e-12 * max(float(np.trace(gram)), 1e-12)
        proj_coef = np.linalg.solve(gram, C.T @ w0)
        w_perp = w0 - SC @ proj_coef
    else:
        w_perp = w0

    quad = max(float(mu @ w_perp), 0.0)
    return math.sqrt(quad) / cfg.risk_aversion


class PremiaPolicy:
    """Unified quantitative equity policy supporting clean ablations and presets."""

    def __init__(self, config: PremiaConfig | None = None) -> None:
        self.config: PremiaConfig = config if config is not None else PremiaConfig()
        self._warm: dict = {}
        self.last_allocator_info: dict = {}

    @classmethod
    def from_preset(cls, name: str, **overrides) -> PremiaPolicy:
        """Construct a :class:`PremiaPolicy` from a named preset in :mod:`config`."""
        return cls(make_preset(name, **overrides))

    def reset(self) -> None:
        """Reset mutable solver warm-start cache for clean isolation across runs."""
        self._warm = {}
        self.last_allocator_info = {}

    def forecast(
        self,
        returns: np.ndarray,
        characteristics: np.ndarray,
    ) -> ForecastResult:
        """Generate strictly causal forecasts and risk parameters for rows ``0..T-1``.

        Row ``s`` predicts ``returns[s]`` using strictly ``returns[:s]`` and
        ``characteristics[:s]``. Works for arbitrary feature count ``K >= 1``.
        """
        R = np.ascontiguousarray(returns, dtype=np.float64)
        X = np.ascontiguousarray(characteristics, dtype=np.float64)
        if R.ndim != 2 or R.shape[0] < 1 or R.shape[1] < 1:
            raise ValueError("returns must be 2D (T, N) with T, N >= 1")
        T, N = R.shape
        if X.ndim != 3 or X.shape[0] != T or X.shape[1] != N or X.shape[2] < 1:
            raise ValueError("characteristics must be 3D (T, N, K) matching returns with K >= 1")

        cfg = self.config
        self.reset()

        betas, raw_betas, market = compute_causal_betas(R, cfg)
        risk_designs, alpha_designs = _precompute_designs(X, betas, cfg)

        risk_series = run_risk_model(
            R, X, betas, market, cfg, risk_designs=risk_designs  # type: ignore[arg-type]
        )
        premia_series = run_premia_model(
            R,
            X,
            betas,
            market,
            risk_series,
            cfg,
            alpha_designs=alpha_designs,  # type: ignore[arg-type]
            risk_designs=risk_designs,  # type: ignore[arg-type]
        )
        residual_series = run_residual_model(
            X,
            betas,
            risk_series,
            premia_series.expected_returns,
            cfg,
            alpha_designs=alpha_designs,  # type: ignore[arg-type]
        )

        expected_returns = premia_series.expected_returns + residual_series.residual_alpha
        diagnostics = {
            "vol_scale_common": risk_series.vol_scale_common,
            "vol_scale_factor": risk_series.vol_scale_factor,
            "shrinkage_intensity": risk_series.shrinkage_intensity,
            "eb_shrinkage_factor": premia_series.eb_shrinkage_factor,
            "wald_stat": premia_series.wald_stat,
            "pooled_residual_slope": residual_series.pooled_slope,
            "pooled_residual_tstat": residual_series.pooled_tstat,
            "config": cfg,
        }
        return ForecastResult(
            expected_returns=expected_returns,
            betas=betas,
            raw_betas=raw_betas,
            specific_var=risk_series.specific_var,
            factor_cov_roots=risk_series.factor_cov_roots,
            premia=premia_series.premia,
            feature_persistence=premia_series.feature_persistence,
            residual_alpha=residual_series.residual_alpha,
            residual_persistence=residual_series.persistence,
            diagnostics=diagnostics,
        )

    def forecast_next(
        self,
        returns: np.ndarray,
        characteristics: np.ndarray,
    ) -> ForecastResult:
        """Run :meth:`forecast` padded with one sentinel row to predict next day ``T``."""
        R = np.ascontiguousarray(returns, dtype=np.float64)
        X = np.ascontiguousarray(characteristics, dtype=np.float64)
        R_pad = np.vstack([R, np.zeros((1, R.shape[1]), dtype=np.float64)])
        X_pad = np.concatenate([X, np.zeros((1, X.shape[1], X.shape[2]), dtype=np.float64)], axis=0)
        return self.forecast(R_pad, X_pad)

    def rebalance(
        self,
        step_idx: int,
        forecast_bundle: ForecastResult,
        history_returns: np.ndarray,
        history_characteristics: np.ndarray,
        held_positions: np.ndarray,
        costs: np.ndarray | float,
        quad_impact: np.ndarray | float = 0.0,
    ) -> np.ndarray:
        """Compute optimal target weights for target return day ``step_idx``.

        Timing contract:
        - ``step_idx`` is the target return index ``s`` (the weights returned
          here will earn ``w' R[step_idx]``).
        - ``history_returns`` and ``history_characteristics`` must contain
          strictly rows ``< step_idx`` (``len(history_returns) == step_idx``).
        - Optimizes directly against the **actual** ``held_positions`` passed in.
        """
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

        # Build causal basis once for the latest published row X[step_idx - 1]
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

        # Garleanu-Pedersen (2013) round-trip cost-aware decay attenuation &
        # persistence-matched effective cost amortization horizon.
        med_cost = float(np.median(cost_vec))
        cost_horizon_eff = cfg.cost_horizon
        phi_eff = float("nan")
        if cfg.decay_aware_blending and med_cost > 0.0 and cfg.gp_cost_aversion > 0.0:
            med_sigma = max(float(np.median(np.sqrt(d))), 1e-4)
            cost_ratio = (cfg.cost_round_trip_mult * med_cost) / med_sigma
            phi = forecast_bundle.feature_persistence[step_idx]
            gp_scale = 1.0 / (1.0 + cfg.gp_cost_aversion * cost_ratio * (1.0 - phi) / 0.01)
            premia_eff = forecast_bundle.premia[step_idx] * gp_scale
            mu_premia = D_alpha @ premia_eff

            res_alpha = forecast_bundle.residual_alpha[step_idx]
            res_var = 0.0
            phi_res = forecast_bundle.residual_persistence
            if np.any(res_alpha != 0.0):
                gp_res = 1.0 / (
                    1.0 + cfg.gp_cost_aversion * cost_ratio * (1.0 - phi_res) / 0.01
                )
                res_eff = gp_res * res_alpha
                res_var = float(np.mean(res_eff * res_eff))
                mu = mu_premia + res_eff
            else:
                mu = mu_premia

            # Signal-variance-weighted causal persistence -> round-trip amortized horizon:
            # H_eff(t) = clip(1 / (c_rt * (1 - phi_eff)), min(H_min, H_max), H_max)
            w_var = premia_eff * premia_eff
            tot_var = float(np.sum(w_var)) + res_var
            if tot_var > 1e-30:
                phi_eff = float(
                    np.clip(
                        (float(np.dot(w_var, phi)) + res_var * phi_res) / tot_var,
                        0.0,
                        0.999,
                    )
                )
                h_raw = 1.0 / max(cfg.cost_round_trip_mult * (1.0 - phi_eff), 1e-6)
                h_lo = min(cfg.cost_horizon_min, cfg.cost_horizon)
                cost_horizon_eff = float(np.clip(h_raw, h_lo, cfg.cost_horizon))
        else:
            mu = forecast_bundle.expected_returns[step_idx]

        # Causal ex-ante portfolio volatility targeting (stateless; no shadow virtual book)
        gamma_eff = cfg.risk_aversion
        if cfg.target_vol is not None:
            sigma_target_daily = cfg.target_vol / math.sqrt(252.0)
            sigma_ex_ante = _ex_ante_neutral_vol(mu, d, B_risk, L, beta, cfg)
            if sigma_ex_ante > 1e-12:
                ratio = sigma_ex_ante / sigma_target_daily
                if cfg.vol_target_mode == "cap":
                    gamma_eff = cfg.risk_aversion * max(1.0, ratio)
                else:
                    gamma_eff = cfg.risk_aversion * float(np.clip(ratio, 0.5, 4.0))

        kappa = cost_vec / cost_horizon_eff
        c2_eff = np.broadcast_to(np.asarray(quad_impact, dtype=np.float64), (n,)) + cfg.quad_impact

        info: dict = {}
        w = allocate_portfolio(
            mu,
            held,
            d,
            B_risk,
            L,
            beta,
            kappa,
            gamma_eff,
            cfg.weight_cap,
            gross_cap=cfg.gross_cap,
            quad_impact=c2_eff,
            dollar_neutral=cfg.dollar_neutral,
            net_target=cfg.net_target,
            beta_neutral=cfg.beta_neutral,
            beta_target=cfg.beta_target,
            warm=self._warm,
            max_iter=cfg.allocator_max_iter,
            tol=cfg.allocator_tol,
            info=info,
        )
        info["gamma_eff"] = gamma_eff
        info["cost_horizon_eff"] = cost_horizon_eff
        info["phi_eff"] = phi_eff
        self.last_allocator_info = info
        return w

    def weights_for_day(
        self,
        step_idx: int,
        forecast_bundle: ForecastResult,
        history_returns: np.ndarray,
        history_characteristics: np.ndarray,
        held_positions: np.ndarray,
        costs: np.ndarray | float,
        quad_impact: np.ndarray | float = 0.0,
    ) -> np.ndarray:
        """Alias for :meth:`rebalance`."""
        return self.rebalance(
            step_idx,
            forecast_bundle,
            history_returns,
            history_characteristics,
            held_positions,
            costs,
            quad_impact=quad_impact,
        )
