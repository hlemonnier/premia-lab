<h1 align="center">Premia Lab</h1>

<p align="center">
  <strong>Characteristic-factor premia, conditional risk modeling, and exact convex cost-aware portfolio construction.</strong><br>
  Pure NumPy/SciPy core · Zero look-ahead · Reproducible on 50 years of public US market data.
</p>

<p align="center">
  <a href="https://github.com/hlemonnier/premia-lab/actions/workflows/ci.yml"><img src="https://github.com/hlemonnier/premia-lab/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2f8c87" alt="MIT License"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-%E2%89%A53.10-355c7d" alt="Python >= 3.10"></a>
  <a href="docs/methodology.md"><img src="https://img.shields.io/badge/core-NumPy%20%2B%20SciPy-1b6b5c" alt="Pure NumPy and SciPy"></a>
</p>

---

## Overview

Premia Lab studies how much net, market-neutral risk-adjusted performance a modest cross-sectional characteristic signal can earn when paired with disciplined statistical shrinkage, conditional risk modeling, and exact transaction-cost optimization.

Every component is strictly causal (row $t$ uses data strictly $< t$), verified by bit-exact future-mutation and prefix-truncation tests, and evaluated on **reproducible public market panels** with strict chronological **Dev / Val / Locked OOS** splits alongside a **multi-regime synthetic stress suite**.

```mermaid
flowchart LR
    A["Returns & K Characteristics<br/>(strictly < t)"] --> B["Rank-Gauss Basis<br/>& Vasicek β"]
    B --> C["Single-Pass Risk Engine<br/>WLS Sandwich Debias + OAS<br/>+ Symmetric QLIKE HAR Vol"]
    B --> D["Woodbury Fama-MacBeth GLS<br/>+ Multivariate James-Stein<br/>& Elementwise EB Shrinkage"]
    C --> D
    D --> E["Round-Trip Garleanu-Pedersen<br/>Decay Attenuation & H_eff(t)"]
    C --> F["Exact Convex Dual-Newton Allocator<br/>1'w = 0, β'w = 0, |w| ≤ cap, ||w||₁ ≤ G<br/>Scale-Safe Duality-Gap Certificate"]
    E --> F
    G["Actual Drifted Book h_t"] --> F
    F --> H["Target Weights w_t<br/>& Audited Close-to-Close Ledger"]
```

### Headline Findings (v0.2 Core & v0.3 Extensions)

