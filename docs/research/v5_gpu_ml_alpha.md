# V5 严格因果滚动 ML 截面 Alpha（`strat_v5_08_gpu_ml_alpha`）

- 代码：`packages/quant-core/src/quant_core/strategies/fam_v5_gpu_ml_alpha.py`（`V5GpuMlEnsembleStrategy`，`STRATEGY_CLASS`）
- GPU 训练：`scripts/train_gpu_alpha.py`
- `asset_class="CN_MULTI"`，`universe_id="CN_ETF_LIQUID"`，5D 调仓，T 收盘出信号、T+1 开盘成交。

## 1. 宇宙选择（仅 IS 2024-02-01 → 2026-01-30）

| 宇宙 | top_n | IS Sharpe | MaxDD | 备注 |
|---|---|---|---|---|
| ETF + 流动性股票（`universe="all"`，早期配置） | 6 / 12 / 20 | -0.04 / 0.25 / 0.37 | -12.2% / -9.8% / -8.8% | 股票与 ETF 同池排名，噪声大 |
| 流动 ETF 截面 + 债券防御袖套（默认） | 20 | 2.02 | -2.9% | 采用 |

`universe` 参数保留 `"etf"`（默认）/ `"all"` 两档，仅 `"etf"` 通过审计。

## 2. 严格 purged walk-forward 公式

调仓日索引 `t`，样本日 `tau`，标签周期 `H`（`horizon`，默认 10；集成 `{H/2, H, 2H}`）：

\[
\mathcal T_t=\{\tau:\ \tau+H\le t\},\qquad y_{i,\tau}=\operatorname{rank}_{cs}\!\Big(\tfrac{P_{i,\tau+H}}{P_{i,\tau}}-1\Big)-\tfrac12
\]

- 训练网格 `tau = t - H/2 - stride*j`，每个 horizon 的标签只在 `tau+h<=t` 时有效（`build_training_set(..., t_limit=t)`），因此 `t` 之后的价格从不进入标签（embargo = 该 horizon 的 `h` 个交易日）。
- 所有特征、标签、模型都只用 `trade_date <= as_of_date` 的切片；价格一律 `adj_close=close*adj_factor`；无 `shift(-k)`、`bfill`、`lead`。
- 截面特征 `x` 先做截面均匀排名 `X=rank_cs(x)-0.5`，缺失特征填 0。
- 样本池：非债券 ETF，剔除停牌/ST、`close>=up_limit*0.995`，20 日均成交额 `>=30e6`（STOCK 档 `>=80e6`）。

### 模型（NumPy，确定性）

1. Ridge：\(\beta=(X^\top X/N+\lambda I)^{-1}X^\top y/N\)，标签为截面排名。
2. Huber-IRLS Ridge：标签 \(\operatorname{clip}(r_{fwd}/(\sigma_{60}\sqrt h),\pm3)\)，权重 \(w=\min(1,1.345\,s/|e|)\)，\(s=1.4826\,\mathrm{MAD}\)。
3. ICIR 线性合成：\(b_f=\mathrm{ICIR}_f/\sum|\mathrm{ICIR}|\)，\(\mathrm{ICIR}_f=\overline{IC_f}/(\mathrm{std}(IC_f)+0.35)\)。
4. 对 3 个 horizon × 2 个训练窗口（`train_days` 与其一半）× 3 个模型取截面 z 分数等权平均。
5. 可选：`data/models/gpu_alpha_walkforward.json` 存在且 `valid_from<=as_of` 时，取最新一折的 PyTorch 残差 MLP 打分，与上面集成 50/50 混合（默认文件不存在，审计不受影响）。

### 状态闸门与仓位

- 伪样本外置信度：用较早 purged 样本拟合 Ridge，在最新 1/3 的 `tau` 上算 RankIC → `ic_conf=clip(0.5+(IC-min_ic)/0.06,0,1)`。
- 风险 ETF 等权指数 `I`：`trend=clip((I/SMA60(I)-1+0.01)/0.02,0,1)`；`dd=clip(1-(1-I/max60 I)/canary_dd,0,1)`；`breadth=clip((frac(P>EMA20)-breadth_floor)/0.2,0,1)`。
- `regime=min(trend,dd,breadth)*(0.6+0.4*ic_conf)`。
- 选股：预测 z>0 的前 `top_n`（默认 20）只，已持仓且排名在 `top_n+rank_buffer` 内保留；权重 \(\propto 1/\sigma_{60}\)，单票 `<=max_weight`，总风险预算 `gross_cap*regime`，再按 \(\min(1,\ target\_vol/\sqrt{252\,w^\top\Sigma w})\) 缩放。
- 剩余仓位转入 `511360.SH`（短融）与 `511010.SH`（国债）各半；这两只缺失时取流动性最高的国债/短融/政金债 ETF。训练样本不足时直接 100% 防御袖套。

## 3. 特征（τ 日收盘可得）

| # | 名称 | 定义 |
|---|---|---|
| 1-4 | `mom{5,20,60,120}_ra` | \((P_\tau/P_{\tau-k}-1)/(\sigma_{60}\sqrt k)\) |
| 5 | `on_id_spread20` | 20 日均值 \(\ln(O_t/C_{t-1})-\ln(C_t/O_t)\)（复权开盘/收盘） |
| 6 | `fip60` | \(\operatorname{sign}(R_{60})(\text{frac}_{neg}-\text{frac}_{pos})\) |
| 7 | `vol_ratio_10_60` | \(\ln(\sigma_{10}/\sigma_{60})\) |
| 8 | `semivol20` | \(\sqrt{\overline{\min(r,0)^2}}\) |
| 9 | `amihud20` | \(\ln(1+10^9\,\overline{|r|/Amt})\) |
| 10 | `dist_high60` | \(P/\max_{60}P-1\) |
| 11 | `dist_ema20` | \(P/\mathrm{EMA}_{20}-1\)（60 期截断 EMA） |
| 12 | `rel_volume5_60` | \(\ln(\overline{Vol}_5/\overline{Vol}_{60})\) |

