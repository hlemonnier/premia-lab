"""Independent verification of v0.3: 3/2-power AC allocator, POET PCA, GP Riccati, and metrics."""
from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.linalg import solve_discrete_are
from scipy.optimize import minimize

from premia_lab import GarleanuPedersenPolicy, PremiaConfig, PremiaPolicy
from premia_lab.allocator import allocate_portfolio
from premia_lab.backtest import run_backtest
from premia_lab.gp_dynamic import gp_unconstrained_step, solve_gp_riccati
from premia_lab.metrics import capacity_summary, risk_calibration_stats, summarize_backtest
from premia_lab.policy import _feasible_trade_caps


def _solve_v3_reference_scipy(
    mu: np.ndarray,
    held: np.ndarray,
    d: np.ndarray,
    B: np.ndarray,
    L: np.ndarray,
    beta: np.ndarray | None,
    kappa: np.ndarray | float,
    gamma: float,
    cap: np.ndarray | float,
    *,
    gross_cap: float | None = None,
    quad_impact: np.ndarray | float = 0.0,
    sqrt_impact: np.ndarray | float = 0.0,
    trade_cap: np.ndarray | float | None = None,
    dollar_neutral: bool = True,
    net_target: float = 0.0,
    beta_neutral: bool = True,
    beta_target: float = 0.0,
) -> tuple[np.ndarray, float]:
    """Smooth C^1 epigraph SLSQP reference including exact 3/2-power AC impact and trade_cap."""
    n = mu.size
    k_v = np.broadcast_to(np.asarray(kappa, dtype=np.float64), (n,)).copy()
    c2_v = np.broadcast_to(np.asarray(quad_impact, dtype=np.float64), (n,)).copy()
    eta_v = np.broadcast_to(np.asarray(sqrt_impact, dtype=np.float64), (n,)).copy()
    cap_v = np.broadcast_to(np.asarray(cap, dtype=np.float64), (n,)).copy()
    if trade_cap is None:
        lo_v = -cap_v
        hi_v = cap_v
    else:
        tc_v = np.broadcast_to(np.asarray(trade_cap, dtype=np.float64), (n,)).copy()
        lo_raw = np.maximum(-cap_v, held - tc_v)
        hi_raw = np.minimum(cap_v, held + tc_v)
        snap = np.clip(held, -cap_v, cap_v)
        lo_v = np.where(lo_raw <= hi_raw, lo_raw, snap)
        hi_v = np.where(lo_raw <= hi_raw, hi_raw, snap)

    M = B @ L
    Sigma = np.diag(d) + M @ M.T

    # Decision vector x = [w (n), t (n), u (n)] where t >= |w - h|, u >= |w|
    # Note: t^{3/2} is C^1 smooth on t >= 0 with derivative 1.5 * sqrt(t).
    def obj(x: np.ndarray) -> float:
        w = x[:n]
        t = np.maximum(x[n : 2 * n], 0.0)
        diff = w - held
        return float(
            -(mu @ w)
            + 0.5 * gamma * float(w @ (Sigma @ w))
            + float(k_v @ t)
            + float(eta_v @ (t * np.sqrt(t)))
            + 0.5 * float((c2_v * diff) @ diff)
        )

    def grad(x: np.ndarray) -> np.ndarray:
        w = x[:n]
        t = np.maximum(x[n : 2 * n], 0.0)
        g = np.zeros(3 * n, dtype=np.float64)
        g[:n] = -mu + gamma * (Sigma @ w) + c2_v * (w - held)
        g[n : 2 * n] = k_v + 1.5 * eta_v * np.sqrt(t)
        return g

    eye_n = np.eye(n, dtype=np.float64)
    zeros_n = np.zeros((n, n), dtype=np.float64)
    A_ineq = np.vstack(
        [
            np.hstack([-eye_n, eye_n, zeros_n]),
            np.hstack([eye_n, eye_n, zeros_n]),
            np.hstack([-eye_n, zeros_n, eye_n]),
            np.hstack([eye_n, zeros_n, eye_n]),
        ]
    )
    b_ineq = np.concatenate([held, -held, np.zeros(n), np.zeros(n)])
    if gross_cap is not None:
        g_row = np.zeros((1, 3 * n), dtype=np.float64)
        g_row[0, 2 * n :] = -1.0
        A_ineq = np.vstack([A_ineq, g_row])
        b_ineq = np.concatenate([b_ineq, [float(gross_cap)]])

    constraints: list[dict] = [
        {
            "type": "ineq",
            "fun": lambda x, A=A_ineq, b=b_ineq: A @ x + b,
            "jac": lambda x, A=A_ineq: A,
        }
    ]
    eq_rows: list[np.ndarray] = []
    eq_rhs: list[float] = []
    if dollar_neutral:
        row = np.zeros(3 * n, dtype=np.float64)
        row[:n] = 1.0
        eq_rows.append(row)
        eq_rhs.append(float(net_target))
    if beta_neutral and beta is not None:
        row = np.zeros(3 * n, dtype=np.float64)
        row[:n] = beta
        eq_rows.append(row)
        eq_rhs.append(float(beta_target))
    if eq_rows:
        A_eq = np.vstack(eq_rows)
        b_eq = np.asarray(eq_rhs, dtype=np.float64)
        constraints.append(
            {
                "type": "eq",
                "fun": lambda x, A=A_eq, b=b_eq: A @ x - b,
                "jac": lambda x, A=A_eq: A,
            }
        )

    bounds = (
        [(float(lo), float(hi)) for lo, hi in zip(lo_v, hi_v)]
        + [(0.0, None)] * n
        + [(0.0, None)] * n
    )
    w0 = np.clip(held, lo_v, hi_v)
    x0 = np.concatenate([w0, np.abs(w0 - held) + 1e-6, np.abs(w0) + 1e-6])
    res = minimize(
        obj,
        x0,
        jac=grad,
        method="SLSQP",
        bounds=bounds,
        constraints=constraints,
        options={"ftol": 1e-14, "maxiter": 1000},
    )
    assert res.success, f"SciPy reference failed: {res.message}"
    w_ref = res.x[:n]
    dw = np.abs(w_ref - held)
    primal_ref = float(
        mu @ w_ref
        - 0.5 * gamma * float(w_ref @ (Sigma @ w_ref))
        - float(k_v @ dw)
        - float(eta_v @ (dw * np.sqrt(dw)))
        - 0.5 * float((c2_v * (w_ref - held)) @ (w_ref - held))
    )
    return w_ref, primal_ref


