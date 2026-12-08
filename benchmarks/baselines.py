"""Transparent benchmark baselines for apples-to-apples evaluation.

Includes:
1. ``EqualWeightMarketBaseline``: passive 1/N buy-and-hold (rebalanced daily to 1/N).
2. ``RankLongShortBaseline``: simple strictly causal dollar- and beta-neutral
   cross-sectional rank long-short portfolio with EWMA turnover smoothing.
3. ``RidgeDiagBaseline``: textbook causal pooled EWMA ridge (linear features) +
   diagonal idiosyncratic variance risk model + simple L1 no-trade shrinkage.
4. ``LegacyN0Baseline``: optional wrapper around the legacy v1
   ``benchmarks.legacy_n0.N0Policy`` (requires ``scikit-learn``).
"""

from __future__ import annotations

import numpy as np

from premia_lab.backtest import LegacyN0Adapter


def _rolling_causal_beta(returns_history: np.ndarray, window: int = 252) -> np.ndarray:
    """Two-pass centered rolling OLS beta vs equal-weight market, Vasicek-shrunk toward 1."""
    T, N = returns_history.shape
    if T < 20:
        return np.ones(N, dtype=np.float64)
    r = returns_history[-min(T, window) :]
    m = r.mean(axis=1)
    mc = m - m.mean()
    vm = float(np.mean(mc * mc))
    if vm <= 1e-12:
        return np.ones(N, dtype=np.float64)
    rc = r - r.mean(axis=0, keepdims=True)
    b = np.mean(rc * mc[:, None], axis=0) / vm
    # Gentle shrinkage toward 1.0 for numerical stability
    return 0.8 * np.clip(b, -1.0, 4.0) + 0.2


def _project_dollar_beta_neutral(
    raw_w: np.ndarray,
    betas: np.ndarray,
    gross_target: float = 1.0,
    weight_cap: float = 0.05,
) -> np.ndarray:
    """Project raw signal weights onto exact 1'w = 0, b'w = 0, ||w||_1 <= gross_target."""
    N = raw_w.size
    A = np.column_stack([np.ones(N, dtype=np.float64), betas.astype(np.float64)])
    w = raw_w.astype(np.float64).copy()
    for _ in range(4):
        coef, *_ = np.linalg.lstsq(A, w, rcond=None)
        w = w - A @ coef
        gross = float(np.abs(w).sum())
        if gross <= 1e-12:
            return np.zeros(N, dtype=np.float64)
        w = w * (gross_target / gross)
        w = np.clip(w, -weight_cap, weight_cap)
    # Final exact projection (preserving cap approximately)
    coef, *_ = np.linalg.lstsq(A, w, rcond=None)
    w = w - A @ coef
    gross = float(np.abs(w).sum())
    if gross > gross_target and gross > 1e-12:
        w = w * (gross_target / gross)
    return w


class EqualWeightMarketBaseline:
    """Passive equal-weight (1/N) benchmark across the panel universe."""

    name: str = "equal_weight_market"

    def forecast(self, returns: np.ndarray, characteristics: np.ndarray) -> np.ndarray:
        return np.zeros_like(returns, dtype=np.float64)

    def rebalance(
        self,
        held_positions: np.ndarray,
        expected_returns: np.ndarray,
        returns_history: np.ndarray,
        characteristics_history: np.ndarray,
        trading_costs: np.ndarray,
    ) -> np.ndarray:
        n = held_positions.size
        # Buy-and-hold equal weight after day 0 to avoid unnecessary daily drift churn
        if float(np.abs(held_positions).sum()) < 1e-9:
            return np.full(n, 1.0 / n, dtype=np.float64)
        return held_positions.copy()


