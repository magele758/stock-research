# V5 BAA 金丝雀宽度防御与 ETF 多资产轮动

策略为 `V5BaaCanaryStrategy`，ID 为 `strat_v5_01_baa_canary`，资产类别为 `CN_ETF`，池为 `CN_ETF_LIQUID`。研究使用 `data/research_is_202402_202601.parquet` 的 2024-02-01 至 2026-01-30 数据。面板含 483 个交易日、439,433 行，其中 195 只 ETF 合计 75,442 行。策略信号只使用 ETF 行，所有调参、成交压力和分段统计均在这 483 个交易日内完成。

## 研究来源与市场适配

Keller (2022) 的 BAA 用快速 13612W 计算金丝雀绝对动量，只要一只金丝雀动量转负就触发全防守，进攻与防守资产用较慢的相对动量排序。Keller 和 Keuning (2017、2018) 的 VAA/DAA 将走弱资产的数量用作防守宽度。这里采用 21/63/126/252 个交易观察近似原论文的 1/3/6/12 个月，加入日频 EMA60、分级防守、ETF 流动性和波动限仓。[BAA](https://ssrn.com/abstract=4166845)、[VAA](https://ssrn.com/abstract=3002624)、[DAA](https://ssrn.com/abstract=3212862)。

## 信号与配置

调整价格为 \(P_{i,t}=C_{i,t} F_{i,t}\)，\(F\) 为乘法复权因子。开、高、低价以同一因子复权，原始价格只用于交易价格与涨停价比较。每个标的按日期排序。累计至少 65 个观察且有有效 63 日滞后价后，动量为

\[
M_{i,t} = 19\frac{\sum_{h\in H_{i,t}}a_h(P_{i,t}/P_{i,t-h}-1)}{\sum_{h\in H_{i,t}}a_h},
\quad (h,a_h)\in\{(21,12),(63,4),(126,2),(252,1)\}.
\]

\(H_{i,t}\) 只含当时已经存在的有效滞后价。热身阶段将可用权重归一到总和 19，四个窗口齐全时恢复完整公式。复权价格的有限窗口 EMA60 为

\[
E_{i,t}=\frac{\sum_{j=0}^{\min(n_i-1,252)}(59/61)^j P_{i,t-j}}
 {\sum_{j=0}^{\min(n_i-1,252)}(59/61)^j}.
\]

缺失或无效观察从 EMA 分子、分母同时剔除。波动为 \(\sigma_i=\sqrt{252}\,\operatorname{std}_{20}(P_{i,t}/P_{i,t-1}-1)\)，标准差用样本口径。计算先截取 \(t\) 日及以前的数据，无未来补值。

### 金丝雀宽度

| 宏观角色 | 优先代码 | 缺失时按当日行业标签、名称和 20 日均成交额匹配 |
| --- | --- | --- |
| 大盘、中盘、创业板 | `510300.SH`、`510500.SH`、`159915.SZ` | 各自的沪深 300、中证 500、创业板宽基 ETF |
| 跨境股票 | `159920.SZ`、`513660.SH` | 恒生类 ETF，再回退至流动性最高的跨境 ETF |
| 黄金 | `518880.SH` | 黄金或上海金现货代理 |
| 国债久期 | `511090.SH`、`511010.SH` | 30 年或十年国债等国债 ETF |

仅使用当日有行情且满足 3,000 万元流动性门槛的成熟金丝雀。角色无可用成员时从分母剔除。同一标的只计一次。令 \(N\) 为可观察金丝雀数，\(b=\sum_i \mathbf{1}[M_i<0\ \lor\ P_i<E_i]\)，则 \(B=b/N\)。无可观察金丝雀时取 \(B=1\)。防守预算比例 \(D=B\) 当 \(B<q\)，\(B\ge q\) 时为 1。六只代理齐全、\(q=0.65\) 时，0 只转弱全进攻，1–3 只转弱按 \(b/6\) 转入防守，4 只及以上全防守。

### 配仓与交易

- **进攻。** 在宽基、行业、红利、跨境、商品 ETF 内选 \(M_i>0\)、\(P_i>E_i\) 的前 \(K\) 只。按风险调整动量 \(S_i=[(1-\lambda)M_i+19\lambda R_{63,i}]/\max(\sigma_i,0.08)^p\) 排序。已持标的获得 \(\eta|S_i|\) 的排序缓冲。同类最多两只，商品最多一只。与任一已选标的同日对齐的 20 日收益相关系数达到 0.88 时跳过。袖套内 \(v_i\propto 1/\max(\sigma_i,0.08)\)，归一后用该篮子的实际收益相关性计算 \(\sigma_p=\sqrt{252}\,\mathrm{std}(\sum_i v_i r_i)\)。初始进攻权重为 \(0.98(1-D)v_i\min(1,\sigma^*/\max(\sigma_p,0.01))\)。
- **商品刹车。** 商品从过去 20 个复权最高价的最大值回撤达到阈值 \(L\) 时停止配置，同时将 \(L\) 写入审计交易引擎的单 ETF 止损字段。其余情况下用 \(m=\min(1,\sigma_c^*/\max(\sigma_i,0.01))\) 缩减权重，另以 \(0.28(1-D)m\) 为头寸上限。
- **防守。** 首选 `511360.SH` 短融、`511010.SH`/ `511260.SH` 国债和 `512890.SH`/ `515450.SH` 红利低波。各角色只纳入正绝对动量 ETF，红利额外需要价格站上 EMA60。同一角色优先续持仍合格的代理。全防守且缺少债券或红利时，分别回退到正动量的国债、政策性金融债、短融，或正动量且正趋势的红利 ETF。防守总预算为 \(0.98D\)，单标的权重按 \(1/\max(\sigma_i,0.003)\) 归一，短融的逆波动系数乘二。空缺和波动刹车留下的预算持现金。
- **日常执行。** `should_rebalance` 每个有效交易日调用信号。常规每五个交易日更新目标，日频复核用今日可观察的金丝雀计算今昨两组信号，风险档位恶化时提前调仓。常规调仓之间保留合格持仓，继续检查商品回撤及波动上限、债券正动量和红利正趋势。新目标与现持标的集合相同且总绝对权重差位于缓冲区时，可延续现有权重。
- **买入条件。** 信号日有行情、未停牌、非 ST、原始收盘价低于涨停价的 99.5%，且 20 日均成交额至少 3,000 万元。信号在 T 日收盘后生成，主审计按 T+1 开盘、压力审计按 T+1 VWAP 撮合。ETF 开盘相对前收的买入价格保护为 2.5%。

## 样本内调参

首轮日频换仓的年化单边换手为 40.74 倍，开盘夏普 0.666、VWAP 夏普 0.377。此后使用固定五日节奏和每日防御检查，避免在金丝雀反复穿越阈值时同步换掉整个进攻篮子。最终参数取 `top_k=5`、`severe_breadth=0.65`、`offensive_vol_target=0.09`、`slow_rank_fraction=0.20`、`ranking_vol_power=1.40`、`selection_buffer=0.25`、`weight_band=0.025`。商品止损 7%，商品年化波动刹车阈值 15%。权重缓冲用全组合的 L1 距离。选择原因为五日方案内风险调整后收益较高、回撤小于 9%，且相邻排程和波动惩罚强度的压力结果仍有正收益。

| 五日候选 | 波动惩罚指数 \(p\) | 样本内开盘夏普 | 最大回撤 |
| --- | ---: | ---: | ---: |
| 其他参数同最终版本 | 0.60 | 1.778 | −4.06% |
| 其他参数同最终版本 | 1.00 | 1.830 | −3.82% |
| **最终版本** | **1.40** | **1.968** | **−5.10%** |
| 其他参数同最终版本 | 1.80 | 1.853 | −4.73% |
| 其他参数同最终版本 | 2.25 | 1.920 | −4.83% |
| 其他参数同最终版本 | 3.00 | 1.916 | −4.79% |

## 资格审计与 CSCV

最终参数通过仓库资格审计，`qualified=true`，拒绝原因为空。独立的多候选 CSCV 超出任务门槛，完整研究验收仍未通过。

| 指标 | 实测 | 任务门槛 |
| --- | ---: | ---: |
| 开盘年化收益 | 19.946% | — |
| 开盘夏普 | **1.968** | ≥ 1.50 |
| 开盘最大回撤 | **−5.096%** | > −9.00% |
| Calmar / Sortino | 3.914 / 4.075 | — |
| VWAP 夏普 | **1.754** | ≥ 1.20 |
| 买入成交率 | **99.019%**（908 / 917） | ≥ 96% |
| 前缀最大差值 | **0.0**（25 个抽样日） | 0.0 |
| 静态前视扫描 | `[]` | `[]` |
| 参数 ±20% 扰动 | **20 / 20** 达到夏普比 0.70，最小比 **0.814** | 通过率 ≥ 0.70 |
| 内置 `cpcv_pbo` | **0.000** | — |
| 多候选 CSCV PBO，8 块 | **0.586**（41 / 70 个组合） | **≤ 0.20，未通过** |

扰动最弱情景是常规周期延长到 6 个交易日，夏普约 1.602。买入尝试中有 2 次涨停拒绝和 7 次开盘价格保护拒绝。年化单边换手 16.101 倍。内置 DSR 为 0.987，使用审计默认的 5 次试验口径。

内置 `cpcv_pbo` 由最终策略的单条日收益序列计算。多候选 CSCV 使用 41 个样本内候选的日收益矩阵，去重后为 39 条路径。4、6、8 块的 PBO 分别为 0.333、0.300、0.586，去掉最初 65 个暖机交易日后，8 块 PBO 为 0.500。按实验组计算，18 个调仓和动量候选的 8 块 PBO 为 0.743，12 个波动惩罚和周期候选为 0.871。全样本夏普和回撤只说明最终参数在这段历史内的表现，候选的相对排序对分段敏感。

## 分段回放

以区间开始前一个交易日的收盘净值为基准。区间累计收益为末日净值除以基准净值再减一。最大回撤为区间内净值相对本段迄今峰值的最小跌幅，峰值从基准日开始累计。参照使用 `510300.SH` 复权收盘价，按买入持有计算。

| 区间 | 交易日 | BAA 开盘回放累计收益 | BAA 开盘最大回撤 | BAA VWAP 累计收益 | BAA VWAP 最大回撤 | 沪深 300 ETF 收益 | 沪深 300 ETF 最大回撤 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **2024-05-20 至 2024-09-18** | 85 | **−2.478%** | **−2.701%** | −2.113% | −2.215% | −11.915% | −12.378% |
| 2025-04-07 至 2025-04-11 | 5 | −0.053% | −0.085% | −0.015% | −0.065% | −3.006% | −6.668% |

## 本地自检

- 全样本面板对 25 个信号日执行前缀和未来数据篡改复核，最大绝对差 **0.0**。静态扫描返回空列表。
- 合成面板复核第 64/65 日热身边界、拆分复权、可用窗口和完整 13612W 公式、金丝雀替代、非调仓日的部分及全防御降档、商品止损、涨停过滤和权重边界。
- 策略审计测试文件中与静态扫描、前缀、撮合及扰动相关的 5 项测试通过。Ruff 检查和格式检查通过。
- 完整 439,433 行面板上，单线程 Polars 对 84 个热身后的信号日计时，实测调用延迟中位数 **8.56 ms**、P95 **13.49 ms**。共享主机上另一次并行任务密集时的 242 次采样中位数为 45.10 ms，P95 为 118.49 ms。

## 复现

工作区的实施入口为 `qualify_strategy`。任务给出的 `audit_strategy` 导入返回 `ImportError`。资格结果字段为 `qualified`，前缀差值字段为 `prefix_max_abs_diff`。下列命令会输出静态发现、逐项扰动及开盘净值。

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python - <<'PY'
from datetime import date

import polars as pl

from quant_core.strategies.audit import qualify_strategy
from quant_core.strategies.fam_v5_baa_canary import STRATEGY_CLASS

bars = pl.read_parquet("data/research_is_202402_202601.parquet")
report, diagnostics = qualify_strategy(
    STRATEGY_CLASS, STRATEGY_CLASS.default_params(), bars,
    is_start=date(2024, 2, 1), is_end=date(2026, 1, 30),
)
print(report.model_dump_json(indent=2))
for key in ("static_findings", "perturbation"):
    print(key, diagnostics[key])
print(list(zip(diagnostics["open_backtest"]["dates"], diagnostics["open_backtest"]["nav_series"])))
PY
```

多候选 CSCV 使用同一成交规则、同一交易日索引和各候选独立的目标与成交路径。连续日期等分为块，枚举对称训练/验证组合，在训练块按夏普选第一名，记录其在互补块的夏普排名落于中位数及以下的比例。代码由仓库的 `compute_cscv_pbo` 执行，重复收益路径自动去重。8 块产生 70 个组合。[Bailey 等 (2017)](https://escholarship.org/uc/item/4w1110bb)。

<details>
<summary>展开样本内候选矩阵的复现代码</summary>

在上面的 Python 命令中，读取 `bars` 后运行以下片段。为提高回放速度，候选矩阵仅传入 ETF，其他资产的行与策略的成交和目标无关。

```python
import numpy as np

from quant_core.strategies.audit import simulate_is_backtest
from quant_core.validation.cpcv import compute_cscv_pbo

base = dict(top_k=4, offensive_vol_target=.10, slow_rank_fraction=.35,
            selection_buffer=.45, ranking_vol_power=1.)
cadence_and_momentum = [
    {}, {"emergency_switch": "severe"}, {"emergency_switch": "flips"},
    {"offensive_vol_target": .075},
    *({"rebalance_every_n_days": n} for n in (4, 6, 7, 10)),
    dict(offensive_vol_target=.12, slow_rank_fraction=0., selection_buffer=0.),
    dict(offensive_vol_target=.12, slow_rank_fraction=.7, selection_buffer=.2),
    dict(top_k=3, slow_rank_fraction=0., selection_buffer=0.),
    dict(top_k=5, offensive_vol_target=.085, slow_rank_fraction=.7, selection_buffer=.2),
    dict(offensive_vol_target=.09, slow_rank_fraction=.2, selection_buffer=.25),
    dict(top_k=5, offensive_vol_target=.09, slow_rank_fraction=.2, selection_buffer=.25),
    dict(offensive_vol_target=.09, slow_rank_fraction=.2, selection_buffer=.25, severe_breadth=.80),
    dict(offensive_vol_target=.09, slow_rank_fraction=.2, selection_buffer=.25, severe_breadth=.52),
    dict(offensive_vol_target=.11, slow_rank_fraction=.15, selection_buffer=.25),
    dict(offensive_vol_target=.11, slow_rank_fraction=.15, selection_buffer=.25, severe_breadth=.75),
]
power = [
    dict(rebalance_every_n_days=n, ranking_vol_power=p)
    for n, exponents in ((5, (.6, 1., 1.4, 1.8, 2.25, 3.)), (4, (1., 1.4, 1.8)), (6, (1., 1.4, 1.8)))
    for p in exponents
]
daily = [
    dict(severe_breadth=q, offensive_vol_target=v)
    for q in (.50, .65, .80)
    for v in (.07, .10, .13)
] + [dict(top_k=k) for k in (3, 6)]
grid = [{**base, **p} for p in cadence_and_momentum]
grid += [{**STRATEGY_CLASS.default_params(), **p} for p in power]
daily_base = {**base, **dict(rebalance_every_n_days=1, slow_rank_fraction=0.,
                            selection_buffer=0., weight_band=0.)}
grid += [{**daily_base, **p} for p in daily]
etfs = bars.filter(pl.col("asset_type") == "ETF")
matrix = np.column_stack([
    simulate_is_backtest(STRATEGY_CLASS(p), etfs, date(2024, 2, 1), date(2026, 1, 30))["daily_returns"]
    for p in grid
])
for n in (4, 6, 8):
    print(n, compute_cscv_pbo(matrix, n_blocks=n))
```

</details>
