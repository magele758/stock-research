# V5-R2：三速凹响应趋势 + 双视窗双向波动目标 + 国债阶梯票息（ETF）

策略类：`V5R2TsmomCarryStrategy`（模块 `quant_core.strategies.fam_v5_r2_tsmom_carry`，导出 `STRATEGY_CLASS`）  
`strategy_id = strat_v5_r2_tsmom_carry`，`universe_id = CN_ETF_LIQUID`，`asset_class = CN_ETF`，`granularity = 1d`，默认 `rebalance_cadence = 5D`  
样本：`data/research_is_202402_202601.parquet` 中 `asset_type == ETF`，**仅样本内** `2024-02-01` .. `2026-01-30`（483 个交易日）。价格一律用 `Padj = close × adj_factor`；流动性与可买性用原始 `amount_ccy` / `up_limit` / `is_suspended` / `is_st`。  
信号在 T 日收盘后生成，审计引擎在 T+1 开盘成交。研究过程中没有读取 `2026-02-01` 之后的任何数据。本文只记录样本内规则与审计结果，不构成买卖建议。

Round 1 基线：`fam_v5_vol_tsmom`（`strat_v5_02_vol_tsmom`，见 `docs/research/v5_vol_tsmom.md`）。

## 1. 相对 Round 1 的改动

| # | 模块 | Round 1 | Round 2 |
|---|---|---|---|
| 1 | 趋势速度 | (8,24),(16,48),(32,96) | **(5,15),(12,36),(24,72)**（蓝图 `strat_01_v2`），同一凹响应 \(\psi\) |
| 2 | 袖套波动管理 | 只降不升：\(g=\min(1,\sigma_p^*/\hat\sigma_p)\)，\(\hat\sigma_p=\max(\sigma_{20},\sigma_{60})\) | **双向**：\(g=\min(\sigma_T/\hat\sigma_p, 2.5)\)，\(\hat\sigma_p=\max(\sigma_{10},\sigma_{60},\sigma_{120})\)；目标 \(\sigma_T\) 随宽基市场波动 \(\max(\sigma_{10},\sigma_{60})\) 自动升降 |
| 3 | 单资产上限 | 只在缩放前生效 | 缩放后再施加一次 `w_max` |
| 4 | 商品 | 无上限 | `ETF_COMMODITY` 合计 **≤ 25%** |
| 5 | 债券 | 4 只长债进入风险袖套；余量等分 511360 + 511010 | 风险袖套**不含债券**；余量全部进入**国债阶梯** 511010/511260/511090（按趋势入选、按波动预算定权），余量停泊 511360 |
| 6 | 换手平滑 | 10 日重叠组合 + 3%/50% 无交易带 | 保持不变（消融显示更紧的带反而更差，见 §6） |

## 2. 数学

记 \(P_t = \text{close}_t \times \text{adj\_factor}_t\)，停牌日因果前向填充，\(r_t = P_t/P_{t-1}-1\)。

**三速趋势（Baz, Granger, Harvey, Le Roux & Rattray 2015）**

\[
\mathrm{EMA}_n(t) = \mathrm{EMA}_n(t-1) + \tfrac{1}{n}\big(P_t - \mathrm{EMA}_n(t-1)\big),\qquad
x_k = \frac{\mathrm{EMA}_{S_k} - \mathrm{EMA}_{L_k}}{\mathrm{std}_{63}(P)},\quad (S_k,L_k)\in\{(5,15),(12,36),(24,72)\}
\]

\[
y_k = \frac{x_k}{\mathrm{std}_{252}(x_k)}\ (\text{因果扩张窗口，至少 20 个观测}),\qquad
\psi(y) = \frac{y\,e^{-y^2/4}}{0.89},\qquad S = \tfrac13\sum_k \psi(y_k)
\]

\(\psi\) 在 \(|y|=\sqrt2\) 处取峰值，之后单调回落到 0：价格越是远离均线（冲顶），信号反而越弱，从而在爆发顶部之前自动减仓。

**单资产仓位与崩溃刹车**（沿用 Round 1）

