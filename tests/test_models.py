"""Model equivariance, warmup safety, null control, signal recovery, and config fidelity tests."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from premia_lab import PremiaConfig, PremiaPolicy
from premia_lab.transforms import (
    compute_causal_betas,
    vasicek_shrink_beta,
    window_ols_beta_and_var,
)


def _simulate_panel(
    T: int,
    N: int,
    K: int,
    seed: int,
    *,
    true_premia: np.ndarray | None = None,
    phi_x: float = 0.90,
    idio_vol: float = 0.014,
    resid_ar1: float = 0.0,
    vol_burst: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Generate a synthetic cross-sectional equity panel with known DGP."""
    rng = np.random.default_rng(seed)
    X = np.empty((T, N, K), dtype=np.float64)
    X[0] = rng.standard_normal((N, K))
    innov_scale = float(np.sqrt(max(1.0 - phi_x * phi_x, 0.0)))
    for t in range(1, T):
        X[t] = phi_x * X[t - 1] + innov_scale * rng.standard_normal((N, K))

    mkt = rng.normal(0.0003, 0.011, size=T)
    true_beta = 1.0 + 0.35 * rng.standard_normal(N)
    prem = np.zeros(K, dtype=np.float64) if true_premia is None else np.asarray(true_premia)

    R = np.empty((T, N), dtype=np.float64)
    R[0] = true_beta * mkt[0] + rng.normal(0.0, idio_vol, size=N)
    u_prev = np.zeros(N, dtype=np.float64)
    for t in range(1, T):
        mult = 2.4 if (vol_burst and (t % 120) >= 85) else 1.0
        u_t = resid_ar1 * u_prev + mult * rng.normal(0.0, idio_vol, size=N)
        u_prev = u_t
        R[t] = true_beta * mkt[t] + X[t - 1] @ prem + u_t
    return R, X, true_beta


@pytest.mark.parametrize("scale", [0.05, 1.0, 20.0])
def test_qlike_volatility_fit_converges_to_its_gradient_tolerance(scale: float) -> None:
    """The fit must stop because its gradient is small, not because the line search gave up.

    Near the optimum the predicted decrease falls below the rounding error of the loss, so an
    exact sufficient-decrease test rejects good Newton steps. Failure modes covered: stopping at
    a gradient far above ``tol``, for small, unit and large variance ratios, on short and long
    samples, with nearly collinear regressors.
    """
    from premia_lab.risk import _fit_qlike_har

    ridge = 0.5
    worst = 0.0
    for seed in range(40):
        rng = np.random.default_rng(seed)
        n = 30 if seed % 2 else 1500
        common = rng.normal(0.0, 0.4, (n, 1))
        X = common + rng.normal(0.0, 1e-3 if seed % 4 < 2 else 0.2, (n, 3))
        y = scale * np.exp(0.3 * common[:, 0]) * rng.chisquare(5, n) / 5.0
        w = _fit_qlike_har(X, y, ridge=ridge)

        Z = np.column_stack([np.ones(n), X])
        ratio = np.clip(y, 1e-6, 50.0) * np.exp(-(Z @ w))
        grad = Z.T @ (1.0 - ratio) / n + ridge * np.r_[0.0, w[1:]]
        worst = max(worst, float(np.max(np.abs(grad))))
    assert worst < 2e-10


