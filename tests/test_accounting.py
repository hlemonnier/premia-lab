"""Exact close-to-close backtest accounting and institutional metrics verification tests."""
from __future__ import annotations

import warnings
from fractions import Fraction

import numpy as np
import pytest
from scipy import signal, stats

from premia_lab import PremiaPolicy
from premia_lab.backtest import run_backtest, slice_result
from premia_lab.metrics import (
    TRADING_DAYS,
    annualized_sharpe,
    deflated_sharpe_ratio,
    factor_regression_hac,
    lo_sharpe_stats,
    max_drawdown_stats,
    paired_sharpe_bootstrap,
    realized_beta_stats,
    summarize_backtest,
)


class _ScriptedPolicy:
    """Deterministic scripted 5-arg policy that records drifted holdings passed by backtest."""

    name = "scripted_golden"

    def __init__(
        self, targets_by_day: dict[int, np.ndarray], vols: dict[int, float] | None = None
    ) -> None:
        self._targets = targets_by_day
        self._vols = vols
        self.observed_drifted: dict[int, np.ndarray] = {}
        self.observed_costs: dict[int, np.ndarray] = {}

    def rebalance(
        self,
        held_positions: np.ndarray,
        expected_returns: np.ndarray | None,
        returns_history: np.ndarray,
        characteristics_history: np.ndarray,
        trading_costs: np.ndarray,
    ) -> np.ndarray:
        observed_day = returns_history.shape[0] - 1
        self.observed_drifted[observed_day] = held_positions.copy()
        self.observed_costs[observed_day] = trading_costs.copy()
        if self._vols is not None:
            self.last_allocator_info = {"status": "ok", "ex_ante_vol": self._vols[observed_day]}
        return self._targets[observed_day].copy()


