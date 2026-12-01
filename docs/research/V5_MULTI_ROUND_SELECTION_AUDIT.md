# V5 Multi-Round Top-Journal Strategy Research & Independent Audit (`18 -> 5`)

> **Strict Anti-Lookahead Information Barrier**: All 18 candidate strategies (5 V4 baselines + 8 V5 Round 1 paper families + 5 V5 Round 2 adversarial evolutions) were designed, calibrated, and selected **exclusively** on frozen In-Sample (IS) clean multiplicative-adjusted data (`2024-02-01` to `2026-01-30`, Sina `hfq.js` factors), using strictly in-sample bear stress windows (`2024-05-20..2024-09-18` A-share drawdown and `2025-03-20..2025-04-15` tariff shock). **Zero `2026-02+` OOS bars were inspected during strategy design or selection.**

## 1. Peer-Reviewed Literature Foundation
Synthesized in [QUANT_PAPERS_MATH_BLUEPRINT.md](QUANT_PAPERS_MATH_BLUEPRINT.md) (25 verified top-journal citations across JF, JFE, RFS, Econometrica, JoPM):
- **Keller & Keuning (2015/2020/2022)**: BAA / VAA 4-Canary `1236W`/`13612W` cross-market early-warning defense.
- **Lopez de Prado (2018)**: Hierarchical Risk Parity (HRP) with Ledoit-Wolf shrinkage covariance + Purged/Embargoed Walk-Forward Validation.
- **Barroso & Santa-Clara (2015, JFE)** & **Baz et al. (2015)**: Dual-horizon volatility-managed momentum + 3-speed concave anti-blowoff EWMA trend speed.
- **Novy-Marx (2012, JFE)**, **Da, Gurun & Warachka (2014, RFS)** & **Bali, Cakici & Whitelaw (2011, JFE)**: Echo intermediate momentum + Frog-in-the-Pan (FIP) continuity + `MAX5` anti-lottery spike filter.
- **Frazzini & Pedersen (2014, JFE)**, **Ang, Chen & Xing (2006, RFS)** & **Lou, Polk & Skouras (2019, JFE)**: Vasicek-shrunk BAB + Downside Beta (`beta^-`) + A-share Overnight-vs-Intraday return asymmetry (`TOW`).
- **Differentiable Beta-Orthogonal Rank-IC Loss**: Cross-sectional ML ensemble trained on RTX 4090 D (`scripts/train_gpu_alpha.py`) penalizing hidden market-beta leakage (`Corr(y_hat, beta_60)^2`).

## 2. Full 18-Candidate Independent IS Audit Table (`2024-02-01..2026-01-30`)

