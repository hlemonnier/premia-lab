"""Characteristic basis, causal beta and risk-state helpers used by N0.

No standalone forecast/rebalance strategy is exposed by this module.
"""

import math
import numpy as np

def _standardize(v, clip):
    c = v - v.mean(axis=0)
    z = np.clip(c / np.maximum(np.sqrt(np.mean(c * c, axis=0)), 1e-12), -clip, clip)
    return z - z.mean(axis=0)

def basis(panel, clip=4.0):
    """13 standardized characteristics and their centered squares, from one published panel.

    The panel is canonicalized to C-contiguous float64 first, so results do not depend on
    the caller's memory layout (reductions follow one accumulation order)."""
    z = _standardize(np.ascontiguousarray(panel, dtype=np.float64), clip)
    s = z * z
    return np.hstack([z, (s - s.mean(axis=0)) / math.sqrt(2.0)])

def _zcol(v, clip):
    """Centered, clipped standardization of one cross-sectional vector (as in the forecast)."""
    v = v - v.mean(); v = np.clip(v / max(v.std(), 1e-12), -clip, clip)
    return v - v.mean()

def causal_betas(R, window=252, min_days=20):
    """beta[t] uses return rows [t-window, t) only; 1 before min_days."""
    T, N = R.shape
    m = R.mean(axis=1)

    def csum(a):
        out = np.zeros((T + 1,) + a.shape[1:]); np.cumsum(a, axis=0, out=out[1:]); return out
    Sm, Smm, Sr, Smr = csum(m), csum(m * m), csum(R), csum(R * m[:, None])
    beta = np.ones((T, N))
    for t in range(min_days, T):
        lo = max(0, t - window); n = t - lo
        mm = (Smm[t] - Smm[lo]) / n - ((Sm[t] - Sm[lo]) / n) ** 2
        if mm > 1e-12:
            beta[t] = ((Smr[t] - Smr[lo]) / n - (Sm[t] - Sm[lo]) / n * (Sr[t] - Sr[lo]) / n) / mm
    return beta, m

def _window_beta(R, window=252, min_days=20):
    """Betas from the last `window` rows of R (all of which are already published)."""
    W = R[-window:]
    if len(W) < min_days:
        return np.ones(R.shape[1])
    c = W - W.mean(axis=0); m = W.mean(axis=1); m = m - m.mean()
    mv = m @ m
    return np.ones(R.shape[1]) if mv <= 1e-12 * len(W) else (m @ c) / mv

class _RiskState:
    def __init__(self, n, k, cfg):
        self.cfg = cfg; self.upto = 1
        self.aF = 2 ** (-1 / cfg["factor_half_life"]); self.aS = 2 ** (-1 / cfg["specific_half_life"])
        self.S2 = np.zeros((k, k)); self.wF = 0.0
        self.U2 = np.zeros(n); self.wS = 0.0
        self.warm = {}

    def absorb(self, R, X, s):
        """Use return row s and characteristics row s-1, both published by the close of day s."""
        beta = _window_beta(R[:s], self.cfg["beta_window"])
        D = basis(X[s - 1], self.cfg["feature_clip"])
        e = R[s] - beta * R[s].mean(); e = e - e.mean()
        G = D.T @ D / len(e)
        f = np.linalg.solve(G + 1e-10 * np.eye(G.shape[0]), D.T @ e / len(e))
        u = e - D @ f
        self.S2 = self.aF * self.S2 + np.outer(f, f); self.wF = self.aF * self.wF + 1
        self.U2 = self.aS * self.U2 + u * u; self.wS = self.aS * self.wS + 1
        self.upto = s + 1

    def model(self):
        F = self.S2 / self.wF
        ev, Q = np.linalg.eigh(0.5 * (F + F.T))
        L = Q * np.sqrt(np.maximum(ev, 0.0) * self.cfg["factor_risk_scale"])
        d = self.U2 / self.wS
        sh = self.cfg["specific_shrinkage"]
        d = (1 - sh) * d + sh * np.median(d)
        return L, np.maximum(d, self.cfg["variance_floor"])

def _final_check(w, beta, target, cfg):
    """Post-processing certificate on the book actually returned."""
    tol = 1e-9 * max(1.0, float(np.abs(beta).sum()) * cfg["weight_cap"])
    if not (np.isfinite(w).all() and np.all(np.abs(w) <= cfg["weight_cap"])
            and float(np.abs(w).sum()) <= cfg["gross_cap"] * (1 + 1e-12)
            and abs(float(beta @ w) - target) <= tol):
        raise RuntimeError("final book failed its post-processing check")
