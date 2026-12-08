"""Exact convex cost-aware portfolio optimizer with duality-gap certification.

Solves, for actual drifted holdings ``h``, expected returns ``mu``, diagonal +
low-rank factor covariance ``Sigma = diag(d) + (B L)(B L)'``, linear one-way
trading costs ``kappa >= 0``, and optional quadratic impact ``c2 >= 0``:

    maximize   mu' w - (gamma / 2) * (w' diag(d) w + ||L' B' w||_2^2)
                     - kappa' |w - h| - (1 / 2) * sum_i c2_i (w_i - h_i)^2
    subject to 1' w = net_target          (if dollar_neutral)
               b' w = beta_target         (if beta_neutral)
               |w_i| <= cap_i
               ||w||_1 <= gross_cap       (embedded exactly in the convex dual)

Dualization
-----------
Introducing ``z = M' w`` (where ``M = B L``), linear equality multipliers
``nu`` for ``C' w = c_eq``, and a nonnegative Lagrange multiplier ``tau >= 0``
for the gross leverage cap ``||w||_1 <= gross_cap``, the inner maximization
over ``w_i in [-cap_i, cap_i]`` separates across stocks into a strictly concave
1D piecewise-quadratic problem with at most two kinks (``0`` and ``h_i``),
admitting an exact vectorized O(1) closed-form solution.

The convex dual ``g(lam, nu, tau)`` is minimized over ``R^r x R^p x R_+`` via
damped projected Newton with Armijo backtracking, active-set handling for
``tau >= 0``, and joint Newton polishing. A scale-safe duality-gap certificate
checks finiteness, box bounds, equality constraints, gross leverage cap, and
duality gap normalized by the economic objective scale (fixing the near-zero
primal fallback bug of the legacy solver).
"""
from __future__ import annotations

import numpy as np


def _as_vec(
    x: np.ndarray | float,
    name: str,
    n: int | None = None,
    *,
    broadcast: bool = False,
) -> np.ndarray:
    arr = np.asarray(x, dtype=np.float64)
    if broadcast and n is not None and arr.ndim == 0:
        arr = np.full(n, float(arr), dtype=np.float64)
    if arr.ndim != 1 or arr.size == 0 or (n is not None and arr.size != n):
        raise ValueError(f"{name} must be a 1D vector of length {n}")
    if not np.isfinite(arr).all():
        raise ValueError(f"{name} must be finite")
    return arr.copy()