@pytest.mark.parametrize(
    "preset",
    ["baseline_ols", "premia_v2_full", "premia_v2_with_residuals", "premia_v2_quadratic"],
)
def test_stock_permutation_equivariance(preset: str) -> None:
    """Permuting stock indices must permute forecasts and weights identically: P w(X) == w(P X)."""
    T, N, K = 180, 24, 5
    prem = np.array([0.0010, -0.0007, 0.0005, 0.0, -0.0004])
    R, X, _ = _simulate_panel(T, N, K, seed=701, true_premia=prem, resid_ar1=-0.12, vol_burst=True)
    # Inject a few NaNs to verify equivariance holds under missing data too
    R[12, 3] = np.nan
    X[20, 7, 2] = np.nan

    rng = np.random.default_rng(702)
    perm = rng.permutation(N)
    R_p = R[:, perm]
    X_p = X[:, perm, :]

    costs = rng.uniform(0.0003, 0.0008, size=N)
    held = rng.normal(0.0, 0.01, size=N)
    held -= held.mean()

    p1 = PremiaPolicy.from_preset(preset)
    p2 = PremiaPolicy.from_preset(preset)
    f1 = p1.forecast(R, X)
    f2 = p2.forecast(R_p, X_p)

    assert float(np.max(np.abs(f2.expected_returns - f1.expected_returns[:, perm]))) < 1e-11
    assert float(np.max(np.abs(f2.betas - f1.betas[:, perm]))) < 1e-11
    # specific_var = base variance * fitted volatility multiplier
    scale1 = f1.diagnostics["vol_scale_common"][:, None]
    scale2 = f2.diagnostics["vol_scale_common"][:, None]
    base1, base2 = f1.specific_var / scale1, f2.specific_var / scale2
    assert float(np.max(np.abs(base2 - base1[:, perm]))) < 1e-14
    assert float(np.max(np.abs(scale2 / scale1 - 1.0))) < 1e-11
    assert float(np.max(np.abs(f2.premia - f1.premia))) < 1e-11

    # Factor covariance F = L L' is stock-permutation invariant
    L1 = f1.factor_cov_roots[-1]
    L2 = f2.factor_cov_roots[-1]
    assert float(np.max(np.abs(L2 @ L2.T - L1 @ L1.T))) < 1e-11

    step = 165
    w1 = p1.rebalance(step, f1, R[:step], X[:step], held, costs)
    permuted_args = (R_p[:step], X_p[:step], held[perm], costs[perm])

    # The allocator itself is equivariant to machine precision on exactly permuted forecasts
    by_stock = ("expected_returns", "betas", "raw_betas", "specific_var", "residual_alpha")
    f1_p = replace(f1, **{name: getattr(f1, name)[:, perm] for name in by_stock})
    p1.reset()  # solve from scratch, not from the first solve's warm start
    w_exact = p1.rebalance(step, f1_p, *permuted_args)
    assert float(np.max(np.abs(w_exact - w1[perm]))) < 1e-14

    # End to end, 1 / (gamma * d) ~ 100 amplifies the forecasts' own summation-order rounding
    w2 = p2.rebalance(step, f2, *permuted_args)
    assert float(np.max(np.abs(w2 - w1[perm]))) < 1e-9


@pytest.mark.parametrize("T", [1, 2])
@pytest.mark.parametrize("K", [1, 4])
@pytest.mark.parametrize(
    "preset",
    ["baseline_ols", "premia_v2_base", "premia_v2_full", "premia_v2_with_residuals"],
)
def test_warmup_safety_T1_and_T2(T: int, K: int, preset: str) -> None:
    """T=1 and T=2 must produce strictly finite forecasts and valid rebalance weights (no 0/0)."""
    N = 12
    R, X, _ = _simulate_panel(T, N, K, seed=801 + T + K)
    policy = PremiaPolicy.from_preset(preset)

    f = policy.forecast(R, X)
    assert f.expected_returns.shape == (T, N)
    assert np.isfinite(f.expected_returns).all()
    assert np.isfinite(f.betas).all()
    assert np.isfinite(f.specific_var).all() and np.all(f.specific_var > 0.0)
    assert np.isfinite(f.factor_cov_roots).all()

    # Live next-day rebalance from T=1 or T=2 observations
    f_next = policy.forecast_next(R, X)
    w = policy.rebalance(T, f_next, R, X, np.zeros(N), np.full(N, 0.0005))
    assert w.shape == (N,)
    assert np.isfinite(w).all()
    assert policy.last_allocator_info["status"] == "ok"
    assert abs(float(np.sum(w))) < 1e-10
    assert float(np.sum(np.abs(w))) <= policy.config.gross_cap + 1e-10


