"""Institutional quantitative evaluation metrics and statistical inference.

Pure ``numpy`` + ``scipy`` implementation covering:
* Gross and net annualized Sharpe ratios
* Lo (2002) autocorrelation-adjusted Sharpe SE and t-statistic
* Circular block-bootstrap paired Sharpe difference CI & p-values (Ledoit-Wolf spirit)
* Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2014)
* Fama-French 5-Factor + Momentum OLS regression with Newey-West HAC standard errors
* Market beta (overall & bottom-decile crisis beta), drawdown, Sortino, Calmar,
  turnover, fee drag, exposure, and breakeven transaction cost.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

import numpy as np
from scipy import stats

from .backtest import BacktestResult

TRADING_DAYS = 252.0


def _is_constant_series(r: np.ndarray) -> bool:
    """Return True if ``r`` is nonfinite or constant up to float64 precision."""
    if r.size < 2 or not np.isfinite(r).all():
        return True
    scale = float(np.max(np.abs(r)))
    return float(np.ptp(r)) <= 1e-14 * max(scale, 1e-30)


def annualized_sharpe(
    returns: np.ndarray, periods_per_year: float = TRADING_DAYS, ddof: int = 0
) -> float:
    """Annualized Sharpe ratio (returns NaN if sample size < 2 or zero variance)."""
    r = np.asarray(returns, dtype=np.float64)
    if _is_constant_series(r):
        return float("nan")
    vol = float(np.std(r, ddof=ddof))
    if vol <= 0.0 or not np.isfinite(vol):
        return float("nan")
    return float(np.sqrt(periods_per_year) * float(np.mean(r)) / vol)


def lo_sharpe_stats(
    returns: np.ndarray,
    max_lag: Optional[int] = None,
    periods_per_year: float = TRADING_DAYS,
) -> dict[str, float]:
    """Lo (2002) autocorrelation-adjusted annualized Sharpe SE and t-statistic.

    Computes the Newey-West / Bartlett-weighted long-run variance of the daily
    Sharpe estimator via the delta method for (mean, variance), then scales by
    ``sqrt(periods_per_year)``.
    """
    r = np.asarray(returns, dtype=np.float64)
    n = r.size
    if n < 5 or _is_constant_series(r):
        return {
            "sharpe": float("nan"),
            "se": float("nan"),
            "t_stat": float("nan"),
            "p_value": float("nan"),
        }

    mu = float(np.mean(r))
    xc = r - mu
    var = float(np.mean(xc * xc))
    if var <= 0.0 or not np.isfinite(var):
        return {
            "sharpe": float("nan"),
            "se": float("nan"),
            "t_stat": float("nan"),
            "p_value": float("nan"),
        }

    sd = float(np.sqrt(var))
    sr_daily = mu / sd
    sr_ann = float(np.sqrt(periods_per_year) * sr_daily)

    # Influence function for daily Sharpe g(m, s^2) = m / sqrt(s^2):
    # dg/dm = 1/sd, dg/ds^2 = -m / (2 * sd^3)
    # z_t = (r_t - mu)/sd - (sr_daily / 2) * ((r_t - mu)^2 / var - 1)
    z = xc / sd - 0.5 * sr_daily * ((xc * xc) / var - 1.0)
    z = z - np.mean(z)

    if max_lag is None:
        # Newey-West rule of thumb: floor(4 * (n / 100)^(2/9))
        max_lag = int(np.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
    max_lag = max(0, min(int(max_lag), n - 2))

    gamma0 = float(np.dot(z, z) / n)
    lrv = gamma0
    for lag in range(1, max_lag + 1):
        w = 1.0 - lag / (max_lag + 1.0)
        gamma_k = float(np.dot(z[lag:], z[:-lag]) / n)
        lrv += 2.0 * w * gamma_k

    # Guard against tiny negative numerical values
    lrv = max(lrv, 1e-16)
    se_daily = float(np.sqrt(lrv / n))
    se_ann = float(np.sqrt(periods_per_year) * se_daily)
    t_stat = float(sr_ann / se_ann) if se_ann > 0.0 else float("nan")
    p_value = (
        float(2.0 * (1.0 - stats.norm.cdf(abs(t_stat)))) if np.isfinite(t_stat) else float("nan")
    )

    return {
        "sharpe": sr_ann,
        "se": se_ann,
        "t_stat": t_stat,
        "p_value": p_value,
        "nw_lags": float(max_lag),
    }


def deflated_sharpe_ratio(
    returns: np.ndarray,
    n_trials: int = 1,
    periods_per_year: float = TRADING_DAYS,
) -> dict[str, float]:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (DSR).

    Computes the probability that the observed daily Sharpe exceeds the expected
    maximum Sharpe under the null across ``n_trials`` independent strategy trials,
    accounting for sample skewness and kurtosis.
    """
    r = np.asarray(returns, dtype=np.float64)
    n = r.size
    if n < 5 or n_trials < 1 or _is_constant_series(r):
        return {
            "dsr": float("nan"),
            "sr_benchmark_ann": float("nan"),
            "skew": float("nan"),
            "excess_kurtosis": float("nan"),
        }

    sd = float(np.std(r, ddof=0))
    if sd <= 0.0:
        return {
            "dsr": float("nan"),
            "sr_benchmark_ann": float("nan"),
            "skew": float("nan"),
            "excess_kurtosis": float("nan"),
        }

    sr_daily = float(np.mean(r)) / sd
    skew = float(stats.skew(r, bias=True))
    kurt = float(stats.kurtosis(r, fisher=False, bias=True))  # Pearson kurtosis (normal = 3)
    excess_kurt = kurt - 3.0

    # Expected maximum daily Sharpe under null across n_trials (Euler-Mascheroni approx)
    if n_trials <= 1:
        sr0_daily = 0.0
    else:
        euler_gamma = 0.5772156649015329
        # Variance of Sharpe estimator under null is 1 / (n - 1)
        sr_std_null = 1.0 / np.sqrt(max(n - 1, 1))
        z1 = float(stats.norm.ppf(1.0 - 1.0 / n_trials))
        z2 = float(stats.norm.ppf(1.0 - 1.0 / (n_trials * np.e)))
        sr0_daily = sr_std_null * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)

    denom_sq = 1.0 - skew * sr_daily + ((kurt - 1.0) / 4.0) * (sr_daily**2)
    denom_sq = max(denom_sq, 1e-12)
    z_stat = (sr_daily - sr0_daily) * np.sqrt(n - 1.0) / np.sqrt(denom_sq)
    dsr = float(stats.norm.cdf(z_stat))

    return {
        "dsr": dsr,
        "z_stat": float(z_stat),
        "sr_benchmark_ann": float(np.sqrt(periods_per_year) * sr0_daily),
        "skew": skew,
        "excess_kurtosis": excess_kurt,
        "n_trials": float(n_trials),
    }


