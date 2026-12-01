"""Daily and cumulative P&L rankings for the paper-trading ledger."""

from __future__ import annotations

import math
import statistics
from datetime import date

from quant_core.schemas import PaperPnlRankingItem, PaperPositionRecord, PaperStrategyOverview

RANK_KEYS = (
    "strategy_ranking_daily",
    "strategy_ranking_cum",
    "position_daily_gainers",
    "position_daily_losers",
    "position_cum_gainers",
    "position_cum_losers",
)


def performance_stats(daily_returns_pct: list[float], nav: float, initial: float, drawdowns: list[float]) -> dict[str, float]:
    """Sharpe (daily pct → fraction), annualized return, max drawdown, win rate."""
    n = len(daily_returns_pct)
    rets = [v / 100.0 for v in daily_returns_pct]
    sharpe = 0.0
    if n >= 2:
        sd = statistics.stdev(rets)
        if sd > 0:
            sharpe = statistics.fmean(rets) / sd * math.sqrt(252.0)
    ann = 0.0
    if n > 0 and initial > 0 and nav > 0:
        ann = ((nav / initial) ** (252.0 / n) - 1.0) * 100.0
    wins = sum(1 for v in daily_returns_pct if v > 0)
    win_rate = (wins / n * 100.0) if n else 0.0
    max_dd = min(drawdowns) if drawdowns else 0.0
    return {
        "sharpe": sharpe,
        "ann_return_pct": ann,
        "max_dd_pct": max_dd,
        "win_rate_pct": win_rate,
    }


def _direction(pnl: float) -> str:
    if pnl > 0:
        return "gain"
    if pnl < 0:
        return "loss"
    return "all"


def _item(**kwargs) -> PaperPnlRankingItem:
    return PaperPnlRankingItem(**kwargs)


