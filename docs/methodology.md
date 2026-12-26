# Methodology & Mathematical Specification

This document specifies the causal timing contract, statistical estimators, convex portfolio optimizer, and evaluation protocol implemented in `premia_lab`.

---

## 1. Causal Timing Contract & Portfolio Accounting

Let $R \in \mathbb{R}^{T \times N}$ denote daily simple returns and $X \in \mathbb{R}^{T \times N \times K}$ denote $K \ge 1$ cross-sectional characteristics observed at market close.

### Information Boundary
* `policy.forecast(returns, characteristics)` produces a `ForecastResult` whose row $s$ predicts $R_s$ using **strictly** $R_{0:s}$ and $X_{0:s}$. The most recent matured training observation available for row $s$ is the pair $(X_{s-2}, R_{s-1})$, applied to published characteristics $X_{s-1}$.
* At close of day $t$ (having observed $R_{0:t+1}$ and $X_{0:t+1}$), `policy.rebalance(step_idx=t+1, ...)` selects target weights $\mathbf{w}_t \in \mathbb{R}^N$ held over day $t+1$.
* Mutating $R_{s:}$ or $X_{s:}$ leaves all forecasts and allocations at indices $\le s$ bit-for-bit invariant.

### Exact Close-to-Close Accounting
Prior to closing trades on day $t$, weights $\mathbf{w}_{t-1}$ earn gross return and drift to pre-trade holdings:

$$
g_t = \mathbf{w}_{t-1}^\top \mathbf{R}_t, \qquad
\mathbf{h}_t = \frac{\mathbf{w}_{t-1} \odot (\mathbf{1} + \mathbf{R}_t)}{1 + g_t},
$$

subject to the solvency check $1 + g_t > 0$. Closing execution costs are charged on actual trades $\Delta \mathbf{w}_t = \mathbf{w}_t - \mathbf{h}_t$:

$$
f_t = \mathbf{c}_{\text{eff},t}^\top |\Delta \mathbf{w}_t| + \frac{1}{2} c_2 \|\Delta \mathbf{w}_t\|_2^2, \qquad
n_t = g_t - f_t,
$$

where $\mathbf{c}_{\text{eff},t} = m \cdot \mathbf{c}_t$ is the one-way proportional cost vector under multiplier $m \ge 0$ and $c_2 \ge 0$ is an optional quadratic impact coefficient. On `start_day`, holdings initialize at zero; with `free_first_trade=True` (default), the opening setup fee is zero and that opening day is excluded so scored metrics cover strictly $[t_{\text{start}} + 1,\; T - 1)$.

---

## 2. Cross-Sectional Transforms & Causal Beta Shrinkage (`transforms.py`)

### Feature Standardization
At each date $t$, every characteristic $k \in \{1,\dots,K\}$ is transformed independently across the finite cross-section of $n_{\text{valid}}$ assets (missing entries map neutrally to $0$):

* **Rank-Gauss (default, `standardization="rank_gauss"`)**: van der Waerden normal scores with average-rank tie handling,
  $$
  z_{t,i,k} = \operatorname{clip}\!\left(\Phi^{-1}\!\left(\frac{\operatorname{rank}(x_{t,i,k})}{n_{\text{valid}} + 1}\right),\, -c,\, c\right), \quad c = 4.0,
  $$
  subsequently re-centered and scaled to unit cross-sectional standard deviation.
* **Robust Winsorized Z-Score (`standardization="winsorized_z"`)**: clips outliers at $\operatorname{median} \pm c \cdot 1.4826 \cdot \operatorname{MAD}$ prior to mean/variance standardization.
* **Optional Quadratic Basis (`include_quadratic=False` default)**: when enabled, appends unit-variance centered squared terms $(z^2 - \overline{z^2}) / \operatorname{sd}(z^2)$.

### Two-Pass Centered Betas & Vasicek (1973) Shrinkage
For row $t$, trailing equal-weighted market returns $m_\tau = \frac{1}{N}\sum_i R_{\tau,i}$ over $\tau \in [\max(0, t - W),\, t)$ ($W = 252$, minimum $20$ days) yield exact two-pass centered OLS betas $\hat{\beta}_{t,i}$ and sampling variances

$$
\hat{\beta}_{t,i} = \frac{\sum_\tau \tilde{m}_\tau \tilde{R}_{\tau,i}}{\sum_\tau \tilde{m}_\tau^2}, \qquad
v_{t,i} = \frac{\hat{\sigma}_{\varepsilon,i}^2}{\sum_\tau \tilde{m}_\tau^2},
$$

avoiding prefix-sum catastrophic cancellation. Empirical Bayes **Vasicek (1973)** shrinkage estimates the cross-sectional prior variance $\tau_t^2 = \max(\operatorname{Var}(\hat{\boldsymbol{\beta}}_t) - \bar{v}_t, 0)$ and shrinks noisy individual betas toward the cross-sectional mean $\bar{\beta}_t$:

