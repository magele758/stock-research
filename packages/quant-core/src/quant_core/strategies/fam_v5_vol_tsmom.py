"""V5-02 — Volatility-managed multi-speed TSMOM on liquid A-share / cross-asset ETFs.

Barroso & Santa-Clara (2015, JFE) constant-volatility managed momentum combined
with the Baz, Granger, Harvey, Le Roux & Rattray (2015) normalized multi-horizon
EWMA trend signal. Signals use only bars with ``trade_date <= as_of_date`` and
are executed at the next session open. Prices are ``close * adj_factor``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_TRADING_DAYS = 252
_SPEEDS: tuple[tuple[int, int], ...] = ((8, 24), (16, 48), (32, 96))
_PRICE_STD_WINDOW = 63
_SIGNAL_STD_WINDOW = 252
_SIGNAL_STD_MIN = 20
_HISTORY_SPAN = timedelta(days=int(380 * 1.8) + 30)
_RESPONSE_NORM = 0.89
_ADV_WINDOW = 20
_DD_WINDOW = 20
_CORR_WINDOW = 60
_MAX_PER_INDUSTRY = 2
_DEPLOY_CAP = 0.99
_LIMIT_GUARD = 0.06
_BAND_ABS = 0.03
_BAND_REL = 0.50
_CARRY_BOND = "511360.SH"
_DURATION_BOND = "511010.SH"
_TREND_BONDS = ("511010.SH", "511090.SH", "511130.SH", "511260.SH")
_COLUMNS = (
    "symbol",
    "name",
    "trade_date",
    "close",
    "adj_factor",
    "amount_ccy",
    "up_limit",
    "is_suspended",
    "is_st",
    "industry_l1",
)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _num(value: Any) -> float:
    out = float(value)
    return out if np.isfinite(out) else 0.0


def _ffill(panel: np.ndarray) -> np.ndarray:
    valid = np.isfinite(panel)
    rows = np.where(valid, np.arange(panel.shape[0])[:, None], 0)
    np.maximum.accumulate(rows, axis=0, out=rows)
    filled = panel[rows, np.arange(panel.shape[1])[None, :]]
    seen = np.maximum.accumulate(valid, axis=0)
    return np.where(seen, filled, np.nan)


def _rolling_std(panel: np.ndarray, window: int, min_obs: int | None = None) -> np.ndarray:
    """Trailing sample std over the last ``window`` rows, expanding until full; NaN below ``min_obs``."""
    need = window if min_obs is None else min_obs
    valid = np.isfinite(panel)
    z = np.where(valid, panel, 0.0)
    zero = np.zeros((1, panel.shape[1]))
    cnt = np.vstack([zero, np.cumsum(valid, axis=0)])
    s1 = np.vstack([zero, np.cumsum(z, axis=0)])
    s2 = np.vstack([zero, np.cumsum(z * z, axis=0)])
    hi = np.arange(1, panel.shape[0] + 1)
    lo = np.maximum(hi - window, 0)
    n = cnt[hi] - cnt[lo]
    m1 = s1[hi] - s1[lo]
    m2 = s2[hi] - s2[lo]
    with np.errstate(invalid="ignore", divide="ignore"):
        var = (m2 - m1 * m1 / n) / (n - 1)
    return np.where(n >= max(need, 2), np.sqrt(np.maximum(var, 0.0)), np.nan)


def _tail_std(panel: np.ndarray, window: int, min_obs: int) -> np.ndarray:
    tail = panel[-window:]
    finite = np.isfinite(tail)
    n = finite.sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mu = np.where(finite, tail, 0.0).sum(axis=0) / np.maximum(n, 1)
        dev = np.where(finite, tail - mu, 0.0)
        var = (dev * dev).sum(axis=0) / np.maximum(n - 1, 1)
    return np.where(n >= min_obs, np.sqrt(var), np.nan)


def _trend_responses(prices: np.ndarray, n_last: int) -> np.ndarray:
    """Baz et al. (2015) responses ``u_k`` for the last ``n_last`` rows, shape (n_last, K, N)."""
    n_rows, n_cols = prices.shape
    alphas = np.asarray([[1.0 / s, 1.0 / l] for s, l in _SPEEDS], dtype=np.float64).reshape(-1, 1)
    ema = np.full((alphas.shape[0], n_cols), np.nan)
    spread = np.full((n_rows, len(_SPEEDS), n_cols), np.nan)
    for t in range(n_rows):
        px = prices[t]
        ema = np.where(np.isfinite(ema), ema + alphas * (px - ema), px)
        spread[t] = ema[0::2] - ema[1::2]
    price_std = _rolling_std(prices, _PRICE_STD_WINDOW)
    with np.errstate(invalid="ignore", divide="ignore"):
        x = spread / price_std[:, None, :]
    x = np.where(np.isfinite(x), x, np.nan).reshape(n_rows, -1)[-(_SIGNAL_STD_WINDOW + n_last) :]
    scale = _rolling_std(x, _SIGNAL_STD_WINDOW, _SIGNAL_STD_MIN)
    with np.errstate(invalid="ignore", divide="ignore"):
        y = x[-n_last:] / scale[-n_last:]
        u = y * np.exp(-(y * y) / 4.0) / _RESPONSE_NORM
    return np.where(np.isfinite(u), u, np.nan).reshape(-1, len(_SPEEDS), n_cols)


def _banded(target: float, current: float) -> float:
    if current > 0.0 and abs(target - current) <= max(_BAND_ABS, _BAND_REL * target):
        return current
    return target


def _ema_up(series: np.ndarray, fast_n: int, slow_n: int) -> bool:
    px = series[np.isfinite(series)]
    if px.size < slow_n:
        return False
    fast = slow = float(px[0])
    for value in px[1:]:
        fast += (float(value) - fast) / fast_n
        slow += (float(value) - slow) / slow_n
    return fast > slow


@dataclass
class _Panel:
    symbols: list[str]
    names: np.ndarray
    industry: np.ndarray
    prices: np.ndarray
    rets: np.ndarray
    amount: np.ndarray
    tradable: np.ndarray


def _load_panel(frame: pl.DataFrame, signal_date: date) -> _Panel | None:
    if _as_date(frame["trade_date"].max()) != signal_date:
        return None
    si = frame["symbol"].rle_id().to_numpy().astype(np.int64)
    day_num = frame["trade_date"].to_physical().to_numpy()
    di = np.searchsorted(np.unique(day_num), day_num)
    n_t, n_s = int(di.max()) + 1, int(si.max()) + 1
    symbols = frame["symbol"].gather(np.flatnonzero(np.r_[True, si[1:] != si[:-1]]))

    adj = frame["adj_factor"].fill_null(1.0).to_numpy().astype(np.float64)
    adj = np.where(adj > 0.0, adj, 1.0)
    close = frame["close"].to_numpy().astype(np.float64)
    prices = np.full((n_t, n_s), np.nan)
    prices[di, si] = np.where(close > 0.0, close * adj, np.nan)
    amount = np.full((n_t, n_s), np.nan)
    amount[di, si] = frame["amount_ccy"].fill_null(np.nan).to_numpy().astype(np.float64)
    prices = _ffill(prices)
    ref = prices[-1]
    prices = prices / np.where(np.isfinite(ref) & (ref > 0.0), ref, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        rets = prices[1:] / prices[:-1] - 1.0

    today = frame.filter(pl.col("trade_date") == signal_date)
    t_idx = symbols.search_sorted(today["symbol"]).to_numpy()
    ok = np.ones(t_idx.size, dtype=bool)
    if "is_suspended" in today.columns:
        ok &= ~today["is_suspended"].fill_null(False).to_numpy().astype(bool)
    if "is_st" in today.columns:
        ok &= ~today["is_st"].fill_null(False).to_numpy().astype(bool)
    if "up_limit" in today.columns:
        up = today["up_limit"].fill_null(np.nan).to_numpy().astype(np.float64)
        t_close = today["close"].to_numpy().astype(np.float64)
        ok &= ~(np.isfinite(up) & (up > 0.0) & (t_close >= up * 0.995))
    tradable = np.zeros(n_s, dtype=bool)
    tradable[t_idx] = ok
    industry = np.full(n_s, "UNKNOWN", dtype=object)
    names = np.full(n_s, "", dtype=object)
    if "industry_l1" in today.columns:
        industry[t_idx] = today["industry_l1"].fill_null("UNKNOWN").to_list()
    if "name" in today.columns:
        names[t_idx] = today["name"].fill_null("").to_list()
    return _Panel(symbols.to_list(), names, industry, prices, rets, amount, tradable)


class V5VolManagedTsmomStrategy(CausalStrategy):
    """Constant-volatility managed, multi-speed normalized EWMA trend on liquid ETFs."""

    strategy_id = "strat_v5_02_vol_tsmom"
    name = "V5 波动率管理多速趋势动量（ETF）"
    family = "fam_v5_vol_tsmom"
    description = (
        "在流动性充足的 A 股宽基/行业/商品/跨境/红利 ETF 及长久期国债 ETF 上，用 Baz et al.(2015) 三组 EWMA 速度的"
        "标准化趋势信号（y·exp(-y²/4) 响应函数修剪过度延伸的冲顶）选择正趋势资产，按 Barroso & Santa-Clara(2015) "
        "恒定波动目标缩放单资产与组合权重，叠加 10/60 日波动比与 20 日高点回撤的连续崩溃刹车；"
        "10 日重叠组合平滑换手，未用风险预算自动转入短融/正动量国债 ETF 获取票息。"
    )
    universe_id = "CN_ETF_LIQUID"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = """
价格：Padj=close*adj_factor，按 symbol,trade_date 排序；停牌日沿用最近收盘价（因果前向填充），r=Padj_t/Padj_{t-1}-1
多速趋势（Baz 2015）：(S,L)∈{(8,24),(16,48),(32,96)}，EMA_n 为 α=1/n 的递推 EWMA
x_k=(EMA_S-EMA_L)/std63(Padj)；y_k=x_k/std252(x_k)（不足 252 日时用 ≥20 个观测的因果扩张窗口）
响应函数 u_k=y_k·exp(-y_k²/4)/0.89，|y|>√2 后单调回落，自动削弱过度延伸的冲顶；S=(u_1+u_2+u_3)/3
波动估计（Barroso 2015）：σ̂=max(std20(r),std60(r))·√252；崩溃比 VR=std10(r)/std60(r)；DD20=Padj/max20(Padj)-1
候选：非债券 ETF 及 511010/511090/511130/511260 国债 ETF；20 日均成交额≥min_amount；S≥s_entry
选股：每个重叠日按 S 降序取 Top-K，同一 industry_l1 至多 2 只，与已选 60 日收益相关≥max_corr 的同质 ETF 跳过
单资产仓位：w_i=min(w_max, σ*/(K·σ̂_i))，对最近 10 个交易日的目标组合取平均（重叠组合）
崩溃刹车：b=clip(1+(DD20+dd_brake/2)/(dd_brake/2),0,1)·min(1,crash_vr/VR)，回撤超 dd_brake 清零
组合波动：σ̂_p=max(std20,std60)(Σw_i r_i)·√252，σ̂_p>port_vol 时整体缩放 port_vol/σ̂_p
执行：当日停牌/ST/收盘贴近涨停的标的不加仓；与现持仓差异不超过 max(3%,50%·目标) 时保持不动
债券：剩余预算 0.99-Σw_i 分给 511360 短融（恒在）与 60 日收益>0 且 EMA16>EMA48 的 511010 国债（持有中二者满足其一即保留）
"""
    execution_rules = (
        "T 日收盘后生成信号，T+1 开盘按目标权重成交；默认每 5 个交易日再平衡，目标为最近 10 个交易日目标组合的平均；"
        "审计回测扣除 5bp 佣金与 8bp 滑点，ETF 免印花税；开盘高开超过 6% 不追买；停牌、ST、收盘贴近涨停的标的不新增仓位；"
        "与现持仓偏离不超过 max(3%, 50%×目标权重) 的仓位不调整；未进入目标组合的持仓在次日开盘清仓；"
        "剩余资金停泊在短融 ETF 511360 与正动量国债 ETF 511010。"
    )
    math_derivation = (
        "[Baz, Granger, Harvey, Le Roux & Rattray 2015, 'Dissecting Investment Strategies in the Cross Section and Time Series'] "
        "P=close*adj_factor, EMA_n(t)=EMA_n(t-1)+(1/n)(P_t-EMA_n(t-1)). "
        "x_k(t)=(EMA_{S_k}(t)-EMA_{L_k}(t))/std_63(P), (S_k,L_k)∈{(8,24),(16,48),(32,96)}. "
        "y_k(t)=x_k(t)/std_252(x_k) (causal expanding window, >=20 obs). "
        "u_k(t)=y_k exp(-y_k^2/4)/0.89 (peak at |y|=√2, u→0 as |y|→∞: trims blow-off tops). "
        "S(i,t)=(1/3)Σ_k u_k(i,t). "
        "[Barroso & Santa-Clara 2015 JFE 'Momentum has its moments'; Moreira & Muir 2017 JF 'Volatility-Managed Portfolios'] "
        "σ̂_i=max(std_20(r_i),std_60(r_i))·√252, VR_i=std_10(r_i)/std_60(r_i), DD20_i=P_t/max_{t-19..t}P-1. "
        "Selection at each of the last M=10 sessions τ: S_i(τ)>=s_entry, Top-K by S with <=2 per industry_l1 and pairwise "
        "corr_60<max_corr; w_i(τ)=min(w_max, σ*/(K·σ̂_i(τ))). "
        "Overlapping portfolios [Jegadeesh & Titman 1993]: w̄_i=(1/M)Σ_τ w_i(τ). "
        "Crash brake: b_i=clip(1+(DD20_i+d/2)/(d/2),0,1)·min(1,c/VR_i), d=dd_brake, c=crash_vr; w_i=w̄_i·b_i. "
        "Portfolio vol management: σ̂_p=max(std_20,std_60)(Σ_i w_i r_i)·√252, g=min(1,σ_p*/σ̂_p), w_i←g·w_i. "
        "No-trade band: keep w_i^cur if |w_i-w_i^cur|<=max(0.03,0.5·w_i). If Σw_i>0.99 then w_i←0.99·w_i/Σw. "
        "Carry sleeve: w_bond=0.99-Σw_i split equally over 511360 and 511010 when R_60(511010)>0 and EMA_16>EMA_48."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        step = max(int(self.params.get("rebalance_every_n_days", 5)), 1)
        self.rebalance_cadence = f"{step}D"

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_k": 8,
            "target_vol": 0.12,
            "port_vol": 0.06,
            "w_max": 0.25,
            "s_entry": 0.4,
            "crash_vr": 1.5,
            "dd_brake": 0.06,
            "max_corr": 0.85,
            "min_amount": 30_000_000.0,
            "tranches": 10,
            "rebalance_every_n_days": 5,
        }

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter((pl.col("trade_date") <= as_of_date) & (pl.col("trade_date") >= as_of_date - _HISTORY_SPAN))
        held = {s: float(w) for s, w in (current_weights or {}).items() if float(w) > 1e-6}
        if hist.is_empty() or "asset_type" not in hist.columns:
            return []
        signal_date = _as_date(as_of_date)
        frame = (
            hist.filter(pl.col("asset_type") == "ETF")
            .select([c for c in _COLUMNS if c in hist.columns])
            .drop_nulls(subset=["symbol", "trade_date", "close"])
            .sort(["symbol", "trade_date"])
        )
        if frame.is_empty():
            return []
        panel = _load_panel(frame, signal_date)
        if panel is None:
            return []

        top_k = max(int(self.params.get("top_k", 8)), 1)
        target_vol = max(float(self.params.get("target_vol", 0.12)), 1e-4)
        port_vol = max(float(self.params.get("port_vol", 0.06)), 1e-4)
        w_max = min(max(float(self.params.get("w_max", 0.25)), 0.0), 1.0)
        s_entry = float(self.params.get("s_entry", 0.4))
        crash_vr = max(float(self.params.get("crash_vr", 1.5)), 1e-6)
        dd_brake = max(abs(float(self.params.get("dd_brake", 0.06))), 1e-6)
        max_corr = float(self.params.get("max_corr", 0.85))
        min_amount = float(self.params.get("min_amount", 30_000_000.0))
        n_tr = max(int(self.params.get("tranches", 10)), 1)

        prices, rets, amount = panel.prices, panel.rets, panel.amount
        n_t, n_s = prices.shape
        if n_t < 3:
            return self._carry_sleeve(panel, {}, held, [], 0.0, np.full(n_s, np.nan), 0.0)
        n_tr = min(n_tr, n_t - 1)
        responses = _trend_responses(prices, n_tr)
        signals = responses.mean(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            recent = rets[-(60 + n_tr) :]
            sigma_hat = np.fmax(_rolling_std(recent, 20), _rolling_std(recent, 60))[-n_tr:] * np.sqrt(_TRADING_DAYS)
            vol_ratio = _tail_std(rets, 10, 10) / _tail_std(rets, 60, 60)
            dd20 = prices[-1] / np.nanmax(prices[-_DD_WINDOW:], axis=0) - 1.0
            ret60 = prices[-1] / prices[-61] - 1.0 if n_t > 61 else np.full(n_s, np.nan)
        adv = np.full((n_tr, n_s), np.nan)
        for j in range(n_tr):
            end = n_t - n_tr + j + 1
            window = amount[max(end - _ADV_WINDOW, 0) : end]
            cnt = np.isfinite(window).sum(axis=0)
            total = np.where(np.isfinite(window), window, 0.0).sum(axis=0)
            adv[j] = np.where(cnt > 0, total / np.maximum(cnt, 1), np.nan)

        trend_bond = np.isin(np.asarray(panel.symbols), _TREND_BONDS)
        risky = (
            ((panel.industry != "ETF_BOND") | trend_bond)[None, :]
            & np.isfinite(prices[-1])[None, :]
            & np.isfinite(signals)
            & np.isfinite(sigma_hat)
            & (sigma_hat > 1e-6)
            & np.isfinite(adv)
            & (adv >= min_amount)
        )
        pool = np.flatnonzero((risky & (signals >= s_entry)).any(axis=0))
        if pool.size >= 2:
            recent = rets[-_CORR_WINDOW:][:, pool]
            with np.errstate(invalid="ignore", divide="ignore"):
                corr = np.corrcoef(np.where(np.isfinite(recent), recent, 0.0), rowvar=False)
            corr = np.where(np.isfinite(corr), corr, 0.0)
        else:
            corr = np.ones((pool.size, pool.size))
        local = {int(i): p for p, i in enumerate(pool)}

        avg = np.zeros(n_s)
        for j in range(n_tr):
            cand = pool[risky[j, pool] & (signals[j, pool] >= s_entry)]
            if cand.size == 0:
                continue
            chosen: list[int] = []
            per_ind: dict[str, int] = {}
            for i in cand[np.lexsort((cand, -signals[j, cand]))]:
                ind = str(panel.industry[i])
                if per_ind.get(ind, 0) >= _MAX_PER_INDUSTRY:
                    continue
                if any(corr[local[int(i)], local[c]] >= max_corr for c in chosen):
                    continue
                chosen.append(int(i))
                per_ind[ind] = per_ind.get(ind, 0) + 1
                if len(chosen) >= top_k:
                    break
            for i in chosen:
                avg[i] += min(w_max, target_vol / (top_k * float(sigma_hat[j, i]))) / n_tr

        raw: dict[int, float] = {}
        brakes: dict[int, float] = {}
        half = dd_brake / 2.0
        for i in np.flatnonzero(avg > 1e-6):
            b_dd = float(np.clip(1.0 + (_num(dd20[i]) + half) / half, 0.0, 1.0))
            vr = _num(vol_ratio[i])
            b_vr = min(1.0, crash_vr / vr) if vr > 0.0 else 1.0
            weight = float(avg[i]) * b_dd * b_vr
            if not panel.tradable[i]:
                weight = min(weight, held.get(panel.symbols[i], 0.0))
            if weight > 1e-6:
                raw[int(i)] = weight
                brakes[int(i)] = b_dd * b_vr

        port_hat = 0.0
        scale = 1.0
        if raw:
            ids = list(raw)
            sleeve = np.where(np.isfinite(rets[:, ids]), rets[:, ids], 0.0) @ np.asarray([raw[i] for i in ids])
            if sleeve.size >= 3:
                port_hat = float(np.std(sleeve[-20:], ddof=1))
                if sleeve.size >= 21:
                    port_hat = max(port_hat, float(np.std(sleeve[-60:], ddof=1)))
                port_hat *= float(np.sqrt(_TRADING_DAYS))
            if port_hat > port_vol:
                scale = port_vol / port_hat
        weights = {i: _banded(w * scale, held.get(panel.symbols[i], 0.0)) for i, w in raw.items()}
        gross = float(sum(weights.values()))
        if gross > _DEPLOY_CAP:
            weights = {i: w * _DEPLOY_CAP / gross for i, w in weights.items()}
            gross = _DEPLOY_CAP

        live = risky[-1] & panel.tradable
        breadth = float(np.mean(signals[-1, live] > 0.0)) if live.any() else 0.0
        targets: list[TargetAllocation] = []
        for i, w in sorted(weights.items(), key=lambda item: panel.symbols[item[0]]):
            s_now = _num(signals[-1, i])
            u = responses[-1, :, i]
            brake_note = f"；崩溃刹车系数 {brakes[i]:.2f}" if brakes[i] < 0.999 else ""
            targets.append(
                TargetAllocation(
                    symbol=panel.symbols[i],
                    target_weight=float(min(max(w, 0.0), 1.0)),
                    asset_type="ETF",
                    score=s_now,
                    limit_guard_pct=_LIMIT_GUARD,
                    indicators={
                        "trend_s": s_now,
                        "u_8_24": _num(u[0]),
                        "u_16_48": _num(u[1]),
                        "u_32_96": _num(u[2]),
                        "sigma_hat_ann": _num(sigma_hat[-1, i]),
                        "vol_ratio_10_60": _num(vol_ratio[i]),
                        "dd_20d_high": _num(dd20[i]),
                        "adv20": _num(adv[-1, i]),
                        "overlap_weight": float(avg[i]),
                        "crash_brake": float(brakes[i]),
                        "port_vol_hat": port_hat,
                        "port_scale": scale,
                        "breadth": breadth,
                        "risk_gross": gross,
                    },
                    rationale=(
                        f"{panel.names[i]} 多速趋势 S={s_now:.2f}（u8/24={_num(u[0]):.2f}，u16/48={_num(u[1]):.2f}，"
                        f"u32/96={_num(u[2]):.2f}），σ̂={_num(sigma_hat[-1, i]):.1%}，{n_tr} 日重叠组合波动预算权重 "
                        f"{avg[i]:.1%}，组合波动缩放 {scale:.2f}，目标 {w:.1%}{brake_note}"
                    ),
                )
            )
        return self._carry_sleeve(panel, weights, held, targets, gross, ret60, breadth)

    @staticmethod
    def _carry_sleeve(
        panel: _Panel,
        weights: dict[int, float],
        held: dict[str, float],
        targets: list[TargetAllocation],
        gross: float,
        ret60: np.ndarray,
        breadth: float,
    ) -> list[TargetAllocation]:
        budget = max(0.0, _DEPLOY_CAP - gross)
        if budget <= 1e-6:
            return targets
        index = {s: k for k, s in enumerate(panel.symbols)}
        bonds: list[int] = []
        for code in (_DURATION_BOND, _CARRY_BOND):
            k = index.get(code)
            if k is None or not panel.tradable[k]:
                continue
            if code == _DURATION_BOND:
                pos_ret = bool(np.isfinite(ret60[k]) and ret60[k] > 0.0)
                ema_up = _ema_up(panel.prices[:, k], 16, 48)
                keep = (pos_ret or ema_up) if held.get(code, 0.0) > 0.0 else (pos_ret and ema_up)
                if not keep:
                    continue
            bonds.append(k)
        if not bonds:
            return targets
        share = budget / len(bonds)
        slack = (1.0 - _DEPLOY_CAP) / len(bonds)
        for k in bonds:
            symbol = panel.symbols[k]
            if k in weights:
                pos = next(n for n, t in enumerate(targets) if t.symbol == symbol)
                old = targets[pos]
                targets[pos] = TargetAllocation(
                    symbol=symbol,
                    target_weight=float(min(old.target_weight + share, 1.0)),
                    asset_type="ETF",
                    score=old.score,
                    limit_guard_pct=_LIMIT_GUARD,
                    indicators={**old.indicators, "bond_budget": float(budget)},
                    rationale=old.rationale + f"；另叠加票息袖套 {share:.1%}",
                )
                continue
            targets.append(
                TargetAllocation(
                    symbol=symbol,
                    target_weight=float(min(_banded(share, held.get(symbol, 0.0)), share + slack)),
                    asset_type="ETF",
                    score=0.0,
                    limit_guard_pct=_LIMIT_GUARD,
                    indicators={
                        "ret_60d": _num(ret60[k]),
                        "bond_budget": float(budget),
                        "breadth": breadth,
                        "risk_gross": float(gross),
                    },
                    rationale=(
                        f"未使用风险预算 {budget:.1%} 转入票息袖套 {panel.names[k]}"
                        f"（60 日收益 {_num(ret60[k]):.2%}），分得 {share:.1%}"
                    ),
                )
            )
        return targets


STRATEGY_CLASS = V5VolManagedTsmomStrategy

__all__ = ["STRATEGY_CLASS", "V5VolManagedTsmomStrategy"]
