"""Independent mathematical verification of the convex dual-Newton portfolio allocator."""
from __future__ import annotations

import numpy as np
import pytest
from scipy.optimize import linprog, minimize

from premia_lab.allocator import allocate_portfolio


def _eval_primal(
    w: np.ndarray,
    mu: np.ndarray,
    h: np.ndarray,
    d: np.ndarray,
    B: np.ndarray,
    L: np.ndarray,
    kappa: np.ndarray,
    gamma: float,
    quad_impact: np.ndarray,
) -> float:
    M = B @ L
    fac_term = float(np.sum((M.T @ w) ** 2)) if M.shape[1] > 0 else 0.0
    return float(
        mu @ w
        - 0.5 * gamma * (float((d * w) @ w) + fac_term)
        - float(kappa @ np.abs(w - h))
        - 0.5 * float((quad_impact * (w - h)) @ (w - h))
    )


def _solve_reference_scipy(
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
    dollar_neutral: bool = True,
    net_target: float = 0.0,
    beta_neutral: bool = True,
    beta_target: float = 0.0,
) -> tuple[np.ndarray, float]:
    """Independent ground-truth solver via smooth epigraph QP with SciPy SLSQP.

    Introduces auxiliary variables ``t >= |w - h|`` and ``u >= |w|`` so the
    entire problem is a C-infinity convex QP with linear constraints and exact
    analytical gradients.
    """
    n = mu.size
    k_v = np.broadcast_to(np.asarray(kappa, dtype=np.float64), (n,)).copy()
    c2_v = np.broadcast_to(np.asarray(quad_impact, dtype=np.float64), (n,)).copy()
    cap_v = np.broadcast_to(np.asarray(cap, dtype=np.float64), (n,)).copy()
    M = B @ L
    Sigma = np.diag(d) + M @ M.T

    # Decision vector x = [w (n), t (n), u (n)]
    def obj(x: np.ndarray) -> float:
        w = x[:n]
        t = x[n : 2 * n]
        diff = w - held
        return float(
            -(mu @ w)
            + 0.5 * gamma * float(w @ (Sigma @ w))
            + float(k_v @ t)
            + 0.5 * float((c2_v * diff) @ diff)
        )

    def grad(x: np.ndarray) -> np.ndarray:
        w = x[:n]
        g = np.zeros(3 * n, dtype=np.float64)
        g[:n] = -mu + gamma * (Sigma @ w) + c2_v * (w - held)
        g[n : 2 * n] = k_v
        return g

    # Linear constraints built in SLSQP format: fun(x) >= 0 (ineq), fun(x) == 0 (eq)
    # Inequality matrix A_ineq @ x + b_ineq >= 0
    rows_ineq: list[np.ndarray] = []
    rhs_ineq: list[float] = []

    eye_n = np.eye(n, dtype=np.float64)
    zeros_n = np.zeros((n, n), dtype=np.float64)
    # t - (w - h) >= 0  <=>  -w + t + h >= 0
    rows_ineq.append(np.hstack([-eye_n, eye_n, zeros_n]))
    rhs_ineq.append(held)
    # t + (w - h) >= 0  <=>  +w + t - h >= 0
    rows_ineq.append(np.hstack([eye_n, eye_n, zeros_n]))
    rhs_ineq.append(-held)
    # u - w >= 0
    rows_ineq.append(np.hstack([-eye_n, zeros_n, eye_n]))
    rhs_ineq.append(np.zeros(n))
    # u + w >= 0
    rows_ineq.append(np.hstack([eye_n, zeros_n, eye_n]))
    rhs_ineq.append(np.zeros(n))

    A_ineq = np.vstack(rows_ineq)
    b_ineq = np.concatenate(rhs_ineq)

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
        # Skip collinear beta row if identical up to scale to ones vector
        collinear = False
        if dollar_neutral:
            b_perp = beta - np.mean(beta)
            if float(np.linalg.norm(b_perp)) <= 1e-10 * float(np.linalg.norm(beta)):
                collinear = True
        if not collinear:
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
        [(-float(c), float(c)) for c in cap_v]
        + [(0.0, None)] * n
        + [(0.0, None)] * n
    )
    w0 = np.clip(held, -cap_v, cap_v)
    x0 = np.concatenate([w0, np.abs(w0 - held), np.abs(w0)])

    res = minimize(
        obj,
        x0,
        jac=grad,
        method="SLSQP",
        bounds=bounds,
        constraints=constraints,
        options={"ftol": 1e-14, "maxiter": 1000},
    )
    assert res.success, f"SciPy SLSQP reference failed: {res.message}"
    w_ref = res.x[:n]
    primal_ref = _eval_primal(w_ref, mu, held, d, B, L, k_v, gamma, c2_v)
    return w_ref, primal_ref


