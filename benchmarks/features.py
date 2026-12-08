"""Strictly causal cross-sectional characteristics and transaction-cost models.

Every feature value at row ``t`` depends ONLY on market observations at indices
``<= t`` (close of day ``t`` and earlier). Cross-sectional standardization is
performed independently per date ``t`` using only cross-sectional values at ``t``.
"""

from __future__ import annotations

import numpy as np

from .data_loader import MarketPanel

EQUITY_FEATURE_NAMES: tuple[str, ...] = (
    "rev_5d",
    "rev_21d",
    "mom_6_1",
    "mom_12_1",
    "vol_scaled_mom_12_1",
    "vol_21d",
    "vol_126d",
    "beta_126d",
    "ivol_63d",
    "downside_vol_63d",
    "log_adv_21d",
    "amihud_illiq_21d",
    "hl_range_21d",
)

KF49_FEATURE_NAMES: tuple[str, ...] = (
    "rev_5d",
    "rev_21d",
    "mom_3_1",
    "mom_6_1",
    "mom_12_1",
    "vol_scaled_mom_12_1",
    "vol_21d",
    "vol_126d",
    "beta_126d",
    "ivol_63d",
    "downside_vol_63d",
    "skew_63d",
    "autocorr_21d",
)


def _rolling_sum(arr: np.ndarray, window: int) -> np.ndarray:
    """Strictly causal trailing rolling sum over ``[t - window + 1, t]``.

    Uses ``sliding_window_view`` instead of ``cumsum`` to avoid long-horizon
    floating-point cancellation drift and guarantee exact prefix invariance.
    """
    from numpy.lib.stride_tricks import sliding_window_view

    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    if T < window:
        return out
    win = sliding_window_view(arr, window, axis=0)  # (T - w + 1, N, w)
    out[window - 1 :] = win.sum(axis=2)
    return out


def _rolling_mean(arr: np.ndarray, window: int) -> np.ndarray:
    return _rolling_sum(arr, window) / float(window)


def _rolling_std(arr: np.ndarray, window: int) -> np.ndarray:
    """Numerically stable two-pass-style causal rolling std (ddof=0)."""
    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    if T < window:
        return out
    # Center globally by a rough constant (0 for returns) then use sliding window
    # Using stride_tricks gives exact centered variance with zero catastrophic cancellation
    from numpy.lib.stride_tricks import sliding_window_view

    win = sliding_window_view(arr, window, axis=0)  # (T - w + 1, N, w)
    out[window - 1 :] = np.std(win, axis=2, ddof=0)
    return out


def _rolling_cumret(returns: np.ndarray, window: int, skip: int = 0) -> np.ndarray:
    """Causal compounded return over ``[t - window - skip + 1, t - skip]``."""
    log_r = np.log1p(np.clip(returns, -0.999999, None))
    s = _rolling_sum(log_r, window)
    if skip > 0:
        shifted = np.full_like(s, np.nan)
        shifted[skip:] = s[:-skip]
        s = shifted
    return np.expm1(s)


def _rolling_beta_and_ivol(
    returns: np.ndarray,
    market: np.ndarray,
    beta_window: int = 126,
    ivol_window: int = 63,
) -> tuple[np.ndarray, np.ndarray]:
    """Causal rolling OLS market beta and idiosyncratic volatility."""
    from numpy.lib.stride_tricks import sliding_window_view

    T, N = returns.shape
    betas = np.full((T, N), np.nan, dtype=np.float64)
    if T >= beta_window:
        r_win = sliding_window_view(returns, beta_window, axis=0)  # (T-w+1, N, w)
        m_win = sliding_window_view(market, beta_window, axis=0)  # (T-w+1, w)
        mc = m_win - m_win.mean(axis=1, keepdims=True)
        var_m = np.mean(mc * mc, axis=1)  # (T-w+1,)
        rc = r_win - r_win.mean(axis=2, keepdims=True)
        cov_rm = np.mean(rc * mc[:, None, :], axis=2)  # (T-w+1, N)
        safe_var = np.where(var_m > 1e-12, var_m, 1.0)
        b = cov_rm / safe_var[:, None]
        b = np.where(var_m[:, None] > 1e-12, b, 1.0)
        betas[beta_window - 1 :] = b

    # Compute causal idiosyncratic residual volatility over trailing ivol_window
    # using the causal beta available within the window (trailing regression on ivol_window)
    ivol = np.full((T, N), np.nan, dtype=np.float64)
    if T >= ivol_window:
        r_w = sliding_window_view(returns, ivol_window, axis=0)
        m_w = sliding_window_view(market, ivol_window, axis=0)
        mc = m_w - m_w.mean(axis=1, keepdims=True)
        var_m = np.mean(mc * mc, axis=1)
        rc = r_w - r_w.mean(axis=2, keepdims=True)
        cov_rm = np.mean(rc * mc[:, None, :], axis=2)
        b_loc = np.where(
            var_m[:, None] > 1e-12, cov_rm / np.where(var_m > 1e-12, var_m, 1.0)[:, None], 1.0
        )
        resid = rc - b_loc[:, :, None] * mc[:, None, :]
        ivol[ivol_window - 1 :] = np.sqrt(np.mean(resid * resid, axis=2))

    return betas, ivol


