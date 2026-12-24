"""Composable, strictly causal quantitative equity policy (premia_lab v2).

Replaces legacy N0's 4-level inheritance stack, shadow books, hardcoded 5%
market sleeve, and risk-payload smuggling with a clean, flat pipeline:
    transforms -> risk -> premia -> residuals -> convex allocator.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import numpy as np

from .allocator import allocate_portfolio
from .config import PremiaConfig, make_preset
from .premia import run_premia_model
from .residuals import run_residual_model
from .risk import run_risk_model
from .transforms import (
    build_basis,
    build_daily_designs,
    compute_causal_betas,
    median,
    standardize_vector,
)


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
    pca_factors: np.ndarray | None = None  # (T, N, k_pca): causal latent residual factor roots
    market_var: np.ndarray | None = None  # (T,): causal variance of the equal-weighted market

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

    def portfolio_ex_ante_var(
        self,
        step_idx: int,
        weights: np.ndarray,
        characteristics_row: np.ndarray,
        cfg: PremiaConfig,
    ) -> float:
        """Compute exact causal ex-ante daily variance ``w' Sigma_t w`` at ``step_idx``."""
        w = np.asarray(weights, dtype=np.float64)
        d = np.maximum(self.specific_var[step_idx], cfg.variance_floor)
        B = self.risk_loadings_at(step_idx, characteristics_row, cfg)
        L = self.factor_cov_roots[step_idx]
        mw = L.T @ (B.T @ w)
        var = float((d * w) @ w + mw @ mw)
        if self.pca_factors is not None and self.pca_factors.shape[2] > 0:
            pw = self.pca_factors[step_idx].T @ w
            var += float(pw @ pw)
        if self.market_var is not None:
            var += float(self.betas[step_idx] @ w) ** 2 * float(self.market_var[step_idx])
        return max(var, 0.0)

    def unit_risk_factors(self, step_idx: int, cfg: PremiaConfig) -> np.ndarray:
        """Return ``(N, k)`` loadings on the unit-variance factors beyond the characteristics.

        These are the latent PCA factors, when enabled, and the market. The characteristic model
        is fitted on market-hedged returns, so a book that may carry beta needs the market's
        variance on top. A beta-neutral book has none and its loadings are left unchanged.
        """
        columns = []
        if self.pca_factors is not None:
            columns.append(self.pca_factors[step_idx])
        may_carry_beta = not (cfg.beta_neutral and cfg.beta_target == 0.0)
        if may_carry_beta and self.market_var is not None:
            columns.append(self.betas[step_idx][:, None] * math.sqrt(self.market_var[step_idx]))
        if not columns:
            return np.zeros((self.betas.shape[1], 0), dtype=np.float64)
        return np.hstack(columns)


def _precompute_designs(
    characteristics: np.ndarray,
    betas: np.ndarray,
    cfg: PremiaConfig,
) -> tuple[np.ndarray, np.ndarray]:
    """Build risk and alpha designs once per published day to avoid redundant work.

    See :func:`premia_lab.transforms.build_daily_designs` for the ``(T, N, M)`` layout. Both
    outputs are the same array when both include the beta column or both omit it.
    """
    with_beta = cfg.include_beta_in_risk or cfg.include_beta_in_alpha
    widest = build_daily_designs(characteristics, betas, cfg, include_beta=with_beta)
    if cfg.include_beta_in_risk == cfg.include_beta_in_alpha:
        return widest, widest
    base = widest[:, :, :-1].copy()
    return (widest, base) if cfg.include_beta_in_risk else (base, widest)


