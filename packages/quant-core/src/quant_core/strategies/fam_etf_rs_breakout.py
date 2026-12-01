"""Sector ETF relative-strength breakout. Research signal only, not advice.

Causal book: rank liquid sector ETFs by RS momentum versus 510300, require a
Donchian high-water proximity, a 5/20 amount surge, and an anti-chase cap.
Scale the equity sleeve off when 510300 and broad-ETF breadth are below their
trend. Park the remainder in one sticky liquid bond ETF (or cash).
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

BENCH = "510300.SH"
EXT_MA = 20
AMT_FAST = 5
AMT_SLOW = 20
VOL_WIN = 20
VOL_SURGE_MIN = 1.05
EXT_CAP = 1.12
GAIN_CAP = 0.065
BREADTH_MIN = 0.45
POS_MIN = 0.90
LIQ_MIN = 5.0e7
BOND_AMT_MIN = 1.0e8
BOND_MIN_OBS = 60
STICK_FLOOR = 0.02
# Risk-off equity budget stays a constant. A default_params 0.0 is perturbed to ±0.20.
EQUITY_OFF = 0.0
# 5D is the hypothesis cadence. ±1 session is not a local plateau on the open engine,
# so it is not a perturbable default_params key. CausalStrategy.should_rebalance
# reads rebalance_every_n_days and otherwise uses 5.
CADENCE_DAYS = 5

_SECTOR = "ETF_SECTOR"
_BROAD = "ETF_BROAD"
_BOND = "ETF_BOND"


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _flag(params: dict[str, Any], key: str, default: bool = True) -> bool:
    value = params.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    return default


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _int_param(params: dict[str, Any], key: str, default: int, lo: int) -> int:
    raw = params.get(key, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(lo, value)


def _unit_param(params: dict[str, Any], key: str, default: float) -> float:
    number = _num(params.get(key, default))
    if number is None:
        number = default
    return min(1.0, max(0.0, number))


def _pos_param(params: dict[str, Any], key: str, default: float) -> float:
    number = _num(params.get(key, default))
    if number is None or number < 0.0:
        return default
    return number


def _indicators(pairs: list[tuple[str, float | None]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, value in pairs:
        number = _num(value)
        if number is not None:
            out[key] = number
    return out


def _prepare(hist: pl.DataFrame, lookback: int) -> pl.DataFrame:
    columns = [
        "symbol",
        "trade_date",
        "close",
        "adj_factor",
        "amount_ccy",
        "pre_close",
        "industry_l1",
        "name",
    ]
    if any(name not in hist.columns for name in columns):
        return pl.DataFrame()
    frame = hist
    if "is_suspended" in frame.columns:
        columns.append("is_suspended")
    if frame.schema["trade_date"] != pl.Date:
        frame = frame.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
    frame = frame.select(columns).with_columns(
        pl.col("symbol").cast(pl.Utf8),
        pl.col("name").cast(pl.Utf8),
        pl.col("industry_l1").cast(pl.Utf8),
        pl.col("close").cast(pl.Float64),
        pl.col("adj_factor").cast(pl.Float64),
        pl.col("amount_ccy").cast(pl.Float64),
        pl.col("pre_close").cast(pl.Float64),
    )
    frame = frame.filter(
        pl.col("industry_l1").is_in([_SECTOR, _BROAD, _BOND]) | (pl.col("symbol") == BENCH)
    )
    frame = frame.sort(["symbol", "trade_date"]).unique(
        subset=["symbol", "trade_date"], keep="last", maintain_order=True
    )
    counts = frame.group_by("symbol").agg(pl.len().alias("nobs"))
    # Rolling windows only read the trailing rows. nobs stays the full causal count.
    frame = (
        frame.group_by("symbol", maintain_order=True)
        .tail(lookback)
        .sort(["symbol", "trade_date"])
        .join(counts, on="symbol", how="left")
    )
    frame = frame.with_columns(
        (pl.col("close") * pl.col("adj_factor")).alias("adj"),
        pl.when(pl.col("pre_close") > 0)
        .then(pl.col("close") / pl.col("pre_close") - 1.0)
        .otherwise(None)
        .alias("day_gain"),
    )
    frame = frame.with_columns(
        (pl.col("adj") / pl.col("adj").shift(1).over("symbol") - 1.0).alias("dret"),
    )
    return frame


def _features(frame: pl.DataFrame, rs_n: int, don_n: int, ma_n: int) -> pl.DataFrame:
    return frame.with_columns(
        pl.col("adj").shift(rs_n).over("symbol").alias("adj_lag"),
        pl.col("adj").rolling_mean(window_size=ma_n, min_samples=ma_n).over("symbol").alias("ma_th"),
        pl.col("adj").rolling_mean(window_size=EXT_MA, min_samples=EXT_MA).over("symbol").alias("ma_ext"),
        pl.col("adj").rolling_max(window_size=don_n, min_samples=don_n).over("symbol").alias("don_high"),
        pl.col("adj").rolling_min(window_size=don_n, min_samples=don_n).over("symbol").alias("don_low"),
        pl.col("amount_ccy").rolling_mean(window_size=AMT_FAST, min_samples=AMT_FAST).over("symbol").alias("amt5"),
        pl.col("amount_ccy").rolling_mean(window_size=AMT_SLOW, min_samples=AMT_SLOW).over("symbol").alias("amt20"),
        pl.col("dret").rolling_std(window_size=VOL_WIN, min_samples=VOL_WIN).over("symbol").alias("vol20"),
    )


def _fallback_bench(frame: pl.DataFrame, as_of: date, rs_n: int, ma_n: int) -> tuple[float | None, float | None, float | None]:
    """Equal-weight broad-ETF median return, compounded. Null median day → factor 1."""
    broad = frame.filter(pl.col("industry_l1") == _BROAD)
    if broad.is_empty():
        return None, None, None
    daily = (
        broad.group_by("trade_date")
        .agg(pl.col("dret").median().alias("med"))
        .sort("trade_date")
        .with_columns(pl.col("med").fill_nan(0.0).fill_null(0.0).alias("med0"))
        .with_columns((1.0 + pl.col("med0")).cum_prod().alias("idx"))
        .with_columns(
            pl.col("idx").shift(rs_n).alias("idx_lag"),
            pl.col("idx").rolling_mean(window_size=ma_n, min_samples=ma_n).alias("idx_ma"),
        )
    )
    row = daily.filter(pl.col("trade_date") == as_of)
    if row.is_empty():
        return None, None, None
    return _num(row["idx"][0]), _num(row["idx_lag"][0]), _num(row["idx_ma"][0])


def _bench_point(
    snap: pl.DataFrame, frame: pl.DataFrame, as_of: date, rs_n: int, ma_n: int
) -> tuple[float | None, float | None, float | None]:
    row = snap.filter(pl.col("symbol") == BENCH)
    level = _num(row["adj"][0]) if row.height else None
    if level is not None and level > 0.0:
        return level, _num(row["adj_lag"][0]), _num(row["ma_th"][0])
    return _fallback_bench(frame, as_of, rs_n, ma_n)


def _breadth(rows: list[dict[str, Any]]) -> float:
    valid = [row for row in rows if row["industry_l1"] == _BROAD and _num(row["ma_th"]) is not None]
    if not valid:
        return 0.0
    above = 0
    for row in valid:
        price = _num(row["adj"])
        ma = _num(row["ma_th"])
        if price is not None and ma is not None and price > ma:
            above += 1
    return above / len(valid)


def _suspended(row: dict[str, Any]) -> bool:
    flag = row.get("is_suspended")
    return flag is True or flag == 1


def _pos_of(row: dict[str, Any]) -> float | None:
    high = _num(row["don_high"])
    low = _num(row["don_low"])
    price = _num(row["adj"])
    if high is None or low is None or price is None:
        return None
    span = high - low
    if span <= 1e-8:
        return None
    pos = (price - low) / span
    return pos if math.isfinite(pos) else None


def _rs_of(row: dict[str, Any], bench: float | None, bench_lag: float | None) -> tuple[float | None, float | None]:
    price = _num(row["adj"])
    lagged = _num(row["adj_lag"])
    if (
        price is None
        or lagged is None
        or bench is None
        or bench_lag is None
        or price <= 0.0
        or lagged <= 0.0
        or bench <= 0.0
        or bench_lag <= 0.0
    ):
        return None, None
    rs_mom = (price / lagged) / (bench / bench_lag) - 1.0
    rs_level = price / bench
    if not math.isfinite(rs_mom):
        rs_mom = None
    if not math.isfinite(rs_level):
        rs_level = None
    return rs_mom, rs_level


def _eligible_bonds(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bonds: list[dict[str, Any]] = []
    for row in rows:
        if row["industry_l1"] != _BOND or _suspended(row):
            continue
        name = row.get("name") or ""
        if "科创债" in name:
            continue
        nobs = _num(row.get("nobs"))
        amt20 = _num(row.get("amt20"))
        vol = _num(row.get("vol20"))
        if nobs is None or nobs < BOND_MIN_OBS:
            continue
        if amt20 is None or amt20 < BOND_AMT_MIN:
            continue
        if vol is None or vol < 0.0:
            continue
        bonds.append(row)
    bonds.sort(key=lambda row: (float(row["vol20"]), -float(row["amt20"]), str(row["symbol"])))
    return bonds


def _pick_bond(
    bonds: list[dict[str, Any]], current_weights: dict[str, float] | None
) -> dict[str, Any] | None:
    if not bonds:
        return None
    if not current_weights:
        return bonds[0]
    held: list[dict[str, Any]] = []
    for row in bonds:
        weight = _num(current_weights.get(str(row["symbol"])))
        if weight is not None and weight > STICK_FLOOR:
            held.append(row)
    if not held:
        return bonds[0]
    held.sort(
        key=lambda row: (
            -float(current_weights.get(str(row["symbol"]), 0.0)),
            float(row["vol20"]),
            str(row["symbol"]),
        )
    )
    return held[0]


def _sector_candidates(
    rows: list[dict[str, Any]],
    *,
    bench: float | None,
    bench_lag: float | None,
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    use_volume = _flag(params, "use_volume", True)
    use_donchian = _flag(params, "use_donchian", True)
    use_anti = _flag(params, "use_anti_chase", True)
    use_rs = _flag(params, "use_rs_rank", True)
    pos_min = _pos_param(params, "pos_min", POS_MIN)
    chosen: list[dict[str, Any]] = []
    for row in rows:
        if row["industry_l1"] != _SECTOR or row["symbol"] == BENCH or _suspended(row):
            continue
        name = row.get("name") or ""
        if "指数" in name:
            continue
        amt20 = _num(row.get("amt20"))
        if amt20 is None or amt20 < LIQ_MIN:
            continue
        rs_mom, rs_level = _rs_of(row, bench, bench_lag)
        pos = _pos_of(row)
        amt5 = _num(row.get("amt5"))
        surge = amt5 / amt20 if amt5 is not None and amt20 > 0.0 else None
        if surge is not None and not math.isfinite(surge):
            surge = None
        ext_ma = _num(row.get("ma_ext"))
        price = _num(row.get("adj"))
        extension = price / ext_ma if price is not None and ext_ma is not None and ext_ma > 0.0 else None
        if extension is not None and not math.isfinite(extension):
            extension = None
        day_gain = _num(row.get("day_gain"))
        if use_anti:
            if extension is None or extension > EXT_CAP:
                continue
            if day_gain is None or day_gain >= GAIN_CAP:
                continue
        if use_volume and (surge is None or surge <= VOL_SURGE_MIN):
            continue
        if use_donchian and (pos is None or pos < pos_min):
            continue
        rank_key = rs_mom if use_rs else pos
        if rank_key is None:
            continue
        if use_rs and rs_mom is None:
            continue
        payload = dict(row)
        payload["rs_mom"] = rs_mom
        payload["rs_level"] = rs_level
        payload["pos"] = pos
        payload["surge"] = surge
        payload["extension"] = extension
        payload["day_gain_v"] = day_gain
        payload["rank_key"] = rank_key
        chosen.append(payload)
    chosen.sort(key=lambda row: (-float(row["rank_key"]), str(row["symbol"])))
    return chosen


def _allocate(
    hist: pl.DataFrame,
    as_of_date: Any,
    current_weights: dict[str, float] | None,
    params: dict[str, Any],
) -> list[TargetAllocation]:
    if hist.is_empty():
        return []
    rs_n = _int_param(params, "rs_lookback", 10, 2)
    don_n = _int_param(params, "donchian_window", 40, 2)
    ma_n = _int_param(params, "ma_window", 40, 2)
    top_k = _int_param(params, "top_k", 3, 1)
    budget_on = _unit_param(params, "equity_budget", 0.75)
    stop = _pos_param(params, "stop_loss_pct", 0.08)
    guard = _pos_param(params, "limit_guard_pct", 0.045)
    lookback = max(rs_n + 1, don_n, ma_n, EXT_MA, AMT_SLOW, VOL_WIN + 1)
    frame = _prepare(hist, lookback)
    if frame.is_empty():
        return []
    as_of = _as_date(as_of_date)
    feat = _features(frame, rs_n, don_n, ma_n)
    snap = feat.filter(pl.col("trade_date") == as_of)
    if snap.is_empty():
        return []
    rows = list(snap.iter_rows(named=True))
    bench, bench_lag, bench_ma = _bench_point(snap, frame, as_of, rs_n, ma_n)
    breadth = _breadth(rows)
    bench_above = (
        bench is not None and bench_ma is not None and bench > bench_ma
    )
    use_throttle = _flag(params, "use_throttle", True)
    use_breadth = _flag(params, "use_breadth", True)
    if use_throttle:
        risk_on = bench_above and (breadth >= BREADTH_MIN if use_breadth else True)
    else:
        risk_on = True
    budget = budget_on if risk_on else EQUITY_OFF
    candidates = _sector_candidates(rows, bench=bench, bench_lag=bench_lag, params=params)
    picked = candidates[:top_k] if budget > 0.0 else []
    regime = _indicators(
        [
            ("breadth", breadth),
            ("bench_above_ma", 1.0 if bench_above else 0.0),
            ("risk_on", 1.0 if risk_on else 0.0),
        ]
    )
    targets: list[TargetAllocation] = []
    equity = 0.0
    if picked:
        n = len(picked)
        slot = budget / n
        for index, row in enumerate(picked):
            weight = budget - slot * (n - 1) if index == n - 1 else slot
            if weight <= 1e-12:
                continue
            equity += weight
            score = _num(row["rs_mom"])
            if score is None:
                score = _num(row["rank_key"]) or 0.0
            targets.append(
                TargetAllocation(
                    symbol=str(row["symbol"]),
                    target_weight=weight,
                    asset_type="ETF",
                    score=score,
                    limit_guard_pct=guard,
                    stop_loss_pct=stop,
                    indicators=_indicators(
                        [
                            ("rs_mom", row["rs_mom"]),
                            ("rs_level", row["rs_level"]),
                            ("donchian_pos", row["pos"]),
                            ("vol_surge", row["surge"]),
                            ("extension", row["extension"]),
                            ("day_gain", row["day_gain_v"]),
                            ("breadth", regime.get("breadth")),
                            ("bench_above_ma", regime.get("bench_above_ma")),
                            ("risk_on", regime.get("risk_on")),
                        ]
                    ),
                    rationale=(
                        f"研究信号：相对强弱动量 {score:.4f} 突破入选，"
                        f"目标权重 {weight:.2%}。回测规则，非投资建议。"
                    ),
                )
            )
    if not _flag(params, "use_bond", True):
        return targets
    bond = _pick_bond(_eligible_bonds(rows), current_weights)
    if bond is None:
        return targets
    bond_w = max(0.0, 1.0 - equity)
    used = sum(item.target_weight for item in targets)
    bond_w = min(bond_w, max(0.0, 1.0 - used))
    if bond_w <= 1e-12:
        return targets
    vol = float(bond["vol20"])
    targets.append(
        TargetAllocation(
            symbol=str(bond["symbol"]),
            target_weight=bond_w,
            asset_type="ETF",
            score=-vol,
            limit_guard_pct=guard,
            stop_loss_pct=None,
            indicators=_indicators(
                [
                    ("bond_vol", vol),
                    ("breadth", regime.get("breadth")),
                    ("bench_above_ma", regime.get("bench_above_ma")),
                    ("risk_on", regime.get("risk_on")),
                ]
            ),
            rationale=(
                f"研究信号：余仓配置低波动债券 {bond['symbol']}，"
                f"权重 {bond_w:.2%}。回测规则，非投资建议。"
            ),
        )
    )
    return targets


class SectorEtfRsBreakoutStrategy(CausalStrategy):
    """Relative-strength breakout on liquid CN sector ETFs, with a bond ballast."""

    strategy_id = "strat_04_etf_rs_break"
    name = "行业ETF相对强弱突破"
    family = "fam_etf_rs_breakout"
    description = (
        "行业ETF相对强弱动量突破，叠加放量、防追高与宽基趋势节流，"
        "余仓配置流动性债券ETF。研究信号，非投资建议。"
    )
    universe_id = "CN_ETF"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = """
相对强弱动量 rs_mom = (P_t/P_{t-N}) / (B_t/B_{t-N}) - 1，P 与 B 均为复权价，B 默认 510300
唐奇安位置 pos_N = (P - low_N) / (high_N - low_N)，高低点取复权收盘
放量比 = 5日成交额均值 / 20日成交额均值 > 1.05
防追高：P / MA20 <= 1.12 且当日涨幅 < 6.5%（涨幅用未复权 close/pre_close）
节流：510300 在自身 MA 之上，且宽基 ETF 中收盘高于自身 MA 的比例 >= 0.45
""".strip()
    execution_rules = """
信号在 T 日收盘生成，T+1 开盘执行；调仓步长固定为 5 个交易日（不进入可扰动参数）
入选行业 ETF 等权分享权益预算，止损为止损价相对建仓成交价的固定比例，只挂在行业袖套
风险关闭时权益预算为 0，行业仓退出，余仓转入债券或现金
债券袖套不挂止损；若当前持仓里仍有合格债券则保持该只，否则选 20 日波动最低者
""".strip()
    math_derivation = (
        "RS_t = P_etf / P_510300 不可横截面比较；可比较的是 "
        "rs_mom = RS_t/RS_{t-N}-1 = (P_t/P_{t-N})/(B_t/B_{t-N})-1。"
        "放量用均值比，因为 sum_5/sum_20 = (mean_5/mean_20)/4，"
        "5 日成交额之和落在 20 日之内时不可能大于 1。"
        "pos_N 用复权收盘的滚动高点和低点。广度是 ETF_BROAD 里 MA 有限且 P>MA 的比例。"
        "引擎止损是 entry*(1-stop)，entry 含 8bp 滑点，不是高水位移动止损。"
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "rs_lookback": 10,
            "donchian_window": 40,
            "ma_window": 40,
            "top_k": 3,
            "equity_budget": 0.75,
            "stop_loss_pct": 0.08,
            "limit_guard_pct": 0.045,
            "use_breadth": True,
            "use_volume": True,
            "use_donchian": True,
            "use_throttle": True,
            "use_anti_chase": True,
            "use_rs_rank": True,
            "use_bond": True,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        return idx % CADENCE_DAYS == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        return _allocate(hist, as_of_date, current_weights, self.params)