| Candidate | Round | Class | IS Sharpe | VWAP Shp | IS Ann | IS MaxDD | Calmar | IS Bear24 (`24-05..09`) | Fill | PBO | Pert | Prefix Diff | Selection |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`strat_v5_r2_baa_hrp`** | R2 | CN_ETF | **2.34** | **2.10** | +18.7% | **-3.5%** | **5.33** | **+2.4% / -1.4%** | 99.7% | **0.00** | 0.88 | 0.0 | **PROMOTED (#1)** |
| **`strat_v5_r2_gpu_ml_ortho`** | R2 | CN_MULTI | **2.29** | **2.02** | +18.6% | **-3.0%** | **6.21** | **+2.1% / -0.8%** | 99.8% | **0.00** | 0.83 | 0.0 | **PROMOTED (#2)** |
| **`strat_v5_r2_tsmom_carry`** | R2 | CN_ETF | **2.27** | **2.12** | +15.9% | **-4.2%** | 3.76 | **+1.6% / -2.1%** | 99.8% | 0.07 | 0.84 | 0.0 | **PROMOTED (#3)** |
| **`strat_v5_r2_stock_fip_max5`** | R2 | CN_STOCK | **1.86** | 1.35 | **+20.6%** | **-6.8%** | 3.02 | **0.0% / 0.0%** | **100.0%** | 0.07 | 0.86 | 0.0 | **PROMOTED (#4)** |
| **`strat_v5_06_bab_downside`** | R1 | CN_STOCK | **1.80** | **1.84** | +10.2% | **-5.4%** | 1.88 | -5.3% / -5.4% | **100.0%** | 0.07 | 0.81 | 0.0 | **PROMOTED (#5)** |
| `v5_08_gpu_ml_alpha` | R1 | CN_MULTI | 2.02 | 1.92 | +11.9% | -2.9% | 4.06 | +1.4% / -0.3% | 99.9% | 0.00 | 0.74 | 0.0 | Superseded by R2 |
| `v5_01_baa_canary` | R1 | CN_ETF | 1.97 | 1.75 | +19.9% | -5.1% | 3.91 | -2.6% / -2.7% | 99.0% | 0.00 | 0.81 | 0.0 | Superseded by R2 |
| `v5_03_hrp_regime` | R1 | CN_ETF | 1.88 | 1.89 | +13.8% | -5.1% | 2.72 | -4.8% / -5.1% | 98.9% | 0.13 | 0.89 | 0.0 | Merged into R2 BAA+HRP |
| `v5_02_vol_tsmom` | R1 | CN_ETF | 1.88 | 1.71 | +8.5% | -3.4% | 2.49 | +1.1% / -0.8% | 100.0% | 0.00 | 0.86 | 0.0 | Superseded by R2 |
| `v5_07_echo_fip_meta` | R1 | CN_STOCK | 1.72 | 1.67 | +23.5% | -10.8% | 2.17 | 0.0% / 0.0% | 100.0% | 0.07 | 0.89 | 0.0 | Superseded by R2 |
| `v5_05_overnight_oi` | R1 | CN_STOCK | 1.53 | 1.45 | +26.6% | -9.7% | 2.73 | -9.1% / -9.5% | 99.9% | 0.00 | 0.96 | 0.0 | Reserve Stock Alpha |
| `v5_04_dual_breadth` | R1 | CN_MULTI | 1.37 | 1.13 | +12.1% | -4.6% | 2.64 | -4.0% / -4.6% | 100.0% | 0.00 | 0.78 | 0.0 | Lower Sharpe |
| `v5_r2_stock_oi_bab` | R2 | CN_STOCK | 1.03 | 0.67 | +17.6% | -13.2% | 1.34 | -7.0% / -7.0% | 99.8% | 0.13 | 0.89 | 0.0 | **REJECTED (regressed)** |
| `v4_02_etf_macro_def` | V4 | CN_ETF | 2.30 | 2.34 | +24.3% | -4.9% | 4.93 | -3.3% / -4.9% | 99.6% | 0.07 | 0.71 | 0.0 | Replaced (68% gold risk) |
| `v4_04_etf_rs_break` | V4 | CN_ETF | 1.50 | 1.08 | +28.7% | -15.5% | 1.84 | -3.5% / -4.2% | 99.2% | 0.13 | 0.64 | 0.0 | Replaced (higher DD) |
| `v4_05_stk_lowvol` | V4 | CN_STOCK | 1.42 | 1.39 | +37.2% | -16.4% | 2.26 | -13.3% / -14.4% | 99.8% | 0.00 | 0.90 | 0.0 | Replaced (naked beta) |
| `v4_07_stk_fip` | V4 | CN_STOCK | 1.29 | 1.22 | +24.2% | -11.7% | 2.07 | -9.0% / -9.1% | 96.6% | 0.20 | 0.86 | 0.0 | Replaced by R2 FIP+MAX5 |
| `v4_01_etf_mom_rot` | V4 | CN_ETF | 1.19 | 1.68 | +27.9% | -16.0% | 1.75 | -4.1% / -9.3% | 95.8% | 0.27 | 0.56 | 0.0 | Replaced (bond lockout) |
