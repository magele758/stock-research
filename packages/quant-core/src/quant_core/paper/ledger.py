"""SQLite ledger for the zero-lookahead paper trading engine."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from quant_core.paper.ranking import build_pnl_rankings, performance_stats
from quant_core.schemas import (
    PaperDailyNavRecord,
    PaperDailySignalItem,
    PaperDashboardResponse,
    PaperOrderRecord,
    PaperPnlRankingItem,
    PaperPositionRecord,
    PaperStrategyDetailResponse,
    PaperStrategyOverview,
    PaperStrategySpec,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_strategies (
    strategy_id TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_daily_nav (
    strategy_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    nav_json TEXT NOT NULL,
    PRIMARY KEY (strategy_id, trade_date)
);
CREATE TABLE IF NOT EXISTS paper_positions (
    strategy_id TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    pos_json TEXT NOT NULL,
    PRIMARY KEY (strategy_id, as_of_date, symbol)
);
CREATE TABLE IF NOT EXISTS paper_orders (
    order_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    exec_date TEXT NOT NULL,
    signal_date TEXT NOT NULL,
    order_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_daily_signals (
    strategy_id TEXT NOT NULL,
    signal_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    signal_json TEXT NOT NULL,
    PRIMARY KEY (strategy_id, signal_date, symbol, action)
);
CREATE TABLE IF NOT EXISTS paper_state (
    strategy_id TEXT PRIMARY KEY,
    last_trade_date TEXT,
    state_json TEXT NOT NULL
);
"""


def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _iso(value: Any) -> str | None:
    parsed = _as_date(value) if not isinstance(value, str) else _as_date(value)
    if isinstance(value, str) and len(value) >= 10 and value[4] == "-":
        return value[:10]
    return parsed.isoformat() if parsed else None