# ---------------------------------------------------------------------------
# 1. Allocator v0.3: Exact 3/2-Power AC Impact + Per-Stock Quad + Trade Cap
# ---------------------------------------------------------------------------


def test_allocator_v3_sqrt_impact_quad_trade_cap_matches_scipy() -> None:
    """Simultaneous binding 3/2-power AC impact, quad impact, trade_cap, gross_cap & neutrality."""
    rng = np.random.default_rng(301)
    n, k = 18, 4
    B = rng.standard_normal((n, k))
    L = 0.012 * rng.standard_normal((k, k))
    d = rng.uniform(0.0002, 0.0006, size=n)
    beta = 1.0 + 0.35 * rng.standard_normal(n)
    mu = rng.normal(0.0, 0.006, size=n)
    held = rng.normal(0.0, 0.02, size=n)
    kappa = rng.uniform(0.0001, 0.0005, size=n)
    quad_impact = rng.uniform(0.002, 0.02, size=n)
    sqrt_impact = rng.uniform(0.004, 0.02, size=n)
    trade_cap = rng.uniform(0.008, 0.025, size=n)

    info: dict = {}
    w = allocate_portfolio(
        mu,
        held,
        d,
        B,
        L,
        beta,
        kappa=kappa,
        gamma=30.0,
        cap=0.06,
        gross_cap=0.22,
        quad_impact=quad_impact,
        sqrt_impact=sqrt_impact,
        trade_cap=trade_cap,
        dollar_neutral=True,
        net_target=0.04,
        beta_neutral=True,
        beta_target=0.06,
        info=info,
    )
    w_ref, primal_ref = _solve_v3_reference_scipy(
        mu,
        held,
        d,
        B,
        L,
        beta,
        kappa=kappa,
        gamma=30.0,
        cap=0.06,
        gross_cap=0.22,
        quad_impact=quad_impact,
        sqrt_impact=sqrt_impact,
        trade_cap=trade_cap,
        dollar_neutral=True,
        net_target=0.04,
        beta_neutral=True,
        beta_target=0.06,
    )

    assert info["status"] == "ok"
    assert abs(info["gap"]) < 1e-10
    assert abs(float(np.sum(w)) - 0.04) < 1e-10
    assert abs(float(beta @ w) - 0.06) < 1e-10
    assert float(np.sum(np.abs(w))) <= 0.22 + 1e-10
    assert np.all(np.abs(w) <= 0.06 + 1e-10)
    assert np.all(np.abs(w - held) <= trade_cap + 1e-10)
    # Verify both gross_cap and trade_cap genuinely bound
    assert info["tau_gross"] > 0.0
    assert int(np.sum(np.abs(w - held) >= trade_cap - 1e-6)) >= 2
    assert float(np.max(np.abs(w - w_ref))) < 1e-5
    assert abs(info["primal"] - primal_ref) < 1e-10


