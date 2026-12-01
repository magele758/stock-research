# V5-02：波动率管理的多速 EWMA 趋势动量（ETF）

策略类：`V5VolManagedTsmomStrategy`（模块 `quant_core.strategies.fam_v5_vol_tsmom`，导出 `STRATEGY_CLASS`）  
`strategy_id = strat_v5_02_vol_tsmom`，`universe_id = CN_ETF_LIQUID`，`asset_class = CN_ETF`，`granularity = 1d`，默认 `rebalance_cadence = 5D`  
样本：`data/research_is_202402_202601.parquet` 中 `asset_type == ETF`，**仅样本内** `2024-02-01` .. `2026-01-30`（483 个交易日，195 只 ETF）。价格一律用 `Padj = close × adj_factor`。  
信号在 T 日收盘后生成，审计引擎在 T+1 开盘成交。本文只记录样本内的规则与审计结果，不构成任何 ETF 的买卖建议，研究过程中没有读取 `2026-02-01` 之后的任何数据。

## 1. 思路

1. **趋势信号**：采用 Baz, Granger, Harvey, Le Roux & Rattray (2015) 的多时间尺度归一化 EWMA 趋势。三组快慢速度 (8,24)、(16,48)、(32,96) 等权合成；响应函数 \(u(y)=y\,e^{-y^2/4}/0.89\) 在 \(|y|=\sqrt2\) 处达到峰值，之后单调回落。因此已经冲顶、过度延伸的资产信号会自动减弱，降低趋势末端崩盘反转的风险。
2. **波动率管理**：采用 Barroso & Santa-Clara (2015, JFE) 与 Moreira & Muir (2017, JF) 的方法。单资产按 \(\sigma^*/\hat\sigma\) 缩放，组合层面再做一次“只降不升”的波动上限。短期波动突然放大（10/60 日波动比）以及从 20 日高点回撤，都会触发**连续**减仓刹车。
3. **跨资产 TSMOM**：候选池包括宽基、行业、商品（黄金/有色）、跨境（纳指/标普/恒生）、红利，以及 4 只长久期国债 ETF（511010/511090/511130/511260）。经典 TSMOM（Moskowitz-Ooi-Pedersen 2012；Baz 2015）本来就覆盖债券。
4. **票息袖套**：未使用的风险预算 \(0.99-\sum w_i\) 不留现金，自动转入短融 ETF 511360（始终配置）和正动量国债 ETF 511010。
5. **重叠组合**（Jegadeesh & Titman 1993）：目标权重取最近 \(M=10\) 个交易日各自目标组合的平均，消除“哪天再平衡”的相位噪声，同时降低换手。

## 2. 数学

记 \(P_t = \text{close}_t \times \text{adj\_factor}_t\)，停牌日沿用最近一个收盘价（因果前向填充），\(r_t = P_t/P_{t-1}-1\)。

**多速趋势（Baz et al. 2015）**

\[
\mathrm{EMA}_n(t) = \mathrm{EMA}_n(t-1) + \tfrac{1}{n}\big(P_t - \mathrm{EMA}_n(t-1)\big)
\]

\[
x_k(t) = \frac{\mathrm{EMA}_{S_k}(t) - \mathrm{EMA}_{L_k}(t)}{\mathrm{std}_{63}(P)}, \qquad (S_k, L_k) \in \{(8,24),(16,48),(32,96)\}
\]

\[
y_k(t) = \frac{x_k(t)}{\mathrm{std}_{252}(x_k)} \quad (\text{不足 252 日时用因果扩张窗口，至少 20 个观测})
\]

\[
u_k(t) = \frac{y_k\, e^{-y_k^2/4}}{0.89}, \qquad S(i,t) = \tfrac13 \sum_k u_k(i,t) \in [-0.96, 0.96]
\]

**波动估计（Barroso & Santa-Clara 2015）**

\[
\hat\sigma_i = \max\big(\mathrm{std}_{20}(r_i), \mathrm{std}_{60}(r_i)\big)\sqrt{252}, \quad
VR_i = \frac{\mathrm{std}_{10}(r_i)}{\mathrm{std}_{60}(r_i)}, \quad
DD20_i = \frac{P_t}{\max_{t-19..t} P} - 1
\]