def test_backtest_exact_two_stock_rational_golden_fixture() -> None:
    """Exact 2-stock rational hand-calculated ledger for g_t, drifted h_t, fees, and n_t."""
    # Exact rational returns on days 0..5 (N=2, start_day=1 => observed days 1, 2, 3, 4)
    R_frac = [
        [Fraction(0), Fraction(0)],
        [Fraction(0), Fraction(0)],
        [Fraction(1, 5), Fraction(-1, 5)],
        [Fraction(-1, 5), Fraction(3, 5)],
        [Fraction(1, 2), Fraction(-1, 4)],
        [Fraction(1, 10), Fraction(-1, 10)],
    ]
    W_frac = {
        1: [Fraction(1, 2), Fraction(-1, 2)],
        2: [Fraction(1, 4), Fraction(-1, 4)],
        3: [Fraction(0), Fraction(0)],
        4: [Fraction(-1, 5), Fraction(1, 5)],
    }
    c_frac = [Fraction(1, 100), Fraction(3, 100)]

    R = np.array([[float(v) for v in row] for row in R_frac], dtype=np.float64)
    X = np.ones((6, 2, 2), dtype=np.float64)
    costs = np.array([float(v) for v in c_frac], dtype=np.float64)
    targets = {d: np.array([float(v) for v in w], dtype=np.float64) for d, w in W_frac.items()}

    # Hand-calculated exact rational expectations for days 2, 3, 4:
    # Day 2: g_2 = (1/2)(1/5) + (-1/2)(-1/5) = 1/5
    #        h_2 = [(1/2)*(6/5)/(6/5), (-1/2)*(4/5)/(6/5)] = [1/2, -1/3]
    #        delta_2 = [1/4 - 1/2, -1/4 + 1/3] = [-1/4, 1/12], to_2 = 1/3
    #        f_2 = (1/100)(1/4) + (3/100)(1/12) = 1/200, n_2 = 1/5 - 1/200 = 39/200
    # Day 3: g_3 = (1/4)(-1/5) + (-1/4)(3/5) = -1/5
    #        h_3 = [(1/4)*(4/5)/(4/5), (-1/4)*(8/5)/(4/5)] = [1/4, -1/2]
    #        delta_3 = [-1/4, 1/2], to_3 = 3/4
    #        f_3 = (1/100)(1/4) + (3/100)(1/2) = 7/400, n_3 = -1/5 - 7/400 = -87/400
    # Day 4: g_4 = 0, h_4 = [0, 0], delta_4 = [-1/5, 1/5], to_4 = 2/5
    #        f_4 = (1/100)(1/5) + (3/100)(1/5) = 4/500 = 1/125, n_4 = -1/125
    exp_h = {
        1: [Fraction(0), Fraction(0)],
        2: [Fraction(1, 2), Fraction(-1, 3)],
        3: [Fraction(1, 4), Fraction(-1, 2)],
        4: [Fraction(0), Fraction(0)],
    }
    exp_g = [Fraction(1, 5), Fraction(-1, 5), Fraction(0)]
    exp_f = [Fraction(1, 200), Fraction(7, 400), Fraction(1, 125)]
    exp_n = [g - f for g, f in zip(exp_g, exp_f)]
    exp_to = [Fraction(1, 3), Fraction(3, 4), Fraction(2, 5)]

    policy = _ScriptedPolicy(targets)
    res = run_backtest(R, X, costs, policy, start_day=1, free_first_trade=True)

    assert np.array_equal(res.scored_indices, np.array([2, 3, 4]))
    assert np.allclose(res.opening_weights, [0.5, -0.5], atol=1e-15, rtol=0.0)
    for d in (1, 2, 3, 4):
        expected_h = np.array([float(v) for v in exp_h[d]], dtype=np.float64)
        assert np.allclose(policy.observed_drifted[d], expected_h, atol=1e-15, rtol=0.0)

    assert np.allclose(res.gross_returns, [float(v) for v in exp_g], atol=1e-15, rtol=0.0)
    assert np.allclose(res.costs, [float(v) for v in exp_f], atol=1e-15, rtol=0.0)
    assert np.allclose(res.net_returns, [float(v) for v in exp_n], atol=1e-15, rtol=0.0)
    assert np.allclose(res.turnover, [float(v) for v in exp_to], atol=1e-15, rtol=0.0)
    assert np.allclose(res.gross_exposure, [0.5, 0.0, 0.4], atol=1e-15, rtol=0.0)
    assert np.allclose(res.net_exposure, [0.0, 0.0, 0.0], atol=1e-15, rtol=0.0)

    # Verify cost_multiplier=2.0 + quadratic impact + free_first_trade=False
    quad_c = Fraction(1, 5)  # 0.2
    policy2 = _ScriptedPolicy(targets)
    res2 = run_backtest(
        R,
        X,
        costs,
        policy2,
        start_day=1,
        cost_multiplier=2.0,
        quad_impact=float(quad_c),
        free_first_trade=False,
    )
    assert np.array_equal(res2.scored_indices, np.array([1, 2, 3, 4]))
    # Day 1 opening trade: delta = [1/2, -1/2], lin = 2*(1/100*1/2 + 3/100*1/2) = 4/100,
    # quad = 0.5 * (1/5) * (1/4 + 1/4) = 1/20 = 5/100 -> total fee = 9/100
    deltas_frac = [
        [Fraction(1, 2), Fraction(-1, 2)],
        [Fraction(-1, 4), Fraction(1, 12)],
        [Fraction(-1, 4), Fraction(1, 2)],
        [Fraction(-1, 5), Fraction(1, 5)],
    ]
    exp_f2 = []
    for dvec in deltas_frac:
        lin = 2 * sum(c * abs(dv) for c, dv in zip(c_frac, dvec))
        quad = Fraction(1, 2) * quad_c * sum(dv * dv for dv in dvec)
        exp_f2.append(float(lin + quad))
    assert np.allclose(res2.costs, exp_f2, atol=1e-15, rtol=0.0)
    assert np.allclose(res2.net_returns, res2.gross_returns - res2.costs, atol=1e-15, rtol=0.0)
    assert np.allclose(policy2.observed_costs[2], 2.0 * costs, atol=1e-15, rtol=0.0)