def test_allocator_v3_drifted_out_of_box_and_zero_trade_cap_pinned_holdings() -> None:
    """Drifted h outside [-cap, +cap] snaps cleanly, and zero trade_cap pins nonzero holdings."""
    rng = np.random.default_rng(302)
    n, k = 16, 3
    B = rng.standard_normal((n, k))
    L = 0.01 * rng.standard_normal((k, k))
    d = np.full(n, 0.0004)
    beta = 1.0 + 0.3 * rng.standard_normal(n)
    mu = rng.normal(0.0, 0.002, size=n)

    held = rng.normal(0.0, 0.015, size=n)
    # Stock 0 drifted far outside [-0.05, +0.05]; stock 1 is pinned at nonzero holding via tc=0
    held[0] = 0.09
    held[1] = -0.025
    trade_cap = np.full(n, 0.04, dtype=np.float64)
    trade_cap[0] = 0.01  # h[0] - tc[0] = 0.08 > cap=0.05 => must snap cleanly to +0.05
    trade_cap[1] = 0.0  # pinned at exact -0.025

    info: dict = {}
    w = allocate_portfolio(
        mu,
        held,
        d,
        B,
        L,
        beta,
        kappa=0.0002,
        gamma=45.0,
        cap=0.05,
        gross_cap=0.50,
        sqrt_impact=0.015,
        trade_cap=trade_cap,
        dollar_neutral=True,
        net_target=0.0,
        beta_neutral=True,
        beta_target=0.0,
        info=info,
    )
    w_ref, primal_ref = _solve_v3_reference_scipy(
        mu,
        held,
        d,
        B,
        L,
        beta,
        kappa=0.0002,
        gamma=45.0,
        cap=0.05,
        gross_cap=0.50,
        sqrt_impact=0.015,
        trade_cap=trade_cap,
    )

    assert info["status"] == "ok"
    assert abs(w[0] - 0.05) < 1e-12
    assert abs(w[1] - (-0.025)) < 1e-12
    assert abs(float(np.sum(w))) < 1e-10
    assert abs(float(beta @ w)) < 1e-10
    assert float(np.sum(np.abs(w))) <= 0.50 + 1e-10
    assert float(np.max(np.abs(w - w_ref))) < 1e-5
    assert abs(info["primal"] - primal_ref) < 1e-10

    # Larger sqrt_impact monotonically reduces turnover ||w - h||_1
    held_feas = np.zeros(n)
    turnovers = []
    for eta in (0.0, 0.005, 0.02, 0.08):
        we = allocate_portfolio(
            mu, held_feas, d, B, L, beta, kappa=0.0001, gamma=45.0, cap=0.05, sqrt_impact=eta
        )
        turnovers.append(float(np.sum(np.abs(we - held_feas))))
    for t_lo, t_hi in zip(turnovers[:-1], turnovers[1:]):
        assert t_hi <= t_lo + 1e-10
    assert turnovers[-1] < 0.5 * turnovers[0]


# ---------------------------------------------------------------------------
# 2. Risk v0.3: Hybrid Residual PCA / POET (MP/TW Null, Spike Recovery, Conservation)
# ---------------------------------------------------------------------------