\[
\hat\sigma_i=\max(\mathrm{std}_{20},\mathrm{std}_{60})(r_i)\sqrt{252},\quad
w_i(\tau)=\min\!\Big(w_{\max},\frac{\sigma^*}{K\hat\sigma_i(\tau)}\Big),\quad
\bar w_i=\frac1{10}\sum_{\tau}w_i(\tau)
\]

候选为非债券 ETF，20 日均成交额 \(\ge\) 3000 万，\(S\ge s_{\text{entry}}\)；Top-K，同一 `industry_l1` 至多 2 只，与已选标的 60 日相关 \(\ge\) `max_corr` 的跳过。

\[
b_i=\mathrm{clip}\!\Big(1+\frac{DD20_i+d/2}{d/2},0,1\Big)\cdot\min\!\Big(1,\frac{c}{VR_i}\Big),\quad VR_i=\frac{\mathrm{std}_{10}}{\mathrm{std}_{60}},\quad DD20_i=\frac{P_t}{\max_{20}P}-1
\]

**市场平静度 → 袖套目标波动（Barroso & Santa-Clara 2015 双视窗）**

\[
m_t=\overline{r_{\text{宽基 ETF},t}},\qquad
\sigma_m=\max(\mathrm{std}_{10},\mathrm{std}_{60})(m)\sqrt{252},\qquad
\sigma_T=\sigma_p^*\cdot\min\!\Big(1,\frac{\sigma_{\text{calm}}}{\sigma_m}\Big)
\]

市场年化波动低于 \(\sigma_{\text{calm}}=15\%\) 时袖套按完整的 \(\sigma_p^*=11\%\) 进攻；市场波动放大时目标按反比例自动收缩。

**双向波动目标**

\[
\hat\sigma_p=\max(\mathrm{std}_{10},\mathrm{std}_{60},\mathrm{std}_{120})\Big(\sum_i\bar w_ib_ir_i\Big)\sqrt{252},\qquad
g=\min\!\Big(\frac{\sigma_T}{\hat\sigma_p},\,2.5\Big),\qquad
w_i=\min(g\,\bar w_ib_i,\ w_{\max}),\quad \sum_i w_i\le 0.99
\]

\(\sigma_{120}\) 是关键的保守项：只用 \(\max(\sigma_{10},\sigma_{60})\) 时，平静期（例如 2025-03 下旬袖套实现波动只有 4.8%）会把杠杆放到 1.66 倍，正好撞上 2025-04-07 的关税跳空。加入 120 日视窗后，近期高波动事件会在更长时间内压住杠杆（§6 消融中 MaxDD 从 -5.9% 降到 -4.5%）。

**商品上限与执行**

\[
\sum_{i\in\text{COMMODITY}}w_i>\kappa\ \Rightarrow\ w_i\leftarrow w_i\cdot\frac{\kappa}{\sum_{\text{COMMODITY}}w},\qquad \kappa=25\%
\]

停牌、ST、收盘 \(\ge\) 涨停价 × 0.995 的标的不加仓；\(|w_i-w_i^{\text{cur}}|\le\max(3\%,50\%\,w_i)\) 时保持现仓（迟滞带）。

**国债阶梯票息**

\[
B=0.99-\sum_i w_i,\qquad
R=\{k\in\{511010,511260,511090\}: S_k>0.1\ (\text{已持有时 } S_k>-0.3)\}
\]

\[
w_k=\frac{B}{|R|+1}\cdot\min\!\Big(1,\frac{\sigma_L}{\hat\sigma_k}\Big)\ (k\in R),\qquad
w_{511360}=B-\sum_{k\in R}w_k,\qquad \sigma_L=5\%
\]

即每档长债最多分得等额预算，但年化波动超过 \(\sigma_L\) 的长久期品种（30 年国债）按 \(\sigma_L/\hat\sigma\) 缩小，多出的部分回到短融。入场/保留阈值不对称（0.1 / -0.3），避免整档债券来回切换。

## 3. 默认参数