$$
\beta_{t,i}^{\text{shrunk}} = \frac{\tau_t^2}{\tau_t^2 + v_{t,i}}\,\hat{\beta}_{t,i} + \frac{v_{t,i}}{\tau_t^2 + v_{t,i}}\,\bar{\beta}_t.
$$

Names with missing days in the window are fitted on the days they were observed (their own $\bar{m}$, $\bar{R}_i$ and residual degrees of freedom). A name with fewer than $20$ observed days has no estimate of its own ($v_{t,i} = \infty$) and takes the cross-sectional mean $\bar{\beta}_t$.

A causal Blume (1975) slope tracker is also supported (`beta_shrinkage_method="blume"`).

---

## 3. Single-Pass Causal Factor & Specific Risk Model (`risk.py`)

Risk estimation executes in a single $O(T(NM + M^2))$ streaming pass over days $s = t - 1$, safely handling warmups down to $T = 1$.

### Causal WLS Factor Returns & Specific Variance
Using the design matrix $\mathbf{B}_{s-1} \in \mathbb{R}^{N \times M}$ (which explicitly includes the standardized shrunk beta factor when `include_beta_in_risk=True`) and market-hedged returns $\mathbf{e}_s = \mathbf{R}_s - \boldsymbol{\beta}_s m_s$, weighted cross-sectional regression with inverse lagged specific variances $\mathbf{D}_{s-1}^{-1} = \operatorname{diag}(d_{s-1}^{-1})$ and an explicit weighted intercept gives

$$
\mathbf{A}_s = \mathbf{B}_c^\top \mathbf{D}_{s-1}^{-1} \mathbf{B}_c, \qquad
\mathbf{f}_s = (\mathbf{A}_s + \epsilon_s \mathbf{I})^{-1} \mathbf{B}_c^\top \mathbf{D}_{s-1}^{-1} \mathbf{e}_c, \qquad
\mathbf{u}_s = \mathbf{e}_c - \mathbf{B}_c \mathbf{f}_s,
$$

where $\epsilon_s = 10^{-6}\max(\operatorname{tr}(\mathbf{A}_s)/M, 10^{-12})$. Idiosyncratic squared residuals $u_{s,i}^2$ accumulate in an EWMA (half-life $126$d), shrunk $20\%$ toward their cross-sectional median and floored at $10^{-6}$ to form $d_{\text{slow}}$.

Only names with an observed return enter a day's regression, and each name's EWMA of $u_{s,i}^2$ runs over its own observed days. Names observed on fewer than $20$ days are given the cross-sectional median variance.

### Market Variance for Directional Books
$\mathbf{F}_t$ is estimated on market-hedged returns, so it holds none of the variance of $m_s$. When the book may carry market exposure (`beta_neutral=False` or `beta_target != 0`), the allocator, the volatility target and the reported ex-ante variance add the unit-variance factor $\sigma_{m,t}\,\boldsymbol{\beta}_t$, with $\sigma_{m,t}^2$ a causal demeaned EWMA variance of $m_s$ (half-life $126$d). A beta-neutral book has $\boldsymbol{\beta}_t^\top \mathbf{w} = 0$, so the default presets are unaffected.

### Sandwich Estimation-Error Debiasing & OAS Correlation Shrinkage
Factor returns accumulate into a demeaned, Bessel-corrected EWMA covariance $\mathbf{F}_{\text{raw}}$ (half-life $126$d). Because cross-sectional OLS/WLS factor returns contain sampling noise $\operatorname{Cov}(\mathbf{f}_s - \mathbf{f}_s^{\text{true}} \mid \mathbf{B}_{s-1}) = \mathbf{A}_{\text{reg}}^{-1} \mathbf{A}_s \mathbf{A}_{\text{reg}}^{-1}$, we maintain an EWMA $\bar{\mathbf{E}}_s$ of this exact **regularized WLS sandwich covariance** restricted to active columns ($\operatorname{diag}(\mathbf{A}_s) > 10^{-10}\sum d_{s-1,i}^{-1}$). Inactive all-zero warmup columns contribute identically $0$, preventing singular-inversion blowups during staggered feature warmups.

Estimation-error debiasing is applied **before** correlation shrinkage:

$$
\mathbf{F}_{\text{clean}} = \operatorname{PSD}_{\ge 0.10\,\lambda(\mathbf{F}_{\text{raw}})}\!\left(\mathbf{F}_{\text{raw}} - \bar{\mathbf{E}}_s\right).
$$

We then apply **Oracle Approximating Shrinkage (OAS; Chen et al., 2010)** to the correlation matrix $\mathbf{C}$ of $\mathbf{F}_{\text{clean}}$ using effective sample size $T_{\text{eff}} = (\sum w)^2 / \sum w^2$:

