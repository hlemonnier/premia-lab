"""Legacy v1 N0 baseline configuration; no learned coefficients or sample data."""
CONFIG = {
    'ridge': 0.1, 'min_training_days': 126,
    'feature_clip': 4.0, 'beta_window': 252, 'factor_half_life': 126.0,
    'specific_half_life': 126.0, 'specific_shrinkage': 0.2,
    'variance_floor': 1e-6, 'factor_risk_scale': 0.3,
    'cost_horizon': 20.0, 'gross_cap': 5.0,
}