def test_pure_null_control_eb_suppresses_leverage_and_turnover() -> None:
    """On pure zero-signal noise, EB premia_v2_full dramatically cuts gross exposure & turnover."""
    T, N, K = 260, 28, 6
    # Pure white-noise returns completely independent of persistent AR(1) characteristics
    R, X, _ = _simulate_panel(
        T, N, K, seed=901, true_premia=np.zeros(K), phi_x=0.92, idio_vol=0.016
    )
    costs = np.full(N, 0.0005, dtype=np.float64)

    def eval_preset(name: str) -> tuple[float, float]:
        policy = PremiaPolicy.from_preset(name)
        bundle = policy.forecast(R, X)
        held = np.zeros(N, dtype=np.float64)
        gross_list = []
        turn_list = []
        for s in range(160, T - 1):
            w = policy.rebalance(s, bundle, R[:s], X[:s], held, costs)
            gross_list.append(float(np.sum(np.abs(w))))
            turn_list.append(float(np.sum(np.abs(w - held))))
            g = float(w @ R[s])
            held = w * (1.0 + R[s]) / (1.0 + g)
        return float(np.mean(gross_list)), float(np.mean(turn_list))

    gross_ols, turn_ols = eval_preset("baseline_ols")
    gross_base, turn_base = eval_preset("premia_v2_base")
    gross_full, turn_full = eval_preset("premia_v2_full")

    # Empirical Bayes + GP decay weighting must suppress noise trading dramatically
    assert gross_full < 0.25 * gross_ols, f"gross_full={gross_full:.4f} vs ols={gross_ols:.4f}"
    assert gross_full < 0.25 * gross_base, f"gross_full={gross_full:.4f} vs base={gross_base:.4f}"
    assert turn_full < 0.20 * turn_ols, f"turn_full={turn_full:.4f} vs ols={turn_ols:.4f}"
    assert turn_full < 0.20 * turn_base, f"turn_full={turn_full:.4f} vs base={turn_base:.4f}"


def test_known_signal_recovery_ic_and_net_sharpe() -> None:
    """PremiaPolicy achieves strong positive IC and net Sharpe on a clean linear-factor DGP."""
    T, N, K = 360, 40, 5
    true_premia = np.array([0.0014, -0.0011, 0.0009, 0.0, 0.0007])
    R, X, _ = _simulate_panel(
        T, N, K, seed=1001, true_premia=true_premia, phi_x=0.92, idio_vol=0.014
    )
    costs = np.full(N, 0.0005, dtype=np.float64)

    policy = PremiaPolicy.from_preset("premia_v2_full")
    bundle = policy.forecast(R, X)

    ics = []
    net_rets = []
    held = np.zeros(N, dtype=np.float64)
    for s in range(180, T - 1):
        pred = bundle.expected_returns[s]
        realized = R[s]
        if float(np.std(pred)) > 1e-12:
            ics.append(float(np.corrcoef(pred, realized)[0, 1]))
        w = policy.rebalance(s, bundle, R[:s], X[:s], held, costs)
        gross = float(w @ R[s])
        fee = float(costs @ np.abs(w - held))
        net_rets.append(gross - fee)
        held = w * (1.0 + R[s]) / (1.0 + gross)

    mean_ic = float(np.mean(ics))
    net_arr = np.asarray(net_rets)
    net_sharpe = float(np.sqrt(252.0) * np.mean(net_arr) / np.std(net_arr))

    assert mean_ic > 0.08, f"Expected strong positive IC, got {mean_ic:.4f}"
    assert net_sharpe > 2.0, f"Expected strong positive net Sharpe, got {net_sharpe:.2f}"


def test_vasicek_beta_shrinkage_beats_ols_mse() -> None:
    """Vasicek (1973) EB shrinkage strictly reduces beta MSE vs raw OLS on noisy panels."""
    rng = np.random.default_rng(1101)
    N = 120
    win = 60
    mse_raw_list = []
    mse_vas_list = []

    for _ in range(25):
        true_beta = 1.0 + 0.30 * rng.standard_normal(N)
        mkt = rng.normal(0.0, 0.010, size=win)
        eps = rng.normal(0.0, 0.025, size=(win, N))
        R_win = np.outer(mkt, true_beta) + eps

        b_raw, v_raw = window_ols_beta_and_var(R_win, min_days=20)
        b_vas = vasicek_shrink_beta(b_raw, v_raw)

        mse_raw_list.append(float(np.mean((b_raw - true_beta) ** 2)))
        mse_vas_list.append(float(np.mean((b_vas - true_beta) ** 2)))

    mean_mse_raw = float(np.mean(mse_raw_list))
    mean_mse_vas = float(np.mean(mse_vas_list))
    assert mean_mse_vas < 0.70 * mean_mse_raw, (
        f"Vasicek MSE ({mean_mse_vas:.4f}) did not clearly beat OLS MSE ({mean_mse_raw:.4f})"
    )

    # Also verify compute_causal_betas applies Vasicek when beta_shrinkage=True
    cfg_on = PremiaConfig(beta_window=60, beta_min_days=20, beta_shrinkage=True)
    cfg_off = PremiaConfig(beta_window=60, beta_min_days=20, beta_shrinkage=False)
    R_long = np.outer(rng.normal(0.0, 0.010, size=100), true_beta) + rng.normal(
        0.0, 0.025, size=(100, N)
    )
    b_on, _, _ = compute_causal_betas(R_long, cfg_on)
    b_off, _, _ = compute_causal_betas(R_long, cfg_off)
    mse_on = float(np.mean((b_on[-1] - true_beta) ** 2))
    mse_off = float(np.mean((b_off[-1] - true_beta) ** 2))
    assert mse_on < mse_off