def test_risk_v3_poet_pca_white_noise_zero_spikes_and_planted_recovery() -> None:
    """POET PCA emits zero spikes on noise, detects planted sectors, and conserves variance."""
    rng = np.random.default_rng(303)
    T, N, K = 240, 45, 4
    X = rng.standard_normal((T, N, K))
    mkt = rng.normal(0.0, 0.01, size=T)
    betas_true = 1.0 + 0.3 * rng.standard_normal(N)

    # 1. Pure white-noise residuals => MP + Tracy-Widom guard must yield ZERO false spikes
    R_noise = np.outer(mkt, betas_true) + rng.normal(0.0, 0.015, size=(T, N))
    cfg_pca = PremiaConfig(
        latent_pca_factors=5,
        pca_half_life=126.0,
        pca_refit_step=5,
        conditional_vol_scaling=False,
        min_training_days=80,
    )
    f_noise = PremiaPolicy(cfg_pca).forecast(R_noise, X)
    assert f_noise.pca_factors is not None
    assert f_noise.pca_factors.shape == (T, N, 5)
    assert float(np.max(np.abs(f_noise.pca_factors))) == 0.0

    # 2. Planted 3 orthogonal latent sector factors (invisible to X) => recovery & conservation
    S_load = np.zeros((N, 3), dtype=np.float64)
    S_load[:15, 0] = 1.0
    S_load[15:30, 1] = 1.0
    S_load[30:, 2] = 1.0
    sector_f = rng.normal(0.0, 0.014, size=(T, 3))
    R_sec = np.outer(mkt, betas_true) + sector_f @ S_load.T + rng.normal(0.0, 0.010, size=(T, N))

    cfg_base = cfg_pca.with_overrides(latent_pca_factors=0)
    f_base = PremiaPolicy(cfg_base).forecast(R_sec, X)
    f_sec = PremiaPolicy(cfg_pca).forecast(R_sec, X)
    assert f_base.pca_factors is None
    assert f_sec.pca_factors is not None

    # Active PCA factors recovered post-warmup
    U_last = f_sec.pca_factors[-1]
    col_norms = np.linalg.norm(U_last, axis=0)
    assert int(np.sum(col_norms > 1e-4)) >= 2

    # Exact diagonal variance conservation: diag(U U') + d_resid == d_base (to < 1e-12)
    for t in (120, 180, T - 1):
        U_t = f_sec.pca_factors[t]
        tot_pca = np.sum(U_t * U_t, axis=1) + f_sec.specific_var[t]
        assert float(np.max(np.abs(tot_pca - f_base.specific_var[t]))) < 1e-12

    # Sector-concentrated L/S portfolio sees genuinely higher ex-ante variance under hybrid PCA
    w_sec = np.zeros(N, dtype=np.float64)
    w_sec[:15] = 1.0 / 15.0
    w_sec[15:30] = -1.0 / 15.0
    var_base = f_base.portfolio_ex_ante_var(T - 1, w_sec, X[T - 2], cfg_base)
    var_pca = f_sec.portfolio_ex_ante_var(T - 1, w_sec, X[T - 2], cfg_pca)
    assert var_pca > 2.0 * var_base

    # 3. Strict 0.0 future-mutation causality across PCA refit boundaries
    for cut in (90, 145, 200):
        R_mut = R_sec.copy()
        X_mut = X.copy()
        R_mut[cut:] = 3.5
        X_mut[cut:] = -4.2
        f_mut = PremiaPolicy(cfg_pca).forecast(R_mut, X_mut)
        pca_diff = f_mut.pca_factors[: cut + 1] - f_sec.pca_factors[: cut + 1]
        var_diff = f_mut.specific_var[: cut + 1] - f_sec.specific_var[: cut + 1]
        assert float(np.max(np.abs(pca_diff))) == 0.0
        assert float(np.max(np.abs(var_diff))) == 0.0


# ---------------------------------------------------------------------------
# 3. GP Dynamic v0.3: Exact DARE vs SciPy, Steady-State Limit, Causality & Policy
# ---------------------------------------------------------------------------