@pytest.mark.parametrize("r_crash", [[-0.30, 0.20], [-0.40, 0.20]])
def test_backtest_solvency_guard_raises_on_ruin(r_crash: list[float]) -> None:
    """Gross return <= -1.0 (total equity wipeout) must trigger RuntimeError solvency guard."""
    # w_1 = [2.0, -2.0], R[2] = [-0.30, 0.20] => g_2 = -0.60 - 0.40 = -1.00 (ruin!)
    R = np.array(
        [
            [0.0, 0.0],
            [0.0, 0.0],
            r_crash,
            [0.01, -0.01],
            [0.01, -0.01],
        ],
        dtype=np.float64,
    )
    X = np.ones((5, 2, 2), dtype=np.float64)
    costs = np.array([0.001, 0.001], dtype=np.float64)
    targets = {
        1: np.array([2.0, -2.0]),
        2: np.array([0.0, 0.0]),
        3: np.array([0.0, 0.0]),
    }
    with pytest.raises(RuntimeError, match="ruin"):
        run_backtest(R, X, costs, _ScriptedPolicy(targets), start_day=1)


def test_metrics_sharpe_and_lo_se_iid_vs_ar1_analytical() -> None:
    """Verify annualized_sharpe and Lo (2002) SE against exact IID and AR(1) analytical formulas."""
    # 1. Exact algebraic check for annualized_sharpe and edge cases
    r_small = np.array([0.01, -0.005, 0.015, 0.005, -0.002], dtype=np.float64)
    expected_sr = float(np.sqrt(TRADING_DAYS) * np.mean(r_small) / np.std(r_small, ddof=0))
    assert abs(annualized_sharpe(r_small) - expected_sr) < 1e-14
    assert np.isnan(annualized_sharpe(np.array([0.01])))
    r_const = np.full(10, 0.002, dtype=np.float64)
    assert np.isnan(annualized_sharpe(r_const))
    assert np.isnan(lo_sharpe_stats(r_const)["sharpe"])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        dsr_const = deflated_sharpe_ratio(r_const)
    assert np.isnan(dsr_const["dsr"])
    assert not caught, f"Unexpected warnings on constant series: {caught}"

    # 2. Exact Mertens/Lo IID identity when max_lag=0 on skewed/leptokurtic sample
    rng = np.random.default_rng(2026)
    r_skew = rng.gamma(shape=3.0, scale=0.005, size=2000) - 0.0145
    sr_d = float(np.mean(r_skew) / np.std(r_skew, ddof=0))
    sk = float(stats.skew(r_skew, bias=True))
    ku = float(stats.kurtosis(r_skew, fisher=False, bias=True))
    se_mertens_ann = float(
        np.sqrt(TRADING_DAYS)
        * np.sqrt((1.0 - sk * sr_d + 0.25 * (ku - 1.0) * sr_d * sr_d) / r_skew.size)
    )
    lo_zero = lo_sharpe_stats(r_skew, max_lag=0)
    assert abs(lo_zero["se"] - se_mertens_ann) < 1e-13

    # 3. Large-sample IID Normal vs AR(1) analytical variance inflation/deflation
    n = 100_000
    mu = 0.0004
    sigma = 0.01
    eps = rng.normal(0.0, sigma, size=n)

    # IID Gaussian series
    r_iid = mu + eps
    lo_iid = lo_sharpe_stats(r_iid, max_lag=15)
    sr_iid_d = float(np.mean(r_iid) / np.std(r_iid, ddof=0))
    se_iid_theory = float(np.sqrt(TRADING_DAYS * (1.0 + 0.5 * sr_iid_d**2) / n))
    assert abs(lo_iid["se"] / se_iid_theory - 1.0) < 0.03

    # Positive AR(1) rho = +0.5 => exact finite-L Bartlett LRV & asymptotic sqrt((1+rho)/(1-rho))
    rho_pos = 0.5
    r_pos = mu + signal.lfilter([1.0], [1.0, -rho_pos], eps)
    L_ar = 45
    lo_pos_0 = lo_sharpe_stats(r_pos, max_lag=0)
    lo_pos_hac = lo_sharpe_stats(r_pos, max_lag=L_ar)
    ratio_pos = lo_pos_hac["se"] / lo_pos_0["se"]
    lags = np.arange(1, L_ar + 1, dtype=np.float64)
    bartlett_pos = float(np.sqrt(1.0 + 2.0 * np.sum((1.0 - lags / (L_ar + 1.0)) * (rho_pos**lags))))
    asymp_pos = float(np.sqrt((1.0 + rho_pos) / (1.0 - rho_pos)))
    assert abs(ratio_pos - bartlett_pos) < 0.04, (
        f"AR(+0.5) SE ratio {ratio_pos:.3f} vs finite-L Bartlett {bartlett_pos:.3f}"
    )
    assert abs(ratio_pos - asymp_pos) < 0.06
    assert lo_pos_hac["t_stat"] < lo_pos_0["t_stat"]

    # Negative AR(1) rho = -0.4 => exact finite-L Bartlett & asymptotic sqrt(0.6 / 1.4) ~ 0.655
    rho_neg = -0.4
    r_neg = mu + signal.lfilter([1.0], [1.0, -rho_neg], eps)
    lo_neg_0 = lo_sharpe_stats(r_neg, max_lag=0)
    lo_neg_hac = lo_sharpe_stats(r_neg, max_lag=L_ar)
    ratio_neg = lo_neg_hac["se"] / lo_neg_0["se"]
    bartlett_neg = float(np.sqrt(1.0 + 2.0 * np.sum((1.0 - lags / (L_ar + 1.0)) * (rho_neg**lags))))
    assert abs(ratio_neg - bartlett_neg) < 0.04, (
        f"AR(-0.4) SE ratio {ratio_neg:.3f} vs finite-L Bartlett {bartlett_neg:.3f}"
    )
    assert lo_neg_hac["t_stat"] > lo_neg_0["t_stat"]