class RankLongShortBaseline:
    """Simple causal dollar- and beta-neutral cross-sectional rank L/S baseline.

    Learns equal-magnitude signed feature weights from trailing expanding causal
    cross-sectional ICs (strictly lagged by 1 day), forms rank scores, projects
    to exact dollar + beta neutrality, and applies EWMA trade smoothing.
    """

    name: str = "rank_ls_neutral"

    def __init__(
        self,
        ic_halflife: float = 252.0,
        trade_smoothing: float = 0.15,
        gross_target: float = 1.0,
        weight_cap: float = 0.05,
    ) -> None:
        self.ic_halflife = float(ic_halflife)
        self.trade_smoothing = float(trade_smoothing)
        self.gross_target = float(gross_target)
        self.weight_cap = float(weight_cap)

    def forecast(self, returns: np.ndarray, characteristics: np.ndarray) -> np.ndarray:
        T, N, K = characteristics.shape
        out = np.zeros((T, N), dtype=np.float64)
        decay = 0.5 ** (1.0 / self.ic_halflife)
        ew_ic = np.zeros(K, dtype=np.float64)
        ew_w = 0.0

        # Forecast row t uses characteristics[t-1] and causal IC state through (X[t-2], R[t-1])
        for t in range(2, T):
            # Matured pair: X[t-2] predicting market-demeaned R[t-1]
            r_prev = returns[t - 1] - returns[t - 1].mean()
            x_prev = characteristics[t - 2]
            r_sd = float(np.std(r_prev))
            if r_sd > 1e-12:
                x_c = x_prev - x_prev.mean(axis=0, keepdims=True)
                x_sd = np.maximum(x_c.std(axis=0), 1e-12)
                ic_t = np.mean((x_c / x_sd[None, :]) * (r_prev[:, None] / r_sd), axis=0)
                ew_ic = decay * ew_ic + ic_t
                ew_w = decay * ew_w + 1.0

            if t >= 126 and ew_w > 1.0:
                mean_ic = ew_ic / ew_w
                # Rank-normalize each characteristic at close t-1, weight by causal trailing IC
                xt = characteristics[t - 1]
                ranks = np.empty_like(xt)
                for k in range(K):
                    order = np.argsort(np.argsort(xt[:, k]))
                    ranks[:, k] = (order.astype(np.float64) / max(N - 1, 1)) - 0.5
                out[t] = ranks @ mean_ic
        return out

    def rebalance(
        self,
        held_positions: np.ndarray,
        expected_returns: np.ndarray,
        returns_history: np.ndarray,
        characteristics_history: np.ndarray,
        trading_costs: np.ndarray,
    ) -> np.ndarray:
        if float(np.std(expected_returns)) <= 1e-12:
            return held_positions.copy()
        betas = _rolling_causal_beta(returns_history)
        target_raw = _project_dollar_beta_neutral(
            expected_returns,
            betas,
            gross_target=self.gross_target,
            weight_cap=self.weight_cap,
        )
        # Smooth toward target to limit turnover, then re-enforce neutrality
        alpha = self.trade_smoothing if float(np.abs(held_positions).sum()) > 1e-9 else 1.0
        blended = (1.0 - alpha) * held_positions + alpha * target_raw
        return _project_dollar_beta_neutral(
            blended,
            betas,
            gross_target=float(min(self.gross_target, max(np.abs(blended).sum(), 1e-6))),
            weight_cap=self.weight_cap,
        )