$$
\delta_t = \operatorname{clip}\!\left(\frac{(1 - 2/M)\operatorname{tr}(\mathbf{C}^2) + M^2}{(T_{\text{eff}} + 1 - 2/M)\max(\operatorname{tr}(\mathbf{C}^2) - M,\, 10^{-12})},\, 0,\, 1\right),
\qquad
\mathbf{C}_{\text{shrunk}} = (1 - \delta_t)\mathbf{C} + \delta_t \mathbf{I}_M,
$$

preserving heterogeneous factor variances while regularizing noisy off-diagonal correlations without arbitrary global discounts.

### Symmetric Causal QLIKE / HAR-EWMA Conditional Volatility Scaling
To respond rapidly to volatility regimes across both factor and idiosyncratic risk, fast EWMA variance trackers at half-lives $(5, 21, 63)$ days form log variance ratios $\mathbf{x}_s \in \mathbb{R}^3$ relative to the $126$-day slow denominator (clipped to $[0.25, 4]$ before log). Matured realized variance ratios $y_s$ are recorded *before* updating slow denominators.

Every $21$ trading days over a trailing $504$-day window (using **all** daily observations), a pure-NumPy damped $4 \times 4$ Newton-Raphson solver minimizes Patton's (2011) strictly consistent penalized QLIKE variance loss:

$$
\min_{\mathbf{w} = [w_0, \mathbf{w}_1]} \;\frac{1}{n}\sum_{j=1}^n \left(y_j e^{-\eta_j} + \eta_j\right) + \frac{\lambda}{2}\|\mathbf{w}_1\|_2^2, \qquad \eta_j = w_0 + \mathbf{x}_j^\top \mathbf{w}_1, \quad \lambda = 0.5.
$$

Predicted multipliers $\exp(\eta) \in [0.5, 2.5]$ scale **both** factor variances via congruence $\mathbf{S}_t \mathbf{L}_t$ (preserving correlations) and cross-sectional specific variances $m_{\text{spec},t}\, \mathbf{d}_{\text{slow},t}$.

---

## 4. Precision-Weighted Fama-MacBeth Premia & Empirical Bayes Shrinkage (`premia.py`)

### Woodbury GLS with Intercept Profiling
Using the causal covariance $\mathbf{\Omega}_s = \mathbf{D}_s + \mathbf{M}_s \mathbf{M}_s^\top$ ($\mathbf{M}_s = \mathbf{B}_{\text{risk},s} \mathbf{L}_s$), its inverse is computed via the Woodbury identity:

$$
\mathbf{\Omega}_s^{-1} = \mathbf{D}_s^{-1} - \mathbf{D}_s^{-1} \mathbf{M}_s \!\left(\mathbf{I}_M + \mathbf{M}_s^\top \mathbf{D}_s^{-1} \mathbf{M}_s\right)^{-1} \mathbf{M}_s^\top \mathbf{D}_s^{-1},
$$

and the cross-sectional intercept is profiled out via $\mathbf{P}_s = \mathbf{\Omega}_s^{-1} - \frac{\mathbf{\Omega}_s^{-1}\mathbf{1}\mathbf{1}^\top \mathbf{\Omega}_s^{-1}}{\mathbf{1}^\top \mathbf{\Omega}_s^{-1}\mathbf{1}}$. Daily normal equations $\mathbf{G}_s = \frac{1}{N}\mathbf{D}_{\alpha,s-1}^\top \mathbf{P}_s \mathbf{D}_{\alpha,s-1}$ and scores $\mathbf{h}_s = \frac{1}{N}\mathbf{D}_{\alpha,s-1}^\top \mathbf{P}_s \mathbf{y}_s$ (along with score outer products $\mathbf{h}_s \mathbf{h}_s^\top$) are accumulated at dual EWMA horizons (`slow=1008d`, `fast=252d`), blended $50/50$ on linear characteristic terms with a smooth $63$-day ramp after `min_training_days=126`. Modes `"wls"` and `"ols"` are retained for controlled ablations.

### Fama-MacBeth Sandwich Covariance & Empirical Bayes Shrinkage
Within each horizon, let $\mathbf{G}_{\text{reg}} = \bar{\mathbf{G}} + \frac{\lambda_{\text{ridge}}}{\max(T_{\text{eff}}/126,\,1)} \operatorname{diag}(\bar{\mathbf{G}})$ and $\hat{\boldsymbol{\theta}} = \mathbf{G}_{\text{reg}}^{-1}\bar{\mathbf{h}}$. The Fama-MacBeth sandwich covariance of $\hat{\boldsymbol{\theta}}$—robust to omitted latent common factors—is

$$
\mathbf{S}_{\text{bar}} = \operatorname{PSD}\!\left(\frac{1}{W}\sum w_s \mathbf{h}_s \mathbf{h}_s^\top - \bar{\mathbf{h}}\bar{\mathbf{h}}^\top\right), \qquad
\mathbf{V}_{\text{rob}} = \frac{1}{T_{\text{eff}}}\,\mathbf{G}_{\text{reg}}^{-1} \mathbf{S}_{\text{bar}} \mathbf{G}_{\text{reg}}^{-1}.
$$

