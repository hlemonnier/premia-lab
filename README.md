# Premia Lab

[![Checks](https://github.com/hlemonnier/premia-lab/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hlemonnier/premia-lab/actions/workflows/ci.yml) · [MIT license](LICENSE)

How much of a stock-selection signal remains after turnover, trading costs and market exposure? Premia Lab builds long–short portfolios from company characteristics, estimates risk and compares allocations under explicit trading constraints. The core library needs Python 3.10+, NumPy and SciPy.

**Read the two benchmarks separately.** The full policy’s historical net Sharpe ratio was 1.028 on 49 US industry portfolios over the full sample and 0.523 on the 2022–2025 holdout for 180 large-cap stocks. The latter universe has survivorship bias. The industry cost model uses the same assumptions across decades.

[Methodology](docs/methodology.md) · [Benchmark data](results/benchmark_summary.json) · [Capacity and risk results](results/v3_study_summary.json)

## Quick Start

Run the synthetic example from a local checkout.

```bash
git clone https://github.com/hlemonnier/premia-lab.git
cd premia-lab
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
python examples/quickstart.py
python -m pytest -q
```

The [example](examples/quickstart.py) runs offline on generated data. Read the net and gross Sharpe ratios together with turnover, fee drag and market beta. The example checks the workflow independently of the historical results.

### Minimal Python API

Run this from the checkout so the synthetic data generator is on the import path. The replay starts at row 252. Day indices must be nonnegative integers. Costs, impact parameters and market returns in the replay window must be finite.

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

## Overview

Premia Lab studies how much net, market-neutral risk-adjusted performance a modest cross-sectional characteristic signal can earn when paired with disciplined statistical shrinkage, conditional risk modeling, and exact transaction-cost optimization.

Forecasts and weights are strictly causal: row $t$ uses only data before day $t$, and trading costs, ADV and volatility use data up to the close they apply to. Bit-exact future-mutation and prefix-truncation tests verify this. The policies are evaluated on **reproducible public market panels** with strict chronological **Dev / Val / Locked OOS** splits alongside a **multi-regime synthetic stress suite**.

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

* **Ken French 49 Industries (`1975–2025`, 12,857 scored days):** Full-sample Net Sharpe **`+1.028`** (Lo $t = +5.56$, Deflated SR = `1.000` at $N_{\text{trials}} = 14$, **FF5+Mom $\alpha = +1.29\%$/yr, NW $t = +5.08$**), MaxDD `-6.41%`, realized $\beta = 0.000$, crisis $\beta = +0.005$, and breakeven cost `4.28x`. Beats legacy v1 `legacy_n0` (`+0.349` SR) by **`+0.679`** (`95% CI [+0.342, +1.044], p < 0.001`). **Almost all of it was earned before 1996:** `96%` of the log growth came in `1975–1995`, and the Sharpe ratio of the 30 years since is about `+0.14`. The Locked OOS (`2016–2025`) shows no measurable alpha (`+0.057` SR, Lo $t = +0.18$, DSR `0.059`, FF5+Mom alpha `-0.02%`/yr at $t = -0.12$). What Empirical Bayes + GP attenuation did there is limit the damage: they cut gross leverage to `0.15x` and fees to `3.2 bps/yr`, for a `-1.11%` MaxDD vs `legacy_n0`'s `-0.383` SR / `-5.89%` MaxDD. Doubling and tripling costs lowers the 50-year SR to `+0.714` and `+0.495`.
* **16-Year Liquid US Large-Cap Equities (`2010–2025`, 180 stocks across 11 sectors; survivorship disclosed):** Monotonic Locked OOS (`2022–2025`) ablation progression from `baseline_ols` (`-0.297`) → `v2_base` (`+0.340`) → `v2_eb` (`+0.425`) → **`premia_v2_full` (`+0.523` Net SR)** with **near-zero beta** ($\beta = -0.003$, crisis $\beta = -0.020$), `-1.35%` MaxDD, and `12.2 bps/yr` fees (`6.5x` lower than `legacy_n0`, or `3.1x` per unit of gross exposure). Over the full 16 years `legacy_n0` scores higher at every cost level (`+0.919 / +0.685 / +0.536` at 1x/2x/3x vs `+0.621 / +0.482 / +0.480`), with a small market exposure. `premia_v2_full` is ahead only in the 4-year OOS at 2x (`+0.404` vs `+0.347`) and 3x (`+0.335` vs `+0.211`), gaps too small to tell from noise.
* **Multi-Regime Synthetic Stress Suite & Null Control:** On `pure_null` (zero true alpha), Empirical Bayes + GP calibration cuts annual fees from `133.0` to `2.3 bps/yr` (MaxDD `-10.3% → -1.5%`), because the book is `3.4x` smaller and pays `17x` less per unit of gross exposure. Under `crisis_high_cost` (3x costs + 3x vol crashes), Net Sharpe rises from `+0.694` (`legacy_n0`) to **`+2.249`** (`premia_v2_full`).
* **Institutional AUM Capacity & Market Impact (v0.3, `180 US Equities`, `$0..$1B`, Almgren–Chriss $Y = 0.5$):** Adding exact closed-form 3/2-power Almgren–Chriss impact and a `2%` ADV trade cap (`premia_v3_impact_aware`) slashes `$1B` impact **4.4x** (`134.5 → 30.9 bps/yr`), lifts 50%-Sharpe capacity $A_{50\%}$ from **`$243M` to `>$1B`**, and increases peak annual net dollar P&L **5.24x** over impact-naive v2 (`$9.80M/yr` vs `$1.87M/yr`) and **2.27x** over `legacy_n0` (`$4.31M/yr`). These are full-sample figures. In Locked OOS, where v2 already trades little, the gain over v2 at `$1B` is `1.09x` (`$3.66M/yr` vs `$3.35M/yr`), and `$1B` is the edge of the tested grid. On `$1B` Locked OOS (`2022–2025`), exact multi-period `gp_riccati` leads (`+0.460` SR, `$4.22M/yr`, `1.29%` max ADV), while hybrid residual PCA (`k = 5`) tightens US-equity ex-ante `vol_ratio` from `1.057 → 1.018` and `1%` VaR exceedance from `1.57% → 1.17%` over the full sample.
* **Convex Solver Reliability:** **`0` fallbacks in `407,088` v0.2 daily solves** at 1x cost across all eight presets and none in `144,828` v0.3 capacity solves (`1.0–2.5 ms/day` on the v0.2 real panels).

---

## Reproducible Public-Market Benchmarks

All tables below come from [`results/benchmark_summary.json`](results/benchmark_summary.json) (v0.2) and [`results/v3_study_summary.json`](results/v3_study_summary.json) (`experiments.readme_overlay`, v0.3). `premia_v2_full` (`CB`) was frozen before its first Locked OOS evaluation, and every number was recomputed on 2026-12-24 with those frozen hyperparameters.

* **Input data:** retrieved 2026-12-23 (UTC). Content SHA-256 starts `192a79cfd048` for KF49 and `8434468f90fa` for US equities; the full hashes are in both results files. Ken French and Yahoo revise history, so a later download gives different numbers. Such a revision, with the model code held fixed, moved KF49 `premia_v2_full` from the `-0.082` Locked OOS SR and `-5.48%` MaxDD published earlier to the `+0.057` and `-6.41%` below.
* **Deflated Sharpe Ratios (DSR):** v0.2 rows use $N_{\text{trials}} = 14$ ($10$ ablation/baseline runs + $4$ Garleanu-Pedersen calibration checks conducted strictly on Dev+Val). `v0.3 ext.` rows use $N_{\text{trials}} = 19$, which adds the $5$ v0.3 specifications, so compare DSRs within each group only.
* **`equal_weight`** is a buy-and-hold reference. Its Sharpe ratio uses raw returns, without subtracting the cash rate, so it is not directly comparable with the market-neutral rows.

### 1. Survivorship-Free Ken French 49 Industries (`1975–2025`, 12,857 scored days)

Value-weighted industry portfolios from the Ken French Data Library, 13 strictly causal return-based characteristics, median one-way cost `6.82 bps` (`5.67–10.0 bps`). Splits: **Dev** `1975–2005` (7,827d), **Val** `2006–2015` (2,517d), **Locked OOS** `2016–2025` (2,513d).

**Historical costs matter.** The model applies the same cost rule in 1975 and 2025, with a median of `6.82 bps`. On the original trading path, the development sample for `premia_v2_full` breaks even at `4.4x` the assumed costs.

Charles M. Jones estimated average one-way costs of 84 basis points for 1925–2000. His [earlier study, Figure 4 and accompanying text](https://users.nber.org/~confer/2001/si2001/jones.pdf) also documents costs below 50 basis points in 1926–1928 and from 1991 onward. The historical series covers different securities. It helps explain why early simulated returns may be optimistic. See the [methodology and sources](docs/methodology.md#historical-trading-costs).

![Ken French 49 Industries Cumulative Equity and Component Ablation](docs/figures/kf49_equity_and_ablation.png)

| Policy | Dev SR | Val SR | Dev+Val SR | **Locked OOS SR** | **Full 50y SR** | Lo $t$ (50y) | DSR (50y) | **FF6 $\alpha$% (NW $t$, 50y)** | MaxDD% (50y) | $\beta$ / Crisis $\beta$ | Fee bps | 2x / 3x **OOS** SR |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `equal_weight` | +1.002 | +0.531 | +0.850 | +0.766 | +0.832 | +5.36 | 1.000 | -0.31 (-0.65) | -55.15 | +0.967 / +0.952 | 0.0 | — |
| `rank_ls` | +0.541 | +0.194 | +0.418 | +0.299 | +0.385 | +2.52 | 0.842 | +0.54 (+1.06) | -27.71 | -0.011 / -0.017 | 88.9 | +0.170 / +0.040 |
| `ridge_diag` | +0.289 | -0.231 | +0.122 | -0.369 | +0.003 | +0.02 | 0.043 | -1.57 (-1.50) | -74.17 | +0.010 / +0.027 | 468.3 | -0.330 / -0.286 |
| `legacy_n0` (v1) | +0.619 | -0.140 | +0.474 | -0.383 | +0.349 | +2.22 | 0.773 | -0.16 (-0.60) | -13.60 | +0.057 / +0.057 | 206.0 | -0.512 / -0.436 |
| `baseline_ols` | +0.404 | -0.513 | +0.227 | -0.735 | +0.086 | +0.54 | 0.131 | -0.10 (-0.25) | -28.26 | -0.003 / -0.007 | 226.2 | -0.790 / -0.688 |
| `premia_v2_base` | +0.559 | -0.261 | +0.406 | -0.335 | +0.300 | +1.79 | 0.658 | +0.74 (+1.38) | -24.43 | -0.014 / -0.023 | 434.9 | -0.508 / -0.375 |
| `premia_v2_eb` | +0.652 | +0.173 | +0.572 | +0.213 | +0.521 | +3.11 | 0.977 | +1.22 (+2.84) | -12.33 | -0.004 / -0.002 | 330.1 | +0.070 / +0.362 |
| **`premia_v2_full`** | **+1.350** | +0.070 | **+1.155** | **+0.057** | **+1.028** | **+5.56** | **1.000** | **+1.29 (+5.08)** | **-6.41** | **-0.000 / +0.005** | **42.5** | **+0.433 / +0.427** |
| `premia_v2_no_condvol` | +1.362 | +0.146 | +1.174 | +0.113 | +1.048 | +5.70 | 1.000 | +1.26 (+5.24) | -5.32 | -0.001 / +0.004 | 42.7 | +0.460 / +0.544 |
| `premia_v2_no_beta_shrink` | +1.310 | +0.064 | +1.119 | +0.130 | +1.001 | +5.45 | 1.000 | +1.28 (+4.97) | -6.70 | -0.000 / +0.005 | 43.6 | +0.511 / +0.625 |
| `premia_v2_with_residuals` | +1.353 | +0.068 | +1.158 | +0.046 | +1.030 | +5.58 | 1.000 | +1.29 (+5.10) | -6.42 | -0.000 / +0.005 | 42.4 | +0.420 / +0.435 |
| `premia_v2_quadratic` | +0.396 | +0.270 | +0.355 | +0.400 | +0.327 | +2.03 | 0.725 | +0.21 (+1.83) | -3.35 | -0.001 / +0.001 | 20.2 | +0.120 / -0.146 |
| `premia_v3_hybrid_risk` *(v0.3 ext.)* | +1.358 | +0.091 | +1.164 | +0.071 | +1.037 | +5.60 | 1.000 | +1.29 (+5.12) | -6.43 | -0.000 / +0.005 | 42.4 | +0.415 / +0.478 |
| `gp_riccati` *(v0.3 ext.)* | +1.260 | +0.137 | +1.083 | +0.130 | +0.970 | +5.31 | 1.000 | +1.55 (+4.81) | -6.51 | -0.001 / +0.004 | 81.6 | -0.023 / -0.163 |

*Note: At `AUM = $0`, `premia_v3_impact_aware` is mathematically identical to `premia_v2_full` because Almgren–Chriss impact scales with $\sqrt{A/\text{ADV}}$; see the `$0..$1B` AUM Capacity study below where `premia_v3_impact_aware` and `gp_riccati` dominate. Rows tagged `v0.3 ext.` were evaluated post-v0.2 OOS unlock with zero alpha retuning.*

**When the performance was earned** (net SR at 1x cost by period, from the published equity curves in two-month steps, so it differs slightly from the daily SR above):

| Policy | 1975–1985 | 1986–1995 | 1996–2005 | 2006–2015 | 2016–2025 | 1975–1995 | 1996–2025 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `premia_v2_full` | +1.08 | +1.00 | +0.23 | +0.09 | +0.05 | +0.99 | +0.14 |
| `legacy_n0` | +0.49 | +0.57 | +0.35 | -0.18 | -0.44 | +0.51 | -0.05 |
| `rank_ls` | +0.97 | +0.35 | -0.00 | +0.17 | +0.34 | +0.69 | +0.16 |

> **Paired circular block-bootstrap (`premia_v2_full`, 1x cost):**
> vs `legacy_n0` — 50y **`+0.679 [+0.342, +1.044], p < 0.001`** | Dev+Val `+0.681 [+0.283, +1.074], p = 0.001` | OOS `+0.440 [-0.325, +1.159], p = 0.265`.
> vs `rank_ls` — 50y **`+0.643 [+0.261, +1.024], p = 0.0035`** | OOS `-0.242 [-0.996, +0.431], p = 0.515`.
>
> On this data release, dropping conditional volatility scaling (`premia_v2_no_condvol`) scores slightly higher on Dev+Val than the frozen default (`+1.174` vs `+1.155`); the order was the reverse on the earlier release. The default was not retuned.

---

### 2. Liquid US Large-Cap Equities (`2010–2025`, 180 stocks, 4,022 scored days)

180 liquid S&P 500 constituents spanning all 11 GICS sectors (Yahoo Finance adjusted OHLCV aligned with Ken French daily factors), 13 strictly causal price/vol/liquidity characteristics, liquidity-calibrated one-way costs (`2.16–20.0 bps`, median `3.37 bps`). Splits: **Dev** `2010–2018` (2,263d), **Val** `2019–2021` (757d), **Locked OOS** `2022–2025` (1,002d). *Survivorship disclosure: continuous listing since 2009 introduces upward bias in passive long-only returns; interpret jointly with the survivorship-free KF49 panel above.*

![US Equities Cumulative Equity and Cost-Stress Resilience](docs/figures/us_equities_oos_and_costs.png)

| Policy | Dev SR | Val SR | Dev+Val SR | **Locked OOS SR** | Full 16y SR | Lo $t$ (OOS / 16y) | DSR (16y) | **FF6 $\alpha$% (NW $t$, OOS / DV)** | MaxDD% (OOS / 16y) | OOS $\beta$ / Crisis $\beta$ | OOS Fee bps | 2x / 3x **OOS** SR |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `equal_weight` | +1.037 | +1.251 | +1.090 | +0.800 | +1.014 | +1.65 / +4.11 | 0.988 | +2.43 (+1.24) / +2.93 (+3.98) | -24.74 / -32.41 | +1.059 / +1.062 | 0.0 | — |
| `rank_ls` | +0.457 | -0.137 | +0.209 | +0.178 | +0.200 | +0.38 / +0.88 | 0.174 | -0.86 (-0.40) / -0.20 (-0.22) | -7.47 / -12.54 | +0.049 / +0.011 | 38.0 | +0.113 / +0.047 |
| `ridge_diag` | -0.387 | -0.806 | -0.523 | -0.339 | -0.470 | -0.72 / -2.07 | 0.000 | -2.92 (-0.79) / -3.80 (-2.05) | -20.38 / -49.16 | +0.121 / -0.015 | 251.1 | -0.517 / -0.764 |
| `legacy_n0` (v1) | +1.233 | +0.246 | +1.013 | +0.576 | +0.919 | +1.22 / +3.71 | 0.972 | +0.90 (+0.90) / +1.36 (+1.77) | -2.39 / -6.57 | +0.081 / +0.067 | 79.1 | +0.347 / +0.211 |
| `baseline_ols` | +0.862 | -1.217 | +0.540 | -0.297 | +0.393 | -0.60 / +1.65 | 0.433 | -0.66 (-0.63) / +1.69 (+1.76) | -3.87 / -15.59 | +0.027 / -0.022 | 55.9 | -0.484 / -0.615 |
| `premia_v2_base` | +0.718 | -0.964 | +0.473 | +0.340 | +0.443 | +0.69 / +1.83 | 0.512 | +0.84 (+0.62) / +2.06 (+1.76) | -4.48 / -12.49 | -0.020 / -0.080 | 86.4 | +0.206 / +0.065 |
| `premia_v2_eb` | +0.722 | -0.147 | +0.611 | +0.425 | +0.562 | +0.91 / +2.26 | 0.694 | +0.36 (+0.75) / +1.76 (+2.17) | -1.64 / -5.83 | -0.003 / -0.023 | 15.2 | +0.254 / +0.364 |
| **`premia_v2_full`** | +0.771 | +0.067 | +0.667 | **+0.523** | +0.621 | +1.14 / +2.49 | 0.771 | **+0.41 (+0.92) / +1.72 (+2.43)** | **-1.35 / -5.10** | **-0.003 / -0.020** | **12.2** | **+0.404 / +0.335** |
| `premia_v2_no_condvol` | +0.801 | +0.305 | +0.707 | +0.313 | +0.631 | +0.69 / +2.56 | 0.783 | +0.19 (+0.54) / +1.70 (+2.63) | -1.19 / -3.63 | -0.004 / -0.018 | 8.8 | +0.416 / +0.455 |
| `premia_v2_no_beta_shrink` | +0.792 | +0.085 | +0.686 | +0.643 | +0.652 | +1.40 / +2.60 | 0.807 | +0.59 (+1.18) / +1.89 (+2.50) | -1.43 / -5.40 | -0.004 / -0.022 | 14.5 | +0.441 / +0.436 |
| `premia_v2_with_residuals` | +0.774 | -0.028 | +0.663 | +0.500 | +0.616 | +1.09 / +2.46 | 0.765 | +0.39 (+0.87) / +1.71 (+2.41) | -1.35 / -5.03 | -0.003 / -0.021 | 12.2 | +0.396 / +0.341 |
| `premia_v2_quadratic` | +1.134 | -0.192 | +0.962 | +0.795 | +0.897 | +1.51 / +3.81 | 0.968 | +0.74 (+1.42) / +2.50 (+3.37) | -1.46 / -4.61 | -0.003 / -0.014 | 17.2 | +0.668 / +0.375 |
| `premia_v3_hybrid_risk` *(v0.3 ext.)* | +0.741 | +0.508 | +0.665 | +0.262 | +0.591 | +0.59 / +2.41 | 0.685 | +0.15 (+0.35) / +1.61 (+2.42) | -1.63 / -5.46 | -0.002 / -0.012 | 13.5 | +0.195 / +0.310 |
| `gp_riccati` *(v0.3 ext.)* | +0.776 | -0.595 | +0.631 | +0.481 | +0.586 | +1.03 / +2.37 | 0.678 | +0.41 (+0.89) / +1.59 (+2.22) | -1.37 / -3.39 | -0.002 / -0.018 | 21.9 | +0.326 / +0.189 |

*Note: At `AUM = $0`, `premia_v3_impact_aware` is mathematically identical to `premia_v2_full` because Almgren–Chriss impact scales with $\sqrt{A/\text{ADV}}$; see the `$0..$1B` AUM Capacity study below where `premia_v3_impact_aware` and `gp_riccati` dominate. Rows tagged `v0.3 ext.` were evaluated post-v0.2 OOS unlock with zero alpha retuning.*

> **How to read the holdout.** On 1x US Equities OOS, `legacy_n0` (`+0.576`) benefited from a hardcoded $+5\%$ market sleeve (`OOS β = +0.081` during a bull market), whereas `premia_v2_full` achieved `+0.523` at **near-zero beta** (`-0.003`), higher FF6 $\alpha$ $t$-stat (`+0.92` vs `+0.90`), and `6.5x` lower fees (`12.2` vs `79.1 bps/yr`). It was ahead of `legacy_n0` at 2x/3x costs on these four years (`+0.404 / +0.335` vs `+0.347 / +0.211`), but behind over the full 16 years at every cost level. Paired bootstrap on 1x OOS vs `legacy_n0` is `-0.053 [-1.263, +1.045], p = 0.937` (statistically indistinguishable on 4 years of daily returns). `premia_v2_quadratic` stayed disabled by default because it degraded 40-year KF49 Dev+Val (`+0.355` vs `+1.155`). `premia_v2_no_beta_shrink` also beat the frozen default on this split (`+0.643`), after trailing it on KF49 Dev+Val (`+1.119` vs `+1.155`).

---

### 3. Multi-Regime Synthetic Stress Suite & 20-Seed Toy Baseline

5 controlled scenarios (`2,520d × 100 stocks`, 3 seeds each) with correlated multi-horizon features, heterogeneous betas $[0.4, 2.0]$, 8 latent risk factors, GARCH(1,1) volatility clustering, Student-$t(5)$ tails, and liquidity-linked costs—plus 20 seeds of the original toy DGP (`800d × 64 stocks`). `±` is the standard deviation across those seeds: it describes the spread of a few draws and is not a confidence interval.

![Multi-Regime Synthetic Stress Suite and Pure-Null Fee Control](docs/figures/synthetic_stress_suite.png)

| Scenario | Oracle Gross SR | `legacy_n0` Net SR (Fee / $\beta$) | `rank_ls` Net SR (Fee) | `baseline_ols` Net SR (Fee) | **`premia_v2_full`** Net SR (Fee / $\beta$ / MaxDD) | `premia_v3_hybrid_risk` *(v0.3 ext.)* (Fee / $\beta$ / MaxDD) | `gp_riccati` *(v0.3 ext.)* (Fee / $\beta$ / MaxDD) |
|---|---:|---|---|---|---|---|---|
| `stationary_linear_factor` | 3.55 | +1.723 (197bp / +0.044) | +1.962 (127bp) | +2.237 (320bp) | **+2.358 ± 0.26** (130bp / -0.004 / -3.01%) | +2.338 ± 0.27 (135.6bp / -0.004 / -3.23%) | +2.379 ± 0.32 (159.2bp / -0.003 / -3.82%) |
| `regime_flip` | 2.24 | +0.273 (143bp / +0.045) | +0.788 (130bp) | +0.717 (167bp) | **+0.992 ± 0.20** (39.6bp / -0.002 / -2.67%) | +0.972 ± 0.20 (41.3bp / -0.002 / -2.71%) | +0.876 ± 0.23 (64.1bp / -0.002 / -3.48%) |
| `nonlinear_residual_ar` | 9.51 | +2.139 (187bp / +0.045) | +1.293 (129bp) | +1.371 (245bp) | +1.511 ± 0.31 (65bp; `+quadratic`: **+2.464**) | +1.502 ± 0.33 (68.1bp / -0.002 / -2.80%) | +1.496 ± 0.34 (105.3bp / -0.002 / -3.01%) |
| `pure_null` (zero signal) | 0.00 | -0.618 (**133bp** / +0.046) | -0.087 (143bp) | -0.457 (130bp) | **-0.235 (2.3bp / +0.000 / -1.50%)** | -0.175 ± 0.21 (2.4bp / +0.000 / -1.39%) | -0.662 ± 0.17 (19.8bp / +0.000 / -3.47%) |
| `crisis_high_cost` (3x) | 3.20 | +0.694 (372bp / +0.043) | +1.349 (379bp) | +1.622 (509bp) | **+2.249 ± 0.21** (102bp / -0.001 / -4.21%) | +2.189 ± 0.24 (104.4bp / -0.000 / -4.85%) | +2.116 ± 0.20 (323.8bp / -0.001 / -5.99%) |
| Legacy Toy (`20 seeds, 800×64`) | — | +0.664 ± 0.67 (75% pos, 136bp) | +1.362 ± 0.64 (95% pos) | +1.290 ± 0.57 (100% pos) | **+0.992 ± 0.70** (100% pos [20/20], 38.6bp) | +0.992 ± 0.70 (100% pos [20/20], 38.6bp) | +0.975 ± 0.69 (95% pos [19/20], 51.6bp) |

---

## Institutional Extensions (v0.3): Capacity, Hybrid Risk & Multi-Period GP

All v0.3 extensions keep v0.2 alpha hyperparameters strictly fixed (zero retuning) and are verified in [`results/v3_study_summary.json`](results/v3_study_summary.json) across real-dollar AUM capacity, ex-ante volatility calibration, and 5 fresh held-out synthetic seeds (`100..104`).

### 1. Real US Equities AUM Capacity & Almgren–Chriss Impact (`180 stocks`, `$0..$1B`, $Y = 0.5$)

Causal 21-day dollar ADV across the 180-stock universe has median `$271.2M/d` (`p10 = $136.0M/d`, `p90 = $802.5M/d`) over `2010–2025` and `$418.9M/d` over `2022–2025` OOS.

![Almgren-Chriss AUM Capacity Curve and Dollar Capacity Envelope](docs/figures/capacity_curve_and_impact.png)

| Policy (`2010–2025` Full) | SR@`$0` | SR@`$100M` | SR@`$500M` | SR@`$1B` | $A_{50\%}$ | Peak Net P&L/yr | `$1B` Spr / Imp (bp) | `$1B` Max / P99 ADV | Fallbacks |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `legacy_n0` (naive) | +0.919 | +0.638 | +0.290 | +0.029 | `$265M` | `$4.31M @ $500M` | 118.9 / 264.9 | 141.9% / 41.3% | n/a |
| `premia_v2_full` (naive) | +0.621 | +0.422 | +0.176 | -0.009 | `$243M` | `$1.87M @ $500M` | 56.9 / 134.5 | 109.6% / 39.2% | `0/36,207` |
| **`premia_v3_impact_aware`** | +0.621 | +0.530 | +0.504 | **+0.498** | **`>$1B`** | **`$9.80M @ $1B`** | **26.4 / 30.9** | **2.00% / 2.00%** | `0/36,207` |
| **`gp_riccati`** | +0.586 | +0.541 | +0.499 | **+0.481** | **`>$1B`** | **`$9.72M @ $1B`** | 43.3 / 39.5 | **2.00% / 2.00%** | `0/36,207` |
| `premia_v3_full` (PCA+AC) | +0.591 | +0.496 | +0.446 | +0.424 | **`>$1B`** | `$8.16M @ $1B` | 26.5 / 31.0 | **2.00% / 2.00%** | `0/36,207` |

> **Locked OOS (`2022–2025`) at `$1B`:** `legacy_n0` collapses from `+0.576` (`$0`) to `+0.002` (`$0.04M/yr`, `13.62%` max ADV, $A_{50\%} = \$252\text{M}$). **`gp_riccati`** leads at `$1B` OOS (`+0.460` SR, `$4.22M/yr`, `1.29%` max ADV), followed by `premia_v3_impact_aware` (`+0.406` SR, `$3.66M/yr`, `2.00%` max ADV) and `premia_v2_full` (`+0.356` SR, `$3.35M/yr`, `7.73%` max ADV).

### 2. Hybrid Residual PCA Risk Calibration & Multi-Period GP Riccati vs. Myopic L1 QP

![Hybrid Residual PCA Risk Calibration and Multi-Period GP Riccati vs Myopic QP](docs/figures/hybrid_risk_and_gp_riccati.png)

| Study / Panel | Comparison (`aum = 0`) | Baseline (`k = 0` / Myopic QP) | v0.3 Extension (`k = 5` PCA / GP Riccati) | Honest Takeaway |
|---|---|---|---|---|
| **Hybrid PCA** — US Eq (`16y` / `OOS`) | Ex-ante `vol_ratio` & `VaR 1%` | `1.057` (`1.57%`) / `1.039` (`1.80%`) | **`1.018` (`1.17%`) / `1.008` (`1.60%`)** | Better calibrated over the full sample (`QLIKE -13.391 → -13.438`), but not OOS (`-15.017 → -14.950`); full SR flat (`+0.621 → +0.591`, $p = 0.69$), OOS softens (`+0.523 → +0.262`, $p = 0.08$) as neutralizing latent clusters trims sector tilts. |
| **Hybrid PCA** — KF49 (`50y`) | MP + Tracy–Widom noise guard | SR `+1.028`, `vol_ratio = 1.011` | SR `+1.037`, `vol_ratio = 1.012` | MP+TW rejects spurious eigenvalues on industry portfolios (`k=3` and `k=5` identical). |
| **Hybrid PCA** — Fresh Synth (`100..104`) | Planted 8-sector clusters | `stat` `+2.271`, `crisis` `+2.079`, `null` `2.7bp` | **`stat` `+2.385`, `crisis` `+2.121`, `null` `2.8bp`** | Recovers true latent sectors (MaxDD `-3.44% → -3.06%`) without inflating null turnover. |
| **GP Riccati** — US Eq (`1x / 2x / 3x`) | Net SR (Gross SR @ 1x) | `+0.621 / +0.482 / +0.480` (`+0.886`) | `+0.586 / +0.376 / +0.203` (**`+0.896`**) | GP beats QP on Gross SR (OOS `+0.710` vs `+0.652`, MaxDD `-3.39%` vs `-5.10%`) but lacks an L1 no-trade deadband under 2x/3x proportional spreads and `pure_null` (`14.5bp` vs `2.7bp`). |
| **GP Riccati** — KF49 (`1x / 2x / 3x`) | Net SR (OOS 1x) | `+1.028 / +0.714 / +0.495` (`+0.057`) | `+0.970 / +0.615 / +0.340` (**`+0.130`**) | GP solves 2.0x–4.0x faster than the QP at `N = 49`, but 2.3x–3.0x slower at `N = 180`. Combined with capacity results: use L1 deadband + exact 3/2-power AC (`premia_v3_impact_aware`) to capture both spread suppression and institutional `$1B` capacity. |

---

## Reproduce the historical benchmarks

These commands download public data and replace published results and figures. Use a fresh checkout. The `--allow-oos` option explicitly enables the held-out period. Keep exploratory tuning on the development data.

```bash
# 2. Reproduce full public-market benchmarks and figures
pip install -e ".[benchmarks,legacy,dev]"
python -m benchmarks.run_benchmarks --policies all --n-trials 14 --split all --allow-oos --output results/benchmark_summary.json
python -m benchmarks.run_v3_study --output results/v3_study_summary.json
python -m benchmarks.plot_results
```

*(Add `--raw-output raw.json` to `run_benchmarks` to keep every computed metric. To skip the optional legacy v1 `legacy_n0` baseline and its scikit-learn dependency, drop the `legacy` extra and pass `--no-legacy` to both runners.)*

## Repository Layout

| Path | Description |
|---|---|
| [`src/premia_lab/`](src/premia_lab/) | Pure NumPy/SciPy core: `config`, `transforms`, `risk` (incl. hybrid POET PCA), `premia`, `residuals`, `allocator` (incl. 3/2-power AC impact & ADV caps), `gp_dynamic`, `policy`, `backtest`, `metrics` |
| [`benchmarks/`](benchmarks/) | Public data loaders (`kf49`, `us_equities` + causal ADV), feature/cost builders, 5-scenario synthetic suite, baselines (incl. optional `legacy_n0`), `capacity`, `run_benchmarks`, `run_v3_study`, `summary` (published JSON format), and `plot_results` |
| [`examples/quickstart.py`](examples/quickstart.py) | Self-contained offline quickstart (~2s, pure NumPy/SciPy) |
| [`results/`](results/) | Verified reproducible JSON summaries (`benchmark_summary.json`, `v3_study_summary.json`) |
| [`docs/methodology.md`](docs/methodology.md) | Complete mathematical specification (v0.2 + v0.3 extensions), timing contract, statistical tests, and limitations |
| [`tests/`](tests/) | Offline verification suite (166 tests): causality, missing data and infeasible limits, data loaders on fabricated sources, convex allocator vs SciPy SLSQP (incl. 3/2-power AC), POET PCA, GP Riccati vs `solve_discrete_are`, accounting, metrics, published numbers vs `results/`, and hygiene |

---

## Contributing

Run `ruff check .` and `python -m pytest -q`. When changing a forecast, allocator or cost model, include a small replay with its expected holdings and net return. Explain when each input becomes observable. Keep benchmark downloads and exploratory runs out of the change.

[Cite the software](CITATION.cff) and identify the preset, dataset, window and costs used in any comparison.

## Scope & License

Premia Lab is experimental quantitative research software released under the [MIT License](LICENSE). Historical and synthetic backtests use idealized close-to-close execution costs and do not constitute investment advice or a claim of future live profitability.