def _make_problem(seed: int, n: int = 16, k: int = 4) -> dict:
    rng = np.random.default_rng(seed)
    B = rng.standard_normal((n, k))
    L = 0.012 * rng.standard_normal((k, k))
    d = rng.uniform(0.00015, 0.0006, size=n)
    beta = 1.0 + 0.35 * rng.standard_normal(n)
    mu = rng.normal(0.0, 0.0012, size=n)
    held = rng.normal(0.0, 0.015, size=n)
    return {"B": B, "L": L, "d": d, "beta": beta, "mu": mu, "held": held}


def _assert_matches_reference(
    *,
    prob: dict,
    kappa: np.ndarray | float,
    gamma: float,
    cap: np.ndarray | float,
    gross_cap: float | None = None,
    quad_impact: np.ndarray | float = 0.0,
    dollar_neutral: bool = True,
    net_target: float = 0.0,
    beta_neutral: bool = True,
    beta_target: float = 0.0,
    w_tol: float = 5e-5,
    primal_tol: float = 1e-10,
) -> tuple[np.ndarray, dict]:
    info: dict = {}
    w = allocate_portfolio(
        prob["mu"],
        prob["held"],
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa,
        gamma,
        cap,
        gross_cap=gross_cap,
        quad_impact=quad_impact,
        dollar_neutral=dollar_neutral,
        net_target=net_target,
        beta_neutral=beta_neutral,
        beta_target=beta_target,
        info=info,
    )
    w_ref, primal_ref = _solve_reference_scipy(
        prob["mu"],
        prob["held"],
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa,
        gamma,
        cap,
        gross_cap=gross_cap,
        quad_impact=quad_impact,
        dollar_neutral=dollar_neutral,
        net_target=net_target,
        beta_neutral=beta_neutral,
        beta_target=beta_target,
    )

    assert info["status"] == "ok", f"Unexpected allocator status: {info}"
    assert abs(info["gap"]) < 1e-10, f"Duality gap too large: {info['gap']:.3e}"

    n = prob["mu"].size
    cap_v = np.broadcast_to(np.asarray(cap, dtype=np.float64), (n,))
    assert np.all(np.abs(w) <= cap_v + 1e-10)
    if dollar_neutral:
        assert abs(float(np.sum(w)) - net_target) < 1e-10
    if beta_neutral and prob["beta"] is not None:
        assert abs(float(prob["beta"] @ w) - beta_target) < 1e-10
    if gross_cap is not None:
        assert float(np.sum(np.abs(w))) <= gross_cap + 1e-10

    assert float(np.max(np.abs(w - w_ref))) < w_tol, (
        f"Weight mismatch vs SciPy: max diff={np.max(np.abs(w - w_ref)):.3e}"
    )
    assert abs(info["primal"] - primal_ref) < primal_tol, (
        f"Primal mismatch vs SciPy: {info['primal']:.12e} vs {primal_ref:.12e}"
    )
    # Dual-Newton solution should never be materially worse than SLSQP
    assert info["primal"] >= primal_ref - primal_tol
    return w, info


def test_allocator_interior_solution_matches_scipy() -> None:
    """Interior solution (no binding box or gross caps) matches SciPy ground truth."""
    prob = _make_problem(seed=11, n=16, k=4)
    w, info = _assert_matches_reference(
        prob=prob,
        kappa=0.0001,
        gamma=80.0,
        cap=0.25,
        gross_cap=3.0,
        w_tol=1e-5,
    )
    assert float(np.max(np.abs(w))) < 0.20
    assert info["gross"] < 2.5
    assert info["tau_gross"] == 0.0


def test_allocator_binding_box_cap_matches_scipy() -> None:
    """Binding per-asset box caps match SciPy ground truth."""
    prob = _make_problem(seed=12, n=16, k=4)
    prob["mu"] = prob["mu"] * 4.0
    cap = 0.03
    w, _ = _assert_matches_reference(
        prob=prob,
        kappa=0.0002,
        gamma=25.0,
        cap=cap,
        gross_cap=2.0,
        w_tol=2e-5,
    )
    assert int(np.sum(np.abs(w) >= cap - 1e-8)) >= 4