From the robust Wald statistic $W = \hat{\boldsymbol{\theta}}^\top \mathbf{V}_{\text{rob}}^{-1} \hat{\boldsymbol{\theta}}$ and per-factor squared $t$-statistics $t_k^2 = \hat{\theta}_k^2 / V_{\text{rob},kk}$, Empirical Bayes applies joint **multivariate James-Stein** and **elementwise SNR** shrinkage:

$$
c_{\text{global}} = \max\!\left(0,\; 1 - \frac{s_{\text{EB}}\,P}{W}\right), \qquad
c_k = \frac{t_k^2}{t_k^2 + \tau_{\text{prior}}}, \qquad
\hat{\boldsymbol{\theta}}_{\text{EB}} = c_{\text{global}}\,(\mathbf{c} \odot \hat{\boldsymbol{\theta}}),
$$

with $s_{\text{EB}} = 1.0$, $\tau_{\text{prior}} = 1.0$ and $P$ the number of columns that have had any data so far (an all-zero warmup column cannot add to $W$). Under pure noise ($W \approx P$), $c_{\text{global}} \to 0$, collapsing gross leverage and fee burn instead of chasing sampling noise.

### Optional Pooled Residual Mean-Reversion (`residuals.py`)
An $O(TN)$ pooled cross-sectional AR(1) overlay estimates a single Fama-MacBeth Empirical-Bayes-shrunk slope on $5$-day EWMA standardized residuals $z_{s,i} = \operatorname{clip}(u_{s,i}/\sqrt{d_{s,i}}, -5, 5)$ and projects predictions orthogonally to $[\mathbf{1}, \mathbf{D}_\alpha]$. Based on Dev+Val ablations, `use_residual_alpha` defaults to `False`.

---

## 5. Round-Trip Garleanu-Pedersen (2013) Calibration (`policy.py`)

For each feature $k$, we maintain a causal cross-sectional autocorrelation $\hat{\phi}_{t,k}$ (EWMA half-life $63$d). With round-trip multiplier $c_{\text{rt}} = 2.0$, median daily cost-to-volatility ratio $\rho_t = (c_{\text{rt}} \cdot \operatorname{median}(\mathbf{c}_t)) / \operatorname{median}(\sqrt{\mathbf{d}_t})$, and cost aversion $\lambda_{\text{GP}} = 1.5$:

1. **Factor-level decay attenuation**: faster-decaying features face steeper round-trip turnover penalties,
   $$
   \tilde{\theta}_{t,k} = \frac{\hat{\theta}_{\text{EB},t,k}}{1 + \lambda_{\text{GP}}\,\rho_t\,(1 - \hat{\phi}_{t,k}) / 0.01}.
   $$
2. **Persistence-matched cost amortization horizon**: weighting feature persistences by active squared premium contributions gives $\bar{\phi}_{\text{eff},t} = \frac{\sum_k \tilde{\theta}_{t,k}^2 \hat{\phi}_{t,k}}{\sum_k \tilde{\theta}_{t,k}^2}$ and effective holding horizon
   $$
   H_{\text{eff}}(t) = \operatorname{clip}\!\left(\frac{1}{c_{\text{rt}}(1 - \bar{\phi}_{\text{eff},t})},\; H_{\min},\; H_{\max}\right), \qquad \boldsymbol{\kappa}_t = \frac{\mathbf{c}_t}{H_{\text{eff}}(t)},
   $$
   with $H_{\min} = 2.0$, $H_{\max} = 20.0$.
3. **Stateless Ex-Ante Volatility Cap**: computing the unconstrained neutral portfolio's ex-ante daily volatility $\sigma_{\text{ex-ante}}$ via Woodbury, effective risk aversion is $\gamma_{\text{eff}} = \gamma \cdot \max(1,\; \sigma_{\text{ex-ante}} / (\sigma_{\text{target}} / \sqrt{252}))$ (`vol_target_mode="cap"`, $\sigma_{\text{target}} = 10\%$ annualized). Risk aversion tightens during volatility spikes without relaxing below baseline in quiet regimes. `vol_target_mode="scale"` also relaxes it in quiet regimes, down to $0.5\,\gamma$.

---

## 6. Exact Multi-Constraint Convex Dual-Newton Allocator (`allocator.py`)

Each rebalance solves the strictly concave portfolio problem directly around **actual drifted holdings** $\mathbf{h}$:

$$
\begin{aligned}
\max_{\mathbf{w} \in \mathbb{R}^N} \quad & \boldsymbol{\mu}^\top \mathbf{w} - \frac{\gamma_{\text{eff}}}{2}\!\left(\mathbf{w}^\top \mathbf{D} \mathbf{w} + \|\mathbf{L}^\top \mathbf{B}_{\text{risk}}^\top \mathbf{w}\|_2^2\right) - \boldsymbol{\kappa}^\top |\mathbf{w} - \mathbf{h}| - \frac{1}{2}\sum_{i=1}^N c_{2,i}(w_i - h_i)^2 \\
\text{subject to} \quad & \mathbf{1}^\top \mathbf{w} = w_{\text{net}} \;\;(= 0), \qquad \boldsymbol{\beta}^\top \mathbf{w} = \beta_{\text{target}} \;\;(= 0), \\
& |w_i| \le w_{\max} \;\;(= 0.05), \qquad \|\mathbf{w}\|_1 \le G \;\;(= 2.0).
\end{aligned}
$$