def test_gp_riccati_matches_scipy_dare_and_markowitz_limit() -> None:
    """solve_gp_riccati matches scipy.linalg.solve_discrete_are (<1e-12) and GP Theorem 1 limits."""
    rng = np.random.default_rng(304)
    n, k = 15, 4
    F_root = 0.015 * rng.standard_normal((n, k))
    Sigma = np.diag(rng.uniform(0.0002, 0.0008, size=n)) + F_root @ F_root.T
    lam_diag = rng.uniform(0.05, 0.40, size=n)
    gamma = 50.0
    rho = 0.995

    Q, x_evals, _, sqrt_lam = solve_gp_riccati(Sigma, lam_diag, gamma, rho)
    # Reconstruct X = Lambda^{1/2} Q diag(x_evals) Q' Lambda^{1/2}
    X_fast = (sqrt_lam[:, None] * Q) @ (x_evals[:, None] * (Q.T * sqrt_lam[None, :]))

    # Independent SciPy DARE: P = A' P A - A' P B (R + B' P B)^{-1} B' P A + Q_cost
    # With A = sqrt(rho) I, B = I, Q_cost = gamma * Sigma, R = diag(lam_diag)
    eye_n = np.eye(n, dtype=np.float64)
    X_scipy = solve_discrete_are(
        math.sqrt(rho) * eye_n, eye_n, gamma * Sigma, np.diag(lam_diag)
    )
    assert float(np.max(np.abs(X_fast - X_scipy))) < 1e-12

    # Direct Riccati fixed-point residual check
    Lambda = np.diag(lam_diag)
    rhs = gamma * Sigma + rho * X_fast - rho * X_fast @ np.linalg.solve(Lambda + X_fast, X_fast)
    assert float(np.max(np.abs(X_fast - rhs))) < 1e-12

    # Exact Theorem 1 steady-state Markowitz limit: at phi=1, rho=1, aim == (1/gamma) Sigma^{-1} mu
    D_alpha = rng.standard_normal((n, 2))
    premia = np.array([0.0012, -0.0009])
    mu = D_alpha @ premia
    _, aim_unit, _, _ = gp_unconstrained_step(
        np.zeros(n), D_alpha, premia, np.array([1.0, 1.0]), Sigma, lam_diag, gamma, rho=1.0
    )
    w_markowitz = np.linalg.solve(gamma * Sigma, mu)
    assert float(np.max(np.abs(aim_unit - w_markowitz))) < 1e-12

    # Persistence monotonicity: slower factor (phi=0.99) gets larger aim weight than fast (phi=0.70)
    d_single = rng.standard_normal((n, 1))
    _, aim_slow, _, _ = gp_unconstrained_step(
        np.zeros(n), d_single, np.array([0.001]), np.array([0.99]), Sigma, lam_diag, gamma, rho
    )
    _, aim_fast, _, _ = gp_unconstrained_step(
        np.zeros(n), d_single, np.array([0.001]), np.array([0.70]), Sigma, lam_diag, gamma, rho
    )
    assert float(np.linalg.norm(aim_slow)) > 1.3 * float(np.linalg.norm(aim_fast))


def test_gp_policy_and_v3_presets_causality_constraints_and_aum_backcompat() -> None:
    """GarleanuPedersenPolicy and v3 presets enforce neutrality, ADV caps, and causality."""
    rng = np.random.default_rng(305)
    T, N, K = 160, 24, 4
    X = np.empty((T, N, K), dtype=np.float64)
    X[0] = rng.standard_normal((N, K))
    for t in range(1, T):
        X[t] = 0.90 * X[t - 1] + np.sqrt(1.0 - 0.90**2) * rng.standard_normal((N, K))
    mkt = rng.normal(0.0003, 0.011, size=T)
    true_beta = 1.0 + 0.35 * rng.standard_normal(N)
    true_premia = np.array([0.0014, -0.0010, 0.0008, 0.0])
    R = np.empty((T, N), dtype=np.float64)
    R[0] = true_beta * mkt[0] + rng.normal(0.0, 0.013, size=N)
    for t in range(1, T):
        R[t] = true_beta * mkt[t] + X[t - 1] @ true_premia + rng.normal(0.0, 0.013, size=N)

    costs = np.full(N, 0.0005, dtype=np.float64)
    adv = rng.uniform(5e6, 50e6, size=N)
    sigma = np.full(N, 0.015, dtype=np.float64)
    held = np.zeros(N, dtype=np.float64)
    aum = 1e8  # $100M
    step = 145

    # 1. v3_impact_aware at aum=0.0 must be bit-exact with v2_full
    p_v2 = PremiaPolicy.from_preset("premia_v2_full")
    p_v3_imp = PremiaPolicy.from_preset("premia_v3_impact_aware")
    f_v2 = p_v2.forecast(R, X)
    f_v3 = p_v3_imp.forecast(R, X)
    w_v2 = p_v2.rebalance(step, f_v2, R[:step], X[:step], held, costs)
    w_v3_0 = p_v3_imp.rebalance(
        step, f_v3, R[:step], X[:step], held, costs, adv=adv, sigma=sigma, aum=0.0
    )
    assert np.array_equal(w_v2, w_v3_0)

    # 2. v3_full and GarleanuPedersenPolicy enforce strict neutrality, ADV caps, and 0.0 causality
    for pol in (
        PremiaPolicy.from_preset("premia_v3_full"),
        GarleanuPedersenPolicy.from_preset("premia_v3_full"),
    ):
        f_full = pol.forecast(R, X)
        w = pol.rebalance(
            step, f_full, R[:step], X[:step], held, costs, adv=adv, sigma=sigma, aum=aum
        )
        info = pol.last_allocator_info
        assert info["status"] == "ok"
        assert abs(float(np.sum(w))) < 1e-10
        assert abs(float(f_full.betas[step] @ w)) < 1e-10
        assert float(np.sum(np.abs(w))) <= pol.config.gross_cap + 1e-10
        assert np.all(np.abs(w) <= pol.config.weight_cap + 1e-10)
        # Hard 2% ADV participation cap strictly respected
        part = (aum * np.abs(w - held)) / adv
        assert float(np.max(part)) <= pol.config.max_adv_participation + 1e-10
        # ex_ante_vol matches ForecastResult.portfolio_ex_ante_var
        expected_var = f_full.portfolio_ex_ante_var(step, w, X[step - 1], pol.config)
        assert abs(info["ex_ante_vol"] - math.sqrt(expected_var)) < 1e-12

        # 0.0 causality diff on future mutation at cut = step
        R_mut = R.copy()
        X_mut = X.copy()
        R_mut[step:] = -8.0
        X_mut[step:] = 9.0
        pol_mut = type(pol)(pol.config)
        f_mut = pol_mut.forecast(R_mut, X_mut)
        w_mut = pol_mut.rebalance(
            step, f_mut, R_mut[:step], X_mut[:step], held, costs, adv=adv, sigma=sigma, aum=aum
        )
        assert float(np.max(np.abs(w_mut - w))) == 0.0