def test_metrics_factor_regression_hac_exact_and_recovery() -> None:
    """Verify FF5+Mom OLS + Newey-West HAC t-stat against known DGP and independent calculation."""
    rng = np.random.default_rng(3030)
    n = 2000
    factor_names = ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom")
    true_betas = np.array([0.15, -0.30, 0.45, 0.25, -0.10, 0.60], dtype=np.float64)
    true_alpha_ann_pct = 5.0
    true_alpha_daily = (true_alpha_ann_pct / 100.0) / TRADING_DAYS

    F = rng.normal(0.0, 0.008, size=(n, len(factor_names)))
    # Autocorrelated residuals so Newey-West HAC genuinely differs from HC1 (nw_lags=0)
    e = np.empty(n, dtype=np.float64)
    e[0] = rng.normal(0.0, 0.0015)
    for t in range(1, n):
        e[t] = 0.45 * e[t - 1] + rng.normal(0.0, 0.0015)

    rf = np.full(n, 0.0001, dtype=np.float64)
    y_total = rf + true_alpha_daily + F @ true_betas + e
    factors = {name: F[:, i] for i, name in enumerate(factor_names)}

    reg = factor_regression_hac(y_total, factors, rf=rf, nw_lags=8)

    # 1. Parameter recovery against ground truth
    assert abs(reg["alpha_ann_pct"] - true_alpha_ann_pct) < 1.5
    assert abs(reg["alpha_ann_pct"] - true_alpha_ann_pct) < 2.5 * reg["alpha_se_ann_pct"]
    assert reg["alpha_t_nw"] > 3.5
    for name, b_true in zip(factor_names, true_betas):
        assert abs(reg["betas"][name] - b_true) < 0.04

    # 2. Independent exact matrix check of OLS + Bartlett HAC formula
    y_ex = y_total - rf
    X = np.column_stack([np.ones(n), F])
    beta_ols = np.linalg.solve(X.T @ X, X.T @ y_ex)
    resid = y_ex - X @ beta_ols
    U = X * resid[:, None]
    S = U.T @ U
    L = 8
    for lag in range(1, L + 1):
        w = 1.0 - lag / (L + 1.0)
        G = U[lag:].T @ U[:-lag]
        S = S + w * (G + G.T)
    XtX_inv = np.linalg.inv(X.T @ X)
    cov_ref = (n / (n - X.shape[1])) * (XtX_inv @ S @ XtX_inv)
    se_ref = np.sqrt(np.diag(cov_ref))
    t_ref = beta_ols / se_ref

    assert abs(reg["alpha_daily"] - beta_ols[0]) < 1e-14
    assert abs(reg["alpha_t_nw"] - t_ref[0]) < 1e-12
    for i, name in enumerate(factor_names):
        assert abs(reg["betas"][name] - beta_ols[i + 1]) < 1e-14
        assert abs(reg["beta_t_nw"][name] - t_ref[i + 1]) < 1e-12

    # 3. Positive residual autocorrelation must inflate HAC SE relative to lag-0 HC1 SE
    reg_lag0 = factor_regression_hac(y_total, factors, rf=rf, nw_lags=0)
    assert reg["alpha_se_ann_pct"] > 1.25 * reg_lag0["alpha_se_ann_pct"]

    # 4. Omitting constant rf shifts daily alpha upward by exactly rf[0]
    reg_norf = factor_regression_hac(y_total, factors, rf=None, nw_lags=8)
    assert abs((reg_norf["alpha_daily"] - reg["alpha_daily"]) - rf[0]) < 1e-14