class RidgeDiagBaseline:
    """Clean causal pooled EWMA ridge + diagonal risk + L1 soft-threshold baseline.

    Represents a disciplined, textbook quant baseline (comparable to early V2/V3
    without factor covariance, conditional vol, or residual overlays).
    """

    name: str = "pooled_ridge_diag"

    def __init__(
        self,
        halflife: float = 504.0,
        ridge: float = 0.5,
        risk_aversion: float = 2.0,
        cost_horizon: float = 20.0,
        gross_cap: float = 2.0,
        weight_cap: float = 0.05,
    ) -> None:
        self.halflife = float(halflife)
        self.ridge = float(ridge)
        self.risk_aversion = float(risk_aversion)
        self.cost_horizon = float(cost_horizon)
        self.gross_cap = float(gross_cap)
        self.weight_cap = float(weight_cap)

    def forecast(self, returns: np.ndarray, characteristics: np.ndarray) -> np.ndarray:
        T, N, K = characteristics.shape
        out = np.zeros((T, N), dtype=np.float64)
        decay = 0.5 ** (1.0 / self.halflife)
        G = np.zeros((K, K), dtype=np.float64)
        h = np.zeros(K, dtype=np.float64)
        w_sum = 0.0
        eye_k = np.eye(K, dtype=np.float64)

        for t in range(2, T):
            # Matured pair: X[t-2] -> market-demeaned R[t-1]
            xm2 = characteristics[t - 2]
            ym1 = returns[t - 1] - returns[t - 1].mean()
            G = decay * G + (xm2.T @ xm2) / float(N)
            h = decay * h + (xm2.T @ ym1) / float(N)
            w_sum = decay * w_sum + 1.0

            if t >= 127 and w_sum > 1.0:
                A = (G / w_sum) + self.ridge * eye_k
                b = h / w_sum
                theta = np.linalg.solve(A, b)
                pred = characteristics[t - 1] @ theta
                out[t] = pred - pred.mean()
        return out

    def rebalance(
        self,
        held_positions: np.ndarray,
        expected_returns: np.ndarray,
        returns_history: np.ndarray,
        characteristics_history: np.ndarray,
        trading_costs: np.ndarray,
    ) -> np.ndarray:
        N = held_positions.size
        mu = np.asarray(expected_returns, dtype=np.float64)
        if float(np.std(mu)) <= 1e-12:
            return np.zeros(N, dtype=np.float64)

        betas = _rolling_causal_beta(returns_history)
        # Causal trailing 126-day idiosyncratic variance (shrunk 20% toward cross-sectional median)
        win = returns_history[-min(len(returns_history), 126) :]
        m = win.mean(axis=1)
        resid = win - np.outer(m, betas)
        var_i = np.var(resid, axis=0, ddof=0)
        med_v = float(np.median(var_i)) if N > 0 else 1e-4
        d = np.maximum(0.8 * var_i + 0.2 * med_v, 1e-6)

        # Diagonal soft-threshold around held_positions with cost_horizon amortization,
        # solved via alternating exact projection onto 1'w = 0 and b'w = 0.
        kappa = np.asarray(trading_costs, dtype=np.float64) / self.cost_horizon
        gamma_d = self.risk_aversion * d
        A = np.column_stack([np.ones(N, dtype=np.float64), betas])
        # Solve dual multiplier nu for A'w = 0 with closed-form diagonal proximal step
        nu = np.zeros(2, dtype=np.float64)
        inv_gd = 1.0 / gamma_d
        M_mat = (A.T * inv_gd[None, :]) @ A + 1e-12 * np.eye(2)
        M_inv = np.linalg.inv(M_mat)

        w = held_positions.copy()
        for _ in range(25):
            grad = mu - A @ nu
            # argmax_w grad*w - 0.5*gamma_d*w^2 - kappa*|w - h|
            # = clip(h + soft_thresh((grad - gamma_d*h)/gamma_d, kappa/gamma_d), -cap, cap)
            step = grad - gamma_d * held_positions
            delta = np.sign(step) * np.maximum(np.abs(step) - kappa, 0.0) * inv_gd
            w = np.clip(held_positions + delta, -self.weight_cap, self.weight_cap)
            res = A.T @ w
            if float(np.max(np.abs(res))) < 1e-9:
                break
            nu = nu + 0.8 * (M_inv @ res)

        # Respect gross cap proportionally (preserves exact 1'w = 0 and b'w = 0)
        gross = float(np.abs(w).sum())
        if gross > self.gross_cap:
            w = w * (self.gross_cap / gross)
        return w


def make_legacy_n0_baseline() -> LegacyN0Adapter:
    """Instantiate the legacy v1 N0 baseline (requires benchmarks.legacy_n0 + sklearn)."""
    return LegacyN0Adapter()