def build_pnl_rankings(
    *,
    overviews: list[PaperStrategyOverview],
    positions: list[PaperPositionRecord],
    symbol_realized: dict[tuple[str, str], float],
    symbol_meta: dict[tuple[str, str], dict[str, float | str]],
    as_of_date: date,
    top_n: int = 20,
) -> dict[str, list[PaperPnlRankingItem]]:
    """Build the six dashboard rankings.

    Cumulative position P&L is realized (closed trades + dividends) plus unrealized,
    keyed by ``(strategy_id, symbol)`` so a flat name still ranks.
    """
    total_nav = sum(o.nav for o in overviews) or 1.0
    strat_daily: list[PaperPnlRankingItem] = []
    strat_cum: list[PaperPnlRankingItem] = []
    names = {o.spec.strategy_id: o.spec.name for o in overviews}
    for ov in overviews:
        mv = ov.nav * (1.0 - ov.cash_pct / 100.0)
        weight = ov.nav / total_nav * 100.0
        common = dict(
            strategy_id=ov.spec.strategy_id,
            strategy_name=ov.spec.name,
            symbol=None,
            name=ov.spec.name,
            asset_type="STRATEGY",
            trade_date=ov.as_of_date,
            daily_pnl=ov.daily_pnl,
            daily_return_pct=ov.daily_return_pct,
            cum_pnl=ov.cum_pnl,
            cum_return_pct=ov.cum_return_pct,
            realized_pnl=ov.realized_pnl,
            unrealized_pnl=ov.unrealized_pnl,
            market_value=mv,
            weight_pct=weight,
            sharpe=ov.sharpe,
            max_dd_pct=ov.max_dd_pct,
            win_rate_pct=ov.win_rate_pct,
            buy_fill_rate_pct=ov.buy_fill_rate_pct,
            status_tag="ACTIVE" if ov.spec.active else "PAUSED",
        )
        strat_daily.append(_item(rank=0, scope="strategy", direction=_direction(ov.daily_pnl), **common))
        strat_cum.append(_item(rank=0, scope="strategy", direction=_direction(ov.cum_pnl), **common))

    strat_daily.sort(key=lambda r: (-r.daily_pnl, r.strategy_id))
    strat_cum.sort(key=lambda r: (-r.cum_pnl, r.strategy_id))

    open_map = {(p.strategy_id, p.symbol): p for p in positions if p.shares > 0}
    keys = set(open_map) | set(symbol_realized) | set(symbol_meta)
    daily_rows: list[tuple[float, PaperPnlRankingItem]] = []
    cum_rows: list[tuple[float, PaperPnlRankingItem]] = []
    for strategy_id, symbol in sorted(keys):
        pos = open_map.get((strategy_id, symbol))
        meta = symbol_meta.get((strategy_id, symbol), {})
        realized = float(symbol_realized.get((strategy_id, symbol), meta.get("realized", 0.0) or 0.0))
        unreal = float(pos.unrealized_pnl) if pos is not None else 0.0
        cum_pnl = realized + unreal
        name = pos.name if pos is not None else str(meta.get("name") or symbol)
        asset = pos.asset_type if pos is not None else str(meta.get("asset_type") or "STOCK")
        if asset not in {"ETF", "STOCK"}:
            asset = "STOCK"
        daily_pnl = float(pos.daily_pnl) if pos is not None else 0.0
        daily_ret = float(pos.daily_return_pct) if pos is not None else 0.0
        cost_basis = float(meta.get("cost_basis") or 0.0)
        if cost_basis <= 0 and pos is not None:
            cost_basis = pos.avg_cost * pos.shares
        cum_ret = cum_pnl / cost_basis * 100.0 if cost_basis else 0.0
        mv = float(pos.market_value) if pos is not None else 0.0
        weight = float(pos.weight_pct) if pos is not None else 0.0
        item_kw = dict(
            strategy_id=strategy_id,
            strategy_name=names.get(strategy_id, strategy_id),
            symbol=symbol,
            name=name,
            asset_type=asset,  # type: ignore[arg-type]
            trade_date=pos.as_of_date if pos is not None else as_of_date,
            daily_pnl=daily_pnl,
            daily_return_pct=daily_ret,
            cum_pnl=cum_pnl,
            cum_return_pct=cum_ret,
            realized_pnl=realized,
            unrealized_pnl=unreal,
            market_value=mv,
            weight_pct=weight,
            status_tag="OPEN" if pos is not None else "CLOSED",
        )
        if pos is not None and daily_pnl != 0:
            daily_rows.append((daily_pnl, _item(rank=0, scope="position_daily", direction=_direction(daily_pnl), **item_kw)))
        if cum_pnl != 0 or pos is not None:
            cum_rows.append((cum_pnl, _item(rank=0, scope="position_cum", direction=_direction(cum_pnl), **item_kw)))

    gainers_d = [it for pnl, it in sorted(daily_rows, key=lambda x: (-x[0], x[1].strategy_id, x[1].symbol or "")) if pnl > 0]
    losers_d = [it for pnl, it in sorted(daily_rows, key=lambda x: (x[0], x[1].strategy_id, x[1].symbol or "")) if pnl < 0]
    gainers_c = [it for pnl, it in sorted(cum_rows, key=lambda x: (-x[0], x[1].strategy_id, x[1].symbol or "")) if pnl > 0]
    losers_c = [it for pnl, it in sorted(cum_rows, key=lambda x: (x[0], x[1].strategy_id, x[1].symbol or "")) if pnl < 0]

    grouped = {
        "strategy_ranking_daily": strat_daily,
        "strategy_ranking_cum": strat_cum,
        "position_daily_gainers": gainers_d,
        "position_daily_losers": losers_d,
        "position_cum_gainers": gainers_c,
        "position_cum_losers": losers_c,
    }
    out: dict[str, list[PaperPnlRankingItem]] = {}
    for key, rows in grouped.items():
        ranked: list[PaperPnlRankingItem] = []
        for i, row in enumerate(rows[: max(top_n, 0)], start=1):
            ranked.append(row.model_copy(update={"rank": i}))
        out[key] = ranked
    return out