def test_config_fidelity_no_dead_or_ignored_keys() -> None:
    """Toggling each key PremiaConfig field must genuinely change policy outputs."""
    T, N, K = 230, 26, 4
    true_premia = np.array([0.0012, -0.0009, 0.0006, 0.0])
    R, X, _ = _simulate_panel(
        T, N, K, seed=1201, true_premia=true_premia, phi_x=0.88, resid_ar1=-0.20, vol_burst=True
    )
    costs = np.full(N, 0.0005, dtype=np.float64)
    held = np.zeros(N, dtype=np.float64)
    step = T - 1

    base_cfg = PremiaConfig(
        beta_window=60,
        min_training_days=80,
        residual_min_days=80,
        beta_shrinkage=True,
        eb_shrinkage=True,
        conditional_vol_scaling=True,
        use_residual_alpha=False,
        include_quadratic=False,
        gross_cap=2.0,
        beta_target=0.0,
        target_vol=None,
    )
    base_pol = PremiaPolicy(base_cfg)
    base_f = base_pol.forecast(R, X)
    base_w = base_pol.rebalance(step, base_f, R[:step], X[:step], held, costs)

    # 1. beta_shrinkage
    f_nobeta = PremiaPolicy(base_cfg.with_overrides(beta_shrinkage=False)).forecast(R, X)
    assert float(np.max(np.abs(f_nobeta.betas[-1] - base_f.betas[-1]))) > 1e-3

    # 2. eb_shrinkage
    f_noeb = PremiaPolicy(base_cfg.with_overrides(eb_shrinkage=False)).forecast(R, X)
    assert float(np.max(np.abs(f_noeb.premia[-1] - base_f.premia[-1]))) > 1e-6

    # 3. conditional_vol_scaling
    f_nocv = PremiaPolicy(base_cfg.with_overrides(conditional_vol_scaling=False)).forecast(R, X)
    assert float(np.max(np.abs(f_nocv.specific_var[-1] - base_f.specific_var[-1]))) > 1e-7
    L0 = base_f.factor_cov_roots[-1]
    L1 = f_nocv.factor_cov_roots[-1]
    assert float(np.max(np.abs(L1 @ L1.T - L0 @ L0.T))) > 1e-9

    # 4. use_residual_alpha
    f_res = PremiaPolicy(base_cfg.with_overrides(use_residual_alpha=True)).forecast(R, X)
    assert float(np.max(np.abs(f_res.residual_alpha[-1]))) > 1e-6
    assert float(np.max(np.abs(f_res.expected_returns[-1] - base_f.expected_returns[-1]))) > 1e-6

    # 5. include_quadratic
    f_quad = PremiaPolicy(base_cfg.with_overrides(include_quadratic=True)).forecast(R, X)
    assert f_quad.premia.shape[1] == base_f.premia.shape[1] + K
    assert float(np.max(np.abs(f_quad.expected_returns[-1] - base_f.expected_returns[-1]))) > 1e-6

    # 6. gross_cap
    tight_gross = 0.25 * float(np.sum(np.abs(base_w)))
    assert tight_gross > 1e-4
    p_gc = PremiaPolicy(base_cfg.with_overrides(gross_cap=tight_gross))
    w_gc = p_gc.rebalance(step, base_f, R[:step], X[:step], held, costs)
    assert float(np.sum(np.abs(w_gc))) <= tight_gross + 1e-10
    assert float(np.max(np.abs(w_gc - base_w))) > 1e-3

    # 7. beta_target (feasible target within [-0.16, +0.16] for N=26, cap=0.05, 1'w=0)
    p_bt = PremiaPolicy(base_cfg.with_overrides(beta_target=0.08))
    w_bt = p_bt.rebalance(step, base_f, R[:step], X[:step], held, costs)
    assert abs(float(base_f.betas[step] @ w_bt) - 0.08) < 1e-10
    assert float(np.max(np.abs(w_bt - base_w))) > 1e-3

    # 8. decay_aware_blending
    p_nogp = PremiaPolicy(base_cfg.with_overrides(decay_aware_blending=False))
    w_nogp = p_nogp.rebalance(step, base_f, R[:step], X[:step], held, costs)
    assert float(np.max(np.abs(w_nogp - base_w))) > 1e-6

    # 9. cost_round_trip_mult & cost_horizon_min
    p_rt1 = PremiaPolicy(base_cfg.with_overrides(cost_round_trip_mult=1.0))
    w_rt1 = p_rt1.rebalance(step, base_f, R[:step], X[:step], held, costs)
    assert float(np.max(np.abs(w_rt1 - base_w))) > 1e-6

    # 10. held_positions sensitivity inside PremiaPolicy.rebalance
    h_alt = base_w * 0.5
    p_held = PremiaPolicy(base_cfg)
    w_held = p_held.rebalance(step, base_f, R[:step], X[:step], h_alt, costs * 4.0)
    assert float(np.sum(np.abs(w_held - base_w))) > 1e-4


