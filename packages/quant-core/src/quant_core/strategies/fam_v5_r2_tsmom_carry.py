"""V5-R2 — 3-speed concave EWMA trend + dual-horizon vol targeting + sovereign bond-ladder carry.

Round-2 evolution of ``fam_v5_vol_tsmom``. Baz, Granger, Harvey, Le Roux & Rattray (2015)
normalized EWMA trend at speeds (5,15), (12,36), (24,72) with the concave response
``psi(y) = y exp(-y^2/4) / 0.89``; Barroso & Santa-Clara (2015) two-sided sleeve
vol targeting on ``max(sigma_10, sigma_60)``; commodity cap; unused risk budget routed
into the top-trend sovereign bond ETFs. Signals use only bars with
``trade_date <= as_of_date`` and are executed at the next session open.
Prices are ``close * adj_factor``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_TRADING_DAYS = 252
_SPEEDS: tuple[tuple[int, int], ...] = ((5, 15), (12, 36), (24, 72))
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
_MAX_LEVER = 2.5
_VOL_FAST = 10
_MKT_SLOW = 60
_SLEEVE_SLOW: tuple[int, ...] = (60, 120)
_RUNG_ENTRY = 0.1
_RUNG_HOLD = 0.3
_LIMIT_GUARD = 0.06
_BAND_ABS = 0.03
_BAND_REL = 0.50
_COMMODITY = "ETF_COMMODITY"
_CARRY_BOND = "511360.SH"
_LADDER = ("511010.SH", "511260.SH", "511090.SH")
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
    """Baz et al. (2015) responses ``psi(y_k)`` for the last ``n_last`` rows, shape (n_last, K, N)."""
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


def _dual_vol(series: np.ndarray, slow: tuple[int, ...]) -> float:
    """Annualized ``max(std_10, std_w for w in slow)`` of a daily return series (Barroso & Santa-Clara)."""
    if series.size < 3:
        return 0.0
    vol = float(np.std(series[-_VOL_FAST:], ddof=1))
    if series.size > _VOL_FAST * 2:
        for w in slow:
            vol = max(vol, float(np.std(series[-w:], ddof=1)))
    return vol * float(np.sqrt(_TRADING_DAYS))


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


class V5R2TsmomCarryStrategy(CausalStrategy):
    """3-speed concave EWMA trend with two-sided dual-horizon vol targeting and bond-ladder carry."""

    strategy_id = "strat_v5_r2_tsmom_carry"
    name = "V5-R2 三速趋势 + 双视窗波动目标 + 国债阶梯票息（ETF）"
    family = "fam_v5_r2_tsmom_carry"
    description = (
        "在流动性充足的 A 股宽基/行业/商品/跨境/红利 ETF 上，用 Baz et al.(2015) 三组 EWMA 速度 (5,15)/(12,36)/(24,72) 的"
        "标准化趋势信号与凹响应 ψ(y)=y·exp(-y²/4)/0.89（自动修剪冲顶）选出正趋势资产；风险袖套按 Barroso & Santa-Clara(2015) "
        "双向波动目标缩放：σ̂=max(σ10,σ60,σ120)，目标波动随宽基市场波动 max(σ10,σ60) 平静度升降；商品合计不超过 25%；"
        "未用风险预算全部转入国债阶梯（511010/511260/511090 按趋势与波动预算入选，余量停泊短融 511360）获取票息。"
    )
    universe_id = "CN_ETF_LIQUID"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = """
价格：Padj=close*adj_factor，按 symbol,trade_date 排序；停牌日沿用最近收盘价（因果前向填充），r=Padj_t/Padj_{t-1}-1
三速趋势（Baz 2015）：(S,L)∈{(5,15),(12,36),(24,72)}，EMA_n 为 α=1/n 的递推 EWMA
x_k=(EMA_S-EMA_L)/std63(Padj)；y_k=x_k/std252(x_k)（不足 252 日时用 ≥20 个观测的因果扩张窗口）
凹响应 ψ(y)=y·exp(-y²/4)/0.89，|y|>√2 后单调回落以修剪冲顶；S=(ψ_1+ψ_2+ψ_3)/3
单资产波动：σ̂_i=max(std20,std60)(r_i)·√252；崩溃比 VR=std10/std60；DD20=Padj/max20(Padj)-1
候选：非债券 ETF，20 日均成交额≥min_amount，S≥s_entry；按 S 降序 Top-K，同一 industry_l1 至多 2 只，60 日相关≥max_corr 跳过
单资产仓位：w_i=min(w_max, σ*/(K·σ̂_i))，对最近 10 个交易日目标组合取平均；连续崩溃刹车 b=clip(1+(DD20+d/2)/(d/2),0,1)·min(1,c/VR)
市场平静度：宽基 ETF 等权日收益 m，σ_m=max(std10,std60)(m)·√252；袖套目标 σ_T=port_vol·min(1,mkt_calm_vol/σ_m)
双向波动目标：σ̂_p=max(std10,std60,std120)(Σw_i r_i)·√252，g=min(σ_T/σ̂_p, 2.5)，w_i←min(g·w_i, w_max)，Σw≤0.99
商品上限：ETF_COMMODITY 合计>commodity_cap 时等比压缩；执行：停牌/ST/收盘贴近涨停不加仓，偏离≤max(3%,50%·目标) 不动
国债阶梯：预算 B=0.99-Σw；511010/511260/511090 趋势 S>0.1 入选（已持有 S>-0.3 保留），每档 (B/n)·min(1,ladder_vol/σ̂)，余量归 511360
"""
    execution_rules = (
        "T 日收盘后生成信号，T+1 开盘按目标权重成交；默认每 5 个交易日再平衡，目标为最近 10 个交易日目标组合的平均；"
        "审计回测扣除 5bp 佣金与 8bp 滑点，ETF 免印花税；开盘高开超过 6% 不追买；停牌、ST、收盘贴近涨停的标的不新增仓位；"
        "与现持仓偏离不超过 max(3%, 50%×目标权重) 的仓位不调整；未进入目标组合的持仓在次日开盘清仓；"
        "商品 ETF 合计不超过 25%；剩余资金进入国债阶梯（正趋势的 511010/511260/511090 按波动预算分配，余量停泊短融 511360）。"
    )
    math_derivation = (
        "[Baz, Granger, Harvey, Le Roux & Rattray 2015] P=close*adj_factor, EMA_n(t)=EMA_n(t-1)+(1/n)(P_t-EMA_n(t-1)). "
        "x_k=(EMA_{S_k}-EMA_{L_k})/std_63(P), (S_k,L_k)∈{(5,15),(12,36),(24,72)}; y_k=x_k/std_252(x_k); "
        "ψ(y)=y·exp(-y²/4)/0.89 (peak |y|=√2, ψ→0 as |y|→∞); S=(1/3)Σ_k ψ(y_k). "
        "[Barroso & Santa-Clara 2015; Moreira & Muir 2017] σ̂_i=max(std_20,std_60)(r_i)√252; "
        "w_i(τ)=min(w_max, σ*/(K σ̂_i(τ))) for Top-K by S>=s_entry (<=2 per industry, corr_60<max_corr); "
        "w̄_i=(1/10)Σ_τ w_i(τ); b_i=clip(1+(DD20_i+d/2)/(d/2),0,1)·min(1,c/VR_i). "
        "Market calm: m_t=mean_{broad ETF}(r), σ_m=max(std_10,std_60)(m)√252, σ_T=σ_p*·min(1,σ_calm/σ_m). "
        "Two-sided vol target: σ̂_p=max(std_10,std_60,std_120)(Σ w̄_i b_i r_i)√252, g=min(σ_T/σ̂_p, 2.5), "
        "w_i=min(g·w̄_i b_i, w_max), Σw<=0.99; Σ_{commodity} w<=κ. No-trade band max(0.03, 0.5 w_i). "
        "Bond ladder: B=0.99-Σw, rungs R={511010,511260,511090: S>0.1 (held: S>-0.3)}, "
        "w_k=(B/(|R|+1))·min(1, σ_L/σ̂_k), w_511360=B-Σ_R w_k."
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
            "port_vol": 0.11,
            "w_max": 0.25,
            "s_entry": 0.4,
            "crash_vr": 1.5,
            "dd_brake": 0.06,
            "max_corr": 0.85,
            "mkt_calm_vol": 0.15,
            "commodity_cap": 0.25,
            "ladder_vol": 0.05,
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
        port_vol = max(float(self.params.get("port_vol", 0.12)), 1e-4)
        w_max = min(max(float(self.params.get("w_max", 0.25)), 0.0), 1.0)
        s_entry = float(self.params.get("s_entry", 0.4))
        crash_vr = max(float(self.params.get("crash_vr", 1.5)), 1e-6)
        dd_brake = max(abs(float(self.params.get("dd_brake", 0.06))), 1e-6)
        max_corr = float(self.params.get("max_corr", 0.85))
        mkt_calm = max(float(self.params.get("mkt_calm_vol", 0.15)), 1e-4)
        commodity_cap = min(max(float(self.params.get("commodity_cap", 0.25)), 0.0), 1.0)
        ladder_vol = max(float(self.params.get("ladder_vol", 0.05)), 0.0)
        min_amount = float(self.params.get("min_amount", 30_000_000.0))
        n_tr = max(int(self.params.get("tranches", 10)), 1)

        prices, rets, amount = panel.prices, panel.rets, panel.amount
        n_t, n_s = prices.shape
        if n_t < 3:
            nan = np.full(n_s, np.nan)
            return self._carry_ladder(panel, held, [], 0.0, nan, nan, ladder_vol)
        n_tr = min(n_tr, n_t - 1)
        responses = _trend_responses(prices, n_tr)
        signals = responses.mean(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            recent = rets[-(60 + n_tr) :]
            sigma_hat = np.fmax(_rolling_std(recent, 20), _rolling_std(recent, 60))[-n_tr:] * np.sqrt(_TRADING_DAYS)
            vol_ratio = _tail_std(rets, 10, 10) / _tail_std(rets, 60, 60)
            dd20 = prices[-1] / np.nanmax(prices[-_DD_WINDOW:], axis=0) - 1.0
        adv = np.full((n_tr, n_s), np.nan)
        for j in range(n_tr):
            end = n_t - n_tr + j + 1
            window = amount[max(end - _ADV_WINDOW, 0) : end]
            cnt = np.isfinite(window).sum(axis=0)
            total = np.where(np.isfinite(window), window, 0.0).sum(axis=0)
            adv[j] = np.where(cnt > 0, total / np.maximum(cnt, 1), np.nan)

        risky = (
            (panel.industry != "ETF_BOND")[None, :]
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
            if weight > 1e-6:
                raw[int(i)] = weight
                brakes[int(i)] = b_dd * b_vr

        broad = rets[-_MKT_SLOW:, panel.industry == "ETF_BROAD"]
        if broad.shape[1] > 0 and np.isfinite(broad).any():
            mkt = np.nanmean(np.where(np.isfinite(broad), broad, np.nan), axis=1)
            mkt_vol = _dual_vol(np.where(np.isfinite(mkt), mkt, 0.0), (_MKT_SLOW,))
        else:
            mkt_vol = 0.0
        sleeve_target = port_vol * (min(1.0, mkt_calm / mkt_vol) if mkt_vol > 0.0 else 1.0)
        port_hat = 0.0
        scale = 1.0
        if raw:
            ids = list(raw)
            sleeve = np.where(np.isfinite(rets[:, ids]), rets[:, ids], 0.0) @ np.asarray([raw[i] for i in ids])
            port_hat = _dual_vol(sleeve, _SLEEVE_SLOW)
            if port_hat > 1e-9:
                scale = min(sleeve_target / port_hat, _MAX_LEVER)
        weights = {i: min(w * scale, w_max) for i, w in raw.items()}
        gross = float(sum(weights.values()))
        if gross > _DEPLOY_CAP:
            weights = {i: w * _DEPLOY_CAP / gross for i, w in weights.items()}
        comm = [i for i in weights if panel.industry[i] == _COMMODITY]
        comm_gross = float(sum(weights[i] for i in comm))
        if comm_gross > commodity_cap:
            for i in comm:
                weights[i] *= commodity_cap / comm_gross
        for i in list(weights):
            if not panel.tradable[i]:
                weights[i] = min(weights[i], held.get(panel.symbols[i], 0.0))
            weights[i] = _banded(weights[i], held.get(panel.symbols[i], 0.0))
            if weights[i] <= 1e-6:
                del weights[i]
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
                        "psi_5_15": _num(u[0]),
                        "psi_12_36": _num(u[1]),
                        "psi_24_72": _num(u[2]),
                        "sigma_hat_ann": _num(sigma_hat[-1, i]),
                        "vol_ratio_10_60": _num(vol_ratio[i]),
                        "dd_20d_high": _num(dd20[i]),
                        "adv20": _num(adv[-1, i]),
                        "overlap_weight": float(avg[i]),
                        "crash_brake": float(brakes[i]),
                        "mkt_vol_hat": mkt_vol,
                        "sleeve_target_vol": sleeve_target,
                        "sleeve_vol_hat": port_hat,
                        "vol_scale": scale,
                        "commodity_gross": comm_gross,
                        "breadth": breadth,
                        "risk_gross": gross,
                    },
                    rationale=(
                        f"{panel.names[i]} 三速趋势 S={s_now:.2f}（ψ5/15={_num(u[0]):.2f}，ψ12/36={_num(u[1]):.2f}，"
                        f"ψ24/72={_num(u[2]):.2f}），σ̂={_num(sigma_hat[-1, i]):.1%}，{n_tr} 日重叠组合波动预算权重 "
                        f"{avg[i]:.1%}，双视窗波动缩放 {scale:.2f}，目标 {w:.1%}{brake_note}"
                    ),
                )
            )
        return self._carry_ladder(panel, held, targets, gross, signals[-1], sigma_hat[-1], ladder_vol)

    @staticmethod
    def _carry_ladder(
        panel: _Panel,
        held: dict[str, float],
        targets: list[TargetAllocation],
        gross: float,
        trend: np.ndarray,
        bond_vol: np.ndarray,
        ladder_vol: float,
    ) -> list[TargetAllocation]:
        budget = max(0.0, _DEPLOY_CAP - gross)
        if budget <= 1e-6:
            return targets
        index = {s: k for k, s in enumerate(panel.symbols)}
        rungs: list[int] = []
        for code in _LADDER:
            k = index.get(code)
            if k is None or not panel.tradable[k]:
                continue
            s = _num(trend[k])
            floor = -_RUNG_HOLD if held.get(code, 0.0) > 0.0 else _RUNG_ENTRY
            if s > floor:
                rungs.append(k)
        anchor = index.get(_CARRY_BOND)
        if anchor is not None and panel.tradable[anchor]:
            rungs.append(anchor)
        if not rungs:
            return targets
        alloc: dict[int, float] = {}
        unit = budget / len(rungs)
        for k in rungs:
            if k == anchor:
                continue
            vol = _num(bond_vol[k])
            alloc[k] = unit * (min(1.0, ladder_vol / vol) if vol > 0.0 else 1.0)
        if anchor is not None and anchor in rungs:
            alloc[anchor] = budget - sum(alloc.values())
        slack = (1.0 - _DEPLOY_CAP) / len(rungs)
        for k in rungs:
            share = alloc[k]
            symbol = panel.symbols[k]
            targets.append(
                TargetAllocation(
                    symbol=symbol,
                    target_weight=float(min(_banded(share, held.get(symbol, 0.0)), share + slack)),
                    asset_type="ETF",
                    score=_num(trend[k]),
                    limit_guard_pct=_LIMIT_GUARD,
                    indicators={
                        "trend_s": _num(trend[k]),
                        "sigma_hat_ann": _num(bond_vol[k]),
                        "bond_budget": float(budget),
                        "risk_gross": float(gross),
                    },
                    rationale=(
                        f"未使用风险预算 {budget:.1%} 转入国债阶梯 {panel.names[k]}"
                        f"（趋势 S={_num(trend[k]):.2f}），分得 {share:.1%}"
                    ),
                )
            )
        return targets


STRATEGY_CLASS = V5R2TsmomCarryStrategy

__all__ = ["STRATEGY_CLASS", "V5R2TsmomCarryStrategy"]