def test_metrics_deflated_sharpe_ratio_formula_and_monotonicity() -> None:
    """DSR matches Bailey & Lopez de Prado (2014) and strictly decreases as n_trials rises."""
    rng = np.random.default_rng(4040)
    r = rng.normal(0.00055, 0.008, size=1000)

    # Exact formula check for n_trials = 1 and n_trials = 25
    sr_d = float(np.mean(r) / np.std(r, ddof=0))
    sk = float(stats.skew(r, bias=True))
    ku = float(stats.kurtosis(r, fisher=False, bias=True))
    denom = float(np.sqrt(1.0 - sk * sr_d + 0.25 * (ku - 1.0) * sr_d**2))

    d1 = deflated_sharpe_ratio(r, n_trials=1)
    assert d1["sr_benchmark_ann"] == 0.0
    expected_z1 = sr_d * np.sqrt(r.size - 1.0) / denom
    assert abs(d1["dsr"] - float(stats.norm.cdf(expected_z1))) < 1e-13

    # Strict monotonicity in n_trials
    trial_grid = (1, 2, 5, 10, 25, 100, 500, 2000)
    dsrs = []
    benchmarks = []
    for k in trial_grid:
        out = deflated_sharpe_ratio(r, n_trials=k)
        dsrs.append(out["dsr"])
        benchmarks.append(out["sr_benchmark_ann"])

    for b_lo, b_hi in zip(benchmarks[:-1], benchmarks[1:]):
        assert b_hi > b_lo
    for p_lo, p_hi in zip(dsrs[:-1], dsrs[1:]):
        assert p_hi < p_lo
    assert 0.0 < dsrs[-1] < dsrs[0] < 1.0


