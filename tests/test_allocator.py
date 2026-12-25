"""Independent mathematical verification of the convex dual-Newton portfolio allocator."""
from __future__ import annotations

import numpy as np
import pytest
from scipy.optimize import brentq, linprog

from premia_lab.allocator import allocate_portfolio
from slsqp_reference import solve_reference_scipy


def _make_problem(seed: int, n: int = 16, k: int = 4) -> dict:
    rng = np.random.default_rng(seed)
    B = rng.standard_normal((n, k))
    L = 0.012 * rng.standard_normal((k, k))
    d = rng.uniform(0.00015, 0.0006, size=n)
    beta = 1.0 + 0.35 * rng.standard_normal(n)
    mu = rng.normal(0.0, 0.0012, size=n)
    held = rng.normal(0.0, 0.015, size=n)
    return {"B": B, "L": L, "d": d, "beta": beta, "mu": mu, "held": held}


def _solve(prob: dict, **options) -> tuple[np.ndarray, dict]:
    """Return the allocator's weights and solver info for ``prob``."""
    info: dict = {}
    return allocate_portfolio(**prob, **options, info=info), info


def _assert_matches_reference(prob: dict, *, w_tol: float, **options) -> tuple[np.ndarray, dict]:
    w, info = _solve(prob, **options)
    w_ref, primal_ref = solve_reference_scipy(**prob, **options)

    assert info["status"] == "ok", f"Unexpected allocator status: {info}"
    assert abs(info["gap"]) < 1e-10, f"Duality gap too large: {info['gap']:.3e}"

    assert np.all(np.abs(w) <= options["cap"] + 1e-10)
    assert abs(float(np.sum(w)) - options.get("net_target", 0.0)) < 1e-10
    assert abs(float(prob["beta"] @ w) - options.get("beta_target", 0.0)) < 1e-10
    assert float(np.sum(np.abs(w))) <= options["gross_cap"] + 1e-10

    assert float(np.max(np.abs(w - w_ref))) < w_tol, (
        f"Weight mismatch vs SciPy: max diff={np.max(np.abs(w - w_ref)):.3e}"
    )
    assert abs(info["primal"] - primal_ref) < 1e-10, (
        f"Primal mismatch vs SciPy: {info['primal']:.12e} vs {primal_ref:.12e}"
    )
    return w, info


def test_allocator_interior_solution_matches_scipy() -> None:
    """Interior solution (no binding box or gross caps) matches SciPy ground truth."""
    prob = _make_problem(seed=11, n=16, k=4)
    w, info = _assert_matches_reference(
        prob,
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
        prob,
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
        prob,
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
        prob,
        kappa=0.0003,
        gamma=45.0,
        cap=0.08,
        gross_cap=0.65,
        net_target=0.12,
        beta_target=0.18,
        w_tol=2e-5,
    )


def test_allocator_collinear_equal_beta_panel() -> None:
    """Equal-beta panel auto-drops redundant constraint when consistent and raises when not."""
    prob = _make_problem(seed=15, n=14, k=3)
    prob["beta"] = np.full(14, 1.25, dtype=np.float64)

    # Consistent targets: beta_target = 1.25 * net_target
    _, info = _assert_matches_reference(
        prob,
        kappa=0.0002,
        gamma=50.0,
        cap=0.08,
        gross_cap=0.50,
        net_target=0.08,
        beta_target=0.10,
        w_tol=2e-5,
    )
    assert info["eq_names"] == ["dollar"]

    # Inconsistent targets must raise ValueError immediately
    with pytest.raises(ValueError, match="infeasible constraints"):
        _solve(prob, kappa=0.0002, gamma=50.0, cap=0.08, beta_target=0.15)


def test_allocator_nonzero_linear_and_quadratic_costs_match_scipy() -> None:
    """Heterogeneous linear kappa + quadratic market impact match SciPy ground truth."""
    prob = _make_problem(seed=16, n=16, k=4)
    rng = np.random.default_rng(160)
    kappa = rng.uniform(0.0001, 0.0008, size=16)
    quad_impact = rng.uniform(0.005, 0.04, size=16)

    _assert_matches_reference(
        prob,
        kappa=kappa,
        gamma=40.0,
        cap=0.06,
        gross_cap=0.45,
        quad_impact=quad_impact,
        w_tol=2e-5,
    )