**选股与单资产仓位**（对最近 \(M\) 个交易日 \(\tau\) 中的每一天分别计算）

- 候选：20 日均成交额 \(\ge\) `min_amount`（3000 万），且 \(S_i(\tau) \ge s_{\text{entry}}=0.4\)；
- 按 \(S\) 降序取 Top-K（\(K=8\)），同一 `industry_l1` 最多 2 只；与已选标的 60 日收益相关系数 \(\ge 0.85\) 的同质 ETF（例如多只 A500、多只黄金）跳过；
- \(w_i(\tau) = \min\!\big(w_{\max}, \sigma^*/(K\hat\sigma_i(\tau))\big)\)，其中 \(\sigma^*=12\%\)，\(w_{\max}=25\%\)；
- 重叠组合：\(\bar w_i = \frac1M \sum_\tau w_i(\tau)\)，\(M=10\)。

**崩溃刹车（只使用当日最新数据）**

\[
b_i = \mathrm{clip}\!\Big(1 + \frac{DD20_i + d/2}{d/2}, 0, 1\Big) \cdot \min\!\Big(1, \frac{c}{VR_i}\Big), \quad d = 6\%,\ c = 1.5
\]

即 20 日回撤在 3% 以内不减仓，3% 到 6% 之间线性降至 0；波动比超过 1.5 时按 \(c/VR\) 缩放（相当于用最新短期波动做 Moreira-Muir 式的逆方差缩放）。

**组合波动管理**

\[
\hat\sigma_p = \max(\mathrm{std}_{20}, \mathrm{std}_{60})\Big(\sum_i \bar w_i b_i r_i\Big)\sqrt{252}, \qquad g = \min(1, \sigma_p^*/\hat\sigma_p),\ \sigma_p^* = 6\%
\]

**执行与票息袖套**

- 无交易带：若 \(|w_i - w_i^{\text{cur}}| \le \max(3\%, 50\% \cdot w_i)\)，则保持现有仓位不动；
- 当日停牌、ST、或收盘价 \(\ge\) 涨停价 × 0.995 的标的不加仓；若 \(\sum w_i > 0.99\)，则等比例压缩；
- \(w_{\text{bond}} = 0.99 - \sum w_i\)：511360 始终配置；511010 在 \(R_{60}>0\) 且 \(\mathrm{EMA}_{16}>\mathrm{EMA}_{48}\) 时入场，已持有时满足任一条件即保留（迟滞，避免一次性搬动约 35% 仓位来回切换）；两者等分预算。

## 3. 默认参数

| 参数 | 值 | 含义 |
|---|---|---|
| `top_k` | 8 | 每个重叠日的最大持仓数，也是波动预算的分母 |
| `target_vol` | 0.12 | 单资产波动预算 \(\sigma^*\)（按 \(K\) 平分） |
| `port_vol` | 0.06 | 风险袖套整体波动上限 \(\sigma_p^*\) |
| `w_max` | 0.25 | 单资产权重上限 |
| `s_entry` | 0.4 | 入场阈值 \(S\) |
| `crash_vr` | 1.5 | 10/60 日波动比刹车阈值 |
| `dd_brake` | 0.06 | 20 日高点回撤的清零阈值 |
| `max_corr` | 0.85 | 同质 ETF 去重的相关系数阈值 |
| `min_amount` | 3e7 | 20 日均成交额门槛（元） |
| `tranches` | 10 | 重叠组合的天数 \(M\) |
| `rebalance_every_n_days` | 5 | 再平衡周期 |

三组速度、63/252 标准化窗口和 0.89 归一常数均直接取自论文，作为结构常量，不参与调参。

## 4. 样本内审计（`qualify_strategy`，2024-02-01 .. 2026-01-30）

当前 `audit.py` 中还没有 `audit_strategy`，因此用同一套门禁 `qualify_strategy(STRATEGY_CLASS, default_params, bars)` 跑完整审计：