另测了 beta60 / 残差动量 / 1 日反转 / 20 日最大收益 4 个额外特征，IS Sharpe 从 1.54 降到 1.21（噪声增加），已移除。

## 4. IS 审计报告（`qualify_strategy`，默认参数，2024-02-01 → 2026-01-30）

| 指标 | 结果 | 门槛 |
|---|---|---|
| `qualified` | True | — |
| `prefix_invariance_max_diff` | 0.0（25 个日期） | 0.0 |
| `static_lookahead_issues` | `[]` | 空 |
| 年化收益 / 基准 | 11.89% / 38.75%（等权全市场，含股票） | — |
| IS Sharpe | 2.02 | >=1.5 |
| Sortino | 3.60 | — |
| MaxDD | -2.93% | > -9% |
| Calmar | 4.06 | — |
| VWAP 压力 Sharpe | 1.92 | >=1.2 |
| CSCV PBO | 0.00 | <=0.20 |
| DSR | 0.978 | — |
| 参数扰动 ±20% 最小比 | 0.742（28 次扰动 100% >= 0.70） | >=0.70 |
| 买入成交率 | 99.85% | >=96% |
| 年化换手 | 5.72 | — |
| 单次 `generate_targets` | 约 50 ms（含完整重训，3 horizon × 2 窗口 × 3 模型） | — |

注意：本策略对等权全市场基准是低 beta 的“债券底仓 + ML 倾斜”，超额收益为负，收益集中在 2024-09 与 2025-07~09 两段行情，状态闸门在 2024-10~2025-06 基本保持防御。

自检命令（仓库当前 `audit.py` 无 `audit_strategy`，用 `qualify_strategy`）：

```bash
.venv/bin/python -c "
import polars as pl
from datetime import date
from quant_core.strategies.audit import qualify_strategy
from quant_core.strategies.fam_v5_gpu_ml_alpha import STRATEGY_CLASS
bars = pl.read_parquet('data/research_is_202402_202601.parquet')
rep, det = qualify_strategy(STRATEGY_CLASS, STRATEGY_CLASS.default_params(), bars,
                            is_start=date(2024,2,1), is_end=date(2026,1,30))
print(rep.model_dump_json(indent=2))
"
```

## 5. RTX 4090 训练 CLI

```bash
# 4090 机器：自动使用 CUDA；Mac/无 CUDA 自动回退 CPU；无 torch 时只跑 Ridge/LightGBM
python scripts/train_gpu_alpha.py \
  --bars data/research_is_202402_202601.parquet \
  --is-end 2026-01-30 --device auto \
  --horizon 10 --n-folds 6 --test-days 40 --min-train-days 100 \
  --seeds 4 --hidden 256 --blocks 3 --epochs 200 \
  --out data/reports/gpu_alpha_eval.json \
  --weights-dir data/models --activate
```

- `--bars ''` 改读 `QuantLake`（`--lake-dir/--snapshot-id/--universe-id`）；`--is-end >= 2026-02-01` 直接拒绝，数据加载后也会再断言最大日期，2026-02+ 不会进入训练。
- 模型：PyTorch 残差 MLP（`Linear→ReLU→[x+W2·ReLU(W1x)]×blocks→Linear`），损失 `1-cos(pred_c,y_c)+0.2·MSE`（截面中心化余弦即 IC），AdamW + 梯度裁剪 + 用训练窗末尾 15%（再按 `tau+H` 净化）做早停；另跑 Ridge 与 LightGBM（已安装才启用），评估时 z 分数等权集成。
- 每折日志：设备名、VRAM 峰值（`torch.cuda.max_memory_allocated`）、训练/测试区间、`purge_check`（`max(tau)+H <= test_start` 断言）、各模型 OOS RankIC/ICIR/命中率/Top20 超额。
- 产物：`data/reports/gpu_alpha_eval.json`（含 `version`、设备、配置、逐折指标、汇总 OOS RankIC、权重路径）；权重 `data/models/<version>.json`；只有 `--activate` 才复制为策略默认读取的 `data/models/gpu_alpha_walkforward.json`。
- 权重格式：每折 `valid_from`（测试起点日期）+ 若干 seed 的 `resmlp`；策略只取 `valid_from<=as_of` 的最新折，保证因果。

CPU 开发机烟测（Mac，IS 内，6 折 240 个 OOS 日期，2 seeds，仅验证流程）：

| 模型 | 平均 OOS RankIC | ICIR | 命中率 |
|---|---|---|---|
| Ridge | +0.009 | 0.03 | 50.0% |
| 残差 MLP | +0.032 | 0.13 | 52.9% |
| LightGBM | -0.012 | -0.06 | 43.8% |

截面 ETF 的单模型 OOS RankIC 很弱，策略的 Sharpe 主要来自防御袖套 + 状态闸门，而不是高 IC；4090 上放大 seeds / hidden 是否有提升需在 IS 内实测，不要用 2026-02+ 数据调参。