def test_allocator_binding_l1_gross_cap_matches_scipy() -> None:
    """Binding convex L1 gross leverage cap produces active tau > 0 and matches SciPy."""
    prob = _make_problem(seed=13, n=16, k=4)
    prob["mu"] = prob["mu"] * 3.0
    gross_cap = 0.35
    w, info = _assert_matches_reference(
        prob=prob,
        kappa=0.00015,
        gamma=30.0,
        cap=0.08,
        gross_cap=gross_cap,
        w_tol=2e-5,
    )
    assert abs(float(np.sum(np.abs(w))) - gross_cap) < 1e-10
    assert info["tau_gross"] > 0.0


def test_allocator_simultaneous_nonzero_dollar_and_beta_targets() -> None:
    """Simultaneous nonzero dollar + beta targets with binding gross cap match SciPy."""
    prob = _make_problem(seed=14, n=18, k=4)
    _assert_matches_reference(
        prob=prob,
        kappa=0.0003,
        gamma=45.0,
        cap=0.08,
        gross_cap=0.65,
        dollar_neutral=True,
        net_target=0.12,
        beta_neutral=True,
        beta_target=0.18,
        w_tol=2e-5,
    )


def test_allocator_collinear_equal_beta_panel() -> None:
    """Equal-beta panel auto-drops redundant constraint when consistent and raises when not."""
    prob = _make_problem(seed=15, n=14, k=3)
    prob["beta"] = np.full(14, 1.25, dtype=np.float64)

    # Consistent targets: beta_target = 1.25 * net_target
    _, info = _assert_matches_reference(
        prob=prob,
        kappa=0.0002,
        gamma=50.0,
        cap=0.08,
        gross_cap=0.50,
        dollar_neutral=True,
        net_target=0.08,
        beta_neutral=True,
        beta_target=0.10,
        w_tol=2e-5,
    )
    assert info["eq_names"] == ["dollar"]

    # Inconsistent targets must raise ValueError immediately
    with pytest.raises(ValueError, match="infeasible constraints"):
        allocate_portfolio(
            prob["mu"],
            prob["held"],
            prob["d"],
            prob["B"],
            prob["L"],
            prob["beta"],
            kappa=0.0002,
            gamma=50.0,
            cap=0.08,
            dollar_neutral=True,
            net_target=0.0,
            beta_neutral=True,
            beta_target=0.15,
        )


def test_allocator_nonzero_linear_and_quadratic_costs_match_scipy() -> None:
    """Heterogeneous linear kappa + quadratic market impact match SciPy ground truth."""
    prob = _make_problem(seed=16, n=16, k=4)
    rng = np.random.default_rng(160)
    kappa = rng.uniform(0.0001, 0.0008, size=16)
    quad_impact = rng.uniform(0.005, 0.04, size=16)

    _assert_matches_reference(
        prob=prob,
        kappa=kappa,
        gamma=40.0,
        cap=0.06,
        gross_cap=0.45,
        quad_impact=quad_impact,
        dollar_neutral=True,
        net_target=0.0,
        beta_neutral=True,
        beta_target=0.0,
        w_tol=2e-5,
    )