# ---------------------------------------------------------------------------
# 4. Backtest & Metrics v0.3: Almgren-Chriss Impact, Risk Calibration, Capacity
# ---------------------------------------------------------------------------


class _ScriptedVolPolicy:
    """Scripted 5-arg policy with known constant ex_ante_vol for golden accounting verification."""

    name = "scripted_ac"

    def __init__(self, targets: dict[int, np.ndarray], vols: dict[int, float]) -> None:
        self._targets = targets
        self._vols = vols
        self.last_allocator_info: dict = {}

    def rebalance(
        self,
        held_positions: np.ndarray,
        expected_returns: np.ndarray | None,
        returns_history: np.ndarray,
        characteristics_history: np.ndarray,
        trading_costs: np.ndarray,
    ) -> np.ndarray:
        day = returns_history.shape[0] - 1
        self.last_allocator_info = {"status": "ok", "iterations": 1, "ex_ante_vol": self._vols[day]}
        return self._targets[day].copy()


def test_backtest_v3_almgren_chriss_golden_fixture_and_aum0_backcompat() -> None:
    """Exact Almgren-Chriss f_spread + f_impact, participation, and ex_ante_vol alignment."""
    # Exact square-root-friendly rational setup (N=2, start_day=1, scored days [2, 3])
    # Day 1 -> w_1 = [0.5, -0.5] (free_first_trade=True)
    # Day 2: R[2] = [0.0, 0.0] => g_2 = 0, h_2 = [0.5, -0.5]
    #        w_2 = [0.25, -0.25] => |dw_2| = [0.25, 0.25]
    #        aum = 1e6, adv = [6.25e6, 25e6] => part_2 = [0.04, 0.01], sqrt(part_2) = [0.2, 0.1]
    #        sigma = [0.02, 0.04], Y = 0.5:
    #          impact_2 = 0.5*0.02*0.2*0.25 + 0.5*0.04*0.1*0.25 = 0.0005 + 0.0005 = 0.0010
    #          spread_2 (c=[0.001, 0.003]) = 0.001*0.25 + 0.003*0.25 = 0.0010
    #          total_2 = 0.0020, net_2 = -0.0020, max_part_2 = 0.04
    # Day 3: R[3] = [0.2, -0.2] => g_3 = 0.1, h_3 = [0.25*1.2/1.1, -0.25*0.8/1.1] = [3/11, -2/11]
    #        w_3 = [0.0, 0.0] => |dw_3| = [3/11, 2/11]
    R = np.array(
        [[0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.2, -0.2], [0.0, 0.0]],
        dtype=np.float64,
    )
    X = np.ones((5, 2, 2), dtype=np.float64)
    costs = np.array([0.001, 0.003], dtype=np.float64)
    adv = np.array([6.25e6, 25.0e6], dtype=np.float64)
    sigma = np.array([0.02, 0.04], dtype=np.float64)
    targets = {
        1: np.array([0.5, -0.5]),
        2: np.array([0.25, -0.25]),
        3: np.array([0.0, 0.0]),
    }
    vols = {1: 0.011, 2: 0.022, 3: 0.033}

    res_ac = run_backtest(
        R,
        X,
        costs,
        _ScriptedVolPolicy(targets, vols),
        start_day=1,
        aum=1e6,
        adv=adv,
        sigma=sigma,
        impact_coeff=0.5,
    )
    dw3 = np.array([3.0 / 11.0, 2.0 / 11.0])
    part3 = (1e6 * dw3) / adv
    exp_spread = np.array([0.001, float(costs @ dw3)])
    exp_impact = np.array([0.001, float(np.sum(0.5 * sigma * np.sqrt(part3) * dw3))])
    exp_gross = np.array([0.0, 0.1])

    assert np.allclose(res_ac.spread_costs, exp_spread, atol=1e-15)
    assert np.allclose(res_ac.impact_costs, exp_impact, atol=1e-15)
    assert np.allclose(res_ac.costs, exp_spread + exp_impact, atol=1e-15)
    assert np.allclose(res_ac.net_returns, exp_gross - (exp_spread + exp_impact), atol=1e-15)
    assert np.allclose(res_ac.max_adv_participation, [0.04, float(np.max(part3))], atol=1e-15)
    # Strictly causal 1-day shift: ex_ante_vol on scored days [2, 3] is [vols[1], vols[2]]
    assert np.allclose(res_ac.ex_ante_vol, [0.011, 0.022], atol=1e-15)

    # aum=0.0 must be bit-exact with omitting aum/adv/sigma altogether
    res_base = run_backtest(R, X, costs, _ScriptedVolPolicy(targets, vols), start_day=1)
    res_zero = run_backtest(
        R, X, costs, _ScriptedVolPolicy(targets, vols), start_day=1, aum=0.0, adv=adv, sigma=sigma
    )
    assert np.array_equal(res_base.net_returns, res_zero.net_returns)
    assert np.array_equal(res_base.costs, res_zero.costs)


