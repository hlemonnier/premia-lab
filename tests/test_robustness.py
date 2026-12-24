"""Inputs the published runs never use: directional books, partial histories, binding ADV caps."""
from __future__ import annotations

import numpy as np
import pytest

from premia_lab import PremiaConfig, PremiaPolicy
from premia_lab.backtest import run_backtest
from premia_lab.gp_dynamic import GarleanuPedersenPolicy
from premia_lab.metrics import paired_sharpe_bootstrap, summarize_backtest
from premia_lab.policy import _feasible_trade_caps
from premia_lab.transforms import window_ols_beta_and_var

POLICIES = [PremiaPolicy, GarleanuPedersenPolicy]


def _panel(
    T: int, N: int, K: int, seed: int, *, premium: float = 8e-4, beta_sd: float = 0.3
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(R, X, beta)`` with persistent features, one priced feature and a market factor."""
    rng = np.random.default_rng(seed)
    X = np.empty((T, N, K))
    X[0] = rng.standard_normal((N, K))
    for t in range(1, T):
        X[t] = 0.95 * X[t - 1] + np.sqrt(1.0 - 0.95**2) * rng.standard_normal((N, K))
    beta = 1.0 + beta_sd * rng.standard_normal(N)
    R = np.outer(rng.normal(3e-4, 0.011, T), beta) + rng.normal(0.0, 0.015, (T, N))
    R[1:] += premium * X[:-1, :, 0]
    return R, X, beta


@pytest.mark.parametrize("policy_cls", POLICIES)
@pytest.mark.parametrize("targets", [{"beta_target": 0.3}, {"net_target": 1.0, "beta_target": 1.0}])
def test_directional_books_include_market_risk(policy_cls: type, targets: dict) -> None:
    """A book with market exposure must report the volatility it then realizes.

    Failure mode: the covariance is built from market-hedged returns only, so a book with beta 1
    looked about three times safer than it was.
    """
    R, X, _ = _panel(700, 60, 3, seed=5)
    policy = policy_cls(PremiaConfig(**targets))
    res = run_backtest(R, X, np.full(60, 3e-4), policy, start_day=252)
    assert 0.85 < summarize_backtest(res)["risk_calibration"]["vol_ratio"] < 1.15


@pytest.mark.parametrize("missing", [0.25, 0.50, 0.75])
def test_partial_history_beta_is_estimated_on_observed_days(missing: float) -> None:
    """Days without a return carry no information about beta and must not pull it toward zero."""
    rng = np.random.default_rng(17)
    T, N = 252, 150
    first = int(missing * T)
    estimates, reported = [], []
    for _ in range(150):
        market = rng.normal(0.0, 0.010, T)
        R = np.outer(market, np.r_[1.5, np.ones(N - 1)]) + rng.normal(0.0, 0.015, (T, N))
        R[:first, 0] = np.nan
        beta, var = window_ols_beta_and_var(R)
        estimates.append(beta[0])
        reported.append(var[0])
    assert abs(np.mean(estimates) - 1.5) < 0.05
    # The reported sampling variance has to describe the spread of the estimates
    assert 0.7 < np.mean(reported) / np.var(estimates) < 1.4


def test_recent_listing_gets_live_betas_and_risk() -> None:
    """Names listed 60 days ago get the same beta and risk, up to noise, as with full history."""
    R, X, _ = _panel(600, 60, 3, seed=8)
    late = slice(0, 6)
    partial = R.copy()
    partial[:540, late] = np.nan
    policy = PremiaPolicy()
    full = policy.forecast(R, X)
    new = policy.forecast(partial, X)
    assert abs(np.mean(new.betas[-1, late] - full.betas[-1, late])) < 0.15
    ratio = np.sqrt(new.specific_var[-1, late] / full.specific_var[-1, late])
    assert np.all((ratio > 0.75) & (ratio < 1.35))
    # The names with full history are barely affected by the others' missing days
    assert np.allclose(new.betas[-1, 6:], full.betas[-1, 6:], atol=0.05)


@pytest.mark.parametrize("policy_cls", POLICIES)
@pytest.mark.parametrize("mode", ["gls", "wls", "ols"])
def test_names_without_a_latest_return_are_not_traded(policy_cls: type, mode: str) -> None:
    """Unlisted names stay at zero and a halted holding stays where it drifted."""
    R, X, _ = _panel(420, 40, 3, seed=21)
    R[:, :3] = np.nan  # never listed
    X[:, :3] = np.nan
    R[-1, 3] = np.nan  # halted today
    policy = policy_cls(PremiaConfig(estimator_mode=mode))
    bundle = policy.forecast_next(R, X)
    held = np.zeros(40)
    held[3:7] = [0.02, -0.02, 0.01, -0.01]
    w = policy.rebalance(len(R), bundle, R, X, held, np.full(40, 3e-4))
    assert np.all(w[:3] == 0.0)
    assert w[3] == pytest.approx(0.02, abs=1e-12)
    assert np.abs(w[4:]).sum() > 0.05
    assert abs(w.sum()) < 1e-8 and abs(bundle.betas[-1] @ w) < 1e-8


@pytest.mark.parametrize("mode", ["gls", "wls", "ols"])
def test_missing_returns_do_not_move_the_premia(mode: str) -> None:
    """Dropping a random fifth of the returns leaves unbiased premia; zero-filling shrank them."""
    R, X, _ = _panel(500, 80, 2, seed=3, premium=2e-3)
    holes = np.random.default_rng(4).random(R.shape) < 0.2
    cfg = PremiaConfig(estimator_mode=mode, eb_shrinkage=False)
    full = PremiaPolicy(cfg).forecast(R, X).premia[300:, 0].mean()
    gaps = PremiaPolicy(cfg).forecast(np.where(holes, np.nan, R), X).premia[300:, 0].mean()
    assert abs(gaps / full - 1.0) < 0.06


@pytest.mark.parametrize("preset", ["premia_v2_full", "baseline_ols", "premia_v3_hybrid_risk"])
def test_partial_histories_stay_causal(preset: str) -> None:
    """Future values, and which of them are missing, never reach an earlier row."""
    R, X, _ = _panel(260, 24, 3, seed=31)
    rng = np.random.default_rng(32)
    R[:, :2] = np.nan
    R[:180, 2] = np.nan
    R[rng.random(R.shape) < 0.03] = np.nan
    R[100] = np.nan  # a day without any observation
    policy = PremiaPolicy.from_preset(preset, min_training_days=60)
    full = policy.forecast(R, X)
    for cut in (101, 185, 230):
        R2, X2 = R.copy(), X.copy()
        R2[cut:] = rng.normal(0.0, 0.05, R[cut:].shape)
        X2[cut:] = rng.standard_normal(X[cut:].shape)
        other = policy.forecast(R2, X2)
        for name in ("expected_returns", "betas", "specific_var", "factor_cov_roots", "premia"):
            assert np.array_equal(getattr(full, name)[: cut + 1], getattr(other, name)[: cut + 1])
        assert np.array_equal(full.market_var[: cut + 1], other.market_var[: cut + 1])
    assert np.isfinite(full.expected_returns).all() and np.isfinite(full.specific_var).all()


def test_empty_characteristics_do_not_shrink_the_live_signal() -> None:
    """Columns that never had data carry no evidence, so they must not count as tested premia."""
    R, X, _ = _panel(420, 60, 3, seed=12)
    empty = np.zeros((*R.shape, 10))
    # GLS weights also depend on the number of factors, so WLS isolates the shrinkage
    policy = PremiaPolicy(PremiaConfig(estimator_mode="wls"))
    base = policy.forecast(R, X)
    padded = policy.forecast(R, np.concatenate([X, empty], axis=2))
    assert np.abs(base.expected_returns[-1]).max() > 1e-5
    assert np.allclose(padded.expected_returns[-1], base.expected_returns[-1], rtol=1e-3, atol=1e-8)


@pytest.mark.parametrize("policy_cls", POLICIES)
def test_backtest_uses_the_policy_impact_coefficient(policy_cls: type) -> None:
    """``PremiaConfig.impact_coeff`` drives both the policy and the ledger unless overridden."""
    R, X, _ = _panel(330, 30, 2, seed=44, premium=2e-3)
    args = (R, X, np.full(30, 3e-4))
    market = {"aum": 2e8, "adv": np.full(30, 1e8), "sigma": np.full(30, 0.018)}

    def run(config_value: float, **override):
        policy = policy_cls.from_preset("premia_v3_impact_aware", impact_coeff=config_value)
        return run_backtest(*args, policy, start_day=252, **market, **override)

    low, high = run(0.1), run(2.0)
    assert (low.impact_coeff, high.impact_coeff) == (0.1, 2.0)
    assert high.turnover.mean() < 0.9 * low.turnover.mean()
    assert np.array_equal(run(0.1, impact_coeff=2.0).net_returns, high.net_returns)


@pytest.mark.parametrize("policy_cls", POLICIES)
def test_adv_caps_relax_when_the_gross_cap_also_binds(policy_cls: type) -> None:
    """Tight ADV caps, neutrality and a low gross cap can each hold alone but not together.

    Failure mode: the guard checked neutrality and gross separately, so the allocator was given
    an empty feasible set and raised in the middle of a backtest.
    """
    R, X, _ = _panel(150, 15, 2, seed=2)
    n = 15
    held = np.zeros(n)
    held[:10] = [0.05, 0.05, 0.05, 0.05, 0.05, -0.05, -0.05, -0.05, -0.05, -0.04]
    policy = policy_cls.from_preset(
        "premia_v3_impact_aware", min_training_days=40, gross_cap=0.2, beta_shrinkage=False
    )
    bundle = policy.forecast(R, X)
    adv = np.full(n, 1e8)
    # 2% of ADV is 0.1% of the book per name: gross can only fall from 0.49 to 0.48 in a day
    w = policy.rebalance(
        149, bundle, R[:149], X[:149], held, np.full(n, 3e-4), adv=adv, sigma=np.full(n, 0.018),
        aum=2e9,
    )
    info = policy.last_allocator_info
    assert np.abs(w).sum() <= 0.2 + 1e-8
    assert abs(w.sum()) < 1e-8 and abs(bundle.betas[149] @ w) < 1e-8
    assert info["adv_cap_multiple"] > 1.0  # the relaxation is reported, not silent


def test_adv_cap_multiple_is_one_when_caps_hold() -> None:
    R, X, _ = _panel(330, 30, 2, seed=44, premium=2e-3)
    policy = PremiaPolicy.from_preset("premia_v3_impact_aware")
    res = run_backtest(
        R, X, np.full(30, 3e-4), policy, start_day=252,
        aum=2e8, adv=np.full(30, 1e8), sigma=np.full(30, 0.018),
    )
    assert policy.last_allocator_info["adv_cap_multiple"] == 1.0
    assert res.max_adv_participation.max() <= 0.02 + 1e-9


def test_feasible_trade_caps_end_with_no_cap() -> None:
    held = np.array([0.05, 0.05, 0.05, 0.05])  # cannot be made neutral with tiny trades
    beta = np.array([0.5, 1.0, 1.0, 1.5])
    cap, raw_tc = np.full(4, 0.05), np.full(4, 1e-9)
    caps = list(_feasible_trade_caps(held, cap, raw_tc, beta, PremiaConfig()))
    assert caps == [(np.inf, None)]


@pytest.mark.parametrize("policy_cls", POLICIES)
def test_impact_aware_rebalance_needs_adv(policy_cls: type) -> None:
    """Without volumes the ADV caps and impact cannot apply, which must not pass silently."""
    R, X, _ = _panel(150, 15, 2, seed=2)
    policy = policy_cls.from_preset("premia_v3_impact_aware")
    bundle = policy.forecast(R, X)
    with pytest.raises(ValueError, match="adv"):
        policy.rebalance(149, bundle, R[:149], X[:149], np.zeros(15), 3e-4, aum=1e9)


@pytest.mark.parametrize("policy_cls", POLICIES)
def test_scale_mode_reaches_a_low_volatility_target(policy_cls: type) -> None:
    """``vol_target_mode="scale"`` must keep tightening however far risk is above the target."""
    R, X, _ = _panel(330, 40, 2, seed=6, premium=2e-3)
    cfg = PremiaConfig(risk_aversion=1.0, target_vol=0.02, vol_target_mode="scale")
    res = run_backtest(R, X, np.zeros(40), policy_cls(cfg), start_day=300)
    assert res.ex_ante_vol is not None
    assert res.ex_ante_vol.max() * np.sqrt(252.0) < 0.022


def test_bootstrap_does_not_report_a_p_value_for_missing_returns() -> None:
    rng = np.random.default_rng(1)
    a, b = rng.normal(5e-4, 0.01, 400), rng.normal(0.0, 0.01, 400)
    a[7] = np.nan
    out = paired_sharpe_bootstrap(a, b, n_bootstrap=100)
    assert np.isnan(out["diff"]) and np.isnan(out["p_value_two_sided"])


def test_breakeven_multiple_scales_the_spread_only() -> None:
    """Impact does not scale with ``cost_multiplier``, so breakeven must not rescale it either."""
    R, X, _ = _panel(330, 30, 2, seed=44, premium=2e-3)
    res = run_backtest(
        R, X, np.full(30, 3e-4), PremiaPolicy(), start_day=252, cost_multiplier=3.0,
        aum=1e8, adv=np.full(30, 1e8), sigma=np.full(30, 0.018),
    )
    mult = summarize_backtest(res)["breakeven_cost_mult_static"]
    base_spread = res.spread_costs / 3.0
    net_at_breakeven = res.gross_returns - mult * base_spread - res.impact_costs
    assert abs(net_at_breakeven.mean()) < 1e-12


@pytest.mark.parametrize(
    "field, value",
    [
        ("beta_window", 10),  # below beta_min_days: every beta silently became 1
        ("beta_shrink_step", 0),
        ("vol_refit_window", 20),
        ("vol_refit_step", 0),
        ("vol_qlike_ridge", -0.1),
        ("persistence_half_life", 0.0),
        ("persistence_half_life", float("nan")),
        ("residual_half_life", -1.0),
        ("residual_slope_half_life", 0.0),
        ("risk_aversion", float("nan")),
        ("beta_target", float("inf")),
    ],
)
def test_config_rejects_values_that_fail_later(field: str, value: float) -> None:
    with pytest.raises(ValueError, match=field):
        PremiaConfig(**{field: value})