def test_risk_zero_warmup_and_collinear_columns_no_debias_collapse() -> None:
    """All-zero / NaN / duplicate warmup columns must NOT poison E_noise or collapse F to 0.10x."""
    rng = np.random.default_rng(1301)
    T, N, K = 220, 40, 5
    X = np.empty((T, N, K), dtype=np.float64)
    X[0] = rng.standard_normal((N, K))
    for t in range(1, T):
        X[t] = 0.90 * X[t - 1] + np.sqrt(1.0 - 0.90**2) * rng.standard_normal((N, K))

    mkt = rng.normal(0.0003, 0.011, size=T)
    true_beta = 1.0 + 0.35 * rng.standard_normal(N)
    # Stochastic factor returns f_t ~ N(0, 0.006^2) so true factor covariance is strictly positive
    R = np.empty((T, N), dtype=np.float64)
    R[0] = true_beta * mkt[0] + rng.normal(0.0, 0.014, size=N)
    for t in range(1, T):
        f_t = rng.normal(0.0, 0.006, size=K)
        R[t] = true_beta * mkt[t] + X[t - 1] @ f_t + rng.normal(0.0, 0.014, size=N)

    # Inject realistic staggered warmup zeros/NaNs AND temporary collinearity:
    # - All features NaN/zero during first 20 days (mimics 21d rolling indicators)
    # - Feature 3 all-zero for first 60 days (mimics 63d rolling indicators)
    # - Feature 1 duplicated onto feature 2 during days 20..45 (rank-deficient A)
    X[:20, :, :] = np.nan
    X[:60, :, 3] = 0.0
    X[20:45, :, 2] = X[20:45, :, 1]

    cfg_debias = PremiaConfig(
        beta_window=60,
        min_training_days=80,
        conditional_vol_scaling=False,
        estimation_error_debias=True,
    )
    cfg_raw = cfg_debias.with_overrides(estimation_error_debias=False)

    f_deb = PremiaPolicy(cfg_debias).forecast(R, X)
    f_raw = PremiaPolicy(cfg_raw).forecast(R, X)

    # Verify post-warmup factor covariance trace stays healthy (no 0.10x eigenvalue floor collapse)
    for t in (120, 170, T - 1):
        L_deb = f_deb.factor_cov_roots[t]
        L_raw = f_raw.factor_cov_roots[t]
        assert np.isfinite(L_deb).all()
        F_deb = L_deb @ L_deb.T
        F_raw = L_raw @ L_raw.T
        tr_ratio = float(np.trace(F_deb) / max(float(np.trace(F_raw)), 1e-30))
        # Must genuinely debias (< 1.0) without collapsing anywhere near the 0.10 floor
        assert 0.65 < tr_ratio <= 1.0 + 1e-9, (
            f"Factor cov trace ratio at t={t} collapsed or blew up: {tr_ratio:.4f}"
        )

    # Strict causality check on the staggered zero/NaN/collinear warmup panel
    cut = 140
    R_mut = R.copy()
    X_mut = X.copy()
    R_mut[cut:] = 9.9
    X_mut[cut:] = -7.7
    f_mut = PremiaPolicy(cfg_debias).forecast(R_mut, X_mut)
    diff_roots = f_mut.factor_cov_roots[: cut + 1] - f_deb.factor_cov_roots[: cut + 1]
    assert float(np.max(np.abs(diff_roots))) == 0.0