| 参数 | 值 | 含义 |
|---|---|---|
| `top_k` | 8 | 每个重叠日最大持仓数，也是波动预算分母 |
| `target_vol` | 0.12 | 单资产波动预算 \(\sigma^*\) |
| `port_vol` | 0.11 | 风险袖套进攻目标波动 \(\sigma_p^*\)（任务要求 11%–13%） |
| `w_max` | 0.25 | 单资产权重上限（缩放前后都生效） |
| `s_entry` | 0.4 | 入场阈值 |
| `crash_vr` | 1.5 | 10/60 日波动比刹车阈值 |
| `dd_brake` | 0.06 | 20 日高点回撤清零阈值 |
| `max_corr` | 0.85 | 同质 ETF 去重的相关系数阈值 |
| `mkt_calm_vol` | 0.15 | 市场平静度阈值 \(\sigma_{\text{calm}}\) |
| `commodity_cap` | 0.25 | 商品 ETF 合计上限 \(\kappa\) |
| `ladder_vol` | 0.05 | 国债阶梯每档波动预算 \(\sigma_L\) |
| `min_amount` | 3e7 | 20 日均成交额门槛（元） |
| `tranches` | 10 | 重叠组合天数 |
| `rebalance_every_n_days` | 5 | 再平衡周期 |

结构常量（不参与调参）：三组速度、63/252 标准化窗口、0.89、袖套视窗 (10,60,120)、市场视窗 (10,60)、杠杆上限 2.5、部署上限 0.99、阶梯阈值 0.1/-0.3、迟滞带 3%/50%。

## 4. 样本内审计（官方 `qualify_strategy`，`n_trials=8`，`run_perturbation=True`）

| 指标 | R1 `v5_vol_tsmom` | **R2 `v5_r2_tsmom_carry`** | R2 目标 |
|---|---|---|---|
| `static_lookahead_issues` | `[]` | `[]` | 为空 |
| `prefix_invariance` / `max_abs_diff` | True / 0.0 | **True / 0.0**（25 个日期） | 0.0 |
| `buy_fill_rate_pct` | 100.0 | **99.79**（1 次涨停拒买） | ≥ 96 |
| IS 年化收益 | 8.47% | **15.93%** | ≥ 15% |
| IS Sharpe（开盘成交） | 1.879 | **2.273** | ≥ 2.10 |
| VWAP 压力 Sharpe | 1.708 | **2.121** | ≥ 1.90 |
| IS Sortino | 2.85 | 3.79 | — |
| IS MaxDD | -3.41% | **-4.23%** | > -5.5% |
| IS Calmar | 2.49 | **3.76** | ≥ 3.3 |
| 年化波动 | ≈4.5% | 6.6% | — |
| 日胜率 | 61.7% | 64.0% | — |
| 年化换手 | 4.92 | 6.46 | — |
| CPCV PBO | 0.000 | **0.067** | ≤ 0.07 |
| DSR | 0.920 | 0.973 | — |
| 参数扰动最小比（±20%） | 0.861 | **0.840** | ≥ 0.78 |
| `qualified` | True | **True** | — |

各参数扰动比（扰动后 Sharpe / 基准 Sharpe，+20% / -20%）：`top_k` 1.031/0.900，`target_vol` 0.972/1.022，`port_vol` 0.994/1.076，`w_max` 1.000/0.986，`s_entry` 0.973/**0.840**，`crash_vr` 0.998/1.006，`dd_brake` 0.992/0.990，`max_corr` **0.843**/1.016，`mkt_calm_vol` 0.950/1.097，`commodity_cap` 1.000/0.986，`ladder_vol` 1.016/0.994，`min_amount` 1.010/1.002，`tranches` 1.070/1.028，`rebalance_every_n_days` 1.007/0.991。

单次 `generate_targets` 空载约 12.7ms（同机同负载下 R1 约 11.9ms）。

## 5. 熊市与冲击窗口（全部在样本内；区间收益 / 区间最大回撤）