* **50-Year Survivorship-Free Ken French 49 Industries (`1975–2025`, 12,857 scored days):** Full-sample Net Sharpe **`+0.993`** (Lo $t = +5.58$, Deflated SR = `1.000` at $N_{\text{trials}} = 14$, **FF5+Mom $\alpha = +1.18\%$/yr, NW $t = +5.10$**), MaxDD `-5.48%`, realized $\beta = 0.000$, crisis $\beta = +0.006$, and breakeven cost `4.14x`. Beats legacy v1 `legacy_n0` (`+0.345` SR) by **`+0.648`** (`95% CI [+0.303, +1.001], p = 0.001`). During the post-2015 return-only alpha drought (`2016–2025` Locked OOS), Empirical Bayes + GP attenuation causally cut gross leverage to `0.14x` and fee burn to `2.8 bps/yr` (`-0.082` SR, `-1.19%` MaxDD vs `legacy_n0`'s `-0.431` SR / `-6.36%` MaxDD), while turning **`+0.437 / +0.440`** under 2x/3x fee stress.
* **16-Year Liquid US Large-Cap Equities (`2010–2025`, 180 stocks across 11 sectors; survivorship disclosed):** Monotonic Locked OOS (`2022–2025`) ablation progression from `baseline_ols` (`-0.296`) → `v2_base` (`+0.339`) → `v2_eb` (`+0.426`) → **`premia_v2_full` (`+0.524` Net SR)** with **zero beta** ($\beta = -0.003$, crisis $\beta = -0.020$), `-1.35%` MaxDD, `12.2 bps/yr` fees (`6.5x` lower than `legacy_n0`), and outright outperformance over `legacy_n0` at 2x (`+0.405` vs `+0.348`) and 3x (`+0.342` vs `+0.212`) costs.
* **Multi-Regime Synthetic Stress Suite & Null Control:** On `pure_null` (zero true alpha), Empirical Bayes + GP calibration cuts annual fee burn **58x** (`133.0 → 2.3 bps/yr`, MaxDD `-10.3% → -1.5%`). Under `crisis_high_cost` (3x costs + 3x vol crashes), Net Sharpe rises from `+0.694` (`legacy_n0`) to **`+2.249`** (`premia_v2_full`).
* **Institutional AUM Capacity & Market Impact (v0.3, `180 US Equities`, `$0..$1B`, Almgren–Chriss $Y = 0.5$):** Adding exact closed-form 3/2-power Almgren–Chriss impact and a `2%` ADV trade cap (`premia_v3_impact_aware`) slashes `$1B` impact **4.4x** (`134.3 → 30.8 bps/yr`), lifts 50%-Sharpe capacity $A_{50\%}$ from **`$242M` to `>$1B`**, and increases peak annual net dollar P&L **5.27x** over impact-naive v2 (`$9.81M/yr` vs `$1.86M/yr`) and **2.27x** over `legacy_n0` (`$4.31M/yr`). On `$1B` Locked OOS (`2022–2025`), exact multi-period `gp_riccati` leads (`+0.463` SR, `$4.24M/yr`, `1.30%` max ADV), while hybrid residual PCA (`k = 5`) tightens US-equity ex-ante `vol_ratio` from `1.057 → 1.018` and `1%` VaR exceedance from `1.54% → 1.17%`.
* **Convex Solver Reliability:** **`1` fallback in `407,088` v0.2 daily solves** at 1x cost across all eight presets (KF49 `premia_v2_quadratic`; `premia_v2_full` had none in `50,886`) and none in `144,828` v0.3 capacity solves (`1.5–3.0 ms/day` on the v0.2 real panels).

---

## Reproducible Public-Market Benchmarks

All tables below are generated directly from [`results/benchmark_summary.json`](results/benchmark_summary.json) (v0.2) and [`results/v3_study_summary.json`](results/v3_study_summary.json) (`experiments.readme_overlay`, v0.3). Locked OOS splits were evaluated **once** after freezing `premia_v2_full` (`CB`). Deflated Sharpe Ratios (DSR) use the exact cumulative trial count $N_{\text{trials}} = 14$ ($10$ ablation/baseline runs + $4$ Garleanu-Pedersen calibration checks conducted strictly on Dev+Val). The `v0.3 ext.` rows reuse $N_{\text{trials}} = 14$ without counting the v0.3 specifications themselves, so their DSRs are upper bounds.

### 1. Survivorship-Free Ken French 49 Industries (`1975–2025`, 12,857 scored days)

Zero survivorship bias (value-weighted CRSP portfolios including all delistings), 13 strictly causal return-based characteristics, median one-way cost `6.82 bps` (`5.67–10.0 bps`). Splits: **Dev** `1975–2005` (7,827d), **Val** `2006–2015` (2,517d), **Locked OOS** `2016–2025` (2,513d).

![Ken French 49 Industries Cumulative Equity and Component Ablation](docs/figures/kf49_equity_and_ablation.png)

| Policy | Dev SR | Val SR | Dev+Val SR | **Locked OOS SR** | **Full 50y SR** | Lo $t$ (50y) | DSR ($n{=}14$) | **FF6 $\alpha$% (NW $t$, 50y)** | MaxDD% (50y) | $\beta$ / Crisis $\beta$ | Fee bps | 2x / 3x **OOS** SR |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `equal_weight` | +1.009 | +0.532 | +0.853 | +0.758 | +0.833 | +5.36 | 1.000 | -0.45 (-0.92) | -54.95 | +0.964 / +0.952 | 0.0 | — |
| `rank_ls` | +0.483 | +0.193 | +0.380 | +0.282 | +0.352 | +2.31 | 0.780 | +0.41 (+0.80) | -27.71 | -0.011 / -0.017 | 89.5 | +0.153 / +0.023 |
| `ridge_diag` | +0.252 | -0.231 | +0.097 | -0.377 | -0.017 | -0.12 | 0.031 | -1.71 (-1.62) | -74.12 | +0.009 / +0.023 | 468.9 | -0.356 / -0.282 |
| `legacy_n0` (v1) | +0.627 | -0.139 | +0.479 | -0.431 | +0.345 | +2.22 | 0.766 | -0.16 (-0.62) | -14.00 | +0.057 / +0.058 | 204.7 | -0.518 / -0.437 |
| `baseline_ols` | +0.334 | -0.511 | +0.168 | -0.734 | +0.035 | +0.22 | 0.069 | -0.21 (-0.55) | -28.24 | -0.003 / -0.006 | 222.3 | -0.797 / -0.689 |
| `premia_v2_base` | +0.550 | -0.275 | +0.395 | -0.340 | +0.290 | +1.75 | 0.631 | +0.70 (+1.34) | -23.78 | -0.014 / -0.019 | 430.0 | -0.500 / -0.390 |
| `premia_v2_eb` | +0.669 | +0.153 | +0.585 | +0.168 | +0.530 | +3.20 | 0.980 | +1.22 (+2.92) | -11.43 | -0.004 / +0.001 | 323.7 | +0.051 / +0.508 |
| **`premia_v2_full`** | **+1.317** | +0.064 | **+1.125** | **-0.082** | **+0.993** | **+5.58** | **1.000** | **+1.18 (+5.10)** | **-5.48** | **-0.000 / +0.006** | **41.2** | **+0.437 / +0.440** |
| `premia_v2_no_condvol` | +1.282 | +0.141 | +1.105 | -0.024 | +0.978 | +5.47 | 1.000 | +1.12 (+5.02) | -4.74 | -0.001 / +0.005 | 40.7 | +0.497 / +0.091 |
| `premia_v2_no_beta_shrink` | +1.249 | +0.062 | +1.065 | -0.013 | +0.944 | +5.36 | 1.000 | +1.15 (+4.88) | -5.29 | +0.000 / +0.006 | 42.4 | +0.512 / +0.560 |
| `premia_v2_with_residuals` | +1.322 | +0.058 | +1.128 | -0.067 | +0.998 | +5.62 | 1.000 | +1.19 (+5.14) | -5.48 | -0.000 / +0.006 | 41.0 | +0.417 / +0.501 |
| `premia_v2_quadratic` | +0.447 | +0.257 | +0.400 | +0.209 | +0.364 | +2.28 | 0.806 | +0.21 (+2.04) | -4.12 | -0.000 / +0.001 | 16.6 | +0.092 / +0.002 |
| `premia_v3_hybrid_risk` *(v0.3 ext.)* | +1.322 | +0.083 | +1.131 | -0.072 | +0.999 | +5.61 | 1.000 | +1.19 (+5.12) | -5.49 | -0.000 / +0.006 | 41.1 | +0.436 / +0.474 |
| `gp_riccati` *(v0.3 ext.)* | +1.223 | +0.122 | +1.049 | +0.052 | +0.935 | +5.28 | 1.000 | +1.46 (+4.78) | -5.75 | -0.001 / +0.005 | 80.9 | -0.103 / -0.245 |

*Note: At `AUM = $0`, `premia_v3_impact_aware` is mathematically identical to `premia_v2_full` because Almgren–Chriss impact scales with $\sqrt{A/\text{ADV}}$; see the `$0..$1B` AUM Capacity study below where `premia_v3_impact_aware` and `gp_riccati` dominate. Rows tagged `v0.3 ext.` were evaluated post-v0.2 OOS unlock with zero alpha retuning.*

> **Paired circular block-bootstrap (`premia_v2_full`, 1x cost):**
> vs `legacy_n0` — 50y **`+0.648 [+0.303, +1.001], p = 0.001`** | Dev+Val `+0.646 [+0.254, +1.044], p = 0.003` | OOS `+0.350 [-0.432, +1.088], p = 0.365`.
> vs `rank_ls` — 50y **`+0.641 [+0.263, +1.021], p = 0.0025`** | OOS `-0.364 [-1.143, +0.333], p = 0.339`.

---

### 2. Liquid US Large-Cap Equities (`2010–2025`, 180 stocks, 4,022 scored days)

180 liquid S&P 500 constituents spanning all 11 GICS sectors (Yahoo Finance adjusted OHLCV aligned with Ken French daily factors), 13 strictly causal price/vol/liquidity characteristics, liquidity-calibrated one-way costs (`2.16–20.0 bps`, median `3.37 bps`). Splits: **Dev** `2010–2018` (2,263d), **Val** `2019–2021` (757d), **Locked OOS** `2022–2025` (1,002d). *Survivorship disclosure: continuous listing since 2009 introduces upward bias in passive long-only returns; interpret jointly with the survivorship-free KF49 panel above.*

![US Equities Cumulative Equity and Cost-Stress Resilience](docs/figures/us_equities_oos_and_costs.png)

| Policy | Dev SR | Val SR | Dev+Val SR | **Locked OOS SR** | Full 16y SR | Lo $t$ (OOS / 16y) | DSR (16y) | **FF6 $\alpha$% (NW $t$, OOS / DV)** | MaxDD% (OOS / 16y) | OOS $\beta$ / Crisis $\beta$ | OOS Fee bps | 2x / 3x **OOS** SR |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `equal_weight` | +1.037 | +1.251 | +1.090 | +0.799 | +1.014 | +1.65 / +4.11 | 0.988 | +2.29 (+1.16) / +2.95 (+4.00) | -24.73 / -32.41 | +1.059 / +1.062 | 0.0 | — |
| `rank_ls` | +0.458 | -0.138 | +0.209 | +0.179 | +0.200 | +0.38 / +0.88 | 0.174 | -0.80 (-0.37) / -0.20 (-0.22) | -7.47 / -12.55 | +0.049 / +0.011 | 38.0 | +0.113 / +0.047 |
| `ridge_diag` | -0.387 | -0.807 | -0.523 | -0.339 | -0.470 | -0.72 / -2.07 | 0.000 | -2.83 (-0.77) / -3.81 (-2.05) | -20.37 / -49.16 | +0.121 / -0.015 | 251.1 | -0.516 / -0.763 |
| `legacy_n0` (v1) | +1.233 | +0.247 | +1.013 | +0.578 | +0.920 | +1.23 / +3.71 | 0.972 | +0.85 (+0.85) / +1.37 (+1.77) | -2.39 / -6.57 | +0.081 / +0.067 | 79.1 | +0.348 / +0.212 |
| `baseline_ols` | +0.863 | -1.217 | +0.540 | -0.296 | +0.394 | -0.60 / +1.65 | 0.434 | -0.66 (-0.63) / +1.69 (+1.76) | -3.86 / -15.58 | +0.027 / -0.022 | 55.9 | -0.483 / -0.614 |
| `premia_v2_base` | +0.717 | -0.963 | +0.471 | +0.339 | +0.441 | +0.68 / +1.82 | 0.510 | +0.82 (+0.61) / +2.05 (+1.75) | -4.49 / -12.51 | -0.020 / -0.080 | 86.5 | +0.206 / +0.065 |
| `premia_v2_eb` | +0.722 | -0.147 | +0.611 | +0.426 | +0.562 | +0.91 / +2.26 | 0.694 | +0.36 (+0.75) / +1.76 (+2.17) | -1.64 / -5.84 | -0.003 / -0.023 | 15.2 | +0.253 / +0.363 |
| **`premia_v2_full`** | +0.769 | +0.071 | +0.665 | **+0.524** | +0.620 | +1.14 / +2.49 | 0.770 | **+0.41 (+0.92) / +1.71 (+2.42)** | **-1.35 / -5.11** | **-0.003 / -0.020** | **12.2** | **+0.405 / +0.342** |
| `premia_v2_no_condvol` | +0.800 | +0.303 | +0.706 | +0.314 | +0.630 | +0.69 / +2.56 | 0.782 | +0.19 (+0.54) / +1.70 (+2.62) | -1.19 / -3.64 | -0.004 / -0.018 | 8.8 | +0.415 / +0.457 |
| `premia_v2_with_residuals` | +0.772 | -0.025 | +0.662 | +0.501 | +0.615 | +1.09 / +2.45 | 0.764 | +0.39 (+0.87) / +1.70 (+2.40) | -1.35 / -5.03 | -0.003 / -0.021 | 12.2 | +0.397 / +0.346 |
| `premia_v2_quadratic` | +1.136 | -0.192 | +0.964 | +0.795 | +0.898 | +1.51 / +3.82 | 0.968 | +0.73 (+1.42) / +2.51 (+3.37) | -1.45 / -4.61 | -0.003 / -0.014 | 17.1 | +0.664 / +0.389 |
| `premia_v3_hybrid_risk` *(v0.3 ext.)* | +0.740 | +0.512 | +0.664 | +0.265 | +0.590 | +0.60 / +2.41 | 0.733 | +0.15 (+0.35) / +1.60 (+2.42) | -1.63 / -5.48 | -0.002 / -0.012 | 13.5 | +0.198 / +0.320 |
| `gp_riccati` *(v0.3 ext.)* | +0.776 | -0.595 | +0.631 | +0.483 | +0.586 | +1.03 / +2.37 | 0.728 | +0.41 (+0.89) / +1.59 (+2.22) | -1.37 / -3.39 | -0.003 / -0.018 | 22.0 | +0.328 / +0.191 |

*Note: At `AUM = $0`, `premia_v3_impact_aware` is mathematically identical to `premia_v2_full` because Almgren–Chriss impact scales with $\sqrt{A/\text{ADV}}$; see the `$0..$1B` AUM Capacity study below where `premia_v3_impact_aware` and `gp_riccati` dominate. Rows tagged `v0.3 ext.` were evaluated post-v0.2 OOS unlock with zero alpha retuning.*

> **Honest OOS diagnosis:** On 1x US Equities OOS, `legacy_n0` (`+0.578`) benefited from a hardcoded $+5\%$ market sleeve (`OOS β = +0.081` during a bull market), whereas `premia_v2_full` achieved `+0.524` at **zero beta** (`-0.003`), higher FF6 $\alpha$ $t$-stat (`+0.92` vs `+0.85`), `6.5x` lower fee burn (`12.2` vs `79.1 bps/yr`), and beat `legacy_n0` at 2x/3x costs (`+0.405 / +0.342` vs `+0.348 / +0.212`). Paired bootstrap on 1x OOS vs `legacy_n0` is `-0.054 [-1.266, +1.044], p = 0.935` (statistically indistinguishable on 4 years of daily returns). `premia_v2_quadratic` stayed disabled by default because it degraded 40-year KF49 Dev+Val (`+0.400` vs `+1.125`).

---

### 3. Multi-Regime Synthetic Stress Suite & 20-Seed Toy Baseline

5 controlled scenarios (`2,520d × 100 stocks`, 3 seeds each) with correlated multi-horizon features, heterogeneous betas $[0.4, 2.0]$, 8 latent risk factors, GARCH(1,1) volatility clustering, Student-$t(5)$ tails, and liquidity-linked costs—plus 20 seeds of the original toy DGP (`800d × 64 stocks`).

![Multi-Regime Synthetic Stress Suite and Pure-Null Fee Control](docs/figures/synthetic_stress_suite.png)

| Scenario | Oracle Gross SR | `legacy_n0` Net SR (Fee / $\beta$) | `rank_ls` Net SR (Fee) | `baseline_ols` Net SR (Fee) | **`premia_v2_full`** Net SR (Fee / $\beta$ / MaxDD) | `premia_v3_hybrid_risk` *(v0.3 ext.)* (Fee / $\beta$ / MaxDD) | `gp_riccati` *(v0.3 ext.)* (Fee / $\beta$ / MaxDD) |
|---|---:|---|---|---|---|---|---|
| `stationary_linear_factor` | 3.55 | +1.723 (197bp / +0.044) | +1.962 (127bp) | +2.237 (320bp) | **+2.358 ± 0.26** (130bp / -0.004 / -3.01%) | +2.338 ± 0.27 (135.6bp / -0.004 / -3.23%) | +2.379 ± 0.32 (159.2bp / -0.003 / -3.82%) |
| `regime_flip` | 2.24 | +0.273 (144bp / +0.045) | +0.788 (130bp) | +0.717 (167bp) | **+0.992 ± 0.20** (39.6bp / -0.002 / -2.67%) | +0.972 ± 0.20 (41.3bp / -0.002 / -2.71%) | +0.875 ± 0.23 (64.1bp / -0.002 / -3.48%) |
| `nonlinear_residual_ar` | 9.51 | +2.139 (187bp / +0.045) | +1.293 (129bp) | +1.371 (245bp) | +1.511 ± 0.31 (65bp; `+quadratic`: **+2.465**) | +1.502 ± 0.33 (68.1bp / -0.002 / -2.80%) | +1.496 ± 0.34 (105.3bp / -0.002 / -3.01%) |
| `pure_null` (zero signal) | 0.00 | -0.618 (**133bp** / +0.046) | -0.087 (143bp) | -0.457 (130bp) | **-0.235 (2.3bp / +0.000 / -1.50% — 58x less fee!)** | -0.175 ± 0.21 (2.4bp / +0.000 / -1.39%) | -0.662 ± 0.17 (19.8bp / +0.000 / -3.47%) |
| `crisis_high_cost` (3x) | 3.20 | +0.694 (372bp / +0.044) | +1.349 (379bp) | +1.622 (509bp) | **+2.249 ± 0.21** (102bp / -0.001 / -4.21%) | +2.189 ± 0.24 (104.4bp / -0.000 / -4.85%) | +2.116 ± 0.20 (323.8bp / -0.001 / -5.99%) |
| Legacy Toy (`20 seeds, 800×64`) | — | +0.664 ± 0.67 (75% pos, 136bp) | +1.362 ± 0.64 (95% pos) | +1.290 ± 0.57 (100% pos) | **+0.992 ± 0.70** (100% pos [20/20], 38.6bp) | +0.992 ± 0.70 (100% pos [20/20], 38.6bp) | +0.975 ± 0.69 (95% pos [19/20], 51.6bp) |

---

## Institutional Extensions (v0.3): Capacity, Hybrid Risk & Multi-Period GP

All v0.3 extensions keep v0.2 alpha hyperparameters strictly fixed (zero retuning) and are verified in [`results/v3_study_summary.json`](results/v3_study_summary.json) across real-dollar AUM capacity, ex-ante volatility calibration, and 5 fresh held-out synthetic seeds (`100..104`).

### 1. Real US Equities AUM Capacity & Almgren–Chriss Impact (`180 stocks`, `$0..$1B`, $Y = 0.5$)

Causal 21-day dollar ADV across the 180-stock universe has median `$271.2M/d` (`p10 = $136.0M/d`, `p90 = $802.5M/d`) over `2010–2025` and `$418.9M/d` over `2022–2025` OOS.

![Almgren-Chriss AUM Capacity Curve and Dollar Capacity Envelope](docs/figures/capacity_curve_and_impact.png)

| Policy (`2010–2025` Full) | SR@`$0` | SR@`$100M` | SR@`$500M` | SR@`$1B` | $A_{50\%}$ | Peak Net P&L/yr | `$1B` Spr / Imp (bp) | `$1B` Max / P99 ADV | Fallbacks |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `legacy_n0` (naive) | +0.920 | +0.639 | +0.291 | +0.029 | `$265M` | `$4.31M @ $500M` | 119.0 / 265.0 | 141.9% / 41.3% | n/a |
| `premia_v2_full` (naive) | +0.620 | +0.422 | +0.175 | -0.010 | `$242M` | `$1.86M @ $500M` | 56.9 / 134.3 | 109.3% / 39.3% | `0/36,207` |
| **`premia_v3_impact_aware`** | +0.620 | +0.529 | +0.504 | **+0.499** | **`>$1B`** | **`$9.81M @ $1B`** | **26.4 / 30.8** | **2.00% / 2.00%** | `0/36,207` |
| **`gp_riccati`** | +0.586 | +0.542 | +0.500 | **+0.481** | **`>$1B`** | **`$9.72M @ $1B`** | 43.3 / 39.5 | **2.00% / 2.00%** | `0/36,207` |
| `premia_v3_full` (PCA+AC) | +0.590 | +0.496 | +0.447 | +0.425 | **`>$1B`** | `$8.17M @ $1B` | 26.5 / 31.0 | **2.00% / 2.00%** | `0/36,207` |

> **Locked OOS (`2022–2025`) at `$1B`:** `legacy_n0` collapses from `+0.578` (`$0`) to `+0.003` (`$0.08M/yr`, `13.62%` max ADV, $A_{50\%} = \$253\text{M}$). **`gp_riccati`** leads at `$1B` OOS (`+0.463` SR, `$4.24M/yr`, `1.30%` max ADV), followed by `premia_v3_impact_aware` (`+0.409` SR, `$3.69M/yr`, `2.00%` max ADV) and `premia_v2_full` (`+0.356` SR, `$3.36M/yr`, `7.72%` max ADV).

### 2. Hybrid Residual PCA Risk Calibration & Multi-Period GP Riccati vs. Myopic L1 QP

![Hybrid Residual PCA Risk Calibration and Multi-Period GP Riccati vs Myopic QP](docs/figures/hybrid_risk_and_gp_riccati.png)

| Study / Panel | Comparison (`aum = 0`) | Baseline (`k = 0` / Myopic QP) | v0.3 Extension (`k = 5` PCA / GP Riccati) | Honest Takeaway |
|---|---|---|---|---|
| **Hybrid PCA** — US Eq (`16y` / `OOS`) | Ex-ante `vol_ratio` & `VaR 1%` | `1.057` (`1.54%`) / `1.039` (`1.80%`) | **`1.018` (`1.17%`) / `1.007` (`1.60%`)** | Monotonic risk calibration win (`QLIKE -13.393 → -13.440`); full SR flat (`+0.620 → +0.590`, $p = 0.70$), OOS softens (`+0.524 → +0.265`, $p = 0.08$) as neutralizing latent clusters trims sector tilts. |
| **Hybrid PCA** — KF49 (`50y`) | MP + Tracy–Widom noise guard | SR `+0.993`, `vol_ratio = 1.014` | SR `+0.999`, `vol_ratio = 1.014` | MP+TW rejects spurious eigenvalues on industry portfolios (`k=3` and `k=5` identical). |
| **Hybrid PCA** — Fresh Synth (`100..104`) | Planted 8-sector clusters | `stat` `+2.271`, `crisis` `+2.079`, `null` `2.7bp` | **`stat` `+2.385`, `crisis` `+2.121`, `null` `2.8bp`** | Recovers true latent sectors (MaxDD `-3.44% → -3.06%`) without inflating null turnover. |
| **GP Riccati** — US Eq (`1x / 2x / 3x`) | Net SR (Gross SR @ 1x) | `+0.620 / +0.483 / +0.484` (`+0.885`) | `+0.586 / +0.376 / +0.203` (**`+0.897`**) | GP beats QP on Gross SR (OOS `+0.713` vs `+0.653`, MaxDD `-3.39%` vs `-5.11%`) and runs 1.7x–2.9x faster on KF49, but lacks an L1 no-trade deadband under 2x/3x proportional spreads and `pure_null` (`14.5bp` vs `2.7bp`). |
| **GP Riccati** — KF49 (`1x / 2x / 3x`) | Net SR (OOS 1x) | `+0.993 / +0.637 / +0.436` (`-0.082`) | `+0.935 / +0.548 / +0.257` (**`+0.052`**) | Combined with capacity results: use L1 deadband + exact 3/2-power AC (`premia_v3_impact_aware`) to capture both spread suppression and institutional `$1B` capacity. |

---

## Quick Start

Core library requires only **Python ≥ 3.10**, `numpy`, and `scipy` (zero `scikit-learn` dependency).

```bash
git clone https://github.com/hlemonnier/premia-lab.git
cd premia-lab

# 1. Install core package + test/lint tools and run offline verification
pip install -e ".[dev]"
pytest -v
python examples/quickstart.py

# 2. Reproduce full public-market benchmarks, v0.3 capacity/risk/GP study & all 5 figures
pip install -e ".[benchmarks,legacy,dev]"
python -m benchmarks.run_benchmarks --policies all --n-trials 14 --split all --allow-oos --output results/benchmark_summary.json
python -m benchmarks.run_v3_study --output results/v3_study_summary.json
python -m benchmarks.plot_results
```

*(To skip the optional legacy v1 `legacy_n0` baseline and its scikit-learn dependency, drop the `legacy` extra and pass `--no-legacy` to both runners.)*

### Minimal Python API

```python
from benchmarks.synthetic import generate_synthetic_scenario
from premia_lab import PremiaPolicy
from premia_lab.backtest import run_backtest
from premia_lab.metrics import summarize_backtest

panel = generate_synthetic_scenario("stationary_linear_factor", days=1260, stocks=80, seed=42)
policy = PremiaPolicy.from_preset("premia_v2_full")

result = run_backtest(panel.returns, panel.characteristics, panel.costs, policy, start_day=252)
summary = summarize_backtest(result)
print(f"Net SR: {summary['net_sharpe']:+.3f} | Beta: {summary['realized_beta']:+.4f}")
```

---

## Repository Layout

| Path | Description |
|---|---|
| [`src/premia_lab/`](src/premia_lab/) | Pure NumPy/SciPy core: `config`, `transforms`, `risk` (incl. hybrid POET PCA), `premia`, `residuals`, `allocator` (incl. 3/2-power AC impact & ADV caps), `gp_dynamic`, `policy`, `backtest`, `metrics` |
| [`benchmarks/`](benchmarks/) | Public data loaders (`kf49`, `us_equities` + causal ADV), feature/cost builders, 5-scenario synthetic suite, baselines (incl. optional `legacy_n0`), `capacity`, `run_benchmarks`, `run_v3_study`, and `plot_results` |
| [`examples/quickstart.py`](examples/quickstart.py) | Self-contained offline quickstart (~2s, pure NumPy/SciPy) |
| [`results/`](results/) | Verified reproducible JSON summaries (`benchmark_summary.json`, `v3_study_summary.json`) |
| [`docs/methodology.md`](docs/methodology.md) | Complete mathematical specification (v0.2 + v0.3 extensions), timing contract, statistical tests, and limitations |
| [`tests/`](tests/) | Offline verification suite (94 tests): causality, convex allocator vs SciPy SLSQP (incl. 3/2-power AC), POET PCA, GP Riccati vs `solve_discrete_are`, accounting, metrics, published numbers vs `results/`, and hygiene |

---

## Scope & License

Premia Lab is experimental quantitative research software released under the [MIT License](LICENSE). Historical and synthetic backtests use idealized close-to-close execution costs and do not constitute investment advice or a claim of future live profitability.