def test_allocator_near_zero_primal_crossing_preserves_factor_covariance() -> None:
    """When optimal primal objective crosses 0.0, solver must NOT drop factor covariance."""
    prob = _make_problem(seed=17, n=16, k=4)
    # Use strong nontrivial factor covariance so dropping factor risk would visibly alter w
    prob["L"] = 0.03 * np.eye(4)
    options = {"gamma": 50.0, "cap": 0.06, "gross_cap": 0.60}

    # Find the scalar kappa at which the optimal primal value crosses 0.0
    k_zero = brentq(lambda k: _solve(prob, kappa=k, **options)[1]["primal"], 0.0, 0.01, xtol=1e-17)
    w, info = _assert_matches_reference(prob, kappa=k_zero, **options, w_tol=3e-5)
    assert abs(info["primal"]) < 1e-7

    # Confirm solution is genuinely different from a diagonal-only (no-factor) solution
    w_diag, _ = _solve({**prob, "L": np.zeros((4, 0))}, kappa=k_zero, **options)
    assert float(np.max(np.abs(w - w_diag))) > 1e-3


def test_allocator_no_trade_zone_and_kappa_monotonicity() -> None:
    """Tiny alpha below kappa produces exact zero trade w == h; larger kappa lowers turnover."""
    prob = _make_problem(seed=18, n=18, k=4)
    gamma = 50.0
    options = {"gamma": gamma, "cap": 0.08, "gross_cap": 1.0}
    M = prob["B"] @ prob["L"]
    Sigma = np.diag(prob["d"]) + M @ M.T

    # Case 1: h = 0, |mu_i| < kappa_i strictly => exact w == 0
    kappa = 0.002
    mu_tiny = np.clip(prob["mu"], -0.0005, 0.0005)
    w0, info0 = _solve({**prob, "mu": mu_tiny, "held": np.zeros(18)}, kappa=kappa, **options)
    assert info0["status"] == "ok"
    assert float(np.max(np.abs(w0))) < 1e-12

    # Case 2: Nonzero feasible h strictly inside box & gross cap; mu = gamma Sigma h + delta
    # with |delta| < kappa => KKT holds with nu = 0 at w == h (exact zero trade!)
    h_feas, _ = _solve(
        {**prob, "held": np.zeros(18)}, kappa=0.0, gamma=gamma, cap=0.04, gross_cap=0.40
    )
    rng = np.random.default_rng(181)
    delta_mu = rng.uniform(-0.4 * kappa, 0.4 * kappa, size=18)
    mu_inside = gamma * (Sigma @ h_feas) + delta_mu
    w_h, info_h = _solve({**prob, "mu": mu_inside, "held": h_feas}, kappa=kappa, **options)
    assert info_h["status"] == "ok"
    assert float(np.max(np.abs(w_h - h_feas))) < 1e-12

    # Case 3: Increasing kappa monotonically reduces turnover ||w - h||_1
    turnovers = []
    for k_val in [0.0, 1e-4, 4e-4, 1e-3, 3e-3, 1e-2]:
        wk, _ = _solve({**prob, "mu": prob["mu"] * 2.0, "held": h_feas}, kappa=k_val, **options)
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

    w, info = _solve(prob, kappa=0.02, gamma=50.0, cap=cap, gross_cap=0.45)
    assert info["status"] == "ok"
    assert np.all(w[:3] == 0.0)
    assert abs(float(np.sum(w))) < 1e-10
    assert abs(float(prob["beta"] @ w)) < 1e-10
    assert float(np.sum(np.abs(w))) <= 0.45 + 1e-10
    assert np.all(np.abs(w) <= cap + 1e-10)

    # gross_cap = 0.0 edge case must cleanly zero all weights
    w_zero, info_zero = _solve(prob, kappa=0.001, gamma=50.0, cap=0.05, gross_cap=0.0)
    assert info_zero["status"] == "ok"
    assert float(np.max(np.abs(w_zero))) < 1e-12


@pytest.mark.parametrize("beta_spread", [1e-4, 1e-7])
def test_allocator_near_collinear_betas_certify_cleanly(beta_spread: float) -> None:
    """Near-collinear betas (shrunk equal-beta panels) must certify cleanly without fallback."""
    prob = _make_problem(seed=20, n=32, k=5)
    rng = np.random.default_rng(200)
    prob["beta"] = 1.0 + beta_spread * rng.standard_normal(32)
    w, info = _solve(prob, kappa=0.0002, gamma=50.0, cap=0.05, gross_cap=1.0)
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
    prob = {
        "mu": mu_v,
        "held": np.zeros(n),
        "d": np.full(n, 1e-6),
        "B": np.zeros((n, 1)),
        "L": np.zeros((1, 1)),
        "beta": beta_v,
    }
    w, info = _solve(prob, kappa=0.0, gamma=1.0, cap=cap, gross_cap=gross_cap)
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