| 窗口 | R1 | **R2** |
|---|---|---|
| **2024-05-20 .. 2024-09-18 熊市** | +0.96% / -0.76% | **+1.64% / -2.08%** |
| 2024-09-19 .. 2024-10-08 急涨 | +4.37% / -0.01% | +13.13% / 0.00% |
| 2024-10-08 .. 2024-11-30 急跌后震荡 | +0.21% / -1.14% | +0.75% / -3.01% |
| **2025-03-20 .. 2025-04-15 关税冲击** | -3.29% / -3.41% | **-2.86% / -3.28%** |
| 2025-03-20 .. 2025-05-20 关税冲击（长窗） | -2.86% / -3.41% | -2.65% / -3.89% |
| 2024 全年（2/1 起） | +5.95% / -1.14% | +15.91% / -3.01% |
| 2025 全年 | +7.95% / -3.41% | +11.24% / -4.23% |

最大的 5 段回撤：2025-02-21→04-30 -4.23%，2024-10-08→10-09 -3.01%，2024-07-17→08-12 -2.08%，2025-11-13→11-21 -2.00%，2025-09-01→09-04 -1.45%。最差单日：2024-10-09 -3.01%（急涨后首个交易日的反转）和 2025-04-07 关税跳空 -2.56%。

## 6. 消融（仅 IS，开盘成交；Sharpe / 年化 / MaxDD / Calmar / VWAP Sharpe）

| 变体 | 结果 | 结论 |
|---|---|---|
| R2 骨架：新速度 + 双向目标 \(\sigma_p^*=12\%\)（\(\max(\sigma_{10},\sigma_{60})\)）+ 长债在袖套 + 阶梯等分 | 1.89 / 20.7% / -9.6% / 2.15 / 1.68 | 收益够，但平静期杠杆在关税跳空前顶到 1.66 倍 |
| 同上，\(\sigma_p^*=7\%\) | 2.06 / 17.2% / -5.9% / 2.90 / 1.87 | 回撤仍超标 |
| 旧速度 (8,24)… vs 新速度（\(\sigma_p^*=8\%\)） | 1.85 / 13.8% / -5.1% / 1.59(VWAP) vs 1.97 / 18.4% / -7.7% / 1.85(VWAP) | 新速度 Sharpe 和 VWAP 都更好 |
| 只降不升（杠杆上限 1.0，R1 方式），\(\sigma_p^*=7\%\) | 1.89 / 10.8% / -6.0% / 1.79 / 1.78 | 无法释放收益 |
| 袖套视窗加入 \(\sigma_{120}\)（\(\sigma_p^*=8\%\)） | 2.07 / 16.6% / -4.5% / 3.66 / 1.89 | **关键改进**：压住平静期杠杆 |
| 视窗改 \(\sigma_{250}\) / 快视窗改 20 日 | 1.86 / 11.0% / -4.9% ； 1.96 / 16.5% / -6.5% | 更差 |
| + 市场平静度 15%（\(\sigma_p^*=11\%\)） | 2.26 / 16.3% / -5.2% / 3.15 / 2.08 | VWAP 和 Sharpe 显著提升 |
| + 阶梯按波动预算（\(\sigma_L=3\%\)）+ 不对称阈值 0.1/-0.3 | 2.24 / 15.9% / -3.7% / 4.26 / 2.06 | 2025 Q1 债市回调的损失大幅减少 |
| 阶梯只用 511010 | 1.94 / 16.1% / -5.4% ；熊市 +0.29% | 熊市票息明显减少 |
| 迟滞带收紧到 2%/25% | 1.89 / 15.7% / -6.9% / 2.27 / 1.75 | 换手上升、更差 → 保持 3%/50% |
| **最终版**：长债移出袖套，\(\sigma_L=5\%\) | **2.27 / 15.9% / -4.2% / 3.76 / 2.12** | 结构最干净，熊市收益最高 |

邻域中有 Sharpe 更高的点（`tranches=12` 为 2.43，`mkt_calm_vol=0.12` 为 2.49，但后者年化只有 12.2%）。最终没有挑选这些单点最优值，默认参数保持在稳健区域的中部。

## 7. 需要如实说明的局限

