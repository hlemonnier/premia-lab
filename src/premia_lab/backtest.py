"""Close-to-close backtest simulator with exact drift and transaction-cost accounting.

Timing contract
---------------
* At close of day ``t``, the policy has observed ``returns[:t + 1]`` and
  ``characteristics[:t + 1]``.
* It computes target portfolio weights ``w_t`` held over day ``t + 1``,
  earning gross return ``g_{t+1} = w_t @ R_{t+1}``.
* Before choosing ``w_t`` at close ``t``, previous weights ``w_{t-1}`` have
  drifted to ``h_t = w_{t-1} * (1 + R_t) / (1 + g_t)``.
* Closing rebalance cost on day ``t`` is charged on actual trades around drifted
  holdings: ``f_t = sum(c_eff * |w_t - h_t|) + 0.5 * quad_impact * sum((w_t - h_t)^2)``.
* Net return on day ``t`` is ``n_t = g_t - f_t``.
* On ``start_day``, positions start at zero (``g = 0``); when ``free_first_trade``
  is True (default), the opening rebalance fee is zero and that opening row is
  dropped from scored metrics so scored observations correspond strictly to
  days ``[start_day + 1, T - 1)``.
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

import numpy as np


@dataclass(frozen=True)
class BacktestResult:
    """Complete daily ledger and timing summary from a single replay."""

    policy_name: str
    start_day: int
    scored_indices: np.ndarray
    scored_dates: Optional[np.ndarray]
    gross_returns: np.ndarray
    net_returns: np.ndarray
    costs: np.ndarray
    turnover: np.ndarray
    gross_exposure: np.ndarray
    net_exposure: np.ndarray
    weights: np.ndarray  # shape (len(scored_indices), N), post-close targets on scored days
    opening_weights: np.ndarray  # shape (N,), target chosen at start_day
    all_weights: np.ndarray  # shape (T - 1 - start_day, N), targets for days [start_day, T - 1)
    market_returns: np.ndarray  # equal-weight market return on scored days
    forecast_seconds: float
    rebalance_seconds: float
    average_rebalance_ms: float
    cost_multiplier: float
    quad_impact: float
    metadata: dict[str, Any] = field(default_factory=dict)
    spread_costs: Optional[np.ndarray] = None
    impact_costs: Optional[np.ndarray] = None
    max_adv_participation: Optional[np.ndarray] = None
    ex_ante_vol: Optional[np.ndarray] = None
    aum: float = 0.0
    impact_coeff: float = 0.5


def _positional_and_all_params(fn: Callable[..., Any]) -> tuple[list[str], frozenset[str]]:
    """Return the ordered positional and the complete parameter names of ``fn``."""
    params = inspect.signature(fn).parameters
    positional = [
        p.name
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return positional, frozenset(params)


def _call_rebalance(
    policy: Any,
    rebalance_params: tuple[list[str], frozenset[str]] | None,
    observed_day: int,
    forecast_bundle: Any,
    returns_history: np.ndarray,
    characteristics_history: np.ndarray,
    drifted_positions: np.ndarray,
    trading_costs: np.ndarray,
    quad_impact: float = 0.0,
    *,
    adv: Optional[np.ndarray] = None,
    sigma: Optional[np.ndarray] = None,
    aum: float = 0.0,
    impact_coeff: float = 0.5,
) -> np.ndarray:
    """Dispatch cleanly to either PremiaPolicy v2/v3 or legacy 5-arg policies.

    Note on indexing:
    * ``observed_day`` is the close index ``t`` whose return ``R[t]`` was just observed
      (so ``len(returns_history) == t + 1``).
    * ``target_day = observed_day + 1`` is the next return index ``s`` earned by the
      returned weights ``w_t`` (matching ``forecast_bundle.expected_returns[s]`` and
      ``PremiaPolicy.rebalance(step_idx=s, ...)``).

    ``rebalance_params`` is :func:`_positional_and_all_params` of ``policy.rebalance``, looked up
    once per replay (``None`` for policies with ``rebalance_step``).
    """
    target_day = observed_day + 1

    if rebalance_params is None:
        out = policy.rebalance_step(
            target_day,
            forecast_bundle,
            returns_history,
            characteristics_history,
            drifted_positions,
            trading_costs,
        )
        return np.asarray(out, dtype=np.float64)

    rebal_fn: Callable[..., Any] = policy.rebalance
    params, all_params = rebalance_params

    # v2/v3 PremiaPolicy & GarleanuPedersenPolicy convention:
    # rebalance(step_idx, forecast_bundle, history_returns, history_characteristics,
    #           held_positions, costs, quad_impact=0.0, adv=None, sigma=None,
    #           aum=0.0, impact_coeff=None)
    # where step_idx == target_day == len(history_returns).
    if params and params[0] in ("step_idx", "day", "t", "target_day", "day_idx"):
        extra_kwargs: dict[str, Any] = {}
        if "quad_impact" in all_params:
            extra_kwargs["quad_impact"] = quad_impact
        if aum > 0.0:
            if "adv" in all_params and adv is not None:
                extra_kwargs["adv"] = adv
            if "sigma" in all_params and sigma is not None:
                extra_kwargs["sigma"] = sigma
            if "aum" in all_params:
                extra_kwargs["aum"] = aum
            if "impact_coeff" in all_params:
                extra_kwargs["impact_coeff"] = impact_coeff
        out = rebal_fn(
            target_day,
            forecast_bundle,
            returns_history,
            characteristics_history,
            drifted_positions,
            trading_costs,
            **extra_kwargs,
        )
        return np.asarray(out, dtype=np.float64)

    # Legacy / baseline 5-arg convention:
    # rebalance(held, expected_next, returns_hist, characteristics_hist, trading_costs)
    if forecast_bundle is None:
        next_forecast = None
    elif isinstance(forecast_bundle, np.ndarray):
        next_forecast = forecast_bundle[target_day]
    elif hasattr(forecast_bundle, "expected_returns"):
        next_forecast = forecast_bundle.expected_returns[target_day]
    else:
        next_forecast = forecast_bundle[target_day]

    out = rebal_fn(
        drifted_positions,
        next_forecast,
        returns_history,
        characteristics_history,
        trading_costs,
    )
    return np.asarray(out, dtype=np.float64)


class LegacyN0Adapter:
    """Optional read-only wrapper around the legacy v1 ``benchmarks.legacy_n0.N0Policy``.

    Lazily imports ``benchmarks.legacy_n0`` only when instantiated so core
    ``premia_lab`` has zero dependency on ``scikit-learn`` or the legacy runtime.
    """

    name: str = "legacy_n0"

    def __init__(self) -> None:
        try:
            from benchmarks.legacy_n0 import N0Policy  # type: ignore[import-not-found]
        except Exception as exc:  # pragma: no cover - optional legacy bridge
            raise ImportError(
                "LegacyN0Adapter requires `benchmarks.legacy_n0` and `scikit-learn`."
            ) from exc
        self._policy = N0Policy()

    def forecast(self, returns: np.ndarray, characteristics: np.ndarray) -> np.ndarray:
        return np.asarray(self._policy.forecast(returns, characteristics), dtype=np.float64)

    def rebalance(
        self,
        held_positions: np.ndarray,
        expected_returns: np.ndarray,
        returns_history: np.ndarray,
        characteristics_history: np.ndarray,
        trading_costs: np.ndarray,
    ) -> np.ndarray:
        return np.asarray(
            self._policy.rebalance(
                held_positions,
                expected_returns,
                returns_history,
                characteristics_history,
                trading_costs,
            ),
            dtype=np.float64,
        )


def run_backtest(
    returns: np.ndarray,
    characteristics: np.ndarray,
    costs: np.ndarray,
    policy: Any,
    start_day: int = 252,
    *,
    cost_multiplier: float = 1.0,
    quad_impact: float = 0.0,
    free_first_trade: bool = True,
    policy_sees_effective_costs: bool = True,
    dates: Optional[Sequence[Any]] = None,
    policy_name: Optional[str] = None,
    market_returns: Optional[np.ndarray] = None,
    end_day: Optional[int] = None,
    precomputed_forecast: Any = None,
    precomputed_forecast_seconds: float = 0.0,
    aum: float = 0.0,
    adv: Optional[np.ndarray] = None,
    sigma: Optional[np.ndarray] = None,
    impact_coeff: Optional[float] = None,
) -> BacktestResult:
    """Execute a strictly causal close-to-close portfolio replay.

    Parameters
    ----------
    returns : ndarray, shape (T, N)
        Daily simple asset returns.
    characteristics : ndarray, shape (T, N, K)
        Cross-sectional characteristics observed at close of each day.
    costs : ndarray, shape (N,) or (T, N)
        Nonnegative one-way proportional transaction cost rates (e.g. 0.0005 = 5 bps).
    policy : object
        Implements ``forecast(returns, characteristics)`` (optional) and ``rebalance(...)``.
    start_day : int, default 252
        Zero-based day index of the opening rebalance. First scored return is ``start_day + 1``.
    cost_multiplier : float, default 1.0
        Multiplicative stress factor applied to one-way proportional costs.
    quad_impact : float, default 0.0
        Optional quadratic market-impact coefficient: adds ``0.5 * quad_impact * ||w - h||_2^2``.
    free_first_trade : bool, default True
        If True, opening rebalance on ``start_day`` incurs zero fee and is omitted from scored rows.
    policy_sees_effective_costs : bool, default True
        If True, the policy receives ``costs * cost_multiplier`` so it can adapt turnover.
    dates : sequence, optional
        Length-``T`` sequence of dates aligned with ``returns``.
    policy_name : str, optional
        Display name recorded in the result.
    market_returns : ndarray, optional, shape (T,)
        Benchmark market returns; defaults to equal-weight cross-sectional mean of ``returns``.
    end_day : int, optional
        Exclusive end index for input slice (defaults to ``T``). Rebalances run over
        ``range(start_day, end_day - 1)``.
    impact_coeff : float, optional
        Almgren-Chriss coefficient ``Y`` charged by the ledger and passed to the policy. Defaults
        to ``policy.config.impact_coeff`` when the policy has one, else 0.5.
    """
    if impact_coeff is None:
        impact_coeff = getattr(getattr(policy, "config", None), "impact_coeff", 0.5)
    r = np.asarray(returns, dtype=np.float64)
    x = np.asarray(characteristics, dtype=np.float64)
    c = np.asarray(costs, dtype=np.float64)

    if r.ndim != 2:
        raise ValueError(f"returns must be 2D (T, N), got shape {r.shape}.")
    T_full, N = r.shape
    T = T_full if end_day is None else int(end_day)
    if T <= start_day + 2 or T > T_full:
        raise ValueError(
            f"Need start_day + 2 < end_day <= T_full; got start={start_day}, end={T}, T={T_full}."
        )
    if N < 2:
        raise ValueError(f"Need at least 2 assets, got N={N}.")
    if x.ndim != 3 or x.shape[:2] != (T_full, N) or x.shape[2] < 1:
        raise ValueError(
            f"characteristics must be (T, N, K) with K>=1, got {x.shape} vs returns {r.shape}."
        )
    if c.ndim == 1:
        if c.shape != (N,):
            raise ValueError(f"1D costs must have shape ({N},), got {c.shape}.")
    elif c.ndim == 2:
        if c.shape != (T_full, N):
            raise ValueError(f"2D costs must have shape ({T_full}, {N}), got {c.shape}.")
    else:
        raise ValueError(f"costs must be 1D (N,) or 2D (T, N), got {c.shape}.")

    r_slice = r[:T]
    x_slice = x[:T]
    c_slice = c[:T] if c.ndim == 2 else c

    if not (
        np.isfinite(r_slice).all() and np.isfinite(x_slice).all() and np.isfinite(c_slice).all()
    ):
        raise ValueError("returns, characteristics, and costs must all be finite.")
    if (c_slice < 0.0).any():
        raise ValueError("trading costs must be nonnegative.")
    if cost_multiplier < 0.0 or quad_impact < 0.0:
        raise ValueError("cost_multiplier and quad_impact must be nonnegative.")
    if aum < 0.0 or impact_coeff < 0.0:
        raise ValueError("aum and impact_coeff must be nonnegative.")

    adv_slice: Optional[np.ndarray] = None
    sigma_slice: Optional[np.ndarray] = None
    use_sqrt_impact = aum > 0.0 and adv is not None and sigma is not None
    if aum > 0.0 and (adv is None or sigma is None):
        raise ValueError("Both adv and sigma must be provided when aum > 0.")
    if adv is not None:
        adv_arr = np.asarray(adv, dtype=np.float64)
        if adv_arr.ndim == 1 and adv_arr.shape == (N,):
            adv_slice = adv_arr
        elif adv_arr.ndim == 2 and adv_arr.shape == (T_full, N):
            adv_slice = adv_arr[:T]
        else:
            raise ValueError(f"adv must have shape ({N},) or ({T_full}, {N}), got {adv_arr.shape}.")
        if not np.isfinite(adv_slice).all() or (adv_slice <= 0.0).any():
            raise ValueError("adv must be finite and strictly positive.")
    if sigma is not None:
        sig_arr = np.asarray(sigma, dtype=np.float64)
        if sig_arr.ndim == 1 and sig_arr.shape == (N,):
            sigma_slice = sig_arr
        elif sig_arr.ndim == 2 and sig_arr.shape == (T_full, N):
            sigma_slice = sig_arr[:T]
        else:
            raise ValueError(
                f"sigma must have shape ({N},) or ({T_full}, {N}), got {sig_arr.shape}."
            )
        if not np.isfinite(sigma_slice).all() or (sigma_slice < 0.0).any():
            raise ValueError("sigma must be finite and nonnegative.")

    if market_returns is not None:
        mkt_full = np.asarray(market_returns, dtype=np.float64)
        if mkt_full.shape != (T_full,):
            raise ValueError(f"market_returns must have shape ({T_full},), got {mkt_full.shape}.")
        mkt_slice = mkt_full[:T]
    else:
        mkt_slice = r_slice.mean(axis=1)

    dates_arr: Optional[np.ndarray] = None
    if dates is not None:
        dates_arr = np.asarray(dates)
        if len(dates_arr) != T_full:
            raise ValueError(f"dates length {len(dates_arr)} does not match T={T_full}.")

    name = policy_name or getattr(policy, "name", type(policy).__name__)

    # 1. Reset state (if stateful) and run causal forecast stage
    if hasattr(policy, "reset") and callable(policy.reset):
        policy.reset()

    if precomputed_forecast is not None:
        forecast_bundle = precomputed_forecast
        forecast_seconds = float(precomputed_forecast_seconds)
    else:
        t0 = time.perf_counter()
        if hasattr(policy, "forecast") and callable(policy.forecast):
            forecast_bundle = policy.forecast(r_slice, x_slice)
        else:
            forecast_bundle = None
        forecast_seconds = time.perf_counter() - t0

    # 2. Sequential close-to-close rebalance loop
    n_steps = (T - 1) - start_day
    positions = np.zeros(N, dtype=np.float64)
    all_weights = np.empty((n_steps, N), dtype=np.float64)
    gross_all = np.empty(n_steps, dtype=np.float64)
    fees_all = np.empty(n_steps, dtype=np.float64)
    spread_all = np.empty(n_steps, dtype=np.float64)
    impact_all = np.zeros(n_steps, dtype=np.float64)
    max_part_all = np.zeros(n_steps, dtype=np.float64)
    ex_ante_vol_all = np.full(n_steps, np.nan, dtype=np.float64)
    turnover_all = np.empty(n_steps, dtype=np.float64)
    rebalance_latencies = np.empty(n_steps, dtype=np.float64)
    alloc_calls = 0
    alloc_fallbacks = 0
    alloc_iters_sum = 0.0
    alloc_statuses: dict[str, int] = {}
    trade_parts_list: list[np.ndarray] = []

    steps_directly = hasattr(policy, "rebalance_step") and callable(policy.rebalance_step)
    rebalance_params = None if steps_directly else _positional_and_all_params(policy.rebalance)

    for step_i, observed_day in enumerate(range(start_day, T - 1)):
        day_ret = r_slice[observed_day]
        earned = float(positions @ day_ret)
        if not np.isfinite(earned) or earned <= -1.0:
            raise RuntimeError(
                f"Portfolio ruin/nonfinite return on day {observed_day}: gross_return={earned}."
            )
        drifted = positions * (1.0 + day_ret) / (1.0 + earned)

        base_cost_t = c_slice[observed_day] if c.ndim == 2 else c_slice
        eff_cost_t = base_cost_t * float(cost_multiplier)
        policy_cost_t = eff_cost_t if policy_sees_effective_costs else base_cost_t

        adv_t = (
            (adv_slice[observed_day] if adv_slice.ndim == 2 else adv_slice)
            if adv_slice is not None
            else None
        )
        sigma_t = (
            (sigma_slice[observed_day] if sigma_slice.ndim == 2 else sigma_slice)
            if sigma_slice is not None
            else None
        )

        tic = time.perf_counter()
        target = _call_rebalance(
            policy=policy,
            rebalance_params=rebalance_params,
            observed_day=observed_day,
            forecast_bundle=forecast_bundle,
            returns_history=r_slice[: observed_day + 1],
            characteristics_history=x_slice[: observed_day + 1],
            drifted_positions=drifted,
            trading_costs=policy_cost_t,
            quad_impact=float(quad_impact),
            adv=adv_t,
            sigma=sigma_t,
            aum=float(aum),
            impact_coeff=float(impact_coeff),
        )
        rebalance_latencies[step_i] = time.perf_counter() - tic

        alloc_info = getattr(policy, "last_allocator_info", None)
        if isinstance(alloc_info, dict):
            alloc_calls += 1
            st = str(alloc_info.get("status", "unknown"))
            alloc_statuses[st] = alloc_statuses.get(st, 0) + 1
            if not st.startswith("ok"):
                alloc_fallbacks += 1
            if "iterations" in alloc_info:
                alloc_iters_sum += float(alloc_info["iterations"])
            elif "iters" in alloc_info:
                alloc_iters_sum += float(alloc_info["iters"])
            if "ex_ante_vol" in alloc_info and alloc_info["ex_ante_vol"] is not None:
                val_vol = float(alloc_info["ex_ante_vol"])
                if np.isfinite(val_vol):
                    ex_ante_vol_all[step_i] = val_vol

        if target.shape != (N,) or not np.isfinite(target).all():
            raise ValueError(
                f"Policy {name!r} returned invalid weights on day {observed_day}: "
                f"shape={target.shape}."
            )

        delta = target - drifted
        abs_delta = np.abs(delta)
        day_turnover = float(abs_delta.sum())
        if observed_day == start_day and free_first_trade:
            spread_fee = 0.0
            impact_fee = 0.0
            fee = 0.0
            day_max_part = 0.0
        else:
            spread_fee = float(eff_cost_t @ abs_delta)
            impact_fee = 0.0
            if quad_impact > 0.0:
                impact_fee += 0.5 * float(quad_impact) * float(delta @ delta)
            day_max_part = 0.0
            if use_sqrt_impact and adv_t is not None and sigma_t is not None:
                part = (float(aum) * abs_delta) / np.maximum(adv_t, 1.0)
                impact_fee += float(
                    np.sum(float(impact_coeff) * sigma_t * np.sqrt(part) * abs_delta)
                )
                day_max_part = float(np.max(part))
                nz = part[abs_delta > 1e-12]
                if nz.size > 0:
                    trade_parts_list.append(nz)
            fee = spread_fee + impact_fee

        all_weights[step_i] = target
        gross_all[step_i] = earned
        spread_all[step_i] = spread_fee
        impact_all[step_i] = impact_fee
        max_part_all[step_i] = day_max_part
        fees_all[step_i] = fee
        turnover_all[step_i] = day_turnover
        positions = target

    # Drop opening row (start_day) from scored series to match close-to-close accounting
    score_offset = 1 if free_first_trade else 0
    scored_indices = np.arange(start_day + score_offset, T - 1, dtype=np.int64)
    scored_dates = dates_arr[scored_indices] if dates_arr is not None else None

    gross = gross_all[score_offset:]
    fees = fees_all[score_offset:]
    spread_scored = spread_all[score_offset:]
    impact_scored = impact_all[score_offset:]
    max_part_scored = max_part_all[score_offset:]
    net = gross - fees
    scored_weights = all_weights[score_offset:]
    scored_turnover = turnover_all[score_offset:]
    gross_exp = np.abs(scored_weights).sum(axis=1)
    net_exp = scored_weights.sum(axis=1)
    scored_mkt = mkt_slice[scored_indices]

    # Strictly causal 1-day alignment: ex_ante_vol computed at close t-1 predicts gross[t]
    if score_offset == 1:
        aligned_vol = ex_ante_vol_all[:-1]
    else:
        aligned_vol = np.concatenate(([np.nan], ex_ante_vol_all[:-1]))
    scored_ex_ante_vol = aligned_vol if np.isfinite(aligned_vol).any() else None

    rebal_total = float(rebalance_latencies.sum())
    avg_rebal_ms = 1000.0 * float(rebalance_latencies.mean())

    meta: dict[str, Any] = {}
    if alloc_calls > 0:
        meta["allocator"] = {
            "calls": alloc_calls,
            "fallbacks": alloc_fallbacks,
            "fallback_rate": float(alloc_fallbacks / alloc_calls),
            "mean_iters": float(alloc_iters_sum / alloc_calls),
            "statuses": alloc_statuses,
        }
    if use_sqrt_impact:
        all_parts = np.concatenate(trade_parts_list) if trade_parts_list else np.zeros(1)
        meta["participation"] = {
            "max_adv_participation": float(np.max(max_part_scored))
            if max_part_scored.size
            else 0.0,
            "p99_daily_max_participation": (
                float(np.percentile(max_part_scored, 99)) if max_part_scored.size else 0.0
            ),
            "p99_trade_participation": float(np.percentile(all_parts, 99)),
            "pct_days_above_2pct_adv": (
                float(100.0 * np.mean(max_part_scored > 0.02)) if max_part_scored.size else 0.0
            ),
        }

    return BacktestResult(
        policy_name=name,
        start_day=start_day,
        scored_indices=scored_indices,
        scored_dates=scored_dates,
        gross_returns=gross,
        net_returns=net,
        costs=fees,
        turnover=scored_turnover,
        gross_exposure=gross_exp,
        net_exposure=net_exp,
        weights=scored_weights,
        opening_weights=all_weights[0].copy(),
        all_weights=all_weights,
        market_returns=scored_mkt,
        forecast_seconds=float(forecast_seconds),
        rebalance_seconds=rebal_total,
        average_rebalance_ms=avg_rebal_ms,
        cost_multiplier=float(cost_multiplier),
        quad_impact=float(quad_impact),
        metadata=meta,
        spread_costs=spread_scored,
        impact_costs=impact_scored,
        max_adv_participation=max_part_scored if use_sqrt_impact else None,
        ex_ante_vol=scored_ex_ante_vol,
        aum=float(aum),
        impact_coeff=float(impact_coeff),
    )


def slice_result(result: BacktestResult, mask: np.ndarray) -> BacktestResult:
    """Slice a BacktestResult along its scored-day axis (e.g. for Dev/Val/OOS reporting)."""
    m = np.asarray(mask, dtype=bool)
    if m.shape != (len(result.net_returns),):
        raise ValueError(
            f"Mask shape {m.shape} does not match scored length {len(result.net_returns)}."
        )
    return BacktestResult(
        policy_name=result.policy_name,
        start_day=result.start_day,
        scored_indices=result.scored_indices[m],
        scored_dates=result.scored_dates[m] if result.scored_dates is not None else None,
        gross_returns=result.gross_returns[m],
        net_returns=result.net_returns[m],
        costs=result.costs[m],
        turnover=result.turnover[m],
        gross_exposure=result.gross_exposure[m],
        net_exposure=result.net_exposure[m],
        weights=result.weights[m],
        opening_weights=result.opening_weights,
        all_weights=result.all_weights,
        market_returns=result.market_returns[m],
        forecast_seconds=result.forecast_seconds,
        rebalance_seconds=result.rebalance_seconds,
        average_rebalance_ms=result.average_rebalance_ms,
        cost_multiplier=result.cost_multiplier,
        quad_impact=result.quad_impact,
        metadata=dict(result.metadata),
        spread_costs=result.spread_costs[m] if result.spread_costs is not None else None,
        impact_costs=result.impact_costs[m] if result.impact_costs is not None else None,
        max_adv_participation=(
            result.max_adv_participation[m] if result.max_adv_participation is not None else None
        ),
        ex_ante_vol=result.ex_ante_vol[m] if result.ex_ante_vol is not None else None,
        aum=result.aum,
        impact_coeff=result.impact_coeff,
    )
