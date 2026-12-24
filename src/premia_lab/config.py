"""Configuration and named presets for premia_lab v2.

Every field on :class:`PremiaConfig` is honored directly by the pipeline;
no hidden module constants override configuration values.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Literal

StandardizationMode = Literal["rank_gauss", "winsorized_z"]
BetaShrinkageMode = Literal["vasicek", "blume", "none"]
FactorCovShrinkageMode = Literal["ledoit_wolf", "fixed", "none"]
EstimatorMode = Literal["gls", "wls", "ols"]
VolTargetMode = Literal["cap", "scale"]


@dataclass(frozen=True)
class PremiaConfig:
    """Complete, transparent hyperparameter specification for :class:`PremiaPolicy`."""

    # --- Cross-sectional feature transforms & causal betas ---
    standardization: StandardizationMode = "rank_gauss"
    feature_clip: float = 4.0
    include_quadratic: bool = False
    beta_window: int = 252
    beta_min_days: int = 20
    beta_shrinkage: bool = True
    beta_shrinkage_method: BetaShrinkageMode = "vasicek"
    beta_shrink_step: int = 21

    # --- Factor & idiosyncratic risk model ---
    factor_half_life: float = 126.0
    specific_half_life: float = 126.0
    specific_shrinkage: float = 0.20
    variance_floor: float = 1e-6
    include_beta_in_risk: bool = True
    factor_cov_shrinkage: FactorCovShrinkageMode = "ledoit_wolf"
    factor_cov_fixed_shrinkage: float = 0.15
    estimation_error_debias: bool = True
    factor_risk_scale: float = 1.0
    conditional_vol_scaling: bool = True
    vol_fast_half_lives: tuple[float, float, float] = (5.0, 21.0, 63.0)
    vol_refit_window: int = 504
    vol_refit_step: int = 21
    vol_qlike_ridge: float = 0.5
    vol_scale_min: float = 0.5
    vol_scale_max: float = 2.5
    latent_pca_factors: int = 0
    pca_half_life: float = 126.0
    pca_refit_step: int = 5

    # --- Premia estimation ---
    estimator_mode: EstimatorMode = "gls"
    slow_half_life: float = 1008.0
    fast_half_life: float = 252.0
    fast_blend: float = 0.50
    ridge: float = 0.10
    min_training_days: int = 126
    warmup_ramp_days: int = 63
    include_beta_in_alpha: bool = True
    eb_shrinkage: bool = True
    eb_strength: float = 1.0
    eb_elementwise_prior: float = 1.0
    decay_aware_blending: bool = True
    gp_cost_aversion: float = 1.5
    persistence_half_life: float = 63.0

    # --- Pooled cross-sectional idiosyncratic residual overlay ---
    use_residual_alpha: bool = False
    residual_half_life: float = 5.0
    residual_slope_half_life: float = 252.0
    residual_min_days: int = 126
    residual_eb_strength: float = 2.0
    residual_slope_cap: float = 0.25
    residual_rms_cap_ratio: float = 0.25

    # --- Convex cost-aware portfolio allocation ---
    risk_aversion: float = 50.0
    cost_horizon: float = 20.0
    cost_horizon_min: float = 2.0
    cost_round_trip_mult: float = 2.0
    quad_impact: float = 0.0
    weight_cap: float = 0.05
    gross_cap: float = 2.0
    dollar_neutral: bool = True
    net_target: float = 0.0
    beta_neutral: bool = True
    beta_target: float = 0.0
    target_vol: float | None = 0.10
    vol_target_mode: VolTargetMode = "cap"
    allocator_max_iter: int = 120
    allocator_tol: float = 1e-11

    # --- Market-impact awareness & multi-period Garleanu-Pedersen (v0.3) ---
    impact_aware: bool = False
    impact_coeff: float = 0.5
    max_adv_participation: float = 0.02
    gp_discount: float = 0.9998
    gp_linear_to_quad_scale: float = 0.005

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        if self.standardization not in ("rank_gauss", "winsorized_z"):
            raise ValueError(f"invalid standardization: {self.standardization!r}")
        if self.beta_shrinkage_method not in ("vasicek", "blume", "none"):
            raise ValueError(f"invalid beta_shrinkage_method: {self.beta_shrinkage_method!r}")
        if self.factor_cov_shrinkage not in ("ledoit_wolf", "fixed", "none"):
            raise ValueError(f"invalid factor_cov_shrinkage: {self.factor_cov_shrinkage!r}")
        if self.estimator_mode not in ("gls", "wls", "ols"):
            raise ValueError(f"invalid estimator_mode: {self.estimator_mode!r}")
        if self.vol_target_mode not in ("cap", "scale"):
            raise ValueError(f"invalid vol_target_mode: {self.vol_target_mode!r}")
        if self.feature_clip <= 0:
            raise ValueError("feature_clip must be positive")
        if self.beta_window < 2 or self.beta_min_days < 2:
            raise ValueError("beta_window and beta_min_days must be >= 2")
        if self.beta_window < self.beta_min_days:
            raise ValueError("beta_window must be at least beta_min_days")
        if self.beta_shrink_step < 1 or self.vol_refit_step < 1:
            raise ValueError("beta_shrink_step and vol_refit_step must be >= 1")
        if self.vol_refit_window < 21:
            raise ValueError("vol_refit_window must be >= 21")
        if self.vol_qlike_ridge < 0:
            raise ValueError("vol_qlike_ridge must be nonnegative")
        if self.persistence_half_life <= 0:
            raise ValueError("persistence_half_life must be positive")
        if self.residual_half_life <= 0 or self.residual_slope_half_life <= 0:
            raise ValueError("residual_half_life and residual_slope_half_life must be positive")
        if self.factor_half_life <= 0 or self.specific_half_life <= 0:
            raise ValueError("risk half-lives must be positive")
        if not (0.0 <= self.specific_shrinkage <= 1.0):
            raise ValueError("specific_shrinkage must lie in [0, 1]")
        if self.variance_floor <= 0:
            raise ValueError("variance_floor must be positive")
        if self.factor_risk_scale <= 0:
            raise ValueError("factor_risk_scale must be positive")
        if not (0.0 < self.vol_scale_min <= 1.0 <= self.vol_scale_max):
            raise ValueError("vol_scale bounds must satisfy 0 < min <= 1 <= max")
        if self.latent_pca_factors < 0:
            raise ValueError("latent_pca_factors must be nonnegative")
        if self.pca_half_life <= 0:
            raise ValueError("pca_half_life must be positive")
        if self.pca_refit_step < 1:
            raise ValueError("pca_refit_step must be >= 1")
        if self.slow_half_life <= 0 or self.fast_half_life <= 0:
            raise ValueError("premia half-lives must be positive")
        if not (0.0 <= self.fast_blend <= 1.0):
            raise ValueError("fast_blend must lie in [0, 1]")
        if self.ridge < 0:
            raise ValueError("ridge must be nonnegative")
        if self.min_training_days < 2:
            raise ValueError("min_training_days must be >= 2")
        if self.warmup_ramp_days < 0:
            raise ValueError("warmup_ramp_days must be nonnegative")
        if self.eb_strength < 0 or self.eb_elementwise_prior < 0:
            raise ValueError("Empirical Bayes parameters must be nonnegative")
        if self.gp_cost_aversion < 0:
            raise ValueError("gp_cost_aversion must be nonnegative")
        if self.risk_aversion <= 0:
            raise ValueError("risk_aversion must be positive")
        if self.cost_horizon <= 0:
            raise ValueError("cost_horizon must be positive")
        if self.cost_horizon_min <= 0:
            raise ValueError("cost_horizon_min must be positive")
        if self.cost_round_trip_mult <= 0:
            raise ValueError("cost_round_trip_mult must be positive")
        if self.quad_impact < 0:
            raise ValueError("quad_impact must be nonnegative")
        if self.weight_cap <= 0 or self.gross_cap <= 0:
            raise ValueError("weight_cap and gross_cap must be positive")
        if self.target_vol is not None and self.target_vol <= 0:
            raise ValueError("target_vol must be positive when provided")
        if self.allocator_max_iter < 1 or self.allocator_tol <= 0:
            raise ValueError("invalid allocator solver tolerances")
        if self.impact_coeff < 0:
            raise ValueError("impact_coeff must be nonnegative")
        if self.max_adv_participation <= 0:
            raise ValueError("max_adv_participation must be positive")
        if not (0.0 < self.gp_discount < 1.0):
            raise ValueError("gp_discount must lie strictly in (0, 1)")
        if self.gp_linear_to_quad_scale <= 0:
            raise ValueError("gp_linear_to_quad_scale must be positive")

    def with_overrides(self, **kwargs) -> PremiaConfig:
        """Return a new validated :class:`PremiaConfig` with fields updated."""
        return replace(self, **kwargs)


def make_preset(name: str, **overrides) -> PremiaConfig:
    """Return a named configuration preset for reproducible ablations.

    Presets:
    - ``baseline_ols``: Pooled OLS premia, unshrunk betas, no EB shrinkage,
      no conditional vol scaling, no GP decay weighting, no residual overlay.
    - ``premia_v2_base``: Rank-Gauss + Vasicek betas + Ledoit-Wolf GLS premia +
      exact dollar/beta/gross-neutral convex allocator (no EB or cond-vol yet).
    - ``premia_v2_eb``: ``premia_v2_base`` + Empirical Bayes shrinkage +
      conditional HAR/QLIKE vol scaling (both factor and specific).
    - ``premia_v2_full``: Full v2 model including Garleanu-Pedersen cost-aware
      decay blending (residual overlay off by default until validated).
    - ``premia_v2_with_residuals``: ``premia_v2_full`` + pooled cross-sectional
      idiosyncratic mean-reversion overlay.
    - ``premia_v2_quadratic``: ``premia_v2_full`` + quadratic characteristic basis.
    """
    presets: dict[str, PremiaConfig] = {
        "baseline_ols": PremiaConfig(
            standardization="winsorized_z",
            beta_shrinkage=False,
            include_beta_in_risk=False,
            factor_cov_shrinkage="none",
            estimation_error_debias=False,
            conditional_vol_scaling=False,
            estimator_mode="ols",
            eb_shrinkage=False,
            decay_aware_blending=False,
            use_residual_alpha=False,
            target_vol=None,
        ),
        "premia_v2_base": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=False,
            estimator_mode="gls",
            eb_shrinkage=False,
            decay_aware_blending=False,
            use_residual_alpha=False,
            target_vol=0.10,
        ),
        "premia_v2_eb": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=False,
            use_residual_alpha=False,
            target_vol=0.10,
        ),
        "premia_v2_full": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=True,
            use_residual_alpha=False,
            target_vol=0.10,
        ),
        "premia_v2_with_residuals": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=True,
            use_residual_alpha=True,
            target_vol=0.10,
        ),
        "premia_v2_quadratic": PremiaConfig(
            standardization="rank_gauss",
            include_quadratic=True,
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=True,
            use_residual_alpha=False,
            target_vol=0.10,
        ),
        "premia_v3_hybrid_risk": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            latent_pca_factors=5,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=True,
            use_residual_alpha=False,
            target_vol=0.10,
        ),
        "premia_v3_impact_aware": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=True,
            use_residual_alpha=False,
            target_vol=0.10,
            impact_aware=True,
            impact_coeff=0.5,
            max_adv_participation=0.02,
        ),
        "premia_v3_full": PremiaConfig(
            standardization="rank_gauss",
            beta_shrinkage=True,
            include_beta_in_risk=True,
            factor_cov_shrinkage="ledoit_wolf",
            estimation_error_debias=True,
            conditional_vol_scaling=True,
            latent_pca_factors=5,
            estimator_mode="gls",
            eb_shrinkage=True,
            decay_aware_blending=True,
            use_residual_alpha=False,
            target_vol=0.10,
            impact_aware=True,
            impact_coeff=0.5,
            max_adv_participation=0.02,
        ),
    }
    if name not in presets:
        raise KeyError(f"unknown preset {name!r}; available: {sorted(presets)}")
    cfg = presets[name]
    return cfg.with_overrides(**overrides) if overrides else cfg