### Dual Formulation & Closed-Form Inner Solution
Linear equality constraints are normalized and Gram-Schmidt orthogonalized into $\mathbf{C}^\top \mathbf{w} = \mathbf{c}_{\text{eq}}$ (automatically dropping redundant rows on constant-beta universes after checking feasibility). Introducing $\mathbf{z} = \mathbf{M}^\top \mathbf{w}$ ($\mathbf{M} = \mathbf{B}_{\text{risk}}\mathbf{L}$), equality multipliers $\boldsymbol{\nu}$, factor duals $\boldsymbol{\lambda}$, and gross-cap multiplier $\tau \ge 0$, the Lagrangian separates across assets into $N$ independent two-kink piecewise-quadratic problems (kinks at $0$ and $h_i$):

$$
w_i^\star(s_i, \tau) = \arg\max_{|w| \le w_{\max}} \; s_i w - \frac{1}{2} \tilde{d}_i w^2 - \kappa_i |w - h_i| - \tau |w|,
$$

where $\tilde{d}_i = \gamma_{\text{eff}} d_i + c_{2,i}$ and $s_i = \mu_i + c_{2,i} h_i - (\mathbf{M}\boldsymbol{\lambda})_i - (\mathbf{C}\boldsymbol{\nu})_i$. This admits an exact $O(N)$ vectorized closed-form maximizer and piecewise-linear subgradient/Hessian over active interior assets.

The smooth convex dual $g(\boldsymbol{\lambda}, \boldsymbol{\nu}, \tau)$ is minimized over $\mathbb{R}^M \times \mathbb{R}^p \times \mathbb{R}_+$ via damped projected Newton with Armijo backtracking, active-set updates on $\tau \ge 0$, Levenberg-Marquardt regularization for kink escape, and joint polishing. Every solve is checked by a **scale-safe duality-gap certificate**:

$$
|D(\boldsymbol{\lambda}, \boldsymbol{\nu}, \tau) - P(\mathbf{w})| \le \max\!\left(10^{-8} \max\!\left(|P(\mathbf{w})|,\; |D|,\; s_{\text{ref}},\; 10^{-4}\right),\; 10^{-10}\right),
$$

preventing spurious diagonal fallbacks when expected returns cross zero. Across all $407{,}088$ v0.2 solves at 1x cost in the benchmark suite there were `0` fallbacks, at `1.0–2.5 ms/day` on the real panels.

If Newton stalls because $\gamma_{\text{eff}}\, d_i\, w_{\max}$ is tiny next to $\mu_i$ (the dual is then almost piecewise linear), the solver follows the optimum from an inflated $\mathbf{d}$ down to the true one before resorting to the matched-diagonal fallback.

---

## 7. Institutional Extensions (v0.3)

All v0.3 extensions leave every v0.2 alpha hyperparameter strictly untouched (zero retuning) and evaluate three orthogonal institutional axes: real-dollar AUM market-impact capacity (`$0` to `$1B`), ex-ante volatility calibration, and 5 fresh held-out synthetic seeds (`100..104`).

### 7.1 Exact Closed-Form 3/2-Power Almgren–Chriss Impact & ADV Trade-Box Caps (`allocator.py`)
At portfolio scale $A > 0$, realized daily execution cost splits into linear bid-ask spread plus Almgren–Chriss square-root market impact ($Y = 0.5$):

$$
f_{\text{spread},t} = \mathbf{c}_t^\top |\Delta \mathbf{w}_t|, \qquad
f_{\text{impact},t} = \sum_{i=1}^N Y\,\sigma_{t,i}\sqrt{\frac{A\,|\Delta w_{t,i}|}{\max(\text{ADV}_{t,i}, 1)}}\,|\Delta w_{t,i}|.
$$

$\sigma_{t,i}$ and $\text{ADV}_{t,i}$ are trailing 21-day estimates that include day $t$, so they are known only at the close where the trade happens.

When `impact_aware=True`, the policy amortizes exact 3/2-power impact directly into the convex allocator with per-stock coefficient $\eta_i = Y\,\sigma_{t,i}\sqrt{A / \text{ADV}_{t,i}} / H_{\text{eff}}(t)$ and enforces daily volume participation limits $|\Delta w_{t,i}| \le \Delta_{\max,i} = 0.02 \cdot \text{ADV}_{t,i} / A$ by intersecting $[-w_{\max}, w_{\max}]$ with $[h_i - \Delta_{\max,i},\, h_i + \Delta_{\max,i}]$ into exact asymmetric box bounds $[\ell_i, u_i]$:

$$
\max_{w_i \in [\ell_i, u_i]} \; s_i w_i - \frac{1}{2}\tilde{d}_i w_i^2 - \kappa_i |w_i - h_i| - \eta_i |w_i - h_i|^{3/2} - \tau |w_i|.
$$

Tight limits can leave no portfolio that is neutral and within the gross cap, for example after a beta jump. The limits then widen by the smallest of $\{2, 4, 8, 32, 128\}$ that restores feasibility, or are dropped if none does. `last_allocator_info["adv_cap_multiple"]` reports the multiple used ($1$ when the limits held). A name whose latest return is missing is not traded at all.

Setting the derivative with respect to $\delta_i = |w_i - h_i| > 0$ to zero yields a quadratic equation in $u = \sqrt{\delta_i}$:

$$
\tilde{d}_i u^2 + \frac{3}{2}\eta_i u - r_i = 0 \quad \Longrightarrow \quad
u = \frac{2 r_i}{\frac{3}{2}\eta_i + \sqrt{\frac{9}{4}\eta_i^2 + 4\tilde{d}_i r_i}}, \qquad \delta_i = u^2,
$$

where $r_i > 0$ is the net marginal return exceeding the linear spread and gross-cap thresholds. This cancellation-free closed form is strictly convex, $O(N)$ vectorized, yields exact smooth interior sensitivity $\frac{\partial w_i}{\partial s_i} = \frac{u}{\tilde{d}_i u + \frac{3}{4}\eta_i}$ for the dual Newton Hessian, and retains exact duality-gap certification (`0` fallbacks across all `144,828` v0.3 capacity solves).

### 7.2 Causal Hybrid Characteristic + Latent Residual PCA Risk (`risk.py`)
When `latent_pca_factors = k > 0` (`default = 0` preserves v0.2 bit-exact), the risk engine augments characteristic factors with latent statistical factors extracted from a strictly causal demeaned EWMA correlation matrix $\mathbf{R}_{\text{corr},t}$ of volatility-standardized characteristic-model residuals (`pca_half_life=126`, `pca_refit_step=5`).

Accounting for the cross-sectional degrees of freedom projected out by the intercept and characteristic regressions ($N_{\text{eff}} = N - \text{dof}$, $s_{\text{dof}} = N / N_{\text{eff}}$, aspect ratio $q = N_{\text{eff}} / T_{\text{eff}}$), the top-$k$ eigenpairs are tested against the Marchenko–Pastur bulk edge plus Johnstone's (2001) Tracy–Widom finite-sample guard:

$$
\lambda_+ = (1 + \sqrt{q})^2, \qquad
\sigma_{\text{TW}} = (1 + \sqrt{q})\!\left(1 + \frac{1}{\sqrt{q}}\right)^{1/3} T_{\text{eff}}^{-2/3}, \qquad
\lambda_{\text{thr}} = \lambda_+ + 2\sigma_{\text{TW}}.
$$

Eigenvalues below $\lambda_{\text{thr}}$ are zeroed (guaranteeing $0$ false spikes on pure white noise). Surviving spikes receive continuous BBP / Donoho–Gavish–Johnstone (2018) optimal shrinkage $\ell_j^\star = s_{\text{dof}}\,\theta_j \cos^2_j$, producing latent root $\mathbf{U}_{\text{pca},t}$ and total covariance

$$
\mathbf{\Sigma}_t = \mathbf{B}_{\text{risk},t} \mathbf{F}_t \mathbf{B}_{\text{risk},t}^\top + \mathbf{U}_{\text{pca},t}\mathbf{U}_{\text{pca},t}^\top + \operatorname{diag}(\mathbf{d}_{\text{resid},t}),
$$

with exact diagonal variance conservation $d_{\text{resid},i} = d_i (1 - r_{\text{diag},i})$ (capped at $r_{\text{diag},i} \le 0.90$) so per-stock variance is never double-counted. Ex-ante risk calibration is audited via `risk_calibration_stats` on $z_t = g_t / \hat{\sigma}_{t-1}$: volatility ratio $\operatorname{std}(z_t)$ (ideal `1.0`), $\mathbb{E}[z_t^2]$ (ideal `1.0`), Gaussian QLIKE loss, and $5\% / 1\%$ lower-tail VaR exceedance rates.

### 7.3 Exact Multi-Period Gârleanu–Pedersen (2013) Riccati Policy (`gp_dynamic.py`)
`GarleanuPedersenPolicy` solves the infinite-horizon discrete-time dynamic program (Gârleanu & Pedersen, 2013, Theorems 1–2):

$$
\max_{\{\mathbf{w}_s\}} \; \mathbb{E}_t \sum_{s \ge t} \rho^{s-t} \!\left[\mathbf{w}_s^\top \boldsymbol{\mu}_s - \frac{\gamma}{2}\mathbf{w}_s^\top \mathbf{\Sigma}\mathbf{w}_s - \frac{1}{2}(\mathbf{w}_s - \mathbf{w}_{s-1})^\top \mathbf{\Lambda}(\mathbf{w}_s - \mathbf{w}_{s-1})\right],
$$