def _dump_model(model: Any) -> str:
    return json.dumps(model.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


def _dump_state(state: dict[str, Any]) -> str:
    def _default(obj: Any) -> str:
        parsed = _as_date(obj)
        if parsed is not None:
            return parsed.isoformat()
        raise TypeError(type(obj).__name__)

    return json.dumps(state, sort_keys=True, ensure_ascii=False, default=_default, separators=(",", ":"))


def _window_return(navs: list[PaperDailyNavRecord], initial: float, sessions: int) -> float:
    if not navs:
        return 0.0
    base = navs[-1 - sessions].nav if len(navs) > sessions else initial
    if base <= 0:
        return 0.0
    return (navs[-1].nav / base - 1.0) * 100.0


class PaperLedger:
    """WAL SQLite store. Tables are namespaced so they can sit beside ``quant_registry.db``."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        parent = Path(self.db_path).parent
        if str(parent) not in {"", "."}:
            parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def upsert_strategy(self, spec: PaperStrategySpec) -> None:
        payload = _dump_model(spec)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO paper_strategies(strategy_id, spec_json) VALUES(?, ?) "
                "ON CONFLICT(strategy_id) DO UPDATE SET spec_json=excluded.spec_json",
                (spec.strategy_id, payload),
            )
            conn.commit()

    def list_strategies(self) -> list[PaperStrategySpec]:
        with self._connect() as conn:
            rows = conn.execute("SELECT spec_json FROM paper_strategies ORDER BY strategy_id").fetchall()
        return [PaperStrategySpec.model_validate_json(row["spec_json"]) for row in rows]

    def reset_strategy(self, strategy_id: str) -> None:
        tables = (
            "paper_strategies",
            "paper_daily_nav",
            "paper_positions",
            "paper_orders",
            "paper_daily_signals",
            "paper_state",
        )
        with self._connect() as conn:
            for table in tables:
                conn.execute(f"DELETE FROM {table} WHERE strategy_id=?", (strategy_id,))
            conn.commit()

    def reset_all(self) -> None:
        with self._connect() as conn:
            for table in (
                "paper_daily_signals",
                "paper_orders",
                "paper_positions",
                "paper_daily_nav",
                "paper_state",
                "paper_strategies",
            ):
                conn.execute(f"DELETE FROM {table}")
            conn.commit()

    def save_day_snapshot(
        self,
        *,
        nav: PaperDailyNavRecord,
        positions: list[PaperPositionRecord],
        orders: list[PaperOrderRecord],
        signals: list[PaperDailySignalItem],
        state: dict[str, Any],
    ) -> None:
        strategy_id = nav.strategy_id
        trade_date = nav.trade_date.isoformat()
        last_trade = _iso(state.get("last_trade_date")) or trade_date
        state = dict(state)
        state["last_trade_date"] = last_trade
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO paper_daily_nav(strategy_id, trade_date, nav_json) VALUES(?, ?, ?) "
                    "ON CONFLICT(strategy_id, trade_date) DO UPDATE SET nav_json=excluded.nav_json",
                    (strategy_id, trade_date, _dump_model(nav)),
                )
                conn.execute(
                    "DELETE FROM paper_positions WHERE strategy_id=? AND as_of_date=?",
                    (strategy_id, trade_date),
                )
                conn.executemany(
                    "INSERT INTO paper_positions(strategy_id, as_of_date, symbol, pos_json) VALUES(?, ?, ?, ?)",
                    [
                        (p.strategy_id, p.as_of_date.isoformat(), p.symbol, _dump_model(p))
                        for p in sorted(positions, key=lambda row: row.symbol)
                    ],
                )
                conn.executemany(
                    "INSERT INTO paper_orders(order_id, strategy_id, exec_date, signal_date, order_json) "
                    "VALUES(?, ?, ?, ?, ?) "
                    "ON CONFLICT(order_id) DO UPDATE SET "
                    "strategy_id=excluded.strategy_id, exec_date=excluded.exec_date, "
                    "signal_date=excluded.signal_date, order_json=excluded.order_json",
                    [
                        (o.order_id, o.strategy_id, o.exec_date.isoformat(), o.signal_date.isoformat(), _dump_model(o))
                        for o in orders
                    ],
                )
                conn.executemany(
                    "INSERT INTO paper_daily_signals(strategy_id, signal_date, symbol, action, signal_json) "
                    "VALUES(?, ?, ?, ?, ?) "
                    "ON CONFLICT(strategy_id, signal_date, symbol, action) DO UPDATE SET signal_json=excluded.signal_json",
                    [
                        (s.strategy_id, s.signal_date.isoformat(), s.symbol, s.action, _dump_model(s))
                        for s in signals
                    ],
                )
                conn.execute(
                    "INSERT INTO paper_state(strategy_id, last_trade_date, state_json) VALUES(?, ?, ?) "
                    "ON CONFLICT(strategy_id) DO UPDATE SET "
                    "last_trade_date=excluded.last_trade_date, state_json=excluded.state_json",
                    (strategy_id, last_trade, _dump_state(state)),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def load_state(self, strategy_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM paper_state WHERE strategy_id=?",
                (strategy_id,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["state_json"])

    def get_latest_date(self, strategy_id: str | None = None) -> date | None:
        sql = "SELECT MAX(trade_date) AS d FROM paper_daily_nav"
        args: tuple[Any, ...] = ()
        if strategy_id is not None:
            sql += " WHERE strategy_id=?"
            args = (strategy_id,)
        with self._connect() as conn:
            row = conn.execute(sql, args).fetchone()
        return _as_date(row["d"]) if row and row["d"] else None

    def get_latest_signals(
        self,
        strategy_id: str,
        *,
        as_of_date: date | None = None,
    ) -> list[PaperDailySignalItem]:
        signals = self._load_signals(strategy_id, as_of_date)
        if not signals:
            return []
        latest = max(item.signal_date for item in signals)
        out = [item for item in signals if item.signal_date == latest]
        out.sort(key=lambda item: (item.symbol, item.action))
        return out

    def get_pnl_rankings(
        self,
        *,
        as_of_date: date | None = None,
        scope: str = "all",
        top_n: int = 20,
    ) -> dict[str, list[PaperPnlRankingItem]]:
        bundle = self._bundle(as_of_date)
        rankings = build_pnl_rankings(
            overviews=bundle["overviews_unranked"],
            positions=bundle["positions"],
            symbol_realized=bundle["symbol_realized"],
            symbol_meta=bundle["symbol_meta"],
            as_of_date=bundle["as_of_date"],
            top_n=top_n,
        )
        if scope == "all":
            return rankings
        return {key: value for key, value in rankings.items() if scope in key}

    def get_strategy_detail(self, strategy_id: str) -> PaperStrategyDetailResponse:
        bundle = self._bundle(None)
        overview = next((item for item in bundle["overviews"] if item.spec.strategy_id == strategy_id), None)
        if overview is None:
            raise KeyError(strategy_id)
        navs = bundle["navs_by_strategy"].get(strategy_id, [])
        positions = [p for p in bundle["positions"] if p.strategy_id == strategy_id]
        orders = [o for o in bundle["orders"] if o.strategy_id == strategy_id]
        next_signals = self.get_latest_signals(strategy_id, as_of_date=overview.as_of_date)
        gainers = [row for row in bundle["rankings"]["position_daily_gainers"] if row.strategy_id == strategy_id]
        losers = [row for row in bundle["rankings"]["position_daily_losers"] if row.strategy_id == strategy_id]
        return PaperStrategyDetailResponse(
            overview=overview,
            nav_series=navs,
            positions=positions,
            orders=orders,
            next_signals=next_signals,
            position_gainers=gainers,
            position_losers=losers,
        )

    def get_dashboard(
        self,
        *,
        snapshot_id: str,
        as_of_date: date | None = None,
        top_n: int = 15,
    ) -> PaperDashboardResponse:
        bundle = self._bundle(as_of_date, top_n=top_n)
        as_of = bundle["as_of_date"]
        overviews = bundle["overviews"]
        rankings = bundle["rankings"]
        orders = bundle["orders"]
        total_initial = sum(item.initial_capital for item in overviews)
        total_nav = sum(item.nav for item in overviews)
        total_daily = sum(item.daily_pnl for item in overviews)
        prev_total = total_nav - total_daily
        total_cum = total_nav - total_initial
        buy_targets = sum(o.target_shares for o in orders if o.side == "BUY")
        buy_filled = sum(o.filled_shares for o in orders if o.side == "BUY")
        curves: dict[str, list[dict[str, Any]]] = {}
        for sid, navs in bundle["navs_by_strategy"].items():
            curves[sid] = [
                {
                    "date": row.trade_date.isoformat(),
                    "trade_date": row.trade_date.isoformat(),
                    "nav": row.nav,
                    "daily_pnl": row.daily_pnl,
                    "daily_return_pct": row.daily_return_pct,
                    "cum_pnl": row.cum_pnl,
                    "cum_return_pct": row.cum_return_pct,
                    "drawdown_pct": row.drawdown_pct,
                }
                for row in navs
            ]
        action_order = {"BUY": 0, "SELL": 1, "HOLD": 2}
        actionable = [
            sig
            for sig in bundle["signals"]
            if sig.signal_date == as_of or (sig.action in {"BUY", "SELL"} and sig.expected_exec_date > as_of)
        ]
        actionable.sort(
            key=lambda sig: (
                action_order.get(sig.action, 3),
                sig.expected_exec_date,
                -sig.target_weight_pct,
                -sig.score,
                sig.strategy_id,
                sig.symbol,
            )
        )
        recent = sorted(orders, key=lambda row: (row.exec_date, row.order_id), reverse=True)[:50]
        sim_start = bundle["sim_start"]
        return PaperDashboardResponse(
            as_of_date=as_of,
            snapshot_id=snapshot_id,
            sim_start_date=sim_start,
            total_initial_capital=total_initial,
            total_nav=total_nav,
            total_daily_pnl=total_daily,
            total_daily_return_pct=(total_daily / prev_total * 100.0) if prev_total else 0.0,
            total_cum_pnl=total_cum,
            total_cum_return_pct=(total_cum / total_initial * 100.0) if total_initial else 0.0,
            overall_buy_fill_rate_pct=(buy_filled / buy_targets * 100.0) if buy_targets else 100.0,
            strategies=overviews,
            strategy_ranking_daily=rankings["strategy_ranking_daily"],
            strategy_ranking_cum=rankings["strategy_ranking_cum"],
            position_daily_gainers=rankings["position_daily_gainers"],
            position_daily_losers=rankings["position_daily_losers"],
            position_cum_gainers=rankings["position_cum_gainers"],
            position_cum_losers=rankings["position_cum_losers"],
            actionable_signals=actionable,
            equity_curves=curves,
            recent_orders=recent,
            disk_budget=None,
        )

    def _bundle(self, as_of_date: date | None, top_n: int = 20) -> dict[str, Any]:
        specs = self.list_strategies()
        spec_map = {spec.strategy_id: spec for spec in specs}
        navs_by: dict[str, list[PaperDailyNavRecord]] = {sid: [] for sid in spec_map}
        with self._connect() as conn:
            nav_rows = conn.execute(
                "SELECT strategy_id, nav_json FROM paper_daily_nav ORDER BY strategy_id, trade_date"
            ).fetchall()
            pos_rows = conn.execute(
                "SELECT strategy_id, as_of_date, pos_json FROM paper_positions ORDER BY strategy_id, as_of_date, symbol"
            ).fetchall()
            order_rows = conn.execute(
                "SELECT order_json FROM paper_orders ORDER BY exec_date, order_id"
            ).fetchall()
            signal_rows = conn.execute(
                "SELECT signal_json FROM paper_daily_signals ORDER BY strategy_id, signal_date, symbol, action"
            ).fetchall()
            state_rows = conn.execute("SELECT strategy_id, state_json FROM paper_state").fetchall()
        for row in nav_rows:
            record = PaperDailyNavRecord.model_validate_json(row["nav_json"])
            if as_of_date is not None and record.trade_date > as_of_date:
                continue
            navs_by.setdefault(record.strategy_id, []).append(record)
        for sid in navs_by:
            navs_by[sid].sort(key=lambda item: item.trade_date)
        latest_by = {sid: rows[-1].trade_date for sid, rows in navs_by.items() if rows}
        as_of = as_of_date or (max(latest_by.values()) if latest_by else None) or date(2026, 2, 2)
        positions: list[PaperPositionRecord] = []
        for row in pos_rows:
            record = PaperPositionRecord.model_validate_json(row["pos_json"])
            if record.as_of_date != latest_by.get(record.strategy_id):
                continue
            if record.as_of_date > as_of:
                continue
            positions.append(record)
        positions.sort(key=lambda item: (item.strategy_id, item.symbol))
        orders = [PaperOrderRecord.model_validate_json(row["order_json"]) for row in order_rows]
        orders = [row for row in orders if row.exec_date <= as_of]
        orders.sort(key=lambda item: (item.exec_date, item.order_id))
        signals = [PaperDailySignalItem.model_validate_json(row["signal_json"]) for row in signal_rows]
        signals = [row for row in signals if row.signal_date <= as_of]
        states = {row["strategy_id"]: json.loads(row["state_json"]) for row in state_rows}
        symbol_realized, symbol_meta = self._symbol_books(states, orders, as_of)
        overviews = self._build_overviews(spec_map, navs_by, orders, states, as_of)
        rankings = build_pnl_rankings(
            overviews=overviews,
            positions=positions,
            symbol_realized=symbol_realized,
            symbol_meta=symbol_meta,
            as_of_date=as_of,
            top_n=top_n,
        )
        daily_rank = {row.strategy_id: row.rank for row in rankings["strategy_ranking_daily"]}
        cum_rank = {row.strategy_id: row.rank for row in rankings["strategy_ranking_cum"]}
        ranked = [
            item.model_copy(
                update={
                    "rank_by_daily_pnl": daily_rank.get(item.spec.strategy_id, 0),
                    "rank_by_cum_pnl": cum_rank.get(item.spec.strategy_id, 0),
                }
            )
            for item in overviews
        ]
        sim_candidates = [rows[0].trade_date for rows in navs_by.values() if rows]
        if not sim_candidates and specs:
            sim_candidates = [spec.start_date for spec in specs]
        sim_start = min(sim_candidates) if sim_candidates else date(2026, 2, 2)
        return {
            "as_of_date": as_of,
            "sim_start": sim_start,
            "overviews_unranked": overviews,
            "overviews": ranked,
            "positions": positions,
            "orders": orders,
            "signals": signals,
            "navs_by_strategy": navs_by,
            "symbol_realized": symbol_realized,
            "symbol_meta": symbol_meta,
            "rankings": rankings,
        }

    def _load_signals(self, strategy_id: str, as_of_date: date | None) -> list[PaperDailySignalItem]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT signal_json FROM paper_daily_signals WHERE strategy_id=? ORDER BY signal_date, symbol, action",
                (strategy_id,),
            ).fetchall()
        out = [PaperDailySignalItem.model_validate_json(row["signal_json"]) for row in rows]
        if as_of_date is not None:
            out = [item for item in out if item.signal_date <= as_of_date]
        return out

    def _symbol_books(
        self,
        states: dict[str, dict[str, Any]],
        orders: list[PaperOrderRecord],
        as_of: date,
    ) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], dict[str, Any]]]:
        realized: dict[tuple[str, str], float] = {}
        meta: dict[tuple[str, str], dict[str, Any]] = {}
        for sid, state in states.items():
            last = _as_date(state.get("last_trade_date"))
            symbols = state.get("symbols") or {}
            if last is not None and as_of >= last:
                for symbol, info in symbols.items():
                    key = (sid, symbol)
                    realized[key] = float(info.get("realized") or 0.0)
                    meta[key] = {
                        "name": info.get("name") or symbol,
                        "asset_type": info.get("asset_type") or "STOCK",
                        "realized": realized[key],
                        "cost_basis": float(info.get("cost_basis") or 0.0),
                    }
                continue
            for order in orders:
                if order.strategy_id != sid or order.exec_date > as_of:
                    continue
                key = (sid, order.symbol)
                realized[key] = realized.get(key, 0.0) + float(order.realized_pnl)
                slot = meta.setdefault(
                    key,
                    {"name": order.name, "asset_type": order.asset_type, "realized": 0.0, "cost_basis": 0.0},
                )
                slot["realized"] = realized[key]
                if order.side == "BUY" and order.status == "FILLED":
                    slot["cost_basis"] = float(slot["cost_basis"]) + order.notional + order.commission
        return realized, meta

    def _build_overviews(
        self,
        spec_map: dict[str, PaperStrategySpec],
        navs_by: dict[str, list[PaperDailyNavRecord]],
        orders: list[PaperOrderRecord],
        states: dict[str, dict[str, Any]],
        as_of: date,
    ) -> list[PaperStrategyOverview]:
        overviews: list[PaperStrategyOverview] = []
        for sid in sorted(spec_map):
            navs = navs_by.get(sid) or []
            if not navs:
                continue
            spec = spec_map[sid]
            latest = navs[-1]
            stats = performance_stats(
                [row.daily_return_pct for row in navs],
                latest.nav,
                spec.initial_capital,
                [row.drawdown_pct for row in navs],
            )
            sid_orders = [row for row in orders if row.strategy_id == sid and row.exec_date <= as_of]
            filled = sum(1 for row in sid_orders if row.status == "FILLED")
            rejected = sum(1 for row in sid_orders if row.status != "FILLED")
            state = states.get(sid) or {}
            last = _as_date(state.get("last_trade_date"))
            if last is not None and as_of >= last:
                realized = sum(float(info.get("realized") or 0.0) for info in (state.get("symbols") or {}).values())
            else:
                realized = sum(row.realized_pnl for row in sid_orders)
            cash_pct = (latest.cash / latest.nav * 100.0) if latest.nav else 0.0
            overviews.append(
                PaperStrategyOverview(
                    spec=spec,
                    as_of_date=latest.trade_date,
                    nav=latest.nav,
                    initial_capital=spec.initial_capital,
                    daily_pnl=latest.daily_pnl,
                    daily_return_pct=latest.daily_return_pct,
                    cum_pnl=latest.cum_pnl,
                    cum_return_pct=latest.cum_return_pct,
                    ann_return_pct=stats["ann_return_pct"],
                    sharpe=stats["sharpe"],
                    max_dd_pct=stats["max_dd_pct"],
                    win_rate_pct=stats["win_rate_pct"],
                    realized_pnl=realized,
                    unrealized_pnl=latest.unrealized_pnl,
                    positions_count=latest.positions_count,
                    cash_pct=cash_pct,
                    buy_fill_rate_pct=latest.buy_fill_rate_pct,
                    total_orders=len(sid_orders),
                    filled_orders=filled,
                    rejected_orders=rejected,
                    recent_5d_return_pct=_window_return(navs, spec.initial_capital, 5),
                    recent_20d_return_pct=_window_return(navs, spec.initial_capital, 20),
                )
            )
        return overviews