def paired_sharpe_bootstrap(
    returns_a: np.ndarray,
    returns_b: np.ndarray,
    *,
    block_length: int = 21,
    n_bootstrap: int = 2000,
    seed: int = 20260101,
    periods_per_year: float = TRADING_DAYS,
) -> dict[str, float]:
    """Paired circular block-bootstrap for Sharpe(A) - Sharpe(B).

    Uses identical resampled date blocks across both return streams to capture
    serial dependence and cross-strategy correlation (Ledoit-Wolf 2008 spirit).
    """
    ra = np.asarray(returns_a, dtype=np.float64)
    rb = np.asarray(returns_b, dtype=np.float64)
    if ra.shape != rb.shape or ra.ndim != 1:
        raise ValueError(
            f"Return series must be 1D with matching shape, got {ra.shape} vs {rb.shape}."
        )
    n = ra.size
    if n < 10 or not (np.isfinite(ra).all() and np.isfinite(rb).all()):
        return {
            "diff": float("nan"),
            "ci_low": float("nan"),
            "ci_high": float("nan"),
            "p_value_two_sided": float("nan"),
            "p_value_one_sided": float("nan"),
        }

    sr_a = annualized_sharpe(ra, periods_per_year=periods_per_year, ddof=0)
    sr_b = annualized_sharpe(rb, periods_per_year=periods_per_year, ddof=0)
    obs_diff = sr_a - sr_b

    bl = max(1, min(int(block_length), n))
    n_blocks = int(np.ceil(n / bl))
    rng = np.random.default_rng(seed)

    # Vectorized circular block indexing
    starts = rng.integers(0, n, size=(n_bootstrap, n_blocks))
    offsets = np.arange(bl, dtype=np.int64)
    idx = (starts[:, :, None] + offsets[None, None, :]) % n
    idx = idx.reshape(n_bootstrap, n_blocks * bl)[:, :n]

    sa = ra[idx]
    sb = rb[idx]
    scale = np.sqrt(periods_per_year)

    std_a = sa.std(axis=1, ddof=0)
    std_b = sb.std(axis=1, ddof=0)
    valid = (std_a > 1e-16) & (std_b > 1e-16)
    if not np.any(valid):
        return {
            "diff": float(obs_diff),
            "ci_low": float("nan"),
            "ci_high": float("nan"),
            "p_value_two_sided": float("nan"),
            "p_value_one_sided": float("nan"),
        }

    boot_a = scale * sa[valid].mean(axis=1) / std_a[valid]
    boot_b = scale * sb[valid].mean(axis=1) / std_b[valid]
    boot_diff = boot_a - boot_b

    ci_low, ci_high = np.quantile(boot_diff, [0.025, 0.975])
    # Centered bootstrap distribution under H0: diff = 0
    centered = boot_diff - obs_diff
    p_two = float((np.sum(np.abs(centered) >= abs(obs_diff)) + 1.0) / (centered.size + 1.0))
    p_one = float((np.sum(centered >= obs_diff) + 1.0) / (centered.size + 1.0))

    return {
        "sharpe_a": float(sr_a),
        "sharpe_b": float(sr_b),
        "diff": float(obs_diff),
        "se_boot": float(np.std(boot_diff, ddof=1)),
        "ci_low": float(ci_low),
        "ci_high": float(ci_high),
        "p_value_two_sided": p_two,
        "p_value_one_sided": p_one,
        "block_length": float(bl),
        "n_bootstrap": float(centered.size),
    }