| 指标 | 值 | 门槛 |
|---|---|---|
| `static_lookahead_issues` | `[]` | 为空 |
| `prefix_invariance_passed` / `max_abs_diff` | True / **0.0**（25 个日期） | 0.0 |
| `buy_fill_rate_pct` | 100.0 | ≥ 96 |
| IS 年化收益 | 8.47% | — |
| **IS Sharpe（开盘价成交）** | **1.879** | ≥ 1.5 |
| IS Sortino | 2.85 | — |
| **IS MaxDD** | **-3.41%** | ETF > -9% |
| IS Calmar | 2.49 | — |
| 日胜率 | 61.7% | — |
| 年化换手 | 4.92 | — |
| **VWAP 压力 Sharpe** | **1.708** | ≥ 1.2 |
| **CPCV PBO** | **0.000** | ≤ 0.20 |
| DSR | 0.920 | — |
| **参数扰动最小比（±20%）** | **0.861** | ≥ 0.70 |
| `qualified` | **True** | — |

各参数的扰动比（扰动后 Sharpe / 基准 Sharpe）：`top_k` 1.016/0.918，`target_vol` 0.922/0.961，`port_vol` 1.010/1.041，`w_max` 0.996/1.007，`s_entry` 0.988/0.990，`crash_vr` 0.992/0.992，`dd_brake` 0.999/1.048，`max_corr` **0.861**/0.995，`min_amount` 1.017/1.043，`tranches` 1.059/0.976，`rebalance_every_n_days` 1.103/1.026。最差的一项是 `max_corr=1.02`，相当于完全关闭同质 ETF 去重，此时 Sharpe 仍有 1.62。

单次 `generate_targets` 热启动耗时约 10ms（Polars 预筛选 + NumPy 透视矩阵，所有滚动统计都用累计和向量化计算）。

## 5. 熊市与冲击窗口（全部在样本内）

| 窗口 | 策略最大回撤 / 区间收益 | 510300 沪深300 | 510500 中证500 |
|---|---|---|---|
| **2024-05-20 .. 2024-09-18 熊市** | **-0.76% / +0.96%** | -12.38% / -12.11% | -18.14% / -17.87% |
| 2024-09-19 .. 2024-10-08 急涨 | -0.01% / +4.37% | 0.00% / +35.13% | -0.72% / +35.78% |
| 2024-10-08 .. 2024-11-30 急跌后震荡 | -1.14% / +0.21% | -12.44% / -9.32% | -11.91% / -4.84% |
| 2025-03-20 .. 2025-05-20 关税冲击 | -3.41% / -2.86% | -9.35% / -1.79% | -12.87% / -5.13% |
| 2024 全年 | -1.14% / +5.95% | -12.44% / +24.98% | -18.58% / +23.91% |
| 2025 全年 | -3.41% / +7.95% | -10.08% / +24.33% | -13.81% / +36.83% |

需要如实说明的几点：

- **2024 熊市窗口的防御有一部分来自预热期**：样本从 2024-02-01 开始，没有更早的历史，趋势信号需要 63 日价格标准差和至少 20 个 \(x\) 观测，第一只风险资产直到 **2024-06-24** 才建仓。在此之前组合只持有 511360/511010。熊市窗口内风险仓平均只有 5.6%，其余时间信号给出的候选很少，原因是 \(S \ge 0.4\) 的权益类资产不多。
- **全样本最大回撤 -3.41%** 发生在 2025-03-19 到 2025-04-07，最差单日是 2025-04-07 的 -2.27%（关税跳空）。跳空发生在开盘前，日频信号无法规避；这一段刹车和组合波动缩放把回撤限制在指数的约 1/3。
- **绝对收益明显低于股指**：全样本风险仓平均仓位只有 23.5%（最高 72%），策略年化波动约 4.5%。2024 年 9 月的急涨只吃到 +4.4%（指数 +35%）。审计报告中的 `is_benchmark_ann_pct = 38.7%` 是全样本 959 只证券的等权平均，`is_excess_ann_pct` 为负是预期结果。本策略的定位是高 Sharpe、低回撤的趋势配置，不是追求 beta。
- 持有次数最多的风险资产包括纳指生物科技、有色（两只）、黄金股、红利低波（两只）、中证2000、标普500、恒生科技和港股通红利，说明跨资产分散确实生效，并没有集中在 A 股权益上。

## 6. 研究过程中的消融（仅 IS，开盘价成交 Sharpe）