def _rolling_downside_vol(returns: np.ndarray, window: int = 63) -> np.ndarray:
    neg = np.minimum(returns, 0.0)
    return np.sqrt(_rolling_mean(neg * neg, window))


def _rolling_skew(returns: np.ndarray, window: int = 63) -> np.ndarray:
    from numpy.lib.stride_tricks import sliding_window_view

    T, N = returns.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    if T < window:
        return out
    w = sliding_window_view(returns, window, axis=0)
    xc = w - w.mean(axis=2, keepdims=True)
    m2 = np.mean(xc * xc, axis=2)
    m3 = np.mean(xc * xc * xc, axis=2)
    sd3 = np.power(np.maximum(m2, 1e-18), 1.5)
    out[window - 1 :] = np.where(m2 > 1e-14, m3 / sd3, 0.0)
    return out


def _rolling_autocorr(returns: np.ndarray, window: int = 21) -> np.ndarray:
    """Causal lag-1 return autocorrelation over trailing ``window`` pairs."""
    from numpy.lib.stride_tricks import sliding_window_view

    T, N = returns.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    if T < window + 1:
        return out
    x_prev = sliding_window_view(returns[:-1], window, axis=0)  # (T-w, N, w)
    x_curr = sliding_window_view(returns[1:], window, axis=0)  # (T-w, N, w)
    xp = x_prev - x_prev.mean(axis=2, keepdims=True)
    xc = x_curr - x_curr.mean(axis=2, keepdims=True)
    num = np.mean(xp * xc, axis=2)
    den = np.sqrt(np.mean(xp * xp, axis=2) * np.mean(xc * xc, axis=2))
    out[window:] = np.where(den > 1e-14, num / np.maximum(den, 1e-14), 0.0)
    return out


def cross_section_standardize(raw: np.ndarray, clip: float = 4.0) -> np.ndarray:
    """Strictly causal per-day cross-sectional z-scoring with winsorization.

    Non-finite values (e.g. during initial feature warmup) are safely mapped to 0.0
    after cross-sectional centering so every output cell is finite.
    """
    T, N, K = raw.shape
    out = np.zeros((T, N, K), dtype=np.float64)
    for k in range(K):
        mat = raw[:, :, k]
        valid = np.isfinite(mat)
        counts = valid.sum(axis=1)
        ok_rows = counts >= 2
        if not np.any(ok_rows):
            continue
        sub = mat[ok_rows]
        sub_v = valid[ok_rows]
        # Compute mean and std strictly across valid assets on each day
        safe = np.where(sub_v, sub, 0.0)
        cnt = sub_v.sum(axis=1, keepdims=True).astype(np.float64)
        mean = safe.sum(axis=1, keepdims=True) / cnt
        diff = np.where(sub_v, sub - mean, 0.0)
        var = (diff * diff).sum(axis=1, keepdims=True) / cnt
        std = np.sqrt(var)
        z = np.where(std > 1e-12, diff / np.where(std > 1e-12, std, 1.0), 0.0)
        z = np.clip(z, -clip, clip)
        # Re-center valid entries after clipping so cross-sectional mean == 0
        z_valid = np.where(sub_v, z, 0.0)
        z_mean = z_valid.sum(axis=1, keepdims=True) / cnt
        z = np.where(sub_v, z - z_mean, 0.0)
        out[ok_rows, :, k] = z
    return out


def build_equity_features(panel: MarketPanel) -> np.ndarray:
    """Build 13 strictly causal cross-sectional characteristics from US equity OHLCV."""
    if panel.close is None or panel.high is None or panel.low is None or panel.volume is None:
        raise ValueError("build_equity_features requires OHLCV fields on MarketPanel.")

    r = panel.returns
    m = panel.market_returns
    dollar_vol = np.maximum(panel.close * panel.volume, 1.0)

    rev_5d = -_rolling_cumret(r, 5, skip=0)
    rev_21d = -_rolling_cumret(r, 21, skip=0)
    mom_6_1 = _rolling_cumret(r, 105, skip=21)
    mom_12_1 = _rolling_cumret(r, 231, skip=21)

    vol_21 = _rolling_std(r, 21)
    vol_126 = _rolling_std(r, 126)
    vol_scaled_mom = mom_12_1 / np.maximum(vol_126, 1e-4)

    beta_126, ivol_63 = _rolling_beta_and_ivol(r, m, beta_window=126, ivol_window=63)
    down_63 = _rolling_downside_vol(r, 63)

    adv_21 = _rolling_mean(dollar_vol, 21)
    log_adv_21 = np.log(np.maximum(adv_21, 1.0))

    amihud_raw = _rolling_mean(np.abs(r) / dollar_vol, 21)
    amihud_21 = np.log(np.maximum(amihud_raw, 1e-16))

    hl_daily = np.log(np.maximum(panel.high / np.maximum(panel.low, 1e-8), 1.0))
    hl_21 = np.log(np.maximum(_rolling_mean(hl_daily, 21), 1e-6))

    raw = np.stack(
        [
            rev_5d,
            rev_21d,
            mom_6_1,
            mom_12_1,
            vol_scaled_mom,
            np.log(np.maximum(vol_21, 1e-6)),
            np.log(np.maximum(vol_126, 1e-6)),
            beta_126,
            np.log(np.maximum(ivol_63, 1e-6)),
            np.log(np.maximum(down_63, 1e-6)),
            log_adv_21,
            amihud_21,
            hl_21,
        ],
        axis=2,
    )
    return cross_section_standardize(raw, clip=4.0)