- **年化收益只是刚过线，并且明显依赖 2024-09 急涨**：最终版年化 15.93%，目标是 15%。2024-09-19 .. 10-08 这 9 个交易日贡献了 +13.1%，剔除这一段后年化只有 8.9%。2025 自然年为 +11.2%，低于 15%。`port_vol` 下调 20% 时年化降到 11.8%（Sharpe 反而升到 2.45）。
- **2024 熊市窗口的回撤比 R1 深**：区间收益 +1.64% 高于 R1 的 +0.96%，但区间最大回撤为 -2.08%，R1 是 -0.76%。R1 在这段时间基本处于预热期，几乎全部持有债券；R2 的快速度更早入场，2024-07 持有纳指生物科技、上证50等标的回撤约 2%。另外，`s_entry` 下调 20% 时熊市窗口收益变为 -2.10%，说明熊市防御对入场阈值敏感。
- **关税跳空无法因果规避**：2025-04-03 不是再平衡日（再平衡日为 03-28 和 04-07），04-07 开盘跳空只能靠 \(\sigma_{120}\) 和市场平静度事先压低杠杆来缓冲。R2 当日 -2.56%，R1 为 -2.27%。
- **PBO 0.067 贴近 0.07 的目标上限**；参数扰动最小比 0.840 略低于 R1 的 0.861。
- **“组合层面日波动上限”的实现方式**：组合风险几乎全部来自风险袖套，因此上限通过袖套双向目标 + \(\sigma_{120}\) 保守项 + 0.99 部署上限 + 单资产 `w_max` 实现，没有再额外叠加一层全组合波动缩放（国债阶梯的波动已被 \(\sigma_L\) 约束）。
- `is_benchmark_ann_pct = 38.7%` 是全样本 959 只证券的等权平均，`is_excess_ann_pct` 为负是预期结果；本策略定位为高 Sharpe、低回撤的趋势配置。

## 8. 防前视约束

- `generate_targets` 第一行即 `bars.filter((trade_date <= as_of_date) & (trade_date >= as_of_date - 714 天))`；无 `shift(-k)`、`bfill`、`lead` 或 `strategy="backward"`（`static_lookahead_scan` 为空）；
- 所有收益、波动、动量指标都基于 \(P=\text{close}\times\text{adj\_factor}\)；流动性用原始 `amount_ccy`，可买性用原始 `up_limit` / `is_suspended` / `is_st`；
- 历史窗口固定 714 个日历天（约 380 个交易日），长于 252+63 的最长依赖，前缀截断与完整面板结果完全一致（`max_abs_diff = 0.0`）；
- `current_weights` 只用于迟滞带、不可交易时不加仓、阶梯保留阈值；审计在前缀不变性测试中传入 `None`，输出仍然确定。

## 9. 复现

```bash
.venv/bin/python -c "
import polars as pl
from datetime import date
from quant_core.strategies.audit import qualify_strategy
from quant_core.strategies.fam_v5_r2_tsmom_carry import STRATEGY_CLASS
bars = pl.read_parquet('data/research_is_202402_202601.parquet')
rep, detail = qualify_strategy(STRATEGY_CLASS, STRATEGY_CLASS.default_params(), bars, is_start=date(2024,2,1), is_end=date(2026,1,30), n_trials=8, run_perturbation=True)
print(rep.model_dump_json(indent=2))
"
```

## 参考文献

- Baz, J., Granger, N., Harvey, C. R., Le Roux, N., & Rattray, S. (2015). *Dissecting Investment Strategies in the Cross Section and Time Series*. SSRN 2695101.
- Barroso, P., & Santa-Clara, P. (2015). Momentum has its moments. *Journal of Financial Economics*, 116(1), 111–120.
- Moreira, A., & Muir, T. (2017). Volatility-Managed Portfolios. *Journal of Finance*, 72(4), 1611–1644.
- Moskowitz, T. J., Ooi, Y. H., & Pedersen, L. H. (2012). Time series momentum. *Journal of Financial Economics*, 104(2), 228–250.
- Jegadeesh, N., & Titman, S. (1993). Returns to Buying Winners and Selling Losers. *Journal of Finance*, 48(1), 65–91.