def test_metrics_v3_risk_calibration_and_capacity_summary() -> None:
    """Verify risk_calibration_stats on known unit-normal DGP and capacity_summary interpolation."""
    rng = np.random.default_rng(306)
    n = 40_000
    sigma_true = rng.uniform(0.004, 0.018, size=n)
    g = sigma_true * rng.standard_normal(n)

    cal_true = risk_calibration_stats(g, sigma_true)
    assert abs(cal_true["vol_ratio"] - 1.0) < 0.02
    assert abs(cal_true["mean_z2"] - 1.0) < 0.03
    assert abs(cal_true["var_5pct_exceedance"] - 0.05) < 0.005
    assert abs(cal_true["var_1pct_exceedance"] - 0.01) < 0.003

    # Proper scoring rule: QLIKE is strictly minimized at the true scale (1.0 vs 0.5x or 2.0x)
    cal_under = risk_calibration_stats(g, 0.5 * sigma_true)
    cal_over = risk_calibration_stats(g, 2.0 * sigma_true)
    assert cal_true["qlike"] < cal_under["qlike"]
    assert cal_true["qlike"] < cal_over["qlike"]
    assert abs(cal_under["vol_ratio"] - 2.0) < 0.04
    assert abs(cal_over["vol_ratio"] - 0.5) < 0.02

    # Exact log-linear interpolation check for capacity_summary
    aum_points = [
        (0.0, {"net_sharpe": 1.0, "ann_net_return_pct": 8.0, "ann_cost_bps": 20.0}),
        (1e6, {"net_sharpe": 0.8, "ann_net_return_pct": 6.0, "ann_cost_bps": 40.0}),
        (10e6, {"net_sharpe": 0.4, "ann_net_return_pct": 3.0, "ann_cost_bps": 100.0}),
        (100e6, {"net_sharpe": -0.2, "ann_net_return_pct": -1.0, "ann_cost_bps": 300.0}),
    ]
    cap = capacity_summary(aum_points)
    # 50% of SR=1.0 is 0.5 => frac = (0.8 - 0.5)/(0.8 - 0.4) = 0.75 between 1M and 10M
    expected_a50 = 1e6 * (10.0**0.75)
    # Breakeven SR=0.0 => frac = 0.4 / (0.4 - (-0.2)) = 2/3 between 10M and 100M
    expected_be = 10e6 * (10.0 ** (2.0 / 3.0))
    assert abs(cap["aum_50pct_sr_usd"] - expected_a50) < 1e-3
    assert abs(cap["breakeven_aum_usd"] - expected_be) < 1e-2
    assert not cap["aum_50pct_above_max_tested"]
    assert not cap["breakeven_above_max_tested"]
    # Peak dollar PnL: 10M * 3% = $0.30M/yr vs 1M * 6% = $0.06M/yr
    assert abs(cap["peak_ann_dollar_pnl_millions"] - 0.30) < 1e-12
    assert cap["peak_pnl_aum_millions"] == 10.0

    # Censored capacity when Net Sharpe stays above 50% at highest tested AUM
    cap_cens = capacity_summary(aum_points[:2])
    assert cap_cens["aum_50pct_sr_usd"] is None
    assert cap_cens["aum_50pct_above_max_tested"] is True

    # End-to-end summarize_backtest populates spread/impact/participation/risk_calibration fields
    T, N, K = 180, 20, 3
    X_s = np.empty((T, N, K), dtype=np.float64)
    X_s[0] = rng.standard_normal((N, K))
    for t in range(1, T):
        X_s[t] = 0.92 * X_s[t - 1] + np.sqrt(1.0 - 0.92**2) * rng.standard_normal((N, K))
    R_s = rng.normal(0.0, 0.012, size=(T, N))
    R_s[1:] += 0.0025 * X_s[:-1, :, 0]
    res_s = run_backtest(
        R_s,
        X_s,
        np.full(N, 0.0005),
        PremiaPolicy.from_preset("premia_v3_full"),
        start_day=145,
        aum=2e7,
        adv=np.full(N, 5e7),
        sigma=np.full(N, 0.015),
    )
    summ = summarize_backtest(res_s)
    assert summ["ann_spread_bps"] > 0.0 and summ["ann_impact_bps"] > 0.0
    assert "max_adv_participation" in summ and summ["max_adv_participation"] <= 0.02 + 1e-9
    assert "risk_calibration" in summ and np.isfinite(summ["risk_calibration"]["qlike"])