with diagonal trading-cost matrix $\mathbf{\Lambda} > 0$, discount $\rho = 0.9998$, and AR(1) factor dynamics $\mathbb{E}_t[\mathbf{m}_{t+1,k}] = \phi_k \mathbf{m}_{t,k}$. Whitening $\tilde{\mathbf{S}} = \mathbf{\Lambda}^{-1/2}(\gamma\mathbf{\Sigma})\mathbf{\Lambda}^{-1/2} = \mathbf{Q}\operatorname{diag}(s_i)\mathbf{Q}^\top$ yields the exact closed-form positive-definite Riccati eigenvalues

$$
x_i = \frac{1}{2}\!\left((s_i - (1 - \rho)) + \sqrt{(s_i - (1 - \rho))^2 + 4 s_i}\right), \qquad \mathbf{X} = \mathbf{\Lambda}^{1/2}\mathbf{Q}\operatorname{diag}(x_i)\mathbf{Q}^\top \mathbf{\Lambda}^{1/2},
$$

matching `scipy.linalg.solve_discrete_are` to `~4e-16` while running ~60x faster. The optimal multi-period trading rule discounts each factor $k$ analytically by its persistence $\phi_k$:

$$
\mathbf{w}_t^\star = (\mathbf{\Lambda} + \mathbf{X})^{-1}\mathbf{\Lambda}\mathbf{h}_t + \sum_{k=1}^P \big((1 - \rho\phi_k)\mathbf{\Lambda} + \mathbf{X}\big)^{-1}\mathbf{m}_{t,k}.
$$

Dollar and shrunk-beta neutrality are enforced via Schur complement in the Bellman Hessian metric $\mathbf{G} = \mathbf{\Lambda} + \mathbf{X}$, falling cleanly into certified `allocate_portfolio` whenever box, ADV participation, or gross caps bind.

**Empirical Synthesis (L1 Deadband vs. Smooth Impact):** Under zero-AUM proportional spreads, L1 no-trade deadbands (`premia_v2_full`) dominate quadratic GP on 2x/3x spread stress and `pure_null` because pure quadratic costs never form an exact zero-trade zone. Under institutional AUM (`$100M–$1B`), smooth impact control dominates: `gp_riccati` leads Locked OOS at `$1B` (`+0.460` SR, `$4.22M/yr`), while `premia_v3_impact_aware` combines *both* L1 no-trade deadbands and exact 3/2-power Almgren–Chriss impact (`+0.498` full SR, `$9.80M/yr` at `$1B`, `A_50% > $1B`).

---

## 8. Evaluation Protocol & Statistical Inference (`metrics.py`)

* **Strict Split Hygiene**: `benchmarks/run_benchmarks.py` defaults to `--split dev_val`, physically excluding Locked OOS rows from policy inputs. `premia_v2_full` was frozen before OOS was first unlocked (`--split all --allow-oos`). Later reruns, including the v0.3 study and the 2026-12-24 regeneration, reuse those frozen hyperparameters.
* **Lo (2002) Autocorrelation-Adjusted Sharpe SE**: computes the Bartlett/Newey-West long-run variance of the daily Sharpe influence function $z_t = \frac{r_t - \mu}{\sigma} - \frac{\widehat{\text{SR}}_d}{2}\!\left(\frac{(r_t - \mu)^2}{\sigma^2} - 1\right)$ with automatic lag $\lfloor 4(n/100)^{2/9}\rfloor$.
* **Deflated Sharpe Ratio (Bailey & López de Prado, 2014)**: adjusts observed Sharpe for non-normality (skewness $\gamma_3$, excess kurtosis $\gamma_4$) and multiple testing across the cumulative trial count: $N_{\text{trials}} = 14$ for v0.2 policies ($10$ Phase 2B ablation/baseline evaluations + $4$ Phase 2C Garleanu-Pedersen calibration candidates) and $N_{\text{trials}} = 19$ for v0.3 specifications (those $14$ plus `hybrid_pca_k3`, `hybrid_pca_k5`, `premia_v3_impact_aware`, `premia_v3_full` and `gp_riccati`).
* **Fama-French 5-Factor + Momentum Regression**: daily OLS excess-return regression against `Mkt-RF`, `SMB`, `HML`, `RMW`, `CMA`, and `MOM` (from the Kenneth R. French Data Library) reporting annualized alpha and Newey-West HAC $t$-statistics.
* **Paired Circular Block-Bootstrap**: $B = 2{,}000$ draws, block length $21$ trading days, deterministic seed, yielding two-sided $p$-values and $95\%$ confidence intervals for Sharpe differences.

---

## 9. Honest Limitations & Rejected Modeling Choices

