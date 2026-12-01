"""双动量与因果 A 股宽度推力的 ETF 风险预算。

股票行情只用于度量宽度，权重只配置高流动性 ETF。
信号在 T 日收盘形成，审计引擎在 T+1 开盘成交。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_OFFENSE = ("ETF_BROAD", "ETF_SECTOR", "ETF_DIVIDEND", "ETF_CROSS_BORDER")
_RF = "511360.SH"
_BOND = "511010.SH"
_DIVIDEND = "512890.SH"
_PARK = (_RF, _BOND)
_HISTORY = 130
_EMA_SPAN = 30
_EMA_LEN = 80
_EMA_DECAY = 1.0 - 2.0 / (_EMA_SPAN + 1.0)
_EMA_W = _EMA_DECAY ** np.arange(_EMA_LEN)
_BLEND_LAGS = (20, 60, 120)
_BLEND_W = np.array([0.50, 0.30, 0.20])
_SEMI_LEN = 60
_VOL_LEN = 20
_MIN_ETF_AMOUNT = 30e6
_MIN_STOCK_AMOUNT = 80e6
_SEMI_FLOOR = 0.08
_MAX_NAME = 0.32
_MAX_PER_INDUSTRY = 2
_HOLD_BONUS = 1.15
_WEIGHT_BAND = 0.035
_CHASE_CAP = 0.10

_STOCK_COLS = ("symbol", "trade_date", "close", "adj_factor", "amount_ccy", "is_st", "is_suspended")
_ETF_COLS = (
    "symbol",
    "name",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "adj_factor",
    "amount_ccy",
    "up_limit",
    "is_suspended",
    "is_st",
    "industry_l1",
    "asset_type",
)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _ema(values: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty(values.size, dtype=np.float64)
    out[0] = values[0]
    for i in range(1, values.size):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def _market_breadth(hist: pl.DataFrame, dates: pl.Series) -> dict[str, float] | None:
    """用截至信号日的股票复权价计算宽度、五日涨跌家数和日频 AD 推力。"""
    if dates.len() < 70:
        return None
    cut = dates[-_HISTORY] if dates.len() > _HISTORY else dates[0]
    stocks = (
        hist.filter((pl.col("trade_date") >= cut) & (pl.col("asset_type") == "STOCK"))
        .select(*_STOCK_COLS)
        .sort(["symbol", "trade_date"])
        .with_columns((pl.col("close") * pl.col("adj_factor")).alias("px"))
        .with_columns(
            pl.col("px").rolling_mean(60, min_samples=60).over("symbol").alias("sma60"),
            pl.col("px").rolling_mean(20, min_samples=20).over("symbol").alias("sma20"),
            pl.col("px").rolling_mean(5, min_samples=5).over("symbol").alias("sma5"),
            pl.col("amount_ccy").fill_null(0.0).rolling_mean(20, min_samples=10).over("symbol").alias("amt20"),
            (pl.col("px") / pl.col("px").shift(5).over("symbol") - 1.0).alias("r5"),
            (pl.col("px") / pl.col("px").shift(1).over("symbol") - 1.0).alias("ret"),
        )
    )
    liquid = stocks.filter(
        (pl.col("amt20") >= _MIN_STOCK_AMOUNT)
        & ~pl.col("is_st").fill_null(False).cast(pl.Boolean)
        & ~pl.col("is_suspended").fill_null(False).cast(pl.Boolean)
        & pl.col("sma60").is_not_null()
        & pl.col("px").is_not_null()
        & (pl.col("px") > 0)
    )
    if liquid.is_empty():
        return None
    breadth = (
        liquid.group_by("trade_date")
        .agg(
            (pl.col("px") > pl.col("sma60")).mean().alias("b60"),
            (pl.col("px") > pl.col("sma20")).mean().alias("b20"),
            (pl.col("px") > pl.col("sma5")).mean().alias("b5"),
            (pl.col("r5") > 0).mean().alias("u5"),
            (pl.col("ret") > 0).sum().alias("up"),
            (pl.col("ret") < 0).sum().alias("dn"),
            pl.len().alias("n"),
        )
        .sort("trade_date")
    )
    if breadth.height < 5:
        return None
    b20 = breadth["b20"].to_numpy().astype(np.float64)
    b60 = breadth["b60"].to_numpy().astype(np.float64)
    b5 = breadth["b5"].to_numpy().astype(np.float64)
    u5 = breadth["u5"].fill_null(0.0).to_numpy().astype(np.float64)
    up = breadth["up"].to_numpy().astype(np.float64)
    dn = breadth["dn"].to_numpy().astype(np.float64)
    den = up + dn
    ad = np.divide(up - dn, den, out=np.zeros_like(up), where=den > 0)
    bmom = b20 - _ema(b20, 20)
    adt = _ema(ad, 10)
    return {
        "b60": float(b60[-1]),
        "b20": float(b20[-1]),
        "b5": float(b5[-1]),
        "u5": float(u5[-1]),
        "bmom": float(bmom[-1]),
        "adt": float(adt[-1]),
        "n": float(breadth["n"][-1]),
    }


def _offense_budget(info: dict[str, float]) -> tuple[float, bool, bool]:
    """慢宽度定结构预算，五日宽度/涨跌家数做崩溃刹车，B20 推力强制再入场。"""
    b60, b20, bmom = info["b60"], info["b20"], info["bmom"]
    b5, u5 = info["b5"], info["u5"]
    thrust = bool(b20 > 0.55 and bmom > 0.0)
    crash = bool(b5 < 0.34 or u5 < 0.32)
    if b60 < 0.35 and not thrust:
        budget = 0.08
    elif crash and not (thrust and b20 > 0.70 and bmom > 0.05):
        budget = 0.12
    elif thrust and b60 < 0.55:
        budget = 0.88
    else:
        level = min(b60, b20)
        budget = float(np.clip(0.12 + 0.70 * ((level - 0.35) / 0.30), 0.12, 0.82))
    if crash and not thrust:
        budget = min(budget, 0.12)
    return float(budget), thrust, crash


def _regime_text(info: dict[str, float], budget: float, thrust: bool, crash: bool) -> str:
    state = "五日宽度刹车" if crash else ("宽度推力再入场" if thrust else "双动量常规配置")
    return (
        f"{state}：B60={info['b60']:.0%}，B20={info['b20']:.0%}，"
        f"宽度动量={info['bmom']:+.1%}，B5={info['b5']:.0%}，"
        f"五日上涨占比={info['u5']:.0%}，AD推力={info['adt']:+.1%}，进攻预算={budget:.0%}"
    )


def _indicators(info: dict[str, float], budget: float, thrust: bool, crash: bool, extra: dict[str, float]) -> dict[str, float]:
    base = {
        "breadth_60": info["b60"],
        "breadth_20": info["b20"],
        "breadth_momentum": info["bmom"],
        "breadth_5": info["b5"],
        "advance_5": info["u5"],
        "ad_thrust": info["adt"],
        "breadth_count": info["n"],
        "offense_budget": float(budget),
        "thrust": 1.0 if thrust else 0.0,
        "crash_brake": 1.0 if crash else 0.0,
    }
    base.update(extra)
    return base


def _allocation(
    symbol: str,
    weight: float,
    score: float,
    info: dict[str, float],
    budget: float,
    thrust: bool,
    crash: bool,
    extra: dict[str, float],
    rationale: str,
    limit_guard: float,
) -> TargetAllocation | None:
    if not 0.0 < weight <= 1.0 or not np.isfinite(weight) or not np.isfinite(score):
        return None
    return TargetAllocation(
        symbol=symbol,
        target_weight=float(weight),
        asset_type="ETF",
        score=float(score),
        limit_guard_pct=limit_guard,
        indicators=_indicators(info, budget, thrust, crash, extra),
        rationale=rationale,
    )


def _park_bonds(
    hist: pl.DataFrame,
    as_of: date,
    gross: float,
    info: dict[str, float] | None,
    reason: str,
) -> list[TargetAllocation]:
    day = hist.filter((pl.col("trade_date") == as_of) & pl.col("symbol").is_in(list(_PARK)))
    if day.is_empty():
        return []
    blank = {"b60": 0.0, "b20": 0.0, "bmom": 0.0, "b5": 0.0, "u5": 0.0, "adt": 0.0, "n": 0.0}
    payload = info or blank
    for symbol in _PARK:
        rows = day.filter(pl.col("symbol") == symbol)
        if rows.is_empty():
            continue
        row = rows.row(0, named=True)
        amount = float(row["amount_ccy"] or 0.0)
        suspended = bool(row["is_suspended"])
        st = bool(row["is_st"])
        locked = float(row["close"]) >= float(row["up_limit"]) * 0.995
        if suspended or st or locked or amount < _MIN_ETF_AMOUNT:
            continue
        item = _allocation(
            symbol,
            gross,
            0.0,
            payload,
            0.0,
            False,
            False,
            {"blend_excess": 0.0, "downside_semi": 0.0, "ema_distance": 0.0, "vol20": 0.0, "amount_ma20": amount},
            reason,
            0.025,
        )
        return [item] if item is not None else []
    return []


def _etf_panel(hist: pl.DataFrame, cut: date) -> dict[str, Any] | None:
    frame = (
        hist.filter(
            (pl.col("trade_date") >= cut)
            & (pl.col("asset_type") == "ETF")
            & pl.col("industry_l1").is_in([*_OFFENSE, "ETF_BOND"])
        )
        .select(*[col for col in _ETF_COLS if col != "asset_type"])
        .sort(["symbol", "trade_date"])
    )
    if frame.is_empty():
        return None
    sizes = frame.group_by("symbol", maintain_order=True).len()["len"].to_numpy().astype(np.intp)
    if sizes.size == 0 or int(sizes.max()) < 61:
        return None
    ends = np.cumsum(sizes) - 1
    width = int(min(_HISTORY, sizes.max()))
    offsets = np.arange(width)
    positions = ends[:, None] - offsets
    valid = offsets[None, :] < sizes[:, None]
    clipped = np.maximum(positions, 0)
    adj_close = frame["close"].to_numpy() * frame["adj_factor"].to_numpy()
    amount = frame["amount_ccy"].fill_null(0.0).to_numpy()
    prices = adj_close[clipped].astype(np.float64, copy=True)
    amounts = amount[clipped].astype(np.float64, copy=True)
    prices[(~valid) | ~np.isfinite(prices) | (prices <= 0)] = np.nan
    amounts[~valid] = np.nan
    rows = frame[ends.tolist()]
    return {
        "prices": prices,
        "amounts": amounts,
        "sizes": sizes,
        "symbols": rows["symbol"].to_list(),
        "names": rows["name"].fill_null("").to_list(),
        "industries": rows["industry_l1"].to_list(),
        "close": rows["close"].to_numpy().astype(np.float64),
        "open": rows["open"].to_numpy().astype(np.float64),
        "high": rows["high"].to_numpy().astype(np.float64),
        "low": rows["low"].to_numpy().astype(np.float64),
        "up_limit": rows["up_limit"].to_numpy().astype(np.float64),
        "suspended": rows["is_suspended"].fill_null(False).to_numpy().astype(bool),
        "st": rows["is_st"].fill_null(False).to_numpy().astype(bool),
        "adj_factor": rows["adj_factor"].to_numpy().astype(np.float64),
    }


def _trailing_return(prices: np.ndarray, lag: int) -> np.ndarray:
    if prices.shape[1] <= lag:
        return np.full(prices.shape[0], np.nan)
    base = prices[:, lag]
    return np.divide(prices[:, 0], base, out=np.full(prices.shape[0], np.nan), where=np.isfinite(base) & (base > 0))


def _blend(prices: np.ndarray) -> np.ndarray:
    parts = np.vstack([_trailing_return(prices, lag) for lag in _BLEND_LAGS])
    finite = np.isfinite(parts)
    weights = _BLEND_W[:, None] * finite
    denom = weights.sum(axis=0)
    numer = np.nansum(np.where(finite, parts, 0.0) * _BLEND_W[:, None], axis=0)
    out = np.divide(numer, denom, out=np.full(prices.shape[0], np.nan), where=denom > 0)
    # 至少要有 60 日收益，避免只有几天噪声就入选。
    return np.where(np.isfinite(parts[1]), out, np.nan)


def _downside_and_vol(prices: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    if prices.shape[1] <= _SEMI_LEN:
        empty = np.full(prices.shape[0], np.nan)
        return empty, empty
    rets = prices[:, :_SEMI_LEN] / prices[:, 1 : _SEMI_LEN + 1] - 1.0
    finite = np.isfinite(rets)
    down = np.where(finite, np.minimum(rets, 0.0), 0.0)
    count = finite.sum(axis=1)
    semi = np.sqrt(np.sum(down * down, axis=1) / np.maximum(count, 1) * 252.0)
    semi = np.where(count >= 40, semi, np.nan)
    vol_slice = rets[:, :_VOL_LEN]
    vol_finite = np.isfinite(vol_slice)
    vol_count = vol_finite.sum(axis=1)
    centered = np.where(vol_finite, vol_slice, 0.0)
    mean = centered.sum(axis=1) / np.maximum(vol_count, 1)
    var = np.where(vol_finite, vol_slice - mean[:, None], 0.0)
    vol = np.sqrt(np.sum(var * var, axis=1) / np.maximum(vol_count - 1, 1) * 252.0)
    vol = np.where(vol_count >= 12, vol, np.nan)
    return semi, vol


def _ema_price(prices: np.ndarray) -> np.ndarray:
    width = min(_EMA_LEN, prices.shape[1])
    window = prices[:, :width]
    weights = _EMA_W[:width]
    finite = np.isfinite(window)
    denom = finite @ weights
    numer = np.where(finite, window, 0.0) @ weights
    return np.divide(numer, denom, out=np.full(prices.shape[0], np.nan), where=denom > 0)


def _book_vol(prices: np.ndarray, picked: list[int], weights: np.ndarray) -> float:
    if not picked or prices.shape[1] <= _VOL_LEN:
        return float("nan")
    block = prices[np.ix_(picked, np.arange(_VOL_LEN + 1))]
    rets = block[:, :-1] / block[:, 1:] - 1.0
    if not np.all(np.isfinite(rets)):
        return float("nan")
    portfolio = weights @ rets
    if portfolio.size < 12:
        return float("nan")
    return float(np.std(portfolio, ddof=1) * np.sqrt(252.0))


class V5DualMomBreadthStrategy(CausalStrategy):
    strategy_id = "strat_v5_04_dual_breadth"
    name = "双动量与A股宽度推力ETF轮动"
    family = "fam_v5_dual_breadth"
    description = (
        "用全市场流动性A股的因果均线宽度和涨跌家数推力决定权益风险预算，"
        "再按Antonaci双动量在宽基、行业、红利和跨境ETF中做Sortino相对强弱排序，"
        "预算之外转入短融、国债和趋势合格的红利低波。"
    )
    universe_id = "CN_MULTI"
    asset_class = "CN_MULTI"
    rebalance_cadence = "5D"
    indicator_summary = (
        "股票复权价的B60=收盘高于SMA60的占比、B20=高于SMA20的占比、"
        "BM=B20-EMA20(B20)、B5=高于SMA5的占比、U5=五日上涨占比、"
        "ADT=日频涨跌家数差比的EMA10。"
        "ETF用20/60/120日混合收益相对511360.SH的超额，除以下行半偏差，"
        "并要求复权价高于EMA30且偏离不超过10%。进攻组合再按20日实现波动缩放到目标波动。"
    )
    execution_rules = (
        "每五个交易日按收盘信号重建组合，间隔日不因权重漂移再平衡。"
        "买入要求信号日未停牌、非ST、"
        "收盘低于涨停价的99.5%，ETF二十日均成交额至少3000万元，"
        "股票只参与宽度统计且二十日均成交额至少8000万元。"
        "信号在收盘后生成，下一交易日开盘成交；境内ETF开盘保护2.5%，跨境ETF为4%。"
        "单标的权重不超过32%，同一行业标签最多两只。剩余预算配置511360.SH、"
        "趋势不弱于短融的511010.SH，以及非崩溃状态下趋势合格的512890.SH。未分配部分为现金。"
    )
    math_derivation = (
        "Antonacci (2012, SSRN 2042750; 2014, Dual Momentum Investing) 的绝对动量过滤加相对动量排序；"
        "Zweig (1986) 的宽度推力用A股横截面重写。P=C×adj_factor，只使用trade_date<=t的行。"
        "B60_t=mean(P>SMA60)，B20_t=mean(P>SMA20)，B5_t=mean(P>SMA5)，"
        "U5_t=mean(P_t/P_{t-5}-1>0)，样本为非ST、未停牌且20日均成交额>=8e7的A股。"
        "BM_t=B20_t-EMA20(B20)，EMA为α=2/21的递推；"
        "A_t=(N+-N-)/(N++N-)，ADT_t=EMA10(A)。"
        "推力=1[B20>0.55且BM>0]；崩溃=1[B5<0.34或U5<0.32]。"
        "B60<0.35且非推力时进攻预算=0.08；崩溃且不是强推力时预算=0.12；"
        "推力且B60<0.55时预算=0.88；否则预算=clip(0.12+0.70×(min(B60,B20)-0.35)/0.30, 0.12, 0.82)。"
        "M_i=Σ_h w_h(P_t/P_{t-h}-1)/Σ_h w_h，(h,w)=(20,0.5),(60,0.3),(120,0.2)，缺窗口重归一，且必须有60日收益。"
        "绝对动量要求M_i>M_511360、P>EMA30且P/EMA30-1<0.10，α=2/31，窗口至多80个观察，避免追买已经远离均线的ETF。"
        "σ-_i=sqrt(252×mean(min(r,0)^2))，得分S=(M_i-M_rf)/max(σ-,0.08)；"
        "强推力且慢宽度尚未修复时改用S=R20/max(σ-,0.08)且R20>0。"
        "入选权重∝1/max(σ-,0.08)，单名<=0.32，同行业<=2，"
        "再乘min(1, σ*/std_20(w'r)×sqrt(252))。"
        "σ*为进攻波动目标（Barroso and Santa-Clara, 2015, JFE）。"
        "剩余预算以511360为现金代理；511010在混合动量不弱于短融且价格高于EMA30时最多拿走避险预算的30%；"
        "512890仅在非崩溃、B60>=0.45且绝对动量、趋势同时成立时最多配置12%。"
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_k": 2,
            "gross": 0.97,
            "rebalance_every_n_days": 5,
            "offensive_vol_target": 0.10,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        step = max(1, int(self.params.get("rebalance_every_n_days", 5)))
        return 0 <= idx < len(trading_dates) and idx % step == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        dates = hist.get_column("trade_date").unique().sort()
        as_of = _as_date(dates[-1])
        gross = float(np.clip(float(self.params["gross"]), 0.50, 0.99))
        holdings = {symbol: float(weight) for symbol, weight in (current_weights or {}).items() if weight and weight > 1e-6}
        info = _market_breadth(hist, dates)
        if info is None:
            return _park_bonds(hist, as_of, gross, None, "股票宽度尚未形成60日样本，资金泊入短久期债券ETF")
        budget, thrust, crash = _offense_budget(info)
        step = max(1, int(self.params["rebalance_every_n_days"]))
        scheduled = (dates.len() - 1) % step == 0
        equity = sum(weight for symbol, weight in holdings.items() if symbol not in _PARK)
        emergency = bool(holdings) and (
            budget <= equity - 0.10 or (thrust and not crash and equity + 0.22 < budget)
        )
        if holdings and not scheduled and not emergency:
            return _hold(holdings, info, budget, thrust, crash)
        built = _rebuild(hist, dates, holdings, info, budget, thrust, crash, gross, self.params, emergency)
        if built:
            return built
        return _park_bonds(hist, as_of, gross, info, "没有可买的进攻或避险ETF，尝试泊入短融或国债")


def _hold(
    holdings: dict[str, float],
    info: dict[str, float],
    budget: float,
    thrust: bool,
    crash: bool,
) -> list[TargetAllocation]:
    reason = "非计划调仓日且宽度预算未越过阈值，维持现有ETF权重。" + _regime_text(info, budget, thrust, crash)
    output: list[TargetAllocation] = []
    ordered = sorted(holdings.items())
    for symbol, weight in ordered:
        item = _allocation(
            symbol,
            min(weight, 1.0),
            weight,
            info,
            budget,
            thrust,
            crash,
            {"blend_excess": 0.0, "downside_semi": 0.0, "ema_distance": 0.0, "vol20": 0.0, "amount_ma20": 0.0},
            reason,
            0.035,
        )
        if item is not None:
            output.append(item)
    total = sum(item.target_weight for item in output)
    if total > 1.0:
        scale = 1.0 / total
        output = [
            TargetAllocation(
                symbol=item.symbol,
                target_weight=item.target_weight * scale,
                asset_type=item.asset_type,
                score=item.score * scale,
                limit_guard_pct=item.limit_guard_pct,
                indicators=item.indicators,
                rationale=item.rationale,
            )
            for item in output
        ]
    return output


def _rebuild(
    hist: pl.DataFrame,
    dates: pl.Series,
    holdings: dict[str, float],
    info: dict[str, float],
    budget: float,
    thrust: bool,
    crash: bool,
    gross: float,
    params: dict[str, Any],
    emergency: bool,
) -> list[TargetAllocation]:
    cut = dates[-_HISTORY] if dates.len() > _HISTORY else dates[0]
    panel = _etf_panel(hist, _as_date(cut))
    if panel is None:
        return []
    prices = panel["prices"]
    blend = _blend(prices)
    semi, vol = _downside_and_vol(prices)
    ema = _ema_price(prices)
    latest = prices[:, 0]
    r20 = _trailing_return(prices, 20)
    symbols: list[str] = panel["symbols"]
    names: list[str] = panel["names"]
    industries: list[str] = panel["industries"]
    index = {symbol: i for i, symbol in enumerate(symbols)}
    if _RF not in index or not np.isfinite(blend[index[_RF]]):
        return []
    rf = index[_RF]
    amount = np.nanmean(panel["amounts"][:, :_VOL_LEN], axis=1)
    ohlc = np.column_stack((panel["open"], panel["high"], panel["low"]))
    adj = panel["adj_factor"]
    adj_ohlc = ohlc * adj[:, None]
    buyable = (
        (~panel["suspended"])
        & (~panel["st"])
        & np.isfinite(panel["close"])
        & np.isfinite(panel["up_limit"])
        & (panel["close"] < panel["up_limit"] * 0.995)
        & np.isfinite(amount)
        & (amount >= _MIN_ETF_AMOUNT)
        & np.isfinite(latest)
        & np.all(np.isfinite(adj_ohlc) & (adj_ohlc > 0), axis=1)
        & (panel["sizes"] >= 61)
    )
    fast_entry = bool(thrust and info["b60"] < 0.55 and not crash)
    extension = np.divide(latest, ema, out=np.zeros_like(latest), where=np.isfinite(ema) & (ema > 0)) - 1.0
    not_chasing = np.isfinite(extension) & (extension < _CHASE_CAP)
    trend = buyable & np.isfinite(ema) & (latest > ema) & np.isfinite(semi) & not_chasing
    if fast_entry:
        excess = r20
        passed = trend & np.isfinite(excess) & (excess > 0)
    else:
        excess = blend - blend[rf]
        passed = trend & np.isfinite(excess) & (excess > 0)
    held = {symbol for symbol, weight in holdings.items() if weight > 0.01}
    score = excess / np.maximum(semi, _SEMI_FLOOR)
    ranking = np.where(np.array([symbol in held for symbol in symbols]), score * _HOLD_BONUS, score)
    ranking = np.where(passed, ranking, -np.inf)
    top_k = max(1, int(params["top_k"]))
    counts: dict[str, int] = {}
    picked: list[int] = []
    for pos in np.argsort(-ranking, kind="stable"):
        if not np.isfinite(ranking[pos]):
            break
        industry = industries[pos]
        if industry not in _OFFENSE or counts.get(industry, 0) >= _MAX_PER_INDUSTRY:
            continue
        picked.append(int(pos))
        counts[industry] = counts.get(industry, 0) + 1
        if len(picked) >= top_k:
            break

    raw = np.zeros(len(picked), dtype=np.float64)
    if picked and budget > 0:
        inverse = np.array([1.0 / max(float(semi[i]), _SEMI_FLOOR) for i in picked])
        raw = inverse / inverse.sum() * budget
        raw = np.minimum(raw, _MAX_NAME)
        if raw.sum() > 0:
            raw *= budget / raw.sum()
        book_vol = _book_vol(prices, picked, raw)
        target_vol = float(params["offensive_vol_target"])
        if np.isfinite(book_vol) and book_vol > max(target_vol, 0.01):
            raw *= target_vol / book_vol

    weights: dict[str, float] = {}
    scores: dict[str, float] = {}
    extras: dict[str, dict[str, float]] = {}
    for pos, weight in zip(picked, raw, strict=True):
        if weight <= 1e-4:
            continue
        symbol = symbols[pos]
        weights[symbol] = float(weight)
        scores[symbol] = float(score[pos])
        extras[symbol] = _feature_map(pos, excess, semi, latest, ema, vol, amount)

    rest = max(gross - sum(weights.values()), 0.0)
    defensive = _defensive_indexes(index, symbols, industries, buyable, blend, latest, ema, semi, info, crash, rf, set(weights))
    if rest > 1e-4 and rf in defensive and buyable[rf]:
        # 短融是现金代理，占避险预算的主体；国债最多三成，红利低波最多 12 个点。
        slots: dict[int, float] = {}
        left = rest
        dividend = index.get(_DIVIDEND)
        if dividend is not None and dividend in defensive:
            take = min(0.12, left * 0.15)
            if take > 1e-4:
                slots[dividend] = take
                left -= take
        bond = index.get(_BOND)
        if bond is not None and bond in defensive and left > 1e-4:
            take = min(left, rest * 0.30)
            if take > 1e-4:
                slots[bond] = take
                left -= take
        slots[rf] = slots.get(rf, 0.0) + left
        for pos, weight in slots.items():
            symbol = symbols[pos]
            weights[symbol] = weights.get(symbol, 0.0) + float(weight)
            scores[symbol] = float(blend[pos] - blend[rf]) if np.isfinite(blend[pos]) else 0.0
            extras[symbol] = _feature_map(pos, blend - blend[rf], semi, latest, ema, vol, amount)

    if sum(weights.values()) > gross + 1e-9:
        factor = gross / sum(weights.values())
        weights = {symbol: weight * factor for symbol, weight in weights.items()}

    same_names = set(weights) == set(holdings)
    if (
        holdings
        and same_names
        and not emergency
        and sum(abs(weights[symbol] - holdings.get(symbol, 0.0)) for symbol in weights) <= _WEIGHT_BAND
    ):
        weights = dict(holdings)

    reason = _regime_text(info, budget, thrust, crash)
    if fast_entry:
        reason += "。慢动量仍为负，按20日Sortino相对强弱重返趋势ETF"
    elif crash:
        reason += "。进攻仓位被五日宽度/涨跌家数刹车压低，其余转入短融、国债或合格红利低波"
    elif info["b60"] < 0.35:
        reason += "。B60低于35%，权益暴露被硬顶住，其余转入避险ETF"
    else:
        reason += "。绝对动量强于短融且价格在EMA30之上，按下行风险调整后的相对动量配置"
    output: list[TargetAllocation] = []
    for symbol, weight in sorted(weights.items(), key=lambda item: (-item[1], item[0])):
        guard = 0.040 if industries[index[symbol]] == "ETF_CROSS_BORDER" else 0.025
        label = names[index[symbol]]
        item = _allocation(
            symbol,
            weight,
            scores.get(symbol, 0.0),
            info,
            budget,
            thrust,
            crash,
            extras.get(symbol, {}),
            f"{label}：{reason}",
            guard,
        )
        if item is not None:
            output.append(item)
    return output


def _feature_map(
    pos: int,
    excess: np.ndarray,
    semi: np.ndarray,
    latest: np.ndarray,
    ema: np.ndarray,
    vol: np.ndarray,
    amount: np.ndarray,
) -> dict[str, float]:
    ema_gap = latest[pos] / ema[pos] - 1.0 if np.isfinite(ema[pos]) and ema[pos] > 0 else 0.0
    return {
        "blend_excess": float(excess[pos]) if np.isfinite(excess[pos]) else 0.0,
        "downside_semi": float(semi[pos]) if np.isfinite(semi[pos]) else 0.0,
        "ema_distance": float(ema_gap) if np.isfinite(ema_gap) else 0.0,
        "vol20": float(vol[pos]) if np.isfinite(vol[pos]) else 0.0,
        "amount_ma20": float(amount[pos]) if np.isfinite(amount[pos]) else 0.0,
    }


def _defensive_indexes(
    index: dict[str, int],
    symbols: list[str],
    industries: list[str],
    buyable: np.ndarray,
    blend: np.ndarray,
    latest: np.ndarray,
    ema: np.ndarray,
    semi: np.ndarray,
    info: dict[str, float],
    crash: bool,
    rf: int,
    used: set[str],
) -> list[int]:
    del symbols, industries, semi
    chosen: list[int] = []
    if buyable[rf]:
        chosen.append(rf)
    bond = index.get(_BOND)
    if (
        bond is not None
        and bond not in chosen
        and buyable[bond]
        and np.isfinite(blend[bond])
        and blend[bond] >= blend[rf]
        and np.isfinite(ema[bond])
        and latest[bond] > ema[bond]
    ):
        chosen.append(bond)
    dividend = index.get(_DIVIDEND)
    if (
        dividend is not None
        and _DIVIDEND not in used
        and buyable[dividend]
        and not crash
        and info["b60"] >= 0.45
        and np.isfinite(blend[dividend])
        and blend[dividend] > blend[rf]
        and np.isfinite(ema[dividend])
        and latest[dividend] > ema[dividend]
    ):
        chosen.append(dividend)
    if not chosen and buyable[rf]:
        chosen.append(rf)
    return chosen


STRATEGY_CLASS = V5DualMomBreadthStrategy
