"""Strict causality, prefix-truncation, forecast_next, and reset reproducibility tests."""
from __future__ import annotations

import numpy as np
import pytest

from premia_lab import PremiaConfig, PremiaPolicy

ALL_PRESETS = (
    "baseline_ols",
    "premia_v2_base",
    "premia_v2_eb",
    "premia_v2_full",
    "premia_v2_with_residuals",
    "premia_v2_quadratic",
)


def _make_panel(
    T: int,
    N: int,
    K: int,
    seed: int,
    *,
    inject_nans: bool = False,
    fortran: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    X = np.empty((T, N, K), dtype=np.float64)
    X[0] = rng.standard_normal((N, K))
    for t in range(1, T):
        X[t] = 0.85 * X[t - 1] + np.sqrt(1.0 - 0.85**2) * rng.standard_normal((N, K))

    mkt = rng.normal(0.0003, 0.011, size=T)
    true_beta = 1.0 + 0.35 * rng.standard_normal(N)
    true_premia = rng.normal(0.0, 0.0008, size=K)

    R = np.empty((T, N), dtype=np.float64)
    R[0] = true_beta * mkt[0] + rng.normal(0.0, 0.014, size=N)
    u_prev = np.zeros(N, dtype=np.float64)
    for t in range(1, T):
        # Volatility regime burst around t=90..115 and mild residual reversal
        vol_mult = 2.0 if 90 <= t < 115 else 1.0
        eps = vol_mult * rng.normal(0.0, 0.014, size=N) - 0.12 * u_prev
        u_prev = eps
        R[t] = true_beta * mkt[t] + X[t - 1] @ true_premia + eps

    if inject_nans:
        # Scatter NaNs in both returns and characteristics across warmup and active periods
        r_mask = rng.random((T, N)) < 0.02
        x_mask = rng.random((T, N, K)) < 0.03
        R[r_mask] = np.nan
        X[x_mask] = np.nan
        # Inject an explicit whole-row NaN feature on one stock at an early date
        R[10, 0] = np.nan
        X[15, 1, :] = np.nan

    if fortran:
        R = np.asfortranarray(R)
        X = np.asfortranarray(X)
    return R, X


def _assert_bundle_prefix_equal(a, b, end_incl: int, *, tol: float = 0.0) -> None:
    """Assert rows ``0..end_incl`` (inclusive) of two ForecastResult objects match."""
    sl = slice(0, end_incl + 1)
    fields = (
        "expected_returns",
        "betas",
        "raw_betas",
        "specific_var",
        "factor_cov_roots",
        "premia",
        "feature_persistence",
        "residual_alpha",
    )
    for name in fields:
        va = getattr(a, name)[sl]
        vb = getattr(b, name)[sl]
        assert np.isfinite(va).all(), f"{name} has non-finite values in reference"
        assert np.isfinite(vb).all(), f"{name} has non-finite values in mutated/truncated run"
        diff = float(np.max(np.abs(va - vb)))
        assert diff <= tol, f"Causality violation in {name} at cut={end_incl}: max diff={diff:.3e}"


@pytest.mark.parametrize("preset", ALL_PRESETS)
def test_multi_cut_future_mutation_and_prefix_truncation_all_presets(preset: str) -> None:
    """Mutating future rows [cut:] or truncating to [:cut+1] must not affect rows <= cut."""
    T, N, K = 145, 14, 5
    R, X = _make_panel(T, N, K, seed=101, inject_nans=True)

    # Cuts spanning: beta warmup (25), QLIKE refit boundary (85), premia min_training_days
    # boundary (127), and post-warmup active period (138).
    cuts = (25, 85, 127, 138)

    policy = PremiaPolicy.from_preset(preset)
    full = policy.forecast(R, X)

    rng = np.random.default_rng(999)
    costs = np.full(N, 0.0005, dtype=np.float64)
    held = np.zeros(N, dtype=np.float64)

    for cut in cuts:
        # 1. Future mutation: aggressively scramble everything at rows >= cut (including row cut!)
        R_mut = R.copy()
        X_mut = X.copy()
        R_mut[cut:] = rng.normal(0.5, 5.0, size=R_mut[cut:].shape)
        X_mut[cut:] = rng.normal(-20.0, 50.0, size=X_mut[cut:].shape)
        R_mut[cut, 0] = np.nan
        X_mut[cut, 0, 0] = np.nan

        mut_res = PremiaPolicy.from_preset(preset).forecast(R_mut, X_mut)
        _assert_bundle_prefix_equal(full, mut_res, cut, tol=0.0)

        # 2. Prefix truncation: keep strictly rows 0..cut (so row `cut` has dummy values)
        R_trunc = R[: cut + 1].copy()
        X_trunc = X[: cut + 1].copy()
        R_trunc[cut] = np.nan
        X_trunc[cut] = 1e6

        trunc_res = PremiaPolicy.from_preset(preset).forecast(R_trunc, X_trunc)
        _assert_bundle_prefix_equal(full, trunc_res, cut, tol=0.0)

        # 3. Rebalance weights at target step `cut` must also be bit-identical
        p_full = PremiaPolicy.from_preset(preset)
        p_trunc = PremiaPolicy.from_preset(preset)
        w_full = p_full.rebalance(cut, full, R[:cut], X[:cut], held, costs)
        w_trunc = p_trunc.rebalance(cut, trunc_res, R_trunc[:cut], X_trunc[:cut], held, costs)
        assert np.isfinite(w_full).all()
        assert float(np.max(np.abs(w_full - w_trunc))) <= 1e-12


@pytest.mark.parametrize("K", [1, 5, 13])
@pytest.mark.parametrize("fortran", [False, True])
def test_causality_arbitrary_K_fortran_and_nans(K: int, fortran: bool) -> None:
    """Bit-exact causality holds for arbitrary K (1, 5, 13), Fortran layouts, and NaNs."""
    T, N = 125, 14
    R, X = _make_panel(T, N, K, seed=202 + K, inject_nans=True, fortran=fortran)

    # Also exercise Blume beta refit boundary by choosing shorter beta_window=40, step=10
    cfg = PremiaConfig(
        beta_window=40,
        beta_shrinkage_method="blume",
        beta_shrink_step=10,
        use_residual_alpha=True,
        min_training_days=80,
        residual_min_days=80,
    )
    full = PremiaPolicy(cfg).forecast(R, X)

    # Cuts hit Blume refit (80), QLIKE refit (85), and active regime (115)
    for cut in (80, 85, 115):
        R_mut = R.copy(order="F" if fortran else "C")
        X_mut = X.copy(order="F" if fortran else "C")
        R_mut[cut:] = -9.9
        X_mut[cut:] = 42.0
        mut = PremiaPolicy(cfg).forecast(R_mut, X_mut)
        _assert_bundle_prefix_equal(full, mut, cut, tol=0.0)


@pytest.mark.parametrize("preset", ["premia_v2_full", "premia_v2_with_residuals", "baseline_ols"])
def test_forecast_next_equals_padded_forecast_final_day(preset: str) -> None:
    """forecast_next(R, X) must match padded forecast(R_pad, X_pad) regardless of sentinel row."""
    T, N, K = 160, 20, 5
    R, X = _make_panel(T, N, K, seed=303, inject_nans=True)

    res_next = PremiaPolicy.from_preset(preset).forecast_next(R, X)
    assert res_next.expected_returns.shape == (T + 1, N)

    # Pad with arbitrary extreme / NaN sentinel values in final row T
    rng = np.random.default_rng(777)
    R_pad = np.vstack([R, rng.normal(100.0, 50.0, size=(1, N))])
    X_pad = np.concatenate([X, rng.normal(-100.0, 50.0, size=(1, N, K))], axis=0)
    R_pad[-1, 0] = np.nan
    X_pad[-1, 1, :] = np.nan

    res_pad = PremiaPolicy.from_preset(preset).forecast(R_pad, X_pad)
    _assert_bundle_prefix_equal(res_next, res_pad, T, tol=0.0)

    # Also verify rebalance on live next day step_idx=T matches identically
    costs = np.full(N, 0.0005)
    held = np.zeros(N)
    w_next = PremiaPolicy.from_preset(preset).rebalance(T, res_next, R, X, held, costs)
    w_pad = PremiaPolicy.from_preset(preset).rebalance(
        T, res_pad, R_pad[:T], X_pad[:T], held, costs
    )
    assert float(np.max(np.abs(w_next - w_pad))) == 0.0


def test_reset_guarantees_bit_exact_reproducibility() -> None:
    """Running twice with reset() produces bit-identical forecasts and rebalance trajectories."""
    T, N, K = 170, 24, 5
    R, X = _make_panel(T, N, K, seed=404)
    costs = np.full(N, 0.0005, dtype=np.float64)

    policy = PremiaPolicy.from_preset("premia_v2_full")

    def run_once() -> tuple:
        policy.reset()
        bundle = policy.forecast(R, X)
        weights = []
        held = np.zeros(N, dtype=np.float64)
        for s in range(130, 155):
            w = policy.rebalance(s, bundle, R[:s], X[:s], held, costs)
            weights.append(w.copy())
            held = w * (1.0 + R[s]) / (1.0 + float(w @ R[s]))
        return bundle, np.asarray(weights)

    b1, w1 = run_once()
    # Pollute warm-start state with a different step before calling reset() via run_once()
    _ = policy.rebalance(160, b1, R[:160], X[:160], np.full(N, 0.01), costs * 5.0)
    b2, w2 = run_once()

    _assert_bundle_prefix_equal(b1, b2, T - 1, tol=0.0)
    assert np.array_equal(w1, w2), f"Non-bit-exact reset: max diff={np.max(np.abs(w1 - w2)):.3e}"


def test_rebalance_rejects_timing_mismatch() -> None:
    """rebalance must enforce len(history) == step_idx and valid step_idx bounds."""
    T, N, K = 30, 10, 3
    R, X = _make_panel(T, N, K, seed=505)
    policy = PremiaPolicy.from_preset("premia_v2_full")
    bundle = policy.forecast(R, X)
    held = np.zeros(N)
    costs = np.full(N, 0.0005)

    # Future leak attempt: passing full R instead of R[:10] for step_idx=10
    with pytest.raises(ValueError, match="causal timing mismatch"):
        policy.rebalance(10, bundle, R, X, held, costs)

    # Out-of-bounds step_idx
    with pytest.raises(ValueError, match="out of bounds"):
        policy.rebalance(0, bundle, R[:0], X[:0], held, costs)
    with pytest.raises(ValueError, match="out of bounds"):
        policy.rebalance(T, bundle, R, X, held, costs)