1. **Survivorship Bias in US Equities**: Selecting $180$ liquid contemporary S&P 500 constituents continuously listed since `2009-01-01` introduces upward survivorship bias in passive long-only returns (and mild selection bias in cross-sectional spreads). Every claim is therefore evaluated jointly against the **50-year survivorship-free Ken French 49 Industry panel** (value-weighted CRSP portfolios including delistings).
2. **Industry Return-Only Alpha Is Mostly Pre-1996**: On Ken French 49 Industries, `96%` of the log growth of `premia_v2_full` came in `1975–1995`, a period that included years with much higher trading costs than the simulated median of `6.82 bps`. See [historical trading costs](#historical-trading-costs). The Dev profit breaks even at `4.4x` the charged cost on a fixed trading path. In Locked OOS (`2016–2025`) return-only signals lost money (`legacy_n0` `-0.383` SR, `baseline_ols` `-0.735`), and `premia_v2_full` shows no measurable alpha (`+0.057` SR, DSR `0.059`). Empirical Bayes and GP attenuation limited its losses by cutting exposure to `0.15x` gross and fees to `3.2 bps/yr` (`-1.11%` MaxDD).
3. **Why Quadratic Expansion & Residual Overlays Stayed Off by Default**:
   * *Quadratic terms (`include_quadratic=True`)* degraded 40-year survivorship-free KF49 Dev+Val Sharpe from `+1.155` to `+0.355` and hurt stationary linear synthetic performance (`+2.358 → +2.128`), so it was rejected prior to OOS unlock. On the subsequent US equities Locked OOS split, `premia_v2_quadratic` happened to reach `+0.795`—we report this transparently without retroactively changing the frozen default.
   * *Pooled idiosyncratic residual reversal (`use_residual_alpha=True`)* added essentially zero net benefit after transaction costs on both real panels (`+1.030` vs `+1.028` on 50y KF49; `+0.500` vs `+0.523` on US Equities OOS) and remained disabled.
4. **Execution Model Idealizations**: Close-to-close proportional (and optional quadratic) trading costs omit intraday market impact, short-borrow fees, locate constraints, and corporate-action execution frictions. This is quantitative research software, not a live trading system.
5. **Known Approximations, Measured and Left Unchanged**: five changes to the frozen model were measured on 2026-12-24, on Dev+Val only. None improves the net Sharpe measurably, so the frozen model stays as published. Each cell is the paired change in net Sharpe with its $95\%$ block-bootstrap interval, against `premia_v2_full` (against `premia_v3_hybrid_risk` for the GLS row). The US panel is a later download than the published one.

   | Change | KF49 Dev+Val | US equities Dev+Val |
   |---|---:|---:|
   | Persistence $\hat{\phi}_k$ ignores the all-zero warmup of late characteristics (it starts at $0$ today) | -0.003 [-0.113, +0.145] | +0.001 [-0.073, +0.075] |
   | Specific variance corrected for the degrees of freedom of the daily regression | -0.011 [-0.209, +0.181] | +0.021 [-0.029, +0.071] |
   | Premia GLS includes the latent PCA factors of hybrid presets | +0.005 [-0.009, +0.019] | -0.054 [-0.198, +0.092] |
   | Training residuals clipped at $3\sigma$ | +0.001 [-0.027, +0.028] | -0.035 [-0.125, +0.056] |
   | Premia trained on 5-day signal lags, without decay attenuation | -0.535 [-0.809, -0.243] | -0.173 [-0.485, +0.122] |

   The degrees-of-freedom correction also makes the KF49 volatility forecast worse (`vol_ratio` from `1.007` to `0.966`).
6. **Numerically Fragile Cells**: rerunning the KF49 benchmark on the same data on another machine moves 161 of its 170 net Sharpe values by less than `0.001`. The exceptions are `premia_v2_no_condvol` at 3x cost on Val (`0.0012`) and `premia_v2_quadratic` at 2x and 3x cost, whose Locked OOS Sharpe at 3x goes from `-0.146` to `+0.115`. That book holds almost nothing there (mean gross exposure `0.060`), so rounding can decide which trades happen. Do not read anything into that cell.

### Historical trading costs

The industry simulation uses the same cost rule throughout. Its median one-way charge is 6.82 basis points. Multiplying the costs on the fixed development-period trading path by 4.4x would erase the gain. A strategy allowed to change its trades in response to higher costs could behave differently.

Charles M. Jones measured half the quoted spread on Dow Jones stocks plus average commissions on NYSE stocks. Both versions of *A Century of Stock Market Liquidity and Trading Costs* report costs below 50 basis points during 1926–1928 and from 1991 through the end of their samples.

| Version | Sample | Mean one-way cost |
| --- | --- | ---: |
| [2001 conference draft, Figure 4](https://users.nber.org/~confer/2001/si2001/jones.pdf) | 1925–1998 | 86 basis points |
| May 2002 working paper, DOI `10.2139/ssrn.313681` | 1925–2000 | 84 basis points |

These are historical estimates for a different group of stocks. Applying either average directly to the industry portfolios would require a separate calibration.