def _build_equality_constraints(
    n: int,
    movable: np.ndarray,
    cap: np.ndarray,
    beta: np.ndarray | None,
    *,
    dollar_neutral: bool,
    net_target: float,
    beta_neutral: bool,
    beta_target: float,
) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Build normalized, full-rank equality matrix ``C (n, p)`` and targets ``c_eq (p,)``.

    Automatically detects collinearity (e.g., when all stocks have identical
    beta = 1.0) and drops the redundant row after verifying target consistency.
    """
    cols: list[np.ndarray] = []
    targets: list[float] = []
    names: list[str] = []

    if dollar_neutral:
        ones = np.ones(n, dtype=np.float64)
        ones[~movable] = 0.0
        max_att = float(np.sum(cap[movable]))
        if abs(net_target) > max_att * (1.0 + 1e-12):
            raise ValueError("net_target exceeds attainable gross range sum(cap)")
        cols.append(ones)
        targets.append(float(net_target))
        names.append("dollar")

    if beta_neutral and beta is not None:
        b = beta.copy()
        b[~movable] = 0.0
        bscale = float(np.max(np.abs(b[movable]))) if np.any(movable) else 0.0
        if bscale > 1e-15:
            bn = b / bscale
            ct = float(beta_target) / bscale
            max_att_b = float(np.abs(bn) @ cap)
            if abs(ct) > max_att_b * (1.0 + 1e-12):
                raise ValueError("beta_target exceeds attainable range sum(|b_i| cap_i)")
            # Orthogonalize beta constraint against dollar constraint for O(1) conditioning
            if cols:
                u = cols[0]
                uu = float(u @ u)
                alpha = float((u @ bn) / uu) if uu > 0.0 else 0.0
                perp = bn - alpha * u
                perp[~movable] = 0.0
                rel_perp = float(np.linalg.norm(perp)) / max(float(np.linalg.norm(bn)), 1e-15)
                if rel_perp <= 1e-6:
                    # Betas are numerically constant across movable stocks -> redundant with 1'w
                    if abs(alpha * targets[0] - ct) > 1e-5 * max(1.0, abs(ct)):
                        raise ValueError(
                            "infeasible constraints: betas are constant across stocks "
                            "and beta_target conflicts with net_target"
                        )
                else:
                    pscale = float(np.max(np.abs(perp[movable])))
                    cols.append(perp / pscale)
                    targets.append((ct - alpha * targets[0]) / pscale)
                    names.append("beta")
            else:
                cols.append(bn)
                targets.append(ct)
                names.append("beta")
        elif abs(beta_target) > 1e-12:
            raise ValueError("nonzero beta_target is infeasible with zero movable betas")

    if not cols:
        return np.zeros((n, 0), dtype=np.float64), np.zeros(0, dtype=np.float64), []

    C = np.column_stack(cols)
    c_eq = np.asarray(targets, dtype=np.float64)
    return C, c_eq, names


def _solve_1d_primal(
    s: np.ndarray,
    h: np.ndarray,
    diag: np.ndarray,
    kappa: np.ndarray,
    tau: float,
    cap: np.ndarray,
    movable: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Exact O(N) vectorized maximizer of
        ``s_i w_i - 0.5 * diag_i * w_i^2 - kappa_i |w_i - h_i| - tau |w_i|``
    subject to ``|w_i| <= cap_i``, where ``diag_i > 0, kappa_i >= 0, tau >= 0``.

    Returns
    -------
    wc : (N,)
        Optimal constrained weights.
    inner : (N,) bool
        Mask of stocks strictly in the smooth interior (nonzero derivative wrt ``s`` & ``tau``).
    """
    a = np.minimum(0.0, h)
    b = np.maximum(0.0, h)
    inv_d = 1.0 / diag

    w_hi = (s - kappa - tau) * inv_d
    w_lo = (s + kappa + tau) * inv_d
    sigma_h = np.sign(h)  # +1 if h > 0, -1 if h < 0, 0 if h == 0
    w_mid = (s + sigma_h * (kappa - tau)) * inv_d

    in_hi = w_hi > b
    in_lo = (~in_hi) & (w_lo < a)
    in_mid = (~in_hi) & (~in_lo) & (w_mid > a) & (w_mid < b)

    # Global unconstrained maximizer across R
    w_mid_clamped = np.clip(w_mid, a, b)
    w_raw = np.where(in_hi, w_hi, np.where(in_lo, w_lo, w_mid_clamped))

    # Strict concavity on R => box-constrained maximizer is exact clip
    wc = np.clip(w_raw, -cap, cap)
    wc = np.where(movable, wc, 0.0)
    inner = (in_hi | in_lo | in_mid) & (np.abs(wc) < cap) & movable
    return wc, inner