def test_allocator_near_zero_primal_crossing_preserves_factor_covariance() -> None:
    """When optimal primal objective crosses 0.0, solver must NOT drop factor covariance."""
    prob = _make_problem(seed=17, n=16, k=4)
    # Use strong nontrivial factor covariance so dropping factor risk would visibly alter w
    prob["L"] = 0.03 * np.eye(4)
    gamma = 50.0
    cap = 0.06
    gross_cap = 0.60

    # Bisect scalar kappa so optimal primal value crosses 0.0 to within 1e-8
    def primal_at(k_val: float) -> tuple[float, dict]:
        inf: dict = {}
        allocate_portfolio(
            prob["mu"],
            prob["held"],
            prob["d"],
            prob["B"],
            prob["L"],
            prob["beta"],
            kappa=k_val,
            gamma=gamma,
            cap=cap,
            gross_cap=gross_cap,
            info=inf,
        )
        return inf["primal"], inf

    lo, hi = 0.0, 0.01
    p_lo, _ = primal_at(lo)
    p_hi, _ = primal_at(hi)
    assert p_lo > 0.0 and p_hi < 0.0

    for _ in range(50):
        mid = 0.5 * (lo + hi)
        p_mid, _ = primal_at(mid)
        if p_mid > 0.0:
            lo = mid
        else:
            hi = mid

    k_zero = 0.5 * (lo + hi)
    w, info = _assert_matches_reference(
        prob=prob,
        kappa=k_zero,
        gamma=gamma,
        cap=cap,
        gross_cap=gross_cap,
        w_tol=3e-5,
        primal_tol=1e-10,
    )
    assert abs(info["primal"]) < 1e-7
    assert info["status"] == "ok"

    # Confirm solution is genuinely different from a diagonal-only (no-factor) solution
    w_diag = allocate_portfolio(
        prob["mu"],
        prob["held"],
        prob["d"],
        prob["B"],
        np.zeros((4, 0), dtype=np.float64),
        prob["beta"],
        kappa=k_zero,
        gamma=gamma,
        cap=cap,
        gross_cap=gross_cap,
    )
    assert float(np.max(np.abs(w - w_diag))) > 1e-3


def test_allocator_no_trade_zone_and_kappa_monotonicity() -> None:
    """Tiny alpha below kappa produces exact zero trade w == h; larger kappa lowers turnover."""
    prob = _make_problem(seed=18, n=18, k=4)
    gamma = 50.0
    cap = 0.08
    gross_cap = 1.0
    M = prob["B"] @ prob["L"]
    Sigma = np.diag(prob["d"]) + M @ M.T

    # Case 1: h = 0, |mu_i| < kappa_i strictly => exact w == 0
    kappa = 0.002
    mu_tiny = np.clip(prob["mu"], -0.0005, 0.0005)
    info0: dict = {}
    w0 = allocate_portfolio(
        mu_tiny,
        np.zeros(18),
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa=kappa,
        gamma=gamma,
        cap=cap,
        gross_cap=gross_cap,
        info=info0,
    )
    assert info0["status"] == "ok"
    assert float(np.max(np.abs(w0))) < 1e-12

    # Case 2: Nonzero feasible h strictly inside box & gross cap; mu = gamma Sigma h + delta
    # with |delta| < kappa => KKT holds with nu = 0 at w == h (exact zero trade!)
    h_feas = allocate_portfolio(
        prob["mu"],
        np.zeros(18),
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa=0.0,
        gamma=gamma,
        cap=0.04,
        gross_cap=0.40,
    )
    rng = np.random.default_rng(181)
    delta_mu = rng.uniform(-0.4 * kappa, 0.4 * kappa, size=18)
    mu_inside = gamma * (Sigma @ h_feas) + delta_mu
    info_h: dict = {}
    w_h = allocate_portfolio(
        mu_inside,
        h_feas,
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa=kappa,
        gamma=gamma,
        cap=cap,
        gross_cap=gross_cap,
        info=info_h,
    )
    assert info_h["status"] == "ok"
    assert float(np.max(np.abs(w_h - h_feas))) < 1e-12

    # Case 3: Increasing kappa monotonically reduces turnover ||w - h||_1
    kappas = [0.0, 1e-4, 4e-4, 1e-3, 3e-3, 1e-2]
    turnovers = []
    for k_val in kappas:
        wk = allocate_portfolio(
            prob["mu"] * 2.0,
            h_feas,
            prob["d"],
            prob["B"],
            prob["L"],
            prob["beta"],
            kappa=k_val,
            gamma=gamma,
            cap=cap,
            gross_cap=gross_cap,
        )
        turnovers.append(float(np.sum(np.abs(wk - h_feas))))
    for t_lo, t_hi in zip(turnovers[:-1], turnovers[1:]):
        assert t_hi <= t_lo + 1e-10
    assert turnovers[-1] < 0.1 * turnovers[0]