def _ex_ante_neutral_vol(
    mu: np.ndarray,
    d: np.ndarray,
    M: np.ndarray,
    beta: np.ndarray,
    cfg: PremiaConfig,
) -> float:
    """Compute unconstrained neutral ex-ante daily volatility at base ``risk_aversion``.

    Uses fast Woodbury inversion of ``Sigma = diag(d) + M M'`` (``M = B L``) projected
    onto the equality-neutral subspace ``C' w = 0``. Completely stateless (no
    shadow virtual portfolio).
    """
    n = mu.size
    if float(np.linalg.norm(mu)) <= 1e-15:
        return 0.0

    inv_d = 1.0 / np.maximum(d, cfg.variance_floor)
    Mi = M * inv_d[:, None]
    cap = np.eye(M.shape[1], dtype=np.float64) + M.T @ Mi

    def solve_sigma(rhs: np.ndarray) -> np.ndarray:
        # rhs can be (n,) or (n, k)
        vi = rhs * (inv_d if rhs.ndim == 1 else inv_d[:, None])
        if M.shape[1] == 0:
            return vi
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


def _attains_all_targets(
    coef: np.ndarray, abs_coef: np.ndarray, lo: np.ndarray, hi: np.ndarray, target: np.ndarray
) -> bool:
    """Return whether every ``coef[j]' w`` can reach ``target[j]`` (to 1e-12) in ``lo <= w <= hi``.

    The range of ``c' w`` over the box is ``c' mid -/+ |c|' half``. When all targets lie inside
    it by far more than rounding error, which is the usual case, two matrix products settle the
    question; otherwise the end points are summed term by term.
    """
    mid, half = 0.5 * (lo + hi), 0.5 * (hi - lo)
    center = coef @ mid
    radius = abs_coef @ half
    margin = 1e-9 * (abs_coef @ np.abs(mid) + radius + np.abs(target))
    if np.all(np.abs(target - center) <= radius - margin):
        return True
    at_lo, at_hi = coef * lo, coef * hi
    return bool(
        np.all(np.minimum(at_lo, at_hi).sum(axis=1) <= target + 1e-12)
        and np.all(np.maximum(at_lo, at_hi).sum(axis=1) >= target - 1e-12)
    )


def _feasible_trade_caps(
    held: np.ndarray,
    cap: np.ndarray,
    raw_tc: np.ndarray,
    beta: np.ndarray,
    cfg: PremiaConfig,
) -> Iterator[tuple[float, np.ndarray | None]]:
    """Yield ``(multiple, trade_cap)`` from the tightest multiple of ``raw_tc`` that looks feasible.

    The last item is ``(inf, None)``: no trade cap at all. Neutrality and the smallest gross the
    box allows are checked separately here, so a yielded cap can still be infeasible when both
    bind; :func:`allocate_within_trade_caps` then moves on to the next one.

    Dollar and beta neutrality are checked jointly: the box attains both targets iff
    ``a * net + b * beta_target`` lies in the range of ``sum_i (a + b * beta_i) w_i`` for every
    direction ``(a, b)``, and it suffices to test directions where one ``a + b * beta_i`` is zero.
    Numerically constant betas make the beta row redundant, as in :func:`allocate_portfolio`.
    """
    tc = np.asarray(raw_tc, dtype=np.float64)
    snap = np.clip(held, -cap, cap)
    distinct = np.linalg.norm(beta - beta.mean()) > 1e-6 * np.linalg.norm(beta)
    if cfg.dollar_neutral and cfg.beta_neutral and distinct:
        a, b = np.concatenate([[1.0], -beta]), np.concatenate([[0.0], np.ones(beta.size)])
        coef = np.empty((beta.size + 1, beta.size), dtype=np.float64)
        coef[0] = 1.0
        np.subtract(beta, beta[:, None], out=coef[1:])
    else:
        a, b = np.array([cfg.dollar_neutral, 0.0]), np.array([0.0, cfg.beta_neutral])
        coef = a[:, None] + b[:, None] * beta[None, :]
    target = a * cfg.net_target + b * cfg.beta_target
    abs_coef = np.abs(coef)
    for mult in (1.0, 2.0, 4.0, 8.0, 32.0, 128.0):
        cand = tc * mult
        lo_raw = np.maximum(-cap, held - cand)
        hi_raw = np.minimum(cap, held + cand)
        lo = np.where(lo_raw <= hi_raw, lo_raw, snap)
        hi = np.where(lo_raw <= hi_raw, hi_raw, snap)

        ok = _attains_all_targets(coef, abs_coef, lo, hi, target)
        if ok:
            min_g = float(np.sum(np.where(lo > 0.0, lo, np.where(hi < 0.0, -hi, 0.0))))
            if min_g > cfg.gross_cap + 1e-12:
                ok = False
        if ok:
            yield mult, cand
    yield math.inf, None