def test_gp_persistence_matched_cost_horizon_mechanics() -> None:
    """Faster-decaying signals yield shorter causal H_eff(t), matching exact GP formula."""
    T, N, K = 200, 30, 3
    true_premia = np.array([0.0018, -0.0014, 0.0012])
    R_fast, X_fast, _ = _simulate_panel(T, N, K, seed=1401, true_premia=true_premia, phi_x=0.55)
    R_slow, X_slow, _ = _simulate_panel(T, N, K, seed=1401, true_premia=true_premia, phi_x=0.96)
    costs = np.full(N, 0.0005, dtype=np.float64)
    held = np.zeros(N, dtype=np.float64)
    step = T - 1

    cfg = PremiaConfig(
        beta_window=60,
        min_training_days=80,
        decay_aware_blending=True,
        cost_horizon=20.0,
        cost_horizon_min=2.0,
        cost_round_trip_mult=2.0,
    )
    p_fast = PremiaPolicy(cfg)
    f_fast = p_fast.forecast(R_fast, X_fast)
    p_fast.rebalance(step, f_fast, R_fast[:step], X_fast[:step], held, costs)
    info_fast = dict(p_fast.last_allocator_info)

    p_slow = PremiaPolicy(cfg)
    f_slow = p_slow.forecast(R_slow, X_slow)
    p_slow.rebalance(step, f_slow, R_slow[:step], X_slow[:step], held, costs)
    info_slow = dict(p_slow.last_allocator_info)

    # Faster features must yield strictly lower causal phi_eff and shorter cost_horizon_eff
    assert info_fast["phi_eff"] < info_slow["phi_eff"] - 0.15
    assert info_fast["cost_horizon_eff"] < info_slow["cost_horizon_eff"]

    # Exact formula check on both regimes
    for inf in (info_fast, info_slow):
        h_expected = float(
            np.clip(
                1.0 / (cfg.cost_round_trip_mult * (1.0 - inf["phi_eff"])),
                cfg.cost_horizon_min,
                cfg.cost_horizon,
            )
        )
        assert abs(inf["cost_horizon_eff"] - h_expected) < 1e-12

    # When decay_aware_blending=False, cost_horizon_eff stays fixed at cfg.cost_horizon
    p_off = PremiaPolicy(cfg.with_overrides(decay_aware_blending=False))
    p_off.rebalance(step, f_fast, R_fast[:step], X_fast[:step], held, costs)
    assert p_off.last_allocator_info["cost_horizon_eff"] == cfg.cost_horizon
    assert np.isnan(p_off.last_allocator_info["phi_eff"])


def test_missing_returns_do_not_dilute_market_or_live_betas() -> None:
    """Unlisted (NaN) names must not shrink the market return or inflate the other betas."""
    rng = np.random.default_rng(1501)
    T, N = 200, 80
    mkt = rng.normal(0.0, 0.010, size=T)
    true_beta = 1.0 + 0.30 * rng.standard_normal(N)
    R = np.outer(mkt, true_beta) + rng.normal(0.0, 0.008, size=(T, N))
    live = slice(N // 2, N)
    R_missing = R.copy()
    R_missing[:, : N // 2] = np.nan  # half of the universe is not listed yet

    # Reference: the same live names observed alone, with nothing missing
    beta_ref, var_ref = window_ols_beta_and_var(R[:, live])
    beta, var = window_ols_beta_and_var(R_missing)
    assert np.allclose(beta[live], beta_ref, rtol=0.0, atol=1e-12)
    assert np.allclose(var[live], var_ref, rtol=0.0, atol=1e-12)

    cfg = PremiaConfig(beta_window=60, beta_shrinkage=False)
    betas_ref, _, market_ref = compute_causal_betas(R[:, live], cfg)
    betas, _, market = compute_causal_betas(R_missing, cfg)
    assert np.allclose(market, market_ref, rtol=0.0, atol=1e-15)
    assert np.allclose(betas[:, live], betas_ref, rtol=0.0, atol=1e-12)

    # A day with no observations at all stays finite
    R_missing[150] = np.nan
    betas_gap, _, market_gap = compute_causal_betas(R_missing, cfg)
    assert market_gap[150] == 0.0
    assert np.isfinite(betas_gap).all()