def test_adv_trade_caps_relax_until_dollar_and_beta_are_jointly_feasible() -> None:
    """Caps that allow each neutrality constraint alone, but not both, must be relaxed."""
    beta = np.array([0.5, 1.0, 1.0, 1.5])
    held = np.array([0.02, -0.02, 0.02, -0.02])  # dollar-neutral, beta exposure -0.02
    cap = np.full(4, 0.05)
    cfg = PremiaConfig()
    # Restoring beta while staying dollar-neutral buys stock 3 against stock 0:
    # b'dw <= (1.5 - 0.5) * tc, so every per-stock cap must reach 0.02.
    multiple, tc = next(_feasible_trade_caps(held, cap, np.full(4, 0.0055), beta, cfg))
    assert tc is not None and multiple == 4.0
    assert np.all(tc >= 0.02)
    assert np.all(tc <= 0.04 + 1e-15)  # smallest doubling that works, not "uncapped"

    # Caps that already work are returned untouched
    wide = np.full(4, 0.021)
    assert np.array_equal(next(_feasible_trade_caps(held, cap, wide, beta, cfg))[1], wide)

    # Betas equal up to noise make the beta row redundant, so it must not loosen tight caps
    flat = 1.0 + 1e-8 * np.array([1.0, -1.0, 1.0, -1.0])
    tight = np.full(4, 1e-9)
    assert np.array_equal(next(_feasible_trade_caps(held, cap, tight, flat, cfg))[1], tight)


@pytest.mark.parametrize("policy_cls", [PremiaPolicy, GarleanuPedersenPolicy])
@pytest.mark.parametrize("seed", [4, 5, 6])
def test_impact_aware_rebalance_from_non_neutral_book_does_not_crash(
    policy_cls: type, seed: int
) -> None:
    """Taking over a beta-exposed $10B book under 2% ADV caps must return a neutral portfolio."""
    rng = np.random.default_rng(seed)
    T, N, K = 110, 15, 2
    X = rng.standard_normal((T, N, K))
    R = np.outer(rng.normal(3e-4, 0.012, T), 1.0 + 0.3 * rng.standard_normal(N))
    R += rng.normal(0.0, 0.018, size=(T, N))
    policy = policy_cls.from_preset("premia_v3_impact_aware", min_training_days=40)
    bundle = policy.forecast(R, X)
    adv = 10.0 ** rng.uniform(7.5, 9.5, N)
    held = 0.02 * rng.standard_normal(N)
    held = np.clip(held - held.mean(), -0.05, 0.05)
    w = policy.rebalance(
        T - 1,
        bundle,
        R[: T - 1],
        X[: T - 1],
        held,
        np.full(N, 5e-4),
        adv=adv,
        sigma=np.full(N, 0.018),
        aum=1e10,
    )
    assert policy.last_allocator_info["status"].startswith("ok")
    assert abs(float(np.sum(w))) < 1e-8
    assert abs(float(bundle.betas[T - 1] @ w)) < 1e-8
    assert float(np.max(np.abs(w))) <= 0.05 + 1e-10