| 变体 | Sharpe | 结论 |
|---|---|---|
| 第一版：Top-5、硬阈值、5 日再平衡、无重叠 | 1.14 | 换手 10.7 倍/年，成本拖累大 |
| + 持仓迟滞（已持有且 S>0 优先保留） | 0.68 | 有害：这套信号的有效期偏短，长期持有落后者会拖累收益 → 弃用 |
| Top-8、s_entry 0.5 | 1.45 | 分散度提升后改善；但 s_entry 0.7 时只有 1.06，阈值敏感 |
| 再平衡 8/10/12 日（无重叠） | 1.49 / 1.69 / 0.93 | **相位噪声极大** → 引入重叠组合 |
| 重叠组合 M=5 | 1.65 | 不同再平衡周期之间的结果稳定在 1.5–1.65 |
| 市场宽度闸门（breadth<30% 减仓） | 1.36–1.57 | 有害：动量常在宽度很低时启动（2024-09）→ 弃用 |
| 组合波动上限 \(\sigma_p^*=6\%\)（只降不升） | 1.72 | 小幅改善，并考虑了资产间相关性 |
| 纳入 4 只国债 ETF | 1.74 | 小幅改善；纳入全部债券 ETF 则降到 1.42（信用债/科创债趋势噪声大） |
| 速度权重偏快 (0.5,0.3,0.2) / 偏慢 (0.2,0.3,0.5) / 单一速度 | 1.55 / 1.74 / 0.99–1.53 | 三速等权（论文默认）最优，多速合成本身就是分散 |
| 无交易带 3%/50% | 1.81 | 降低调仓换手 |
| 硬刹车 → **连续刹车** | 1.81 → 1.90 | 硬刹车（先清零再买回）对 dd_brake 敏感（0.08 时 1.56），连续刹车后为 1.82 |
| 再平衡 × 重叠组合二维网格 | M=10 时 4/5/6 日分别为 1.93/1.88/2.07 | 选择 M=10 这一稳健区域，而不是单点最优的 (5,6)=2.06 |

## 7. 防前视约束

- `generate_targets` 第一行即 `bars.filter((trade_date <= as_of_date) & (trade_date >= as_of_date - 714 天))`，没有 `shift(-k)`、`bfill`、`lead` 或 `strategy="backward"`；
- 所有指标都在 \(P = \text{close} \times \text{adj\_factor}\) 上计算，按 `["symbol","trade_date"]` 排序后透视成“日期 × 标的”矩阵；停牌日只做前向填充；
- 历史窗口固定为 714 个日历天（约 380 个交易日），远长于 252+63 的最长窗口，因此前缀截断与完整面板的结果完全一致（审计 `max_abs_diff = 0.0`，并已用“未来行 ×10”的冲击面板验证）；
- `current_weights` 只用于无交易带与“不可交易时不加仓”的判断。审计在做前缀不变性测试时传入 `None`，输出仍然是确定的。

## 8. 复现

```bash
.venv/bin/python -c "
import polars as pl
from datetime import date
from quant_core.strategies.audit import qualify_strategy
from quant_core.strategies.fam_v5_vol_tsmom import STRATEGY_CLASS
bars = pl.read_parquet('data/research_is_202402_202601.parquet')
rep, _ = qualify_strategy(STRATEGY_CLASS, STRATEGY_CLASS.default_params(), bars, is_start=date(2024,2,1), is_end=date(2026,1,30))
print(rep.model_dump_json(indent=2))
"
```

## 参考文献

- Baz, J., Granger, N., Harvey, C. R., Le Roux, N., & Rattray, S. (2015). *Dissecting Investment Strategies in the Cross Section and Time Series*. SSRN 2695101.
- Barroso, P., & Santa-Clara, P. (2015). Momentum has its moments. *Journal of Financial Economics*, 116(1), 111–120.
- Moreira, A., & Muir, T. (2017). Volatility-Managed Portfolios. *Journal of Finance*, 72(4), 1611–1644.
- Moskowitz, T. J., Ooi, Y. H., & Pedersen, L. H. (2012). Time series momentum. *Journal of Financial Economics*, 104(2), 228–250.
- Jegadeesh, N., & Titman, S. (1993). Returns to Buying Winners and Selling Losers. *Journal of Finance*, 48(1), 65–91.
