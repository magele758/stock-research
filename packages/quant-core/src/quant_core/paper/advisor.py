"""V5.0 Action Advisor ("今日买什么 · 建仓与调仓决策卡引擎").

Synthesizes the live causal ``PaperLedger`` (active audited strategies, current
positions, and next-session signals) together with causal ``QuantLake`` bars
(``trade_date <= as_of_date``) into an actionable ``ActionAdvisorResponse``.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

import polars as pl

from quant_core.paper.ledger import PaperLedger
from quant_core.schemas import (
    ActionAdvisorResponse,
    ConsensusAllocationItem,
    MarketRegimeWeather,
    PaperDailySignalItem,
    PaperPositionRecord,
    PaperStrategyOverview,
)

_LOT_SIZE = 100
_ADV_WINDOW = 20
_TREND_WINDOW = 60
_ETF_LIMIT_GUARD_MULT = 1.025
_STOCK_LIMIT_GUARD_MULT = 1.035
_EQUITY_STOP_LOSS_MULT = 0.92
_RAW_CNY_ADV_HEURISTIC = 1_000_000.0

# Explicit bond / money-market ETF codes (6-digit prefix / base code).
# Convertible bond ETFs (e.g. 511380/511180) are intentionally excluded.
_BOND_MONEY_BASE_CODES: frozenset[str] = frozenset(
    {
        "511360",  # 短融ETF
        "511010",  # 国债ETF
        "511020",  # 活跃国债ETF
        "511030",  # 公司债ETF
        "511060",  # 5年地方债ETF
        "511090",  # 30年国债ETF
        "511100",  # 基准国债ETF
        "511130",  # 30年国债ETF
        "511220",  # 城投债ETF
        "511260",  # 十年国债ETF
        "511270",  # 10年地方债ETF
        "511520",  # 政金债券ETF
        "511880",  # 银华日利
        "511990",  # 华宝添益
        "159649",  # 国开债ETF
        "159650",  # 国开ETF
        "159651",  # 国开债券ETF
        "159816",  # 0-4地债ETF
    }
)

# Safe-haven low-vol dividend and physical gold ETF base codes for DEFENSIVE_CORE bucket.
_DEFENSIVE_DIV_GOLD_BASE_CODES: frozenset[str] = frozenset(
    {
        "512890",  # 红利低波ETF
        "515450",  # 红利低波50ETF
        "510880",  # 红利ETF
        "515080",  # 中证红利ETF
        "515180",  # 红利ETF易方达
        "563020",  # 红利低波ETF易方达
        "518880",  # 黄金ETF
        "518800",  # 黄金基金ETF
        "159934",  # 黄金ETF易方达
        "159937",  # 黄金ETF基金
    }
)

_BOND_NAME_TOKENS: tuple[str, ...] = (
    "短融",
    "国债",
    "政金债",
    "国开债",
    "国开ETF",
    "地债",
    "地方债",
    "城投债",
    "信用债",
    "公司债",
    "科创债",
    "货币",
    "银华日利",
    "华宝添益",
    "添益",
    "日利",
)

_ETF_CODE_PREFIXES: tuple[str, ...] = ("51", "56", "58", "159", "551", "501", "502")


@dataclass(frozen=True)
class _SymbolBarStats:
    symbol: str
    name: str
    board: str
    industry_l1: str
    ref_close: float
    adv_20d_mn: float
    mom_20d_pct: float | None
    vol_20d_ann_pct: float | None
    buyability_pct: float


def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _next_weekday(day: date) -> date:
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def _base_code(symbol: str) -> str:
    return symbol.strip().upper().split(".", 1)[0]


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def _infer_asset_type(
    symbol: str,
    hint: str | None = None,
    board: str = "",
    industry_l1: str = "",
) -> Literal["ETF", "STOCK"]:
    if hint in {"ETF", "STOCK"}:
        return hint  # type: ignore[return-value]
    board_u = board.strip().upper()
    if board_u in {"ETF", "ETF_20"}:
        return "ETF"
    if industry_l1.strip().upper().startswith("ETF_"):
        return "ETF"
    code = _base_code(symbol)
    if code.startswith(_ETF_CODE_PREFIXES):
        return "ETF"
    return "STOCK"


def _is_bond_or_money_etf(
    symbol: str,
    name: str = "",
    asset_type: str = "",
    industry_l1: str = "",
) -> bool:
    code = _base_code(symbol)
    if code in _BOND_MONEY_BASE_CODES:
        return True
    ind = industry_l1.strip().upper()
    if ind == "ETF_BOND":
        return True
    # SH bond/money ETFs live under 511* (excluding convertible bond 511380/511180) and 551* (科创债ETF).
    if code.startswith("551"):
        return True
    if code.startswith("511") and "转债" not in (name or "") and code not in {"511380", "511180"}:
        return True
    return bool(asset_type == "ETF" and name and "转债" not in name and any(tok in name for tok in _BOND_NAME_TOKENS))


def _is_defensive_core_etf(
    symbol: str,
    name: str = "",
    asset_type: str = "",
    industry_l1: str = "",
) -> bool:
    if _is_bond_or_money_etf(symbol, name, asset_type, industry_l1):
        return True
    code = _base_code(symbol)
    if code in _DEFENSIVE_DIV_GOLD_BASE_CODES:
        return True
    ind = industry_l1.strip().upper()
    if ind == "ETF_DIVIDEND":
        return True
    if asset_type == "ETF" and name:
        if "红利" in name:
            return True
        if "黄金" in name and "黄金股" not in name:
            return True
    return False


def _trade_date_expr(frame: pl.DataFrame) -> pl.Expr:
    dtype = frame.schema.get("trade_date")
    if dtype in (pl.String, pl.Utf8):
        return pl.col("trade_date").str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False)
    return pl.col("trade_date").cast(pl.Date)


def _prepare_causal_bars(bars: pl.DataFrame, as_of_date: date) -> pl.DataFrame:
    """Strictly filter bars to ``trade_date <= as_of_date`` and attach ``adj_close``."""
    if bars is None or bars.is_empty():
        return pl.DataFrame()
    if "symbol" not in bars.columns or "trade_date" not in bars.columns or "close" not in bars.columns:
        return pl.DataFrame()

    frame = (
        bars.with_columns(
            pl.col("symbol").cast(pl.String),
            _trade_date_expr(bars).alias("trade_date"),
            pl.col("close").cast(pl.Float64),
        )
        .filter(pl.col("trade_date").is_not_null() & (pl.col("trade_date") <= as_of_date))
        .sort(["symbol", "trade_date"])
        .unique(subset=["symbol", "trade_date"], keep="last", maintain_order=True)
    )
    if frame.is_empty():
        return frame

    if "adj_close" in frame.columns:
        adj_expr = (
            pl.when(pl.col("adj_close").cast(pl.Float64).is_finite() & (pl.col("adj_close").cast(pl.Float64) > 0))
            .then(pl.col("adj_close").cast(pl.Float64))
            .otherwise(pl.col("close"))
        )
    elif "adj_factor" in frame.columns:
        factor = (
            pl.when(pl.col("adj_factor").cast(pl.Float64).is_finite() & (pl.col("adj_factor").cast(pl.Float64) > 0))
            .then(pl.col("adj_factor").cast(pl.Float64))
            .otherwise(1.0)
        )
        adj_expr = pl.col("close") * factor
    else:
        adj_expr = pl.col("close")

    return frame.with_columns(adj_expr.alias("adj_close"))


def _compute_csi300_trend_60d(causal_bars: pl.DataFrame) -> tuple[float, str]:
    """Compute causal 60D return of 510300.SH, falling back to broad equal-weight market."""
    if causal_bars.is_empty():
        return 0.0, "沪深300(无行情)"

    for candidate in ("510300.SH", "510300"):
        sub = causal_bars.filter(
            (pl.col("symbol") == candidate) & pl.col("adj_close").is_finite() & (pl.col("adj_close") > 0)
        ).sort("trade_date")
        if sub.height >= 2:
            prices = sub.get_column("adj_close").to_list()
            base_px = prices[-1 - _TREND_WINDOW] if len(prices) > _TREND_WINDOW else prices[0]
            if base_px > 0:
                ret_pct = (prices[-1] / base_px - 1.0) * 100.0
                return round(ret_pct, 2), f"沪深300({candidate})"

    # Fallback: equal-weight daily return compounded over up to 60 trading sessions.
    pool = causal_bars.filter(pl.col("adj_close").is_finite() & (pl.col("adj_close") > 0))
    if "market" in pool.columns:
        cn_only = pool.filter(~pl.col("market").cast(pl.String).str.to_uppercase().str.starts_with("US"))
        if not cn_only.is_empty():
            pool = cn_only
    if "industry_l1" in pool.columns:
        non_bond = pool.filter(pl.col("industry_l1").cast(pl.String).fill_null("") != "ETF_BOND")
        if not non_bond.is_empty():
            pool = non_bond

    non_bond_codes = pool.filter(
        ~pl.col("symbol").str.slice(0, 3).is_in(["511", "551"])
    )
    if not non_bond_codes.is_empty():
        pool = non_bond_codes

    daily = (
        pool.sort(["symbol", "trade_date"])
        .with_columns((pl.col("adj_close") / pl.col("adj_close").shift(1).over("symbol") - 1.0).alias("_ret"))
        .filter(pl.col("_ret").is_finite() & (pl.col("_ret") > -0.35) & (pl.col("_ret") < 0.35))
        .group_by("trade_date")
        .agg(pl.col("_ret").mean().alias("_mkt_ret"))
        .sort("trade_date")
        .tail(_TREND_WINDOW)
    )
    if daily.is_empty():
        return 0.0, "全市场等权基准"

    level = 1.0
    for r in daily.get_column("_mkt_ret").to_list():
        level *= 1.0 + _safe_float(r, 0.0)
    return round((level - 1.0) * 100.0, 2), "全市场等权基准"


def _compute_breadth_above_ma60(causal_bars: pl.DataFrame) -> tuple[float, int, int]:
    """Compute percentage of active CN stocks with ``adj_close > SMA_60``."""
    if causal_bars.is_empty():
        return 50.0, 0, 0

    pool = causal_bars.filter(pl.col("adj_close").is_finite() & (pl.col("adj_close") > 0))
    if pool.is_empty():
        return 50.0, 0, 0

    if "market" in pool.columns:
        cn_only = pool.filter(~pl.col("market").cast(pl.String).str.to_uppercase().str.starts_with("US"))
        if not cn_only.is_empty():
            pool = cn_only

    # Prefer CN stocks (exclude ETFs); fall back to non-bond ETFs if panel has only ETFs.
    stocks = pool
    if "board" in stocks.columns:
        stocks = stocks.filter(~pl.col("board").cast(pl.String).str.to_uppercase().is_in(["ETF", "ETF_20"]))
    if "industry_l1" in stocks.columns:
        stocks = stocks.filter(~pl.col("industry_l1").cast(pl.String).fill_null("").str.to_uppercase().str.starts_with("ETF_"))
    stocks = stocks.filter(
        ~(
            pl.col("symbol").str.slice(0, 2).is_in(["51", "56", "58"])
            | pl.col("symbol").str.slice(0, 3).is_in(["159", "551", "501", "502"])
        )
    )

    if stocks.is_empty():
        # ETF-only panel fallback: exclude bond ETFs so breadth remains informative.
        stocks = pool
        if "industry_l1" in stocks.columns:
            non_bond = stocks.filter(pl.col("industry_l1").cast(pl.String).fill_null("") != "ETF_BOND")
            if not non_bond.is_empty():
                stocks = non_bond
        non_511 = stocks.filter(~pl.col("symbol").str.slice(0, 3).is_in(["511", "551"]))
        if not non_511.is_empty():
            stocks = non_511

    if stocks.is_empty():
        return 50.0, 0, 0

    counts = stocks.group_by("symbol").len()
    max_hist = int(counts.get_column("len").max() or 0)
    if max_hist < 2:
        return 50.0, 0, 0

    min_samples = 20 if max_hist >= 20 else max(2, max_hist // 2)
    with_ma = stocks.sort(["symbol", "trade_date"]).with_columns(
        pl.col("adj_close").rolling_mean(window_size=_TREND_WINDOW, min_samples=min_samples).over("symbol").alias("_sma60")
    )

    last_date = with_ma.select(pl.col("trade_date").max()).item()
    latest = with_ma.filter(pl.col("trade_date") == last_date)
    if "is_suspended" in latest.columns:
        latest = latest.filter(~pl.col("is_suspended").cast(pl.Boolean).fill_null(False))
    if "volume_shares" in latest.columns:
        has_vol = latest.filter(pl.col("volume_shares").cast(pl.Float64).fill_null(0.0) > 0)
        if not has_vol.is_empty():
            latest = has_vol

    eligible = latest.filter(pl.col("_sma60").is_finite() & (pl.col("_sma60") > 0))
    total = eligible.height
    if total == 0:
        return 50.0, 0, 0

    above = eligible.filter(pl.col("adj_close") > pl.col("_sma60")).height
    return round(above / total * 100.0, 2), above, total


def _extract_symbol_metrics(causal_bars: pl.DataFrame, symbols: set[str]) -> dict[str, _SymbolBarStats]:
    """Compute causal per-symbol metrics (ref_close, ADV in million CNY, 20D trend/vol, buyability)."""
    if causal_bars.is_empty() or not symbols:
        return {}

    sub = causal_bars.filter(pl.col("symbol").is_in(sorted(symbols))).sort(["symbol", "trade_date"])
    if sub.is_empty():
        return {}

    keep_cols = ["symbol", "trade_date", "close", "adj_close"]
    for opt in ("name", "board", "industry_l1", "amount_ccy", "volume_shares", "up_limit", "is_suspended"):
        if opt in sub.columns:
            keep_cols.append(opt)
    sub = sub.select(keep_cols).group_by("symbol", maintain_order=True).tail(_ADV_WINDOW + 5)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in sub.iter_rows(named=True):
        grouped.setdefault(str(row["symbol"]), []).append(row)

    out: dict[str, _SymbolBarStats] = {}
    for sym, rows in grouped.items():
        if not rows:
            continue
        last = rows[-1]
        ref_close = _safe_float(last.get("close"), 0.0)
        name = str(last.get("name") or sym)
        board = str(last.get("board") or "")
        industry_l1 = str(last.get("industry_l1") or "")

        # 20D average daily turnover in million CNY.
        adv_rows = rows[-_ADV_WINDOW:]
        amts: list[float] = []
        for r in adv_rows:
            amt = _safe_float(r.get("amount_ccy"), 0.0)
            if amt <= 0:
                vol = _safe_float(r.get("volume_shares"), 0.0)
                px = _safe_float(r.get("close"), 0.0)
                if vol > 0 and px > 0:
                    amt = vol * px
            amts.append(max(0.0, amt))
        adv_20d_mn = round((sum(amts) / len(amts)) / 1_000_000.0, 2) if amts else 0.0

        # 20D momentum and annualized volatility on adjusted close.
        adj_series = [_safe_float(r.get("adj_close"), 0.0) for r in rows if _safe_float(r.get("adj_close"), 0.0) > 0]
        mom_20d_pct: float | None = None
        if len(adj_series) >= _ADV_WINDOW + 1 and adj_series[-1 - _ADV_WINDOW] > 0:
            mom_20d_pct = round((adj_series[-1] / adj_series[-1 - _ADV_WINDOW] - 1.0) * 100.0, 2)

        vol_20d_ann_pct: float | None = None
        vol_tail = adj_series[-(_ADV_WINDOW + 1) :]
        if len(vol_tail) >= 6:
            rets = [vol_tail[i] / vol_tail[i - 1] - 1.0 for i in range(1, len(vol_tail)) if vol_tail[i - 1] > 0]
            if len(rets) >= 5:
                vol_20d_ann_pct = round(statistics.stdev(rets) * math.sqrt(252.0) * 100.0, 2)

        # Buyability check on latest causal bar.
        is_sus = bool(last.get("is_suspended")) if last.get("is_suspended") is not None else False
        vol_last = _safe_float(last.get("volume_shares"), -1.0)
        up_limit = _safe_float(last.get("up_limit"), 0.0)
        if (
            is_sus
            or ref_close <= 0
            or (vol_last >= 0 and vol_last == 0)
            or (up_limit > 0 and ref_close >= up_limit * 0.998)
        ):
            buyability = 0.0
        elif 0 < adv_20d_mn < 5.0:
            buyability = 70.0
        elif 0 < adv_20d_mn < 20.0:
            buyability = 85.0
        else:
            buyability = 99.0

        out[sym] = _SymbolBarStats(
            symbol=sym,
            name=name,
            board=board,
            industry_l1=industry_l1,
            ref_close=ref_close,
            adv_20d_mn=adv_20d_mn,
            mom_20d_pct=mom_20d_pct,
            vol_20d_ann_pct=vol_20d_ann_pct,
            buyability_pct=buyability,
        )
    return out


def _classify_weather(
    *,
    as_of_date: date,
    csi300_trend_60d_pct: float,
    benchmark_label: str,
    breadth_above_ma60_pct: float,
    breadth_above: int,
    breadth_total: int,
    defensive_allocation_pct: float,
    active_strategy_count: int,
) -> MarketRegimeWeather:
    """Map causal market trend, breadth, and strategy defensive posture to MarketRegimeWeather."""
    has_strategies = active_strategy_count > 0

    if (
        (csi300_trend_60d_pct <= -12.0 and breadth_above_ma60_pct < 28.0)
        or breadth_above_ma60_pct < 20.0
        or csi300_trend_60d_pct <= -18.0
        or (has_strategies and defensive_allocation_pct >= 75.0 and breadth_above_ma60_pct < 35.0 and csi300_trend_60d_pct < -5.0)
    ):
        regime: Literal["RISK_ON", "NEUTRAL", "DEFENSIVE", "STRESS"] = "STRESS"
    elif (
        csi300_trend_60d_pct <= -3.0
        or breadth_above_ma60_pct < 42.0
        or (has_strategies and defensive_allocation_pct >= 45.0)
    ):
        regime = "DEFENSIVE"
    elif (
        (csi300_trend_60d_pct >= 5.0 and breadth_above_ma60_pct >= 58.0 and (not has_strategies or defensive_allocation_pct < 30.0))
        or (csi300_trend_60d_pct >= 3.0 and breadth_above_ma60_pct >= 65.0 and (not has_strategies or defensive_allocation_pct < 35.0))
    ):
        regime = "RISK_ON"
    else:
        regime = "NEUTRAL"

    trend_score = _clamp(50.0 + csi300_trend_60d_pct * 3.0, 0.0, 100.0)
    breadth_score = _clamp(breadth_above_ma60_pct, 0.0, 100.0)
    if has_strategies:
        consensus_risk = _clamp(100.0 - defensive_allocation_pct, 0.0, 100.0)
        raw_budget = 0.35 * trend_score + 0.35 * breadth_score + 0.30 * consensus_risk
    else:
        raw_budget = 0.50 * trend_score + 0.50 * breadth_score

    band = {
        "STRESS": (10.0, 25.0),
        "DEFENSIVE": (30.0, 55.0),
        "NEUTRAL": (55.0, 75.0),
        "RISK_ON": (75.0, 95.0),
    }[regime]
    risk_budget_pct = round(_clamp(raw_budget, band[0], band[1]), 1)

    if regime == "STRESS":
        headline = "高压避险：A股宽基深度走弱且宽度极低，策略共识以现金及短融/国债ETF防守为主"
    elif regime == "DEFENSIVE":
        headline = "防御模式：A股宽基偏弱，策略共识以短融/红利低波防守为主"
    elif regime == "RISK_ON":
        headline = "进攻模式：A股宽基趋势与均线宽度共振走强，可按策略共识积极布局核心多头"
    else:
        headline = "震荡均衡：市场多空分歧，建议以核心共识均衡配置并严守限价与止损纪律"

    breadth_detail = (
        f"A股站上60日均线宽度{breadth_above_ma60_pct:.1f}%（{breadth_above}/{breadth_total}只）"
        if breadth_total > 0
        else f"市场60日均线宽度默认参考{breadth_above_ma60_pct:.1f}%（样本不足）"
    )
    if has_strategies:
        strategy_detail = f"{active_strategy_count}个在运行策略当前合计{defensive_allocation_pct:.1f}%仓位配置于现金及债券/短融ETF"
    else:
        strategy_detail = "当前模拟盘暂无在运行策略"

    rationale = (
        f"{benchmark_label}近60日涨跌幅{csi300_trend_60d_pct:+.2f}%，"
        f"{breadth_detail}，{strategy_detail}；"
        f"综合判定为{regime}环境，建议权益风险预算控制在{risk_budget_pct:.1f}%左右。"
    )

    return MarketRegimeWeather(
        as_of_date=as_of_date,
        regime_label=regime,
        risk_budget_pct=risk_budget_pct,
        csi300_trend_60d_pct=round(csi300_trend_60d_pct, 2),
        breadth_above_ma60_pct=round(breadth_above_ma60_pct, 2),
        defensive_allocation_pct=round(defensive_allocation_pct, 2),
        headline=headline,
        rationale=rationale,
    )


def _load_active_positions(
    ledger: PaperLedger,
    active_overviews: list[PaperStrategyOverview],
    as_of_date: date,
) -> dict[str, list[PaperPositionRecord]]:
    """Load current open positions per active strategy causally as of ``as_of_date``."""
    active_ids = {ov.spec.strategy_id for ov in active_overviews}
    by_strat: dict[str, list[PaperPositionRecord]] = {sid: [] for sid in active_ids}
    if not active_ids:
        return by_strat

    # Fast indexed lookup directly against SQLite paper_positions (avoids re-bundling all orders/signals).
    if hasattr(ledger, "_connect"):
        with ledger._connect() as conn:
            for ov in active_overviews:
                sid = ov.spec.strategy_id
                pos_date = min(ov.as_of_date, as_of_date).isoformat()
                rows = conn.execute(
                    "SELECT pos_json FROM paper_positions WHERE strategy_id=? AND as_of_date=? ORDER BY symbol",
                    (sid, pos_date),
                ).fetchall()
                for row in rows:
                    rec = PaperPositionRecord.model_validate_json(row["pos_json"])
                    if rec.shares > 0:
                        by_strat[sid].append(rec)
        return by_strat

    if hasattr(ledger, "_bundle"):
        bundle = ledger._bundle(as_of_date)
        for pos in bundle.get("positions") or []:
            if pos.strategy_id in active_ids and pos.shares > 0:
                by_strat[pos.strategy_id].append(pos)
        return by_strat

    if hasattr(ledger, "get_strategy_detail"):
        for sid in sorted(active_ids):
            try:
                detail = ledger.get_strategy_detail(sid)
            except KeyError:
                continue
            for pos in detail.positions:
                if pos.as_of_date <= as_of_date and pos.shares > 0:
                    by_strat[sid].append(pos)
    return by_strat


def _resolve_adv_20d_mn(symbol: str, stats_map: dict[str, _SymbolBarStats], raw_signal_adv: float = 0.0) -> float:
    """Return 20D average daily turnover strictly in million CNY."""
    stats = stats_map.get(symbol)
    if stats is not None and stats.adv_20d_mn > 0:
        return stats.adv_20d_mn
    val = _safe_float(raw_signal_adv, 0.0)
    if val <= 0:
        return 0.0
    # PaperTradingEngine historically wrote raw CNY amount_ccy into adv_20d_mn.
    if val > _RAW_CNY_ADV_HEURISTIC:
        return round(val / 1_000_000.0, 2)
    return round(val, 2)


def _normalize_signal_item(sig: PaperDailySignalItem, stats_map: dict[str, _SymbolBarStats]) -> PaperDailySignalItem:
    adv_mn = _resolve_adv_20d_mn(sig.symbol, stats_map, sig.adv_20d_mn)
    stats = stats_map.get(sig.symbol)
    updates: dict[str, Any] = {"adv_20d_mn": adv_mn}
    if sig.ref_close <= 0 and stats is not None and stats.ref_close > 0:
        updates["ref_close"] = stats.ref_close
    return sig.model_copy(update=updates)


def _build_plain_rationale(
    *,
    action_bucket: Literal["CORE_BUY", "DEFENSIVE_CORE", "TACTICAL_BUY", "WATCH"],
    is_bond: bool,
    supporting_strategies: list[str],
    stats: _SymbolBarStats | None,
    adv_20d_mn: float,
    limit_guard_price: float | None,
    stop_loss_price: float | None,
    expected_buyability_pct: float,
    suggested_shares: int,
    budget_cny: float,
) -> str:
    votes = len(supporting_strategies)
    shown = "、".join(supporting_strategies[:3])
    if votes > 3:
        shown = f"{shown}等{votes}个策略"

    if is_bond:
        role = "短融/债基低波底仓（现金替代与回撤缓冲）"
    elif action_bucket == "DEFENSIVE_CORE":
        role = "红利低波/避险防御核心"
    elif action_bucket == "CORE_BUY":
        role = "多策略共识核心配置" if votes >= 2 else "高权重核心多头"
    elif action_bucket == "TACTICAL_BUY":
        role = "战术弹性配置"
    else:
        role = "分散卫星观察仓"

    parts: list[str] = [f"获{votes}个策略共识（{shown}），定位{role}"]

    metrics: list[str] = []
    if stats is not None and stats.mom_20d_pct is not None:
        metrics.append(f"近20日涨跌{stats.mom_20d_pct:+.1f}%")
    if stats is not None and stats.vol_20d_ann_pct is not None:
        metrics.append(f"20日年化波动{stats.vol_20d_ann_pct:.1f}%")
    if adv_20d_mn > 0:
        metrics.append(f"日均成交{adv_20d_mn:.1f}百万元")
    if metrics:
        parts.append("，".join(metrics))

    guards: list[str] = []
    if limit_guard_price is not None and limit_guard_price > 0:
        guards.append(f"次日限价保护{limit_guard_price:.3f}元")
    if stop_loss_price is not None and stop_loss_price > 0:
        guards.append(f"参考止损{stop_loss_price:.3f}元")
    if guards:
        parts.append("；".join(guards))

    if expected_buyability_pct <= 10.0:
        parts.append("注意接近涨停或停牌，次日可买性低")
    if budget_cny > 0 and suggested_shares == 0:
        parts.append("当前预算下不足1手(100股)，建议作观察或归并至核心ETF")

    return "；".join(parts) + "。"


def _build_risk_warnings(
    *,
    weather: MarketRegimeWeather,
    fresh_allocations: list[ConsensusAllocationItem],
    stats_map: dict[str, _SymbolBarStats],
    active_strategy_count: int,
    budget_cny: float,
) -> list[str]:
    warnings: list[str] = [
        "研究与模拟参考，非投资建议：本决策卡由历史因果模型与模拟盘持仓共识合成，不构成实盘投资承诺，请结合自身风险承受能力审慎决策。",
        "T+1与限价防追高纪律：A股股票及多数场内ETF实行T+1交收，次日开盘价若高于限价保护价(limit_guard_price)或触发一字涨停，应放弃追单并严守止损位。",
    ]

    if active_strategy_count == 0:
        warnings.append("空账本提示：当前模拟盘暂无在运行策略，暂无法生成多策略共识配置，建议保持现金观望并先完成策略审计入库。")
        return warnings

    if weather.regime_label == "STRESS":
        warnings.append(
            f"高压避险警示：当前宽基60日趋势({weather.csi300_trend_60d_pct:+.1f}%)与均线宽度({weather.breadth_above_ma60_pct:.1f}%)偏弱，"
            f"在运行策略已有{weather.defensive_allocation_pct:.1f}%资金配置于现金及债券/短融ETF，请严控权益敞口切勿逆势重仓。"
        )
    elif weather.regime_label == "DEFENSIVE":
        warnings.append(
            f"防御态势提示：当前市场处于防御区间（宽基60日{weather.csi300_trend_60d_pct:+.1f}%，站上MA60宽度{weather.breadth_above_ma60_pct:.1f}%，"
            f"策略防守仓位{weather.defensive_allocation_pct:.1f}%），建议优先保留短融/现金缓冲并分批建仓。"
        )

    illiquid_names: list[str] = []
    low_buyable_names: list[str] = []
    high_vol_items: list[tuple[str, float]] = []
    zero_lot_count = 0

    for item in fresh_allocations:
        if 0 < item.adv_20d_mn < 50.0:
            illiquid_names.append(f"{item.name}({item.symbol}, 日均{item.adv_20d_mn:.1f}M)")
        if item.expected_buyability_pct < 90.0:
            low_buyable_names.append(f"{item.name}({item.symbol})")
        st = stats_map.get(item.symbol)
        if st is not None and st.vol_20d_ann_pct is not None and st.vol_20d_ann_pct >= 35.0:
            high_vol_items.append((f"{item.name}({item.symbol})", st.vol_20d_ann_pct))
        if budget_cny > 0 and item.suggested_shares == 0:
            zero_lot_count += 1

    if illiquid_names:
        sample = "、".join(illiquid_names[:4])
        warnings.append(f"低流动性提示：{sample} 近20日日均成交额不足50百万元，大额建仓需拆单并防范冲击成本。")

    if low_buyable_names:
        sample = "、".join(low_buyable_names[:4])
        warnings.append(f"可买性风险提示：{sample} 近期存在涨停、停牌或成交偏薄情况，次日开盘成交概率偏低。")

    if high_vol_items:
        high_vol_items.sort(key=lambda pair: -pair[1])
        sample = "、".join(name for name, _ in high_vol_items[:4])
        max_vol = high_vol_items[0][1]
        warnings.append(f"高波动提示：{sample} 近20日年化波动率偏高（最高{max_vol:.1f}%），务必严守止损价位并控制单票权重。")

    if zero_lot_count > 0:
        warnings.append(
            f"整手资金门槛提示：按¥{budget_cny:,.0f}预算与A股100股(1手)规则，共有{zero_lot_count}个小权重标的不足1手，可优先执行前排ETF并将零头保留为现金。"
        )

    return warnings


def _build_summary_headline(
    *,
    weather: MarketRegimeWeather,
    fresh_allocations: list[ConsensusAllocationItem],
    tomorrow_orders: list[PaperDailySignalItem],
    cash_reserve_pct: float,
    budget_cny: float,
    active_strategy_count: int,
) -> str:
    regime_cn = {
        "STRESS": "高压避险",
        "DEFENSIVE": "防御模式",
        "NEUTRAL": "震荡均衡",
        "RISK_ON": "进攻模式",
    }[weather.regime_label]

    if active_strategy_count == 0 or not fresh_allocations:
        return (
            f"当前【{regime_cn}】暂无可执行多策略建仓标的，"
            f"建议保留{cash_reserve_pct:.1f}%现金观望（预算¥{budget_cny:,.0f}）。"
        )

    top_str = "、".join(f"{item.name}{item.consensus_weight_pct:.1f}%" for item in fresh_allocations[:3])
    delta_count = sum(1 for s in tomorrow_orders if s.action in {"BUY", "SELL"})
    if delta_count > 0:
        order_part = f"次日有{delta_count}笔调仓买卖指令"
    elif tomorrow_orders:
        order_part = "次日非调仓日，暂无新增买卖单，维持核心持仓"
    else:
        order_part = "次日暂无新增调仓指令"

    return (
        f"当前【{regime_cn}】建议权益风险预算{weather.risk_budget_pct:.1f}%："
        f"按¥{budget_cny:,.0f}预算精选{len(fresh_allocations)}个共识标的（首推{top_str}），"
        f"保留现金{cash_reserve_pct:.1f}%；{order_part}。"
    )


def build_action_advisor(
    ledger: PaperLedger,
    bars: pl.DataFrame,
    snapshot_id: str,
    budget_cny: float = 100_000.0,
    as_of_date: date | None = None,
    max_items: int = 12,
) -> ActionAdvisorResponse:
    """Synthesize active audited strategies into a concrete buy/rebalance plan."""
    clean_budget = max(0.0, _safe_float(budget_cny, 0.0))
    clean_max_items = max(0, int(max_items))

    # 1. Resolve causal as_of_date without ever peeking past an explicit as_of_date.
    ledger_latest = ledger.get_latest_date() if hasattr(ledger, "get_latest_date") else None
    if as_of_date is not None:
        effective_as_of = as_of_date
    elif ledger_latest is not None:
        effective_as_of = ledger_latest
    elif bars is not None and not bars.is_empty() and "trade_date" in bars.columns:
        max_bar_date = _as_date(bars.select(_trade_date_expr(bars).max()).item())
        effective_as_of = max_bar_date or date(2026, 2, 2)
    else:
        effective_as_of = date(2026, 2, 2)

    dashboard = ledger.get_dashboard(
        snapshot_id=snapshot_id,
        as_of_date=effective_as_of,
        top_n=max(50, clean_max_items * 4),
    )
    active_overviews: list[PaperStrategyOverview] = [ov for ov in dashboard.strategies if ov.spec.active]
    active_ids = {ov.spec.strategy_id for ov in active_overviews}
    strategy_names = {ov.spec.strategy_id: ov.spec.name for ov in active_overviews}

    # 2. Prepare strictly causal bars (trade_date <= effective_as_of).
    causal_bars = _prepare_causal_bars(bars, effective_as_of)

    # 3. Gather current positions and actionable signals for active strategies.
    positions_by_strat = _load_active_positions(ledger, active_overviews, effective_as_of)
    active_signals = [sig for sig in dashboard.actionable_signals if sig.strategy_id in active_ids]

    relevant_symbols: set[str] = set()
    for pos_list in positions_by_strat.values():
        for pos in pos_list:
            relevant_symbols.add(pos.symbol)
    for sig in active_signals:
        relevant_symbols.add(sig.symbol)

    stats_map = _extract_symbol_metrics(causal_bars, relevant_symbols)

    # 4. MarketRegimeWeather (100% causal).
    csi300_trend_60d_pct, benchmark_label = _compute_csi300_trend_60d(causal_bars)
    breadth_pct, breadth_above, breadth_total = _compute_breadth_above_ma60(causal_bars)

    if active_overviews:
        def_weights: list[float] = []
        for ov in active_overviews:
            sid = ov.spec.strategy_id
            cash_w = _clamp(_safe_float(ov.cash_pct, 0.0), 0.0, 100.0)
            bond_w = 0.0
            for pos in positions_by_strat.get(sid, []):
                st = stats_map.get(pos.symbol)
                ind = st.industry_l1 if st is not None else ""
                if _is_bond_or_money_etf(pos.symbol, pos.name, pos.asset_type, ind):
                    bond_w += max(0.0, _safe_float(pos.weight_pct, 0.0))
            def_weights.append(_clamp(cash_w + bond_w, 0.0, 100.0))
        defensive_allocation_pct = sum(def_weights) / len(def_weights)
    else:
        defensive_allocation_pct = 0.0

    weather = _classify_weather(
        as_of_date=effective_as_of,
        csi300_trend_60d_pct=csi300_trend_60d_pct,
        benchmark_label=benchmark_label,
        breadth_above_ma60_pct=breadth_pct,
        breadth_above=breadth_above,
        breadth_total=breadth_total,
        defensive_allocation_pct=defensive_allocation_pct,
        active_strategy_count=len(active_overviews),
    )

    # 5. Build normalized per-strategy target allocations (holdings + pending BUY/SELL/HOLD).
    signals_by_strat_sym: dict[tuple[str, str], PaperDailySignalItem] = {}
    for sig in sorted(
        active_signals,
        key=lambda s: (s.signal_date, 1 if s.action in {"BUY", "SELL"} else 0, s.expected_exec_date),
    ):
        signals_by_strat_sym[(sig.strategy_id, sig.symbol)] = sig

    # Accumulate across equal-weighted active strategies.
    symbol_votes_info: dict[str, dict[str, Any]] = {}
    n_active = len(active_overviews)
    if n_active > 0:
        strat_share = 1.0 / n_active
        for ov in active_overviews:
            sid = ov.spec.strategy_id
            sname = strategy_names[sid]
            strat_weights: dict[str, float] = {}
            strat_pos_map: dict[str, PaperPositionRecord] = {}
            strat_sig_map: dict[str, PaperDailySignalItem] = {}

            for pos in positions_by_strat.get(sid, []):
                w = max(0.0, _safe_float(pos.weight_pct, 0.0))
                if w > 0:
                    strat_weights[pos.symbol] = w
                    strat_pos_map[pos.symbol] = pos

            for (s_id, sym), sig in signals_by_strat_sym.items():
                if s_id != sid:
                    continue
                strat_sig_map[sym] = sig
                tgt_w = max(0.0, _safe_float(sig.target_weight_pct, 0.0))
                if sig.action == "BUY":
                    strat_weights[sym] = tgt_w if tgt_w > 0 else strat_weights.get(sym, 0.0)
                elif sig.action == "SELL":
                    if tgt_w <= 1e-6:
                        strat_weights.pop(sym, None)
                    else:
                        strat_weights[sym] = tgt_w
                else:  # HOLD
                    if tgt_w > 0:
                        strat_weights[sym] = tgt_w

            # Cap single-strategy total weight at 100% to guarantee normalized consensus.
            total_strat_w = sum(strat_weights.values())
            if total_strat_w > 100.0:
                scale = 100.0 / total_strat_w
                strat_weights = {sym: w * scale for sym, w in strat_weights.items()}

            for sym, w in strat_weights.items():
                if w <= 1e-6:
                    continue
                pos = strat_pos_map.get(sym)
                sig = strat_sig_map.get(sym)
                entry = symbol_votes_info.setdefault(
                    sym,
                    {
                        "consensus_weight_pct": 0.0,
                        "supporters": [],
                        "name": None,
                        "asset_type": None,
                        "ref_close": 0.0,
                        "limit_guards": [],
                        "stop_losses": [],
                        "take_profits": [],
                        "buyabilities": [],
                        "signal_advs": [],
                        "score_num": 0.0,
                        "score_den": 0.0,
                    },
                )
                contrib = strat_share * w
                entry["consensus_weight_pct"] += contrib
                entry["supporters"].append((w, sname))

                if entry["name"] is None:
                    entry["name"] = (sig.name if sig and sig.name else None) or (pos.name if pos and pos.name else None)
                if entry["asset_type"] is None:
                    entry["asset_type"] = (sig.asset_type if sig else None) or (pos.asset_type if pos else None)
                if entry["ref_close"] <= 0:
                    entry["ref_close"] = (
                        _safe_float(sig.ref_close, 0.0)
                        if sig and _safe_float(sig.ref_close, 0.0) > 0
                        else _safe_float(pos.close_price, 0.0)
                        if pos
                        else 0.0
                    )

                if sig is not None:
                    if sig.limit_guard_price is not None and _safe_float(sig.limit_guard_price, 0.0) > 0:
                        entry["limit_guards"].append(_safe_float(sig.limit_guard_price, 0.0))
                    if sig.stop_loss_price is not None and _safe_float(sig.stop_loss_price, 0.0) > 0:
                        entry["stop_losses"].append((w, _safe_float(sig.stop_loss_price, 0.0)))
                    if sig.take_profit_price is not None and _safe_float(sig.take_profit_price, 0.0) > 0:
                        entry["take_profits"].append((w, _safe_float(sig.take_profit_price, 0.0)))
                    entry["buyabilities"].append(_safe_float(sig.expected_buyability_pct, 99.0))
                    if _safe_float(sig.adv_20d_mn, 0.0) > 0:
                        entry["signal_advs"].append(_safe_float(sig.adv_20d_mn, 0.0))
                    entry["score_num"] += w * _safe_float(sig.score, 0.0)
                    entry["score_den"] += w
                elif pos is not None:
                    if pos.stop_loss_price is not None and _safe_float(pos.stop_loss_price, 0.0) > 0:
                        entry["stop_losses"].append((w, _safe_float(pos.stop_loss_price, 0.0)))
                    if pos.take_profit_price is not None and _safe_float(pos.take_profit_price, 0.0) > 0:
                        entry["take_profits"].append((w, _safe_float(pos.take_profit_price, 0.0)))
                    entry["score_num"] += w * _safe_float(pos.signal_score, 0.0)
                    entry["score_den"] += w

    # 6. Build ranked ConsensusAllocationItem list.
    raw_items: list[ConsensusAllocationItem] = []
    for sym, info in symbol_votes_info.items():
        stats = stats_map.get(sym)
        name = str(info["name"] or (stats.name if stats is not None else sym))
        board = stats.board if stats is not None else ""
        industry_l1 = stats.industry_l1 if stats is not None else ""
        asset_type = _infer_asset_type(sym, info["asset_type"], board, industry_l1)

        ref_close = stats.ref_close if (stats is not None and stats.ref_close > 0) else _safe_float(info["ref_close"], 0.0)
        adv_20d_mn = _resolve_adv_20d_mn(
            sym,
            stats_map,
            max(info["signal_advs"]) if info["signal_advs"] else 0.0,
        )

        # Deduplicate supporters while preserving highest weight order.
        supporters_sorted = sorted(info["supporters"], key=lambda pair: (-pair[0], pair[1]))
        supporting_strategies: list[str] = []
        seen_names: set[str] = set()
        for _, sname in supporters_sorted:
            if sname not in seen_names:
                seen_names.add(sname)
                supporting_strategies.append(sname)
        votes = len(supporting_strategies)

        consensus_weight_pct = round(_clamp(float(info["consensus_weight_pct"]), 0.0, 100.0), 2)
        if consensus_weight_pct <= 0:
            continue

        is_bond = _is_bond_or_money_etf(sym, name, asset_type, industry_l1)
        is_def_core = _is_defensive_core_etf(sym, name, asset_type, industry_l1)
        if is_def_core:
            action_bucket: Literal["CORE_BUY", "DEFENSIVE_CORE", "TACTICAL_BUY", "WATCH"] = "DEFENSIVE_CORE"
        elif votes >= 2 or consensus_weight_pct >= 5.0:
            action_bucket = "CORE_BUY"
        elif consensus_weight_pct >= 1.5:
            action_bucket = "TACTICAL_BUY"
        else:
            action_bucket = "WATCH"

        suggested_amount_cny = round(clean_budget * consensus_weight_pct / 100.0, 2)
        if ref_close > 0 and suggested_amount_cny > 0:
            suggested_shares = math.floor((suggested_amount_cny / ref_close) / _LOT_SIZE) * _LOT_SIZE
        else:
            suggested_shares = 0

        # Limit guard price: prefer signal's guard if set, else ref_close * 1.025 (ETF) / 1.035 (STOCK).
        if info["limit_guards"]:
            limit_guard_price: float | None = round(min(info["limit_guards"]), 4)
        elif ref_close > 0:
            guard_mult = _ETF_LIMIT_GUARD_MULT if asset_type == "ETF" else _STOCK_LIMIT_GUARD_MULT
            limit_guard_price = round(ref_close * guard_mult, 4)
        else:
            limit_guard_price = None

        # Stop-loss price: None for bond/money ETFs; signal/position stop if set, else ref_close * 0.92.
        if is_bond:
            stop_loss_price: float | None = None
        else:
            valid_stops = [(w, px) for w, px in info["stop_losses"] if px > 0 and (ref_close <= 0 or px < ref_close)]
            if valid_stops:
                w_sum = sum(w for w, _ in valid_stops)
                stop_loss_price = round(sum(w * px for w, px in valid_stops) / w_sum, 4)
            elif ref_close > 0:
                stop_loss_price = round(ref_close * _EQUITY_STOP_LOSS_MULT, 4)
            else:
                stop_loss_price = None

        # Take-profit price: None for bond/money ETFs; propagate weighted average if specified.
        if is_bond:
            take_profit_price: float | None = None
        else:
            valid_takes = [(w, px) for w, px in info["take_profits"] if px > 0 and (ref_close <= 0 or px > ref_close)]
            if valid_takes:
                w_sum = sum(w for w, _ in valid_takes)
                take_profit_price = round(sum(w * px for w, px in valid_takes) / w_sum, 4)
            else:
                take_profit_price = None

        buy_candidates: list[float] = []
        if stats is not None:
            buy_candidates.append(stats.buyability_pct)
        if info["buyabilities"]:
            buy_candidates.append(min(info["buyabilities"]))
        expected_buyability_pct = round(min(buy_candidates), 1) if buy_candidates else 99.0

        score = round(info["score_num"] / info["score_den"], 4) if info["score_den"] > 0 else 0.0

        plain_rationale = _build_plain_rationale(
            action_bucket=action_bucket,
            is_bond=is_bond,
            supporting_strategies=supporting_strategies,
            stats=stats,
            adv_20d_mn=adv_20d_mn,
            limit_guard_price=limit_guard_price,
            stop_loss_price=stop_loss_price,
            expected_buyability_pct=expected_buyability_pct,
            suggested_shares=suggested_shares,
            budget_cny=clean_budget,
        )

        raw_items.append(
            ConsensusAllocationItem(
                rank=0,
                symbol=sym,
                name=name,
                asset_type=asset_type,
                action_bucket=action_bucket,
                consensus_weight_pct=consensus_weight_pct,
                suggested_amount_cny=suggested_amount_cny,
                suggested_shares=suggested_shares,
                supporting_strategies=supporting_strategies,
                strategy_votes=votes,
                ref_close=round(ref_close, 4),
                limit_guard_price=limit_guard_price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                expected_buyability_pct=expected_buyability_pct,
                adv_20d_mn=adv_20d_mn,
                score=score,
                plain_rationale=plain_rationale,
            )
        )

    raw_items.sort(
        key=lambda item: (
            -item.consensus_weight_pct,
            -item.strategy_votes,
            -item.score,
            item.symbol,
        )
    )
    fresh_allocations = [
        item.model_copy(update={"rank": idx})
        for idx, item in enumerate(raw_items[:clean_max_items], start=1)
    ]

    allocated_weight_pct = sum(item.consensus_weight_pct for item in fresh_allocations)
    cash_reserve_pct = round(max(0.0, 100.0 - allocated_weight_pct), 2)
    cash_reserve_cny = round(clean_budget * cash_reserve_pct / 100.0, 2)

    # 7. Tomorrow delta orders: prioritize BUY/SELL; fall back to top-weight HOLDs on non-rebalance days.
    normalized_signals = [_normalize_signal_item(sig, stats_map) for sig in active_signals]
    delta_orders = [sig for sig in normalized_signals if sig.action in {"BUY", "SELL"}]
    hold_orders = [sig for sig in normalized_signals if sig.action == "HOLD"]

    if delta_orders:
        delta_orders.sort(
            key=lambda s: (
                0 if s.action == "BUY" else 1,
                s.expected_exec_date,
                -max(s.target_weight_pct, s.current_weight_pct),
                -s.score,
                s.strategy_id,
                s.symbol,
            )
        )
        tomorrow_limit = max(clean_max_items * 2, 24) if clean_max_items > 0 else 0
        tomorrow_orders = delta_orders[:tomorrow_limit]
    else:
        hold_orders.sort(
            key=lambda s: (
                -max(s.target_weight_pct, s.current_weight_pct),
                -s.score,
                s.strategy_id,
                s.symbol,
            )
        )
        tomorrow_orders = hold_orders[:clean_max_items]

    # Resolve causal next_exec_date strictly > effective_as_of.
    exec_candidates = [
        sig.expected_exec_date
        for sig in (tomorrow_orders or normalized_signals)
        if sig.expected_exec_date > effective_as_of
    ]
    next_exec_date = min(exec_candidates) if exec_candidates else _next_weekday(effective_as_of)

    # 8. Summary headline and honest risk warnings.
    summary_headline = _build_summary_headline(
        weather=weather,
        fresh_allocations=fresh_allocations,
        tomorrow_orders=tomorrow_orders,
        cash_reserve_pct=cash_reserve_pct,
        budget_cny=clean_budget,
        active_strategy_count=n_active,
    )
    risk_warnings = _build_risk_warnings(
        weather=weather,
        fresh_allocations=fresh_allocations,
        stats_map=stats_map,
        active_strategy_count=n_active,
        budget_cny=clean_budget,
    )

    return ActionAdvisorResponse(
        as_of_date=effective_as_of,
        next_exec_date=next_exec_date,
        snapshot_id=snapshot_id,
        budget_cny=clean_budget,
        weather=weather,
        fresh_allocations=fresh_allocations,
        tomorrow_orders=tomorrow_orders,
        cash_reserve_pct=cash_reserve_pct,
        cash_reserve_cny=cash_reserve_cny,
        summary_headline=summary_headline,
        risk_warnings=risk_warnings,
    )


__all__ = ["build_action_advisor"]