def test_allocator_infeasible_initial_holdings_and_edge_caps() -> None:
    """Exact constraints hold even when held_positions violate all bounds and caps are mixed."""
    prob = _make_problem(seed=19, n=20, k=4)
    # Initial holdings violate box caps, gross cap, dollar neutrality, and beta neutrality
    prob["held"] = np.linspace(-0.15, 0.25, 20)
    cap = np.full(20, 0.05)
    cap[:3] = 0.0  # frozen assets with nonzero held weights

    info: dict = {}
    w = allocate_portfolio(
        prob["mu"],
        prob["held"],
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa=0.02,
        gamma=50.0,
        cap=cap,
        gross_cap=0.45,
        dollar_neutral=True,
        net_target=0.0,
        beta_neutral=True,
        beta_target=0.0,
        info=info,
    )
    assert info["status"] == "ok"
    assert np.all(w[:3] == 0.0)
    assert abs(float(np.sum(w))) < 1e-10
    assert abs(float(prob["beta"] @ w)) < 1e-10
    assert float(np.sum(np.abs(w))) <= 0.45 + 1e-10
    assert np.all(np.abs(w) <= cap + 1e-10)

    # gross_cap = 0.0 edge case must cleanly zero all weights
    info_zero: dict = {}
    w_zero = allocate_portfolio(
        prob["mu"],
        prob["held"],
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa=0.001,
        gamma=50.0,
        cap=0.05,
        gross_cap=0.0,
        info=info_zero,
    )
    assert info_zero["status"] == "ok"
    assert float(np.max(np.abs(w_zero))) < 1e-12


@pytest.mark.parametrize("beta_spread", [1e-4, 1e-7])
def test_allocator_near_collinear_betas_certify_cleanly(beta_spread: float) -> None:
    """Near-collinear betas (shrunk equal-beta panels) must certify cleanly without fallback."""
    prob = _make_problem(seed=20, n=32, k=5)
    rng = np.random.default_rng(200)
    prob["beta"] = 1.0 + beta_spread * rng.standard_normal(32)
    info: dict = {}
    w = allocate_portfolio(
        prob["mu"],
        prob["held"],
        prob["d"],
        prob["B"],
        prob["L"],
        prob["beta"],
        kappa=0.0002,
        gamma=50.0,
        cap=0.05,
        gross_cap=1.0,
        dollar_neutral=True,
        net_target=0.0,
        beta_neutral=True,
        beta_target=0.0,
        info=info,
    )
    assert info["status"] == "ok", f"Unexpected status on near-collinear betas: {info}"
    assert abs(float(np.sum(w))) < 1e-10
    if beta_spread > 1e-5:
        assert info["eq_names"] == ["dollar", "beta"]
        assert abs(float(prob["beta"] @ w)) < 1e-10
    else:
        assert info["eq_names"] == ["dollar"]
        assert abs(float(prob["beta"] @ w)) < 1e-6
    assert abs(info["gap"]) < 1e-9


@pytest.mark.parametrize("beta", [[1.0, 1.0, 1.0, 1.0], [0.8, 1.1, 0.9, 1.2]])
@pytest.mark.parametrize("mu", [[0.45, 0.10, -0.05, -0.30], [0.020, 0.005, -0.003, -0.015]])
@pytest.mark.parametrize("cap, gross_cap", [(0.30, 0.50), (0.05, 0.16)])
def test_allocator_vertex_optimum_is_certified_when_risk_term_is_negligible(
    beta: list[float], mu: list[float], cap: float, gross_cap: float
) -> None:
    """Feasible problems whose optimum sits on caps must solve, not stall or use another model."""
    n = 4
    mu_v, beta_v = np.array(mu), np.array(beta)
    info: dict = {}
    w = allocate_portfolio(
        mu_v,
        np.zeros(n),
        np.full(n, 1e-6),
        np.zeros((n, 1)),
        np.zeros((1, 1)),
        beta_v,
        kappa=0.0,
        gamma=1.0,
        cap=cap,
        gross_cap=gross_cap,
        info=info,
    )
    assert info["status"].startswith("ok"), info
    assert abs(float(np.sum(w))) < 1e-9
    assert abs(float(beta_v @ w)) < 1e-9
    assert float(np.max(np.abs(w))) <= cap + 1e-10
    assert float(np.sum(np.abs(w))) <= gross_cap + 1e-7

    # With variance ~1e-6 the risk term is < 1e-6, so the LP optimum is the reference value
    ref = linprog(
        np.r_[-mu_v, mu_v],
        A_ub=np.vstack([np.ones(2 * n)]),
        b_ub=[gross_cap],
        A_eq=np.vstack([np.r_[np.ones(n), -np.ones(n)], np.r_[beta_v, -beta_v]]),
        b_eq=[0.0, 0.0],
        bounds=(0.0, cap),
    )
    assert ref.status == 0
    assert abs(float(mu_v @ w) - (-ref.fun)) < 1e-6