def allocate_portfolio(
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
    warm: dict | None = None,
    max_iter: int = 120,
    tol: float = 1e-11,
    info: dict | None = None,
    _fallback: bool = False,
) -> np.ndarray:
    """Solve the exact convex factor-risk + L1/L2 cost + gross-cap portfolio QP.

    Parameters
    ----------
    mu : (N,)
        Expected returns.
    held : (N,)
        Actual drifted holdings prior to trading.
    d : (N,)
        Strictly positive specific variances.
    B : (N, K)
        Factor loading matrix.
    L : (K, r)
        Factor covariance square-root (``F = L L'``).
    beta : (N,) or None
        Asset betas for the neutrality constraint (optional if ``beta_neutral=False``).
    kappa : (N,) or scalar
        Nonnegative linear one-way transaction cost penalty (e.g. ``costs / cost_horizon``).
    gamma : float
        Positive risk aversion.
    cap : (N,) or scalar
        Nonnegative per-asset absolute weight cap.
    gross_cap : float or None
        Maximum L1 gross leverage ``sum(|w_i|) <= gross_cap`` embedded directly in the dual.
    quad_impact : (N,) or scalar
        Nonnegative quadratic market impact coefficient ``c2`` (``0.5 * c2 * (w - h)^2``).
    dollar_neutral, net_target : bool, float
        Optional dollar neutrality constraint ``1' w = net_target``.
    beta_neutral, beta_target : bool, float
        Optional beta neutrality constraint ``b' w = beta_target``.
    warm : dict or None
        Optional mutable dict for warm-starting dual variables across steps.
    max_iter, tol : int, float
        Maximum projected-Newton iterations and convergence tolerance.
    info : dict or None
        If provided, populated with status, duality gap, residuals, and primal value.
    """
    mu_v = _as_vec(mu, "mu")
    n = mu_v.size
    h_v = _as_vec(held, "held", n)
    d_v = _as_vec(d, "d", n)
    k_v = _as_vec(kappa, "kappa", n, broadcast=True)
    c2_v = _as_vec(quad_impact, "quad_impact", n, broadcast=True)
    cap_v = _as_vec(cap, "cap", n, broadcast=True)
    beta_v = _as_vec(beta, "beta", n) if beta is not None else None

    B_m = np.asarray(B, dtype=np.float64)
    L_m = np.asarray(L, dtype=np.float64)
    if B_m.ndim != 2 or B_m.shape[0] != n or L_m.ndim != 2 or L_m.shape[0] != B_m.shape[1]:
        raise ValueError("B must be (n, k) and L must be (k, r)")
    if not (np.isfinite(B_m).all() and np.isfinite(L_m).all()):
        raise ValueError("B and L must be finite")

    gamma = float(gamma)
    if not np.isfinite(gamma) or gamma <= 0.0:
        raise ValueError("gamma must be positive and finite")
    if np.any(d_v <= 0.0):
        raise ValueError("specific variances must be strictly positive")
    if np.any(k_v < 0.0) or np.any(c2_v < 0.0) or np.any(cap_v < 0.0):
        raise ValueError("kappa, quad_impact, and cap must be nonnegative")

    movable = cap_v > 0.0
    if not np.any(movable):
        bad_dollar = dollar_neutral and abs(net_target) > 1e-12
        bad_beta = beta_neutral and abs(beta_target) > 1e-12
        if bad_dollar or bad_beta:
            raise ValueError("nonzero equality target infeasible when all caps are zero")
        w0 = np.zeros(n, dtype=np.float64)
        if info is not None:
            info.update(
                status="ok",
                gap=0.0,
                factor_residual=0.0,
                eq_residual=0.0,
                gross=0.0,
                gross_excess=0.0,
                primal=float(-k_v @ np.abs(h_v) - 0.5 * (c2_v * h_v) @ h_v),
                iterations=0,
            )
        return w0

    use_gross = gross_cap is not None
    G = float(gross_cap) if use_gross else float("inf")
    if use_gross:
        if not np.isfinite(G) or G < 0.0:
            raise ValueError("gross_cap must be finite and nonnegative")
        if dollar_neutral and abs(net_target) > G * (1.0 + 1e-12):
            raise ValueError("net_target exceeds gross_cap")
        # If box caps already force ||w||_1 <= G, no gross constraint is needed.
        if float(np.sum(cap_v)) <= G * (1.0 - 1e-12):
            use_gross = False

    C, c_eq, eq_names = _build_equality_constraints(
        n,
        movable,
        cap_v,
        beta_v,
        dollar_neutral=dollar_neutral,
        net_target=net_target,
        beta_neutral=beta_neutral,
        beta_target=beta_target,
    )
    p = C.shape[1]

    M = B_m @ L_m
    # Drop identically zero factor columns to keep dual well-conditioned
    if M.shape[1] > 0:
        col_norms = np.linalg.norm(M, axis=0)
        keep = col_norms > 1e-15
        M = M[:, keep]
    r = M.shape[1]

    # Fold quadratic impact into diagonal curvature & linear score
    diag = gamma * d_v + c2_v
    mu_eff = mu_v + c2_v * h_v
    c2_const = -0.5 * float((c2_v * h_v) @ h_v)

    A_eq = np.hstack([M, C]) if (r + p) > 0 else np.zeros((n, 0), dtype=np.float64)
    A_eq[~movable] = 0.0
    m_lin = r + p
    m_tot = m_lin + (1 if use_gross else 0)
    tau_idx = m_lin

    eq_scale = max(float(np.max(np.abs(C).T @ cap_v)) if p > 0 else 1.0, 1.0)
    eq_tol = max(1e-13 * eq_scale, 1e-14)
    gross_tol = max(1e-11 * max(G, 1.0), 1e-12) if use_gross else float("inf")

    if m_tot == 0:
        w, _ = _solve_1d_primal(mu_eff, h_v, diag, k_v, 0.0, cap_v, movable)
        primal_val = float(
            mu_v @ w - 0.5 * gamma * float((d_v * w) @ w)
            - k_v @ np.abs(w - h_v) - 0.5 * float((c2_v * (w - h_v)) @ (w - h_v))
        )
        if info is not None:
            info.update(
                status="ok",
                gap=0.0,
                factor_residual=0.0,
                eq_residual=0.0,
                gross=float(np.abs(w).sum()),
                gross_excess=0.0,
                primal=primal_val,
                iterations=0,
            )
        return w

    def primal_from_theta(theta: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        s = mu_eff - (A_eq @ theta[:m_lin] if m_lin > 0 else 0.0)
        tau = float(theta[tau_idx]) if use_gross else 0.0
        w, inner = _solve_1d_primal(s, h_v, diag, k_v, tau, cap_v, movable)
        return w, s, inner

    def dual_value(theta: np.ndarray, w: np.ndarray, s: np.ndarray) -> float:
        tau = float(theta[tau_idx]) if use_gross else 0.0
        phi = (
            float(s @ w)
            - 0.5 * float((diag * w) @ w)
            - float(k_v @ np.abs(w - h_v))
            - tau * float(np.abs(w).sum())
            + c2_const
        )
        val = phi
        if r > 0:
            lam = theta[:r]
            val += float(lam @ lam) / (2.0 * gamma)
        if p > 0:
            val += float(theta[r:m_lin] @ c_eq)
        if use_gross:
            val += tau * G
        return val

    def dual_grad(theta: np.ndarray, w: np.ndarray) -> np.ndarray:
        g = np.empty(m_tot, dtype=np.float64)
        if m_lin > 0:
            g[:m_lin] = -(A_eq.T @ w)
        if r > 0:
            g[:r] += theta[:r] / gamma
        if p > 0:
            g[r:m_lin] += c_eq
        if use_gross:
            g[tau_idx] = G - float(np.abs(w).sum())
        return g

    def project_theta(theta: np.ndarray) -> np.ndarray:
        if use_gross and theta[tau_idx] < 0.0:
            theta = theta.copy()
            theta[tau_idx] = 0.0
        return theta

    # Precompute reference full-interior diagonal curvature for LM stabilization on kink stalls
    inv_diag_all = np.where(movable, 1.0 / diag, 0.0)
    full_H_diag = np.zeros(m_tot, dtype=np.float64)
    if m_lin > 0:
        full_H_diag[:m_lin] = np.sum((A_eq * A_eq) * inv_diag_all[:, None], axis=0)
    if r > 0:
        full_H_diag[:r] += 1.0 / gamma
    if use_gross:
        full_H_diag[tau_idx] = float(np.sum(inv_diag_all))
    full_H_diag = np.maximum(full_H_diag, 1e-12)

    def solve_pass(theta_init: np.ndarray, iters: int) -> tuple[np.ndarray, np.ndarray, int]:
        theta = project_theta(theta_init.copy())
        w, s, inner = primal_from_theta(theta)
        val = dual_value(theta, w, s)
        n_it = 0

        for it in range(1, iters + 1):
            n_it = it
            g = dual_grad(theta, w)

            # Projected gradient optimality check (KKT for tau >= 0)
            fac_limit = tol * (1.0 + float(np.max(np.abs(theta[:r]))) / gamma) if r > 0 else 0.0
            fac_ok = (r == 0) or (float(np.max(np.abs(g[:r]))) <= fac_limit)
            eq_ok = (p == 0) or (float(np.max(np.abs(g[r:m_lin]))) <= eq_tol)
            if use_gross:
                tau = theta[tau_idx]
                # KKT: g_tau = G - ||w||_1 >= -gross_tol; if tau > 0 then |g_tau| <= gross_tol
                gross_ok = (g[tau_idx] >= -gross_tol) and (
                    tau <= 1e-14 or abs(g[tau_idx]) <= gross_tol
                )
            else:
                gross_ok = True

            if fac_ok and eq_ok and gross_ok:
                break

            # Active set for bound tau >= 0: freeze tau at 0 when tau == 0 and g[tau] >= 0
            tau_frozen = use_gross and (theta[tau_idx] <= 0.0) and (g[tau_idx] >= 0.0)
            active_dim = m_lin if tau_frozen else m_tot

            # Build generalized Hessian on active coordinates
            if np.any(inner):
                inv_di = 1.0 / diag[inner]
                if active_dim == m_lin:
                    Ai = A_eq[inner]
                else:
                    # Active tau column: sign(w_i) on inner set (d(w_i)/d(tau) = -sign(w_i)/diag_i)
                    Ai = (
                        np.column_stack([A_eq[inner], np.sign(w[inner])])
                        if m_lin > 0
                        else np.sign(w[inner])[:, None]
                    )
                H = Ai.T @ (Ai * inv_di[:, None])
            else:
                H = np.zeros((active_dim, active_dim), dtype=np.float64)

            if r > 0:
                H[np.arange(r), np.arange(r)] += 1.0 / gamma

            # Scale-aware Levenberg-Marquardt stabilization (prevents 1e23 jump when inner is empty)
            h_diag = np.diag(H)
            lm_floor = np.where(
                h_diag < 1e-10 * full_H_diag[:active_dim],
                1e-3 * full_H_diag[:active_dim],
                1e-11 * np.maximum(h_diag, full_H_diag[:active_dim]),
            )
            H[np.diag_indices(active_dim)] += lm_floor

            g_act = g[:active_dim]
            try:
                step_act = -np.linalg.solve(H, g_act)
            except np.linalg.LinAlgError:
                step_act = -g_act

            step = np.zeros(m_tot, dtype=np.float64)
            step[:active_dim] = step_act

            # Ensure descent direction in projected space
            if use_gross and not tau_frozen and theta[tau_idx] <= 0.0 and step[tau_idx] < 0.0:
                step[tau_idx] = 0.0
            slope = float(g @ step)
            if not np.isfinite(slope) or slope >= -1e-30:
                # Fall back to projected steepest descent
                step = -g
                if use_gross and theta[tau_idx] <= 0.0 and step[tau_idx] < 0.0:
                    step[tau_idx] = 0.0
                slope = float(g @ step)
                if slope >= 0.0:
                    break

            # When all stocks sit on kinks (inner empty), scale initial trial step to cross a kink
            if not np.any(inner) and m_lin > 0:
                ds = np.abs(A_eq @ step[:m_lin])
                margin = np.maximum(k_v - np.abs(s - diag * h_v), 0.0)
                valid_m = movable & (ds > 1e-15)
                if np.any(valid_m):
                    kink_alpha = float(np.min(margin[valid_m] / ds[valid_m]))
                    if kink_alpha > 0.0 and np.isfinite(kink_alpha):
                        # Jump cleanly past the nearest kink if default step undershoots
                        if kink_alpha > 1.0:
                            step = step * (1.25 * kink_alpha)
                            slope = float(g @ step)

            # Projected Armijo backtracking line search
            t_step = 1.0
            accepted = False
            for _ in range(55):
                cand = project_theta(theta + t_step * step)
                wc, sc, ic = primal_from_theta(cand)
                vc = dual_value(cand, wc, sc)
                actual_dir = cand - theta
                dir_deriv = float(g @ actual_dir)
                armijo_rhs = val + 1e-4 * min(dir_deriv, 0.0) + 1e-15 * max(abs(val), 1.0)
                if np.isfinite(vc) and vc <= armijo_rhs:
                    theta, w, s, inner, val = cand, wc, sc, ic, vc
                    accepted = True
                    break
                t_step *= 0.5
            if not accepted:
                # Try scaled projected steepest-descent steps to escape sharp kinks
                sd = -g
                if use_gross and theta[tau_idx] <= 0.0 and sd[tau_idx] < 0.0:
                    sd[tau_idx] = 0.0
                sd_norm = float(np.linalg.norm(sd))
                if sd_norm <= 0.0:
                    break
                sd = sd / sd_norm
                moved = False
                for alpha_sd in (1e-1, 1e-2, 1e-3, 1e-4, 1e-6, 1e-8, 1e-10):
                    cand = project_theta(theta + alpha_sd * sd)
                    wc, sc, ic = primal_from_theta(cand)
                    vc = dual_value(cand, wc, sc)
                    if np.isfinite(vc) and vc < val:
                        theta, w, s, inner, val = cand, wc, sc, ic, vc
                        moved = True
                        break
                if not moved:
                    break

        return w, theta, n_it

    def certify(w: np.ndarray, theta: np.ndarray) -> tuple[bool, dict]:
        s = mu_eff - (A_eq @ theta[:m_lin] if m_lin > 0 else 0.0)
        q = (M.T @ w - theta[:r] / gamma) if r > 0 else np.zeros(0, dtype=np.float64)
        eq_res = (C.T @ w - c_eq) if p > 0 else np.zeros(0, dtype=np.float64)
        gross = float(np.abs(w).sum())
        gross_excess = max(0.0, gross - G) if use_gross else 0.0
        tau = float(theta[tau_idx]) if use_gross else 0.0

        # Exact primal objective
        quad_spec = 0.5 * gamma * float((d_v * w) @ w)
        quad_fac = 0.5 * gamma * float((M.T @ w) @ (M.T @ w)) if r > 0 else 0.0
        l1_cost = float(k_v @ np.abs(w - h_v))
        l2_cost = 0.5 * float((c2_v * (w - h_v)) @ (w - h_v))
        lin_ret = float(mu_v @ w)
        primal_val = lin_ret - quad_spec - quad_fac - l1_cost - l2_cost

        # Exact analytical duality gap D(theta) - P(w)
        fac_gap = 0.5 * gamma * float(q @ q) if r > 0 else 0.0
        eq_gap = -float(theta[r:m_lin] @ eq_res) if p > 0 else 0.0
        gross_gap = tau * (G - gross) if use_gross else 0.0
        gap = fac_gap + eq_gap + gross_gap
        dual_val = dual_value(theta, w, s)

        # Scale-safe denominator: never collapses when primal_val crosses 0!
        scale_ref = max(
            abs(primal_val),
            abs(dual_val),
            abs(lin_ret) + quad_spec + quad_fac + l1_cost + l2_cost,
            1e-4,
        )
        max_eq = float(np.max(np.abs(eq_res))) if p > 0 else 0.0
        max_fac = float(np.max(np.abs(q))) if r > 0 else 0.0

        gap_tol = max(1e-8 * scale_ref, 1e-10)
        ok = (
            bool(np.isfinite(w).all())
            and bool(np.all(np.abs(w) <= cap_v * (1.0 + 1e-12) + 1e-15))
            and max_eq <= max(1e-8 * eq_scale, 1e-10)
            and gross_excess <= max(1e-7 * max(G, 1.0), 1e-9)
            and fac_gap <= gap_tol
            and abs(gap) <= gap_tol
        )
        cert = {
            "gap": gap,
            "factor_residual": max_fac,
            "eq_residual": max_eq,
            "gross": gross,
            "gross_excess": gross_excess,
            "primal": primal_val,
            "dual": dual_val,
            "tau_gross": tau,
            "eq_names": eq_names,
        }
        return ok, cert

    # Warm start if dimensions match
    theta0 = np.zeros(m_tot, dtype=np.float64)
    if (
        warm is not None
        and isinstance(warm.get("theta"), np.ndarray)
        and warm["theta"].shape == (m_tot,)
        and np.isfinite(warm["theta"]).all()
    ):
        theta0 = project_theta(warm["theta"].copy())

    w, theta, iters = solve_pass(theta0, max_iter)
    ok, cert = certify(w, theta)
    status = "ok"

    if not ok:
        # Recovery pass: continue from current dual iterate
        w, theta, it2 = solve_pass(theta, max_iter)
        iters += it2
        ok, cert = certify(w, theta)
        status = "ok_after_recovery"

    if not ok:
        # Cold restart with extra budget
        w, theta, it3 = solve_pass(np.zeros(m_tot, dtype=np.float64), 2 * max_iter)
        iters += it3
        ok, cert = certify(w, theta)
        status = "ok_after_cold_restart"

    if not ok:
        if _fallback:
            raise RuntimeError(
                f"allocator failed to certify solution (gap={cert['gap']:.3e}, "
                f"eq={cert['eq_residual']:.3e}, gross_ex={cert['gross_excess']:.3e})"
            )
        # Certified matched-diagonal fallback (preserves caps, neutrality, and gross cap)
        sub_info: dict = {}
        d_matched = d_v + np.sum(M * M, axis=1)
        w = allocate_portfolio(
            mu_v,
            h_v,
            d_matched,
            B_m,
            np.zeros((B_m.shape[1], 0), dtype=np.float64),
            beta_v,
            k_v,
            gamma,
            cap_v,
            gross_cap=gross_cap,
            quad_impact=c2_v,
            dollar_neutral=dollar_neutral,
            net_target=net_target,
            beta_neutral=beta_neutral,
            beta_target=beta_target,
            warm=None,
            max_iter=max_iter,
            tol=tol,
            info=sub_info,
            _fallback=True,
        )
        if info is not None:
            info.update(
                sub_info,
                status="fallback_diagonal",
                iterations=iters + sub_info.get("iterations", 0),
            )
        if warm is not None:
            warm.pop("theta", None)
        return w

    if info is not None:
        info.update(cert, status=status, iterations=iters)
    if warm is not None:
        warm["theta"] = theta.copy()
    return w