def allocate_within_trade_caps(
    solve: Callable[[np.ndarray | None], np.ndarray],
    held: np.ndarray,
    beta: np.ndarray,
    cfg: PremiaConfig,
    *,
    adv_cap: np.ndarray | None,
    tradable: np.ndarray,
) -> tuple[np.ndarray, float]:
    """Run ``solve(trade_cap)`` under the tightest ADV caps that admit a feasible portfolio.

    Names that are not ``tradable`` keep their held weight whatever the ADV caps. Returns the
    weights and the multiple of ``adv_cap`` that was needed (1 unless the caps had to give way
    to neutrality and the gross cap, ``inf`` if they had to be dropped).
    """
    cap = np.full(held.size, cfg.weight_cap, dtype=np.float64)

    def pinned(trade_cap: np.ndarray | None) -> np.ndarray | None:
        if tradable.all():
            return trade_cap
        unlimited = cap + np.abs(held)
        return np.where(tradable, unlimited if trade_cap is None else trade_cap, 0.0)

    if adv_cap is None:
        return solve(pinned(None)), 1.0
    raw_tc = np.where(tradable, adv_cap, 0.0)
    for multiple, trade_cap in _feasible_trade_caps(held, cap, raw_tc, beta, cfg):
        try:
            return solve(pinned(trade_cap)), multiple
        except RuntimeError:
            if trade_cap is None:
                raise
    raise AssertionError("unreachable: the last candidate has no trade cap")


def _adv_trade_cap(adv: np.ndarray, aum: float, cfg: PremiaConfig) -> np.ndarray:
    """Largest weight change per name that stays within ``cfg.max_adv_participation``."""
    return np.maximum((cfg.max_adv_participation * adv) / float(aum), 0.0)