def build_kf49_features(panel: MarketPanel) -> np.ndarray:
    """Build 13 strictly causal return-based characteristics for Ken French 49 Industries."""
    r = panel.returns
    m = panel.market_returns

    rev_5d = -_rolling_cumret(r, 5, skip=0)
    rev_21d = -_rolling_cumret(r, 21, skip=0)
    mom_3_1 = _rolling_cumret(r, 42, skip=21)
    mom_6_1 = _rolling_cumret(r, 105, skip=21)
    mom_12_1 = _rolling_cumret(r, 231, skip=21)

    vol_21 = _rolling_std(r, 21)
    vol_126 = _rolling_std(r, 126)
    vol_scaled_mom = mom_12_1 / np.maximum(vol_126, 1e-4)

    beta_126, ivol_63 = _rolling_beta_and_ivol(r, m, beta_window=126, ivol_window=63)
    down_63 = _rolling_downside_vol(r, 63)
    skew_63 = _rolling_skew(r, 63)
    ac_21 = _rolling_autocorr(r, 21)

    raw = np.stack(
        [
            rev_5d,
            rev_21d,
            mom_3_1,
            mom_6_1,
            mom_12_1,
            vol_scaled_mom,
            np.log(np.maximum(vol_21, 1e-6)),
            np.log(np.maximum(vol_126, 1e-6)),
            beta_126,
            np.log(np.maximum(ivol_63, 1e-6)),
            np.log(np.maximum(down_63, 1e-6)),
            skew_63,
            ac_21,
        ],
        axis=2,
    )
    return cross_section_standardize(raw, clip=4.0)


def estimate_equity_costs(
    panel: MarketPanel,
    *,
    base_bps: float = 2.0,
    min_bps: float = 2.0,
    max_bps: float = 20.0,
    impact_scale: float = 2.5,
    window: int = 63,
) -> np.ndarray:
    """Causal time-varying one-way transaction costs (decimal) calibrated to vol & ADV.

    Formula at day ``t`` for stock ``i`` (using only trailing ``window`` days):
        ``bps_{t,i} = clip(base_bps + impact_scale * (sigma / 0.015) / sqrt(ADV / 1e8), min, max)``

    For a liquid S&P 500 stock (ADV ~$100M, daily vol ~1.5%), this produces ~4.5 bps
    one-way; for mega-cap names (ADV ~$1B), ~2.8 bps; for smaller/volatile names or
    during market-stress volatility spikes, up to 20 bps.
    """
    if panel.close is None or panel.volume is None:
        raise ValueError("estimate_equity_costs requires close and volume on MarketPanel.")

    dv = np.maximum(panel.close * panel.volume, 1e4)
    adv = _rolling_mean(dv, window)
    vol = _rolling_std(panel.returns, window)

    # Fill initial warmup rows (< window - 1) using expanding causal estimate
    T, N = panel.returns.shape
    for t in range(min(window - 1, T)):
        adv[t] = dv[: t + 1].mean(axis=0)
        vol[t] = panel.returns[: t + 1].std(axis=0) if t > 0 else 0.015

    vol_norm = np.maximum(vol, 0.005) / 0.015
    adv_norm = np.sqrt(np.maximum(adv, 1e5) / 1e8)
    bps = np.clip(base_bps + impact_scale * vol_norm / adv_norm, min_bps, max_bps)
    return (bps * 1e-4).astype(np.float64)


def estimate_kf49_costs(
    panel: MarketPanel,
    *,
    min_bps: float = 5.0,
    max_bps: float = 10.0,
    window: int = 63,
) -> np.ndarray:
    """Causal time-varying one-way execution costs (5–10 bps) for sector/industry baskets."""
    vol = _rolling_std(panel.returns, window)
    T, N = panel.returns.shape
    for t in range(min(window - 1, T)):
        vol[t] = panel.returns[: t + 1].std(axis=0) if t > 0 else 0.012
    # Linear scaling in daily vol around typical 1.2% daily sector vol
    bps = np.clip(5.0 + 2.0 * (np.maximum(vol, 0.004) / 0.012), min_bps, max_bps)
    return (bps * 1e-4).astype(np.float64)