def factor_regression_hac(
    returns: np.ndarray,
    factors: Mapping[str, np.ndarray],
    *,
    rf: Optional[np.ndarray] = None,
    nw_lags: Optional[int] = None,
    periods_per_year: float = TRADING_DAYS,
) -> dict[str, Any]:
    """OLS factor regression (e.g. FF5 + Momentum) with Newey-West HAC t-stats.

    Parameters
    ----------
    returns : ndarray, shape (T,)
        Daily strategy returns (excess returns if ``rf`` is None and strategy is
        self-financing long-short; otherwise pass ``rf`` to subtract risk-free rate).
    factors : dict[str, ndarray]
        Mapping of factor name -> daily factor return series of length ``T``.
    rf : ndarray, optional
        Daily risk-free rate of length ``T`` (subtracted from ``returns`` if supplied).
    nw_lags : int, optional
        Newey-West Bartlett lag truncation; defaults to ``floor(4 * (T/100)^(2/9))``.
    """
    y = np.asarray(returns, dtype=np.float64)
    if rf is not None:
        y = y - np.asarray(rf, dtype=np.float64)

    names = list(factors.keys())
    if not names:
        raise ValueError("factors mapping must be non-empty.")
    X_fac = np.column_stack([np.asarray(factors[k], dtype=np.float64) for k in names])
    n = y.size
    if X_fac.shape[0] != n:
        raise ValueError(f"Factor length {X_fac.shape[0]} != returns length {n}.")

    # Drop any rows with nonfinite values
    mask = np.isfinite(y) & np.isfinite(X_fac).all(axis=1)
    y = y[mask]
    X_fac = X_fac[mask]
    n = y.size
    p = X_fac.shape[1] + 1
    if n <= p + 2:
        return {
            "alpha_ann_pct": float("nan"),
            "alpha_t_nw": float("nan"),
            "r2": float("nan"),
            "betas": {},
        }

    X = np.column_stack([np.ones(n, dtype=np.float64), X_fac])
    XtX_inv = np.linalg.pinv(X.T @ X)
    coef = XtX_inv @ (X.T @ y)
    resid = y - X @ coef

    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    ss_res = float(np.sum(resid * resid))
    r2 = float(1.0 - ss_res / ss_tot) if ss_tot > 0.0 else float("nan")

    # Newey-West HAC covariance: (X'X)^-1 S (X'X)^-1
    if nw_lags is None:
        nw_lags = int(np.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
    nw_lags = max(0, min(int(nw_lags), n - 2))

    U = X * resid[:, None]  # (n, p)
    S = U.T @ U
    for lag in range(1, nw_lags + 1):
        w = 1.0 - lag / (nw_lags + 1.0)
        Gamma = U[lag:].T @ U[:-lag]
        S = S + w * (Gamma + Gamma.T)

    # Small-sample degrees-of-freedom adjustment n / (n - p)
    dof_scale = n / max(n - p, 1)
    cov = dof_scale * (XtX_inv @ S @ XtX_inv)
    se = np.sqrt(np.maximum(np.diag(cov), 1e-24))
    t_stats = coef / se
    p_vals = 2.0 * (1.0 - stats.norm.cdf(np.abs(t_stats)))

    alpha_daily = float(coef[0])
    alpha_se_daily = float(se[0])
    alpha_ann_pct = float(alpha_daily * periods_per_year * 100.0)

    betas = {name: float(coef[i + 1]) for i, name in enumerate(names)}
    beta_t = {name: float(t_stats[i + 1]) for i, name in enumerate(names)}

    return {
        "n_obs": int(n),
        "alpha_daily": alpha_daily,
        "alpha_ann_pct": alpha_ann_pct,
        "alpha_se_ann_pct": float(alpha_se_daily * periods_per_year * 100.0),
        "alpha_t_nw": float(t_stats[0]),
        "alpha_p_nw": float(p_vals[0]),
        "r2": r2,
        "nw_lags": int(nw_lags),
        "betas": betas,
        "beta_t_nw": beta_t,
    }


def max_drawdown_stats(returns: np.ndarray) -> dict[str, float]:
    """Compute max drawdown (fraction, negative) and max drawdown duration (days)."""
    r = np.asarray(returns, dtype=np.float64)
    if r.size == 0:
        return {"max_drawdown": float("nan"), "max_dd_duration_days": 0.0}
    equity = np.concatenate(([1.0], np.cumprod(1.0 + r)))
    peak = np.maximum.accumulate(equity)
    dd = equity[1:] / np.maximum(peak[1:], 1e-12) - 1.0
    max_dd = float(np.min(dd))

    # Longest underwater spell
    max_dur = 0
    cur = 0
    for val in dd:
        if val < -1e-12:
            cur += 1
            if cur > max_dur:
                max_dur = cur
        else:
            cur = 0
    return {"max_drawdown": max_dd, "max_dd_duration_days": float(max_dur)}


def realized_beta_stats(
    strategy_returns: np.ndarray, market_returns: np.ndarray
) -> dict[str, float]:
    """Compute overall market beta and crisis (bottom-10% market days) beta."""
    y = np.asarray(strategy_returns, dtype=np.float64)
    m = np.asarray(market_returns, dtype=np.float64)
    if y.size < 5 or y.size != m.size:
        return {"beta": float("nan"), "crisis_beta": float("nan"), "corr_market": float("nan")}

    var_m = float(np.var(m, ddof=0))
    if var_m <= 1e-18:
        beta = float("nan")
        corr = float("nan")
    else:
        cov = float(np.mean((y - y.mean()) * (m - m.mean())))
        beta = cov / var_m
        sd_y = float(np.std(y, ddof=0))
        corr = cov / (sd_y * np.sqrt(var_m)) if sd_y > 1e-18 else float("nan")

    # Crisis beta: regression slope on worst 10% market days
    q10 = float(np.quantile(m, 0.10))
    cmask = m <= q10
    if int(cmask.sum()) >= 5:
        mc = m[cmask]
        yc = y[cmask]
        vc = float(np.var(mc, ddof=0))
        crisis_beta = (
            float(np.mean((yc - yc.mean()) * (mc - mc.mean())) / vc) if vc > 1e-18 else float("nan")
        )
    else:
        crisis_beta = float("nan")

    return {"beta": float(beta), "crisis_beta": float(crisis_beta), "corr_market": float(corr)}


def risk_calibration_stats(
    gross_returns: np.ndarray,
    ex_ante_vol: np.ndarray,
    *,
    min_vol: float = 1e-8,
) -> dict[str, float]:
    """Evaluate ex-ante daily volatility forecast calibration against realized returns.

    Computes standardized returns ``z_t = g_t / sigma_{t-1}`` over all active days
    with finite ``sigma_{t-1} > min_vol`` and reports:
    * ``vol_ratio``: ``std(z_t)`` (ideal = 1.0; >1 indicates risk underestimation)
    * ``mean_z2``: ``mean(z_t^2)`` (ideal = 1.0)
    * ``qlike``: Patton (2011) variance QLIKE ``mean(g_t^2 / s_t^2 + log(s_t^2))``
      (lower is strictly better; proper scoring rule invariant to zero-return days)
    * ``qlike_excess``: ``mean(g_t^2 / s_t^2 - log(g_t^2 / s_t^2) - 1)`` on nonzero days
    * ``var_5pct_exceedance``: fraction of days with ``z_t < Phi^{-1}(0.05)`` (ideal = 0.05)
    * ``var_1pct_exceedance``: fraction of days with ``z_t < Phi^{-1}(0.01)`` (ideal = 0.01)
    """
    g = np.asarray(gross_returns, dtype=np.float64)
    s = np.asarray(ex_ante_vol, dtype=np.float64)
    if g.shape != s.shape or g.ndim != 1:
        raise ValueError(f"gross_returns {g.shape} and ex_ante_vol {s.shape} must match (T,).")

    valid = np.isfinite(g) & np.isfinite(s) & (s > min_vol)
    n_active = int(valid.sum())
    if n_active < 5:
        return {
            "n_active": float(n_active),
            "vol_ratio": float("nan"),
            "mean_z2": float("nan"),
            "qlike": float("nan"),
            "qlike_excess": float("nan"),
            "var_5pct_exceedance": float("nan"),
            "var_1pct_exceedance": float("nan"),
        }

    gv = g[valid]
    sv = s[valid]
    z = gv / sv
    z2 = z * z
    sv2 = sv * sv
    qlike = float(np.mean(z2 + np.log(sv2)))

    nz = z2 > 1e-18
    qlike_ex = float(np.mean(z2[nz] - np.log(z2[nz]) - 1.0)) if np.any(nz) else float("nan")

    q05 = float(stats.norm.ppf(0.05))
    q01 = float(stats.norm.ppf(0.01))
    return {
        "n_active": float(n_active),
        "vol_ratio": float(np.std(z, ddof=0)),
        "mean_z2": float(np.mean(z2)),
        "qlike": qlike,
        "qlike_excess": qlike_ex,
        "var_5pct_exceedance": float(np.mean(z < q05)),
        "var_1pct_exceedance": float(np.mean(z < q01)),
    }


def _log_interp_aum_crossing(
    aums: np.ndarray,
    sharpes: np.ndarray,
    target_sr: float,
) -> tuple[Optional[float], bool]:
    """Find first downward crossing of ``sharpes`` through ``target_sr`` in log-AUM space.

    Returns ``(aum_crossing, censored_above_max)``.
    """
    if aums.size < 2:
        return None, False
    for i in range(len(aums) - 1):
        s0, s1 = float(sharpes[i]), float(sharpes[i + 1])
        a0, a1 = float(aums[i]), float(aums[i + 1])
        if not (np.isfinite(s0) and np.isfinite(s1)):
            continue
        if s0 >= target_sr >= s1 and s0 > s1:
            frac = (s0 - target_sr) / (s0 - s1)
            if a0 > 0.0 and a1 > 0.0:
                aum_cross = float(np.exp(np.log(a0) + frac * (np.log(a1) - np.log(a0))))
            else:
                aum_cross = float(a0 + frac * (a1 - a0))
            return aum_cross, False
    if np.isfinite(sharpes[-1]) and float(sharpes[-1]) >= target_sr:
        return None, True
    return None, False


def capacity_summary(aum_points: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
    """Summarize AUM capacity curve from ``[(aum_usd, summary_metrics), ...]``.

    Computes per-AUM annualized net dollar P&L, 50% Sharpe capacity ``A_50%``,
    breakeven AUM (Net SR = 0), and peak annual net dollar P&L ($M/yr).
    """
    if not aum_points:
        raise ValueError("aum_points must be non-empty.")
    ordered = sorted(aum_points, key=lambda kv: float(kv[0]))
    aums = np.array([float(a) for a, _ in ordered], dtype=np.float64)
    srs = np.array([float(m.get("net_sharpe", float("nan"))) for _, m in ordered], dtype=np.float64)
    ann_rets = np.array(
        [float(m.get("ann_net_return_pct", float("nan"))) / 100.0 for _, m in ordered],
        dtype=np.float64,
    )
    dollar_pnls = aums * ann_rets

    sr0 = float(srs[0])
    if np.isfinite(sr0) and sr0 > 0.0:
        a50, a50_cens = _log_interp_aum_crossing(aums, srs, 0.5 * sr0)
        abe, abe_cens = _log_interp_aum_crossing(aums, srs, 0.0)
    else:
        a50, a50_cens = None, False
        abe, abe_cens = None, False

    finite_pnl = np.isfinite(dollar_pnls)
    if np.any(finite_pnl):
        best_idx = int(np.argmax(np.where(finite_pnl, dollar_pnls, -np.inf)))
        peak_pnl_usd = float(dollar_pnls[best_idx])
        peak_pnl_aum = float(aums[best_idx])
    else:
        peak_pnl_usd = float("nan")
        peak_pnl_aum = float("nan")

    return {
        "zero_aum_net_sharpe": sr0,
        "aum_50pct_sr_usd": a50,
        "aum_50pct_sr_millions": (a50 / 1e6) if a50 is not None else None,
        "aum_50pct_above_max_tested": a50_cens,
        "breakeven_aum_usd": abe,
        "breakeven_aum_millions": (abe / 1e6) if abe is not None else None,
        "breakeven_above_max_tested": abe_cens,
        "peak_ann_dollar_pnl_usd": peak_pnl_usd,
        "peak_ann_dollar_pnl_millions": peak_pnl_usd / 1e6 if np.isfinite(peak_pnl_usd) else None,
        "peak_pnl_aum_usd": peak_pnl_aum,
        "peak_pnl_aum_millions": peak_pnl_aum / 1e6 if np.isfinite(peak_pnl_aum) else None,
        "curve": [
            {
                "aum_usd": float(a),
                "aum_millions": float(a / 1e6),
                "net_sharpe": float(m["net_sharpe"]),
                "ann_net_return_pct": float(m["ann_net_return_pct"]),
                "ann_dollar_pnl_millions": float((a * m["ann_net_return_pct"] / 100.0) / 1e6),
                "ann_spread_bps": float(m.get("ann_spread_bps", m["ann_cost_bps"])),
                "ann_impact_bps": float(m.get("ann_impact_bps", 0.0)),
                "max_adv_participation": float(m.get("max_adv_participation", 0.0)),
                "p99_daily_max_participation": float(m.get("p99_daily_max_participation", 0.0)),
            }
            for a, m in ordered
        ],
    }


def summarize_backtest(
    result: BacktestResult,
    *,
    n_trials: int = 1,
    factors: Optional[Mapping[str, np.ndarray]] = None,
    rf: Optional[np.ndarray] = None,
    periods_per_year: float = TRADING_DAYS,
) -> dict[str, Any]:
    """Compute the full institutional evaluation scorecard for a BacktestResult."""
    net = result.net_returns
    gross = result.gross_returns
    costs = result.costs
    n = net.size

    sr_net = annualized_sharpe(net, periods_per_year=periods_per_year, ddof=0)
    sr_gross = annualized_sharpe(gross, periods_per_year=periods_per_year, ddof=0)
    lo = lo_sharpe_stats(net, periods_per_year=periods_per_year)
    dsr = deflated_sharpe_ratio(net, n_trials=n_trials, periods_per_year=periods_per_year)
    dd = max_drawdown_stats(net)
    beta = realized_beta_stats(net, result.market_returns)

    ann_net = float(np.mean(net) * periods_per_year) if n > 0 else float("nan")
    ann_gross = float(np.mean(gross) * periods_per_year) if n > 0 else float("nan")
    ann_vol = float(np.std(net, ddof=0) * np.sqrt(periods_per_year)) if n > 1 else float("nan")
    ann_cost = float(np.mean(costs) * periods_per_year) if n > 0 else float("nan")

    # Compounded CAGR
    if n > 0:
        total_growth = float(np.prod(1.0 + net))
        cagr = float(total_growth ** (periods_per_year / n) - 1.0) if total_growth > 0.0 else -1.0
    else:
        cagr = float("nan")

    # Sortino (downside semi-deviation below 0)
    down = np.minimum(net, 0.0)
    down_vol = (
        float(np.sqrt(np.mean(down * down)) * np.sqrt(periods_per_year)) if n > 0 else float("nan")
    )
    sortino = float(ann_net / down_vol) if down_vol > 1e-12 else float("nan")
    calmar = (
        float(ann_net / abs(dd["max_drawdown"]))
        if np.isfinite(dd["max_drawdown"]) and abs(dd["max_drawdown"]) > 1e-12
        else float("nan")
    )

    daily_turnover = float(np.mean(result.turnover)) if n > 0 else float("nan")
    ann_turnover = (
        float(daily_turnover * periods_per_year) if np.isfinite(daily_turnover) else float("nan")
    )

    # Fixed-path breakeven multiple of the base spread. Impact does not scale with the multiplier.
    mean_gross = float(np.mean(gross)) if n > 0 else float("nan")
    mean_cost = float(np.mean(costs)) if n > 0 else float("nan")
    mean_impact = float(np.mean(result.impact_costs)) if result.impact_costs is not None else 0.0
    mean_spread = mean_cost - mean_impact
    if mean_spread > 1e-14 and result.cost_multiplier > 0.0:
        base_mean_spread = mean_spread / result.cost_multiplier
        breakeven_mult = float((mean_gross - mean_impact) / base_mean_spread)
    else:
        breakeven_mult = float("nan")
    # Breakeven flat one-way bps per dollar traded (gross_return / turnover)
    breakeven_bps = (
        float((mean_gross / daily_turnover) * 1e4) if daily_turnover > 1e-12 else float("nan")
    )

    out: dict[str, Any] = {
        "policy": result.policy_name,
        "n_days": int(n),
        "cost_multiplier": float(result.cost_multiplier),
        "net_sharpe": sr_net,
        "gross_sharpe": sr_gross,
        "lo_sharpe_se": lo["se"],
        "lo_t_stat": lo["t_stat"],
        "lo_p_value": lo["p_value"],
        "dsr": dsr["dsr"],
        "skew": dsr["skew"],
        "excess_kurtosis": dsr["excess_kurtosis"],
        "ann_net_return_pct": ann_net * 100.0,
        "ann_gross_return_pct": ann_gross * 100.0,
        "cagr_pct": cagr * 100.0,
        "ann_vol_pct": ann_vol * 100.0,
        "ann_cost_bps": ann_cost * 1e4,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown_pct": dd["max_drawdown"] * 100.0,
        "max_dd_duration_days": dd["max_dd_duration_days"],
        "realized_beta": beta["beta"],
        "crisis_beta": beta["crisis_beta"],
        "market_corr": beta["corr_market"],
        "daily_turnover": daily_turnover,
        "ann_turnover": ann_turnover,
        "mean_gross_exposure": float(np.mean(result.gross_exposure)) if n > 0 else float("nan"),
        "max_gross_exposure": float(np.max(result.gross_exposure)) if n > 0 else float("nan"),
        "mean_net_exposure": float(np.mean(result.net_exposure)) if n > 0 else float("nan"),
        "max_abs_net_exposure": float(np.max(np.abs(result.net_exposure)))
        if n > 0
        else float("nan"),
        "breakeven_cost_mult_static": breakeven_mult,
        "breakeven_one_way_bps": breakeven_bps,
        "forecast_seconds": result.forecast_seconds,
        "average_rebalance_ms": result.average_rebalance_ms,
    }

    if "allocator" in result.metadata:
        out["allocator"] = dict(result.metadata["allocator"])

    if result.spread_costs is not None and n > 0:
        out["ann_spread_bps"] = float(np.mean(result.spread_costs) * periods_per_year * 1e4)
    if result.impact_costs is not None and n > 0:
        out["ann_impact_bps"] = float(np.mean(result.impact_costs) * periods_per_year * 1e4)
    if result.aum > 0.0:
        out["aum_usd"] = float(result.aum)
        out["ann_dollar_pnl_millions"] = float((result.aum * ann_net) / 1e6)
    if result.max_adv_participation is not None and n > 0:
        out["max_adv_participation"] = float(np.max(result.max_adv_participation))
        out["p99_daily_max_participation"] = float(np.percentile(result.max_adv_participation, 99))
        out["pct_days_above_2pct_adv"] = float(100.0 * np.mean(result.max_adv_participation > 0.02))
    if result.ex_ante_vol is not None and n > 0:
        out["risk_calibration"] = risk_calibration_stats(gross, result.ex_ante_vol)

    if factors is not None:
        reg = factor_regression_hac(net, factors, rf=rf, periods_per_year=periods_per_year)
        out["ff_alpha_ann_pct"] = reg["alpha_ann_pct"]
        out["ff_alpha_t_nw"] = reg["alpha_t_nw"]
        out["ff_alpha_p_nw"] = reg["alpha_p_nw"]
        out["ff_r2"] = reg["r2"]
        out["ff_betas"] = reg["betas"]

    return out