def test_metrics_circular_block_bootstrap_reproducibility_and_power() -> None:
    """Circular block bootstrap is seed-reproducible, antisymmetric, and detects real alpha."""
    rng = np.random.default_rng(5050)
    n = 750
    base = rng.normal(0.0002, 0.008, size=n)
    better = base + 0.0010 + rng.normal(0.0, 0.002, size=n)

    b1 = paired_sharpe_bootstrap(better, base, block_length=21, n_bootstrap=600, seed=12345)
    b2 = paired_sharpe_bootstrap(better, base, block_length=21, n_bootstrap=600, seed=12345)
    b_diff_seed = paired_sharpe_bootstrap(
        better, base, block_length=21, n_bootstrap=600, seed=54321
    )

    # Bit-exact reproducibility with identical seed
    assert b1 == b2
    assert b1["se_boot"] != b_diff_seed["se_boot"]

    # Detects strong positive Sharpe gap
    assert b1["diff"] > 1.0
    assert b1["ci_low"] > 0.0
    assert b1["p_value_one_sided"] < 0.01
    assert b1["p_value_two_sided"] < 0.02

    # Antisymmetry on swapping (A, B) with same seed
    b_swap = paired_sharpe_bootstrap(base, better, block_length=21, n_bootstrap=600, seed=12345)
    assert abs(b_swap["diff"] + b1["diff"]) < 1e-13
    assert abs(b_swap["ci_low"] + b1["ci_high"]) < 1e-12
    assert abs(b_swap["ci_high"] + b1["ci_low"]) < 1e-12

    # Identical streams yield exact zero diff and p=1
    b_same = paired_sharpe_bootstrap(base, base, block_length=21, n_bootstrap=300, seed=12345)
    assert b_same["diff"] == 0.0
    assert b_same["ci_low"] == 0.0 and b_same["ci_high"] == 0.0
    assert b_same["p_value_two_sided"] == 1.0


def test_metrics_drawdown_crisis_beta_and_backtest_integration() -> None:
    """Verify max drawdown, crisis beta, slice_result, and PremiaPolicy backtest integration."""
    # Exact hand-checked drawdown: equity = [1.1, 0.88, 0.792, 0.99, 1.188]
    # peak = [1.1, 1.1, 1.1, 1.1, 1.188], dd = [0, -0.2, -0.28, -0.1, 0], duration = 3 days
    dd = max_drawdown_stats(np.array([0.10, -0.20, -0.10, 0.25, 0.20]))
    assert abs(dd["max_drawdown"] - (-0.28)) < 1e-14
    assert dd["max_dd_duration_days"] == 3.0

    # Immediate day-1 loss from initial capital 1.0: equity [1.0, 0.9, 0.81] => -19%, 2 days
    dd_start = max_drawdown_stats(np.array([-0.10, -0.10]))
    assert abs(dd_start["max_drawdown"] - (-0.19)) < 1e-14
    assert dd_start["max_dd_duration_days"] == 2.0

    # Asymmetric crisis beta: zero beta on normal days, 0.5 beta on worst 15% market days
    rng = np.random.default_rng(6060)
    m = rng.normal(0.0, 0.012, size=1000)
    q15 = float(np.quantile(m, 0.15))
    y = np.where(m <= q15, 0.5 * m, 0.0)
    rb = realized_beta_stats(y, m)
    assert abs(rb["crisis_beta"] - 0.5) < 1e-12
    assert rb["beta"] < 0.25

    # End-to-end PremiaPolicy + run_backtest + slice_result + summarize_backtest
    T, N, K = 200, 22, 4
    X = rng.standard_normal((T, N, K))
    R = rng.normal(0.0, 0.012, size=(T, N))
    R[1:] += 0.0020 * X[:-1, :, 0]
    costs = np.full(N, 0.0005, dtype=np.float64)

    policy = PremiaPolicy.from_preset("premia_v2_full")
    res = run_backtest(R, X, costs, policy, start_day=155)
    assert np.allclose(res.net_returns, res.gross_returns - res.costs, atol=1e-15)

    mask = np.arange(len(res.net_returns)) >= 10
    sub = slice_result(res, mask)
    assert len(sub.net_returns) == int(mask.sum())

    summary = summarize_backtest(
        sub,
        n_trials=3,
        factors={"Mkt-RF": sub.market_returns},
    )
    assert summary["n_days"] == int(mask.sum())
    assert np.isfinite(summary["net_sharpe"])
    assert np.isfinite(summary["ff_alpha_ann_pct"])
    assert abs(summary["max_abs_net_exposure"]) < 1e-9