def _vol_target_risk_aversion(ex_ante_vol: float, cfg: PremiaConfig) -> float:
    """Return the risk aversion that meets the volatility target (``cap`` or ``scale`` mode)."""
    if cfg.target_vol is None or ex_ante_vol <= 1e-12:
        return cfg.risk_aversion
    ratio = ex_ante_vol / (cfg.target_vol / math.sqrt(252.0))
    # "scale" may also lever up a quiet book, by at most 2x; neither mode limits the tightening
    return cfg.risk_aversion * max(1.0 if cfg.vol_target_mode == "cap" else 0.5, ratio)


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
            R, X, betas, market, cfg, risk_designs=risk_designs
        )
        premia_series = run_premia_model(
            R,
            X,
            betas,
            market,
            risk_series,
            cfg,
            alpha_designs=alpha_designs,
            risk_designs=risk_designs,
        )
        residual_series = run_residual_model(
            X,
            betas,
            risk_series,
            premia_series.expected_returns,
            cfg,
            alpha_designs=alpha_designs,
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
            pca_factors=risk_series.pca_factors,
            market_var=risk_series.market_var,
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
        adv: np.ndarray | None = None,
        sigma: np.ndarray | None = None,
        aum: float = 0.0,
        impact_coeff: float | None = None,
    ) -> np.ndarray:
        """Compute optimal target weights for target return day ``step_idx``.

        Timing contract:
        - ``step_idx`` is the target return index ``s`` (the weights returned
          here will earn ``w' R[step_idx]``).
        - ``history_returns`` and ``history_characteristics`` must contain
          strictly rows ``< step_idx`` (``len(history_returns) == step_idx``).
        - Optimizes directly against the **actual** ``held_positions`` passed in.

        A name whose latest return is missing (NaN: unlisted, halted or delisted) is not traded.
        With ``cfg.impact_aware`` and ``aum > 0``, trades are limited to
        ``cfg.max_adv_participation`` of ``adv``. If that leaves no portfolio that is neutral and
        within the gross cap, the limits are widened and ``last_allocator_info`` reports by how
        much in ``adv_cap_multiple``.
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

        # Augment risk loadings with latent PCA factors and market risk where they apply
        M_unit = forecast_bundle.unit_risk_factors(step_idx, cfg)
        k_unit = M_unit.shape[1]
        if k_unit > 0:
            B_alloc = np.hstack([B_risk, M_unit])
            L_alloc = np.zeros((L.shape[0] + k_unit, L.shape[1] + k_unit), dtype=np.float64)
            L_alloc[: L.shape[0], : L.shape[1]] = L
            L_alloc[L.shape[0] :, L.shape[1] :] = np.eye(k_unit, dtype=np.float64)
        else:
            B_alloc = B_risk
            L_alloc = L

        M_risk = B_alloc @ L_alloc

        # Garleanu-Pedersen (2013) round-trip cost-aware decay attenuation &
        # persistence-matched effective cost amortization horizon.
        med_cost = median(cost_vec)
        cost_horizon_eff = cfg.cost_horizon
        phi_eff = float("nan")
        if cfg.decay_aware_blending and med_cost > 0.0 and cfg.gp_cost_aversion > 0.0:
            med_sigma = max(median(np.sqrt(d)), 1e-4)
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
            gamma_eff = _vol_target_risk_aversion(
                _ex_ante_neutral_vol(mu, d, M_risk, beta, cfg), cfg
            )

        kappa = cost_vec / cost_horizon_eff
        c2_eff = np.broadcast_to(np.asarray(quad_impact, dtype=np.float64), (n,)) + cfg.quad_impact

        # Exact closed-form 3/2-power Almgren-Chriss impact & hard ADV participation cap
        sqrt_impact_eff: np.ndarray | float = 0.0
        adv_cap: np.ndarray | None = None
        if cfg.impact_aware and aum > 0.0:
            if adv is None:
                raise ValueError("impact-aware rebalancing with aum > 0 requires adv")
            adv_vec = np.maximum(np.asarray(adv, dtype=np.float64), 1.0)
            if sigma is not None:
                sig_vec = np.maximum(np.asarray(sigma, dtype=np.float64), 1e-4)
            else:
                sig_vec = np.sqrt(
                    np.maximum(d + np.sum(M_risk * M_risk, axis=1), cfg.variance_floor)
                )
            Y_eff = cfg.impact_coeff if impact_coeff is None else float(impact_coeff)
            if Y_eff > 0.0:
                sqrt_impact_eff = (
                    Y_eff * sig_vec * np.sqrt(float(aum) / adv_vec)
                ) / cost_horizon_eff
            adv_cap = _adv_trade_cap(adv_vec, aum, cfg)

        info: dict = {}

        def solve(trade_cap: np.ndarray | None) -> np.ndarray:
            return allocate_portfolio(
                mu,
                held,
                d,
                B_alloc,
                L_alloc,
                beta,
                kappa,
                gamma_eff,
                cfg.weight_cap,
                gross_cap=cfg.gross_cap,
                quad_impact=c2_eff,
                sqrt_impact=sqrt_impact_eff,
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

        w, info["adv_cap_multiple"] = allocate_within_trade_caps(
            solve, held, beta, cfg, adv_cap=adv_cap, tradable=np.isfinite(R_hist[-1])
        )
        mw = M_risk.T @ w
        ex_ante_var = max(float((d * w) @ w + mw @ mw), 0.0)
        info["gamma_eff"] = gamma_eff
        info["cost_horizon_eff"] = cost_horizon_eff
        info["phi_eff"] = phi_eff
        info["ex_ante_var"] = ex_ante_var
        info["ex_ante_vol"] = math.sqrt(ex_ante_var)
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
        adv: np.ndarray | None = None,
        sigma: np.ndarray | None = None,
        aum: float = 0.0,
        impact_coeff: float | None = None,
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
            adv=adv,
            sigma=sigma,
            aum=aum,
            impact_coeff=impact_coeff,
        )
