"""SciPy reference solution of the allocator's problem, shared by the allocator tests."""
from __future__ import annotations

import numpy as np
from scipy.optimize import minimize


def solve_reference_scipy(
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
    # Equal betas repeat the dollar row, which SLSQP cannot handle
    if beta_neutral and beta is not None and not (dollar_neutral and np.ptp(beta) == 0.0):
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
