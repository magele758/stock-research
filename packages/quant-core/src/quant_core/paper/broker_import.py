"""Tonghuashun / MiniQMT holdings & trade importer and live portfolio evaluator.

Read-only diagnosis against imported broker rows and paper-strategy signals.
This module never places orders.
"""

from __future__ import annotations

import csv
import io
import math
import re
import sqlite3
from datetime import UTC, date, datetime
from itertools import pairwise
from pathlib import Path

import numpy as np
import polars as pl

from quant_core.paper.ledger import PaperLedger
from quant_core.schemas import (
    BrokerHoldingDiagnosis,
    BrokerHoldingInput,
    BrokerImportRequest,
    BrokerPortfolioEvalResponse,
    BrokerTradeInput,
)

_SYMBOL_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")
_HOLDING_ALIASES: dict[str, str] = {
    "证券代码": "symbol",
    "股票代码": "symbol",
    "代码": "symbol",
    "symbol": "symbol",
    "证券名称": "name",
    "股票名称": "name",
    "名称": "name",
    "name": "name",
    "股票余额": "shares",
    "持仓数量": "shares",
    "当前持仓": "shares",
    "证券数量": "shares",
    "实际数量": "shares",
    "股数": "shares",
    "shares": "shares",
    "可用余额": "available",
    "可用数量": "available",
    "可卖数量": "available",
    "available": "available",
    "成本价": "avg_cost",
    "持仓成本": "avg_cost",
    "买入均价": "avg_cost",
    "参考成本价": "avg_cost",
    "avg_cost": "avg_cost",
    "市价": "market_price",
    "当前价": "market_price",
    "最新价": "market_price",
    "现价": "market_price",
    "market_price": "market_price",
    "市值": "market_value",
    "最新市值": "market_value",
    "参考市值": "market_value",
    "market_value": "market_value",
    "盈亏": "unrealized_pnl",
    "浮动盈亏": "unrealized_pnl",
    "参考盈亏": "unrealized_pnl",
    "持仓盈亏": "unrealized_pnl",
    "unrealized_pnl": "unrealized_pnl",
}
_TRADE_ALIASES: dict[str, str] = {
    "成交日期": "trade_date",
    "发生日期": "trade_date",
    "交易日期": "trade_date",
    "日期": "trade_date",
    "trade_date": "trade_date",
    "证券代码": "symbol",
    "股票代码": "symbol",
    "代码": "symbol",
    "symbol": "symbol",
    "证券名称": "name",
    "股票名称": "name",
    "名称": "name",
    "name": "name",
    "操作": "side",
    "买卖标志": "side",
    "业务名称": "side",
    "买卖": "side",
    "side": "side",
    "成交数量": "shares",
    "发生数量": "shares",
    "数量": "shares",
    "shares": "shares",
    "成交均价": "price",
    "成交价格": "price",
    "成交价": "price",
    "价格": "price",
    "price": "price",
    "成交金额": "amount",
    "发生金额": "amount",
    "金额": "amount",
    "amount": "amount",
    "手续费": "fee",
    "佣金": "fee",
    "印花税": "fee",
    "过户费": "fee",
    "fee": "fee",
}
_SUMMARY_WORDS = {"合计", "总计", "汇总", "小计", "总市值", "总资产"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS broker_accounts (
    account_label TEXT PRIMARY KEY,
    broker TEXT NOT NULL,
    cash_cny REAL NOT NULL,
    imported_at TEXT NOT NULL,
    bridge_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_holdings (
    account_label TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL,
    shares INTEGER NOT NULL,
    available_shares INTEGER,
    avg_cost REAL NOT NULL,
    market_price REAL,
    market_value REAL,
    unrealized_pnl REAL,
    source TEXT NOT NULL,
    PRIMARY KEY (account_label, symbol)
);
CREATE TABLE IF NOT EXISTS broker_trades (
    trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_label TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL,
    side TEXT NOT NULL,
    shares INTEGER NOT NULL,
    price REAL NOT NULL,
    amount REAL,
    fee REAL NOT NULL,
    source TEXT NOT NULL
);
"""


def normalize_cn_symbol(raw: str) -> str:
    """Normalize Tonghuashun / broker / manual A-share codes to ``XXXXXX.SH/.SZ/.BJ``."""
    text = str(raw or "").strip()
    text = text.replace("“", "").replace("”", "").replace('"', "").replace("'", "")
    text = text.replace("＝", "=")
    if text.startswith("="):
        text = text[1:].strip()
    text = re.sub(r"\s+", "", text).upper().replace("_", "")
    matched = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", text)
    if matched:
        return f"{matched.group(1)}.{matched.group(2)}"
    matched = re.fullmatch(r"(SH|SZ|BJ)\.?(\d{6})", text)
    if matched:
        return f"{matched.group(2)}.{matched.group(1)}"
    matched = re.fullmatch(r"(\d{6})", text)
    if matched:
        code = matched.group(1)
        return f"{code}.{_exchange_for_code(code)}"
    return text


def parse_tonghuashun_holdings(text: str, source: str = "tonghuashun") -> list[BrokerHoldingInput]:
    """Parse a Tonghuashun holdings export (CSV, TSV, or pasted aligned table)."""
    header, rows = _parse_table(text, _HOLDING_ALIASES, required=("symbol", "shares"))
    if header is None:
        return []
    parsed: list[BrokerHoldingInput] = []
    for cells in rows:
        if _is_summary_row(cells):
            continue
        symbol = normalize_cn_symbol(_cell(cells, header, "symbol"))
        if _SYMBOL_RE.fullmatch(symbol) is None:
            continue
        shares_val = _num(_cell(cells, header, "shares"))
        if shares_val is None or shares_val <= 0:
            continue
        cost = _num(_cell(cells, header, "avg_cost"))
        if cost is None:
            continue
        available = _num(_cell(cells, header, "available"))
        market_price = _num(_cell(cells, header, "market_price"))
        market_value = _num(_cell(cells, header, "market_value"))
        unrealized = _num(_cell(cells, header, "unrealized_pnl"))
        parsed.append(
            BrokerHoldingInput(
                symbol=symbol,
                name=_cell(cells, header, "name").strip(),
                shares=round(shares_val),
                available_shares=None if available is None else round(available),
                avg_cost=float(cost),
                market_price=None if market_price is None else float(market_price),
                market_value=None if market_value is None else float(market_value),
                unrealized_pnl=None if unrealized is None else float(unrealized),
                source=source,
            )
        )
    return _merge_holdings(parsed)


def parse_tonghuashun_trades(text: str, source: str = "tonghuashun") -> list[BrokerTradeInput]:
    """Parse a Tonghuashun trade blotter / 交割单 export."""
    header, rows = _parse_table(text, _TRADE_ALIASES, required=("symbol", "side"))
    if header is None:
        return []
    parsed: list[BrokerTradeInput] = []
    for cells in rows:
        if _is_summary_row(cells):
            continue
        symbol = normalize_cn_symbol(_cell(cells, header, "symbol"))
        if _SYMBOL_RE.fullmatch(symbol) is None:
            continue
        trade_day = _parse_date(_cell(cells, header, "trade_date"))
        side = _map_side(_cell(cells, header, "side"))
        shares_val = _num(_cell(cells, header, "shares"))
        if trade_day is None or side is None or shares_val is None or shares_val <= 0:
            continue
        price = _num(_cell(cells, header, "price"))
        amount = _num(_cell(cells, header, "amount"))
        fee = _sum_cells(cells, header.get("fee", []))
        shares = round(shares_val)
        if price is None and amount is not None and shares > 0:
            price = amount / shares
        if price is None or price <= 0:
            continue
        if amount is None:
            amount = price * shares
        parsed.append(
            BrokerTradeInput(
                trade_date=trade_day,
                symbol=symbol,
                name=_cell(cells, header, "name").strip(),
                side=side,
                shares=shares,
                price=float(price),
                amount=float(amount),
                fee=float(fee),
                source=source,
            )
        )
    return parsed


class BrokerPortfolioStore:
    """WAL SQLite store for one or more imported broker accounts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        parent = Path(self.db_path).parent
        if str(parent) not in {"", "."}:
            parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    def import_payload(self, req: BrokerImportRequest) -> dict[str, int | str]:
        text_holdings = parse_tonghuashun_holdings(req.holdings_text, source=req.broker) if req.holdings_text.strip() else []
        text_trades = parse_tonghuashun_trades(req.trades_text, source=req.broker) if req.trades_text.strip() else []
        holdings = _merge_holdings([*req.holdings, *text_holdings])
        trades = _merge_trade_sources(list(req.trades), text_trades)
        holdings = [_normalized_holding(row, req.broker) for row in holdings if row.shares > 0]
        trades = [_normalized_trade(row, req.broker) for row in trades if row.shares > 0]
        imported_at = datetime.now(UTC).isoformat()
        bridge_status = "miniqmt_readonly" if req.broker == "miniqmt" else "imported_snapshot"
        with self._connect() as conn:
            if not req.replace_existing:
                holdings = _merge_holdings([*_load_holding_inputs(conn, req.account_label), *holdings])
            else:
                conn.execute("DELETE FROM broker_holdings WHERE account_label=?", (req.account_label,))
                conn.execute("DELETE FROM broker_trades WHERE account_label=?", (req.account_label,))
            conn.execute(
                "INSERT INTO broker_accounts(account_label, broker, cash_cny, imported_at, bridge_status) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(account_label) DO UPDATE SET "
                "broker=excluded.broker, cash_cny=excluded.cash_cny, "
                "imported_at=excluded.imported_at, bridge_status=excluded.bridge_status",
                (req.account_label, req.broker, float(req.cash_cny), imported_at, bridge_status),
            )
            conn.execute("DELETE FROM broker_holdings WHERE account_label=?", (req.account_label,))
            conn.executemany(
                "INSERT INTO broker_holdings("
                "account_label, symbol, name, shares, available_shares, avg_cost, "
                "market_price, market_value, unrealized_pnl, source"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        req.account_label,
                        row.symbol,
                        row.name,
                        row.shares,
                        row.available_shares,
                        row.avg_cost,
                        row.market_price,
                        row.market_value,
                        row.unrealized_pnl,
                        row.source,
                    )
                    for row in holdings
                ],
            )
            existing_keys = _existing_trade_keys(conn, req.account_label) if not req.replace_existing else set()
            fresh = [row for row in trades if _trade_key(row) not in existing_keys]
            conn.executemany(
                "INSERT INTO broker_trades("
                "account_label, trade_date, symbol, name, side, shares, price, amount, fee, source"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        req.account_label,
                        row.trade_date.isoformat(),
                        row.symbol,
                        row.name,
                        row.side,
                        row.shares,
                        row.price,
                        row.amount,
                        row.fee,
                        row.source,
                    )
                    for row in fresh
                ],
            )
            conn.commit()
        return {
            "account_label": req.account_label,
            "broker": req.broker,
            "holdings": len(holdings),
            "trades": len(fresh),
            "imported_at": imported_at,
        }

    def list_accounts(self) -> list[dict[str, object]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT a.account_label, a.broker, a.cash_cny, a.imported_at, a.bridge_status, "
                "(SELECT COUNT(*) FROM broker_holdings h WHERE h.account_label=a.account_label) AS holdings_count, "
                "(SELECT COUNT(*) FROM broker_trades t WHERE t.account_label=a.account_label) AS trades_count "
                "FROM broker_accounts a ORDER BY a.account_label"
            ).fetchall()
        return [
            {
                "account_label": row["account_label"],
                "broker": row["broker"],
                "cash_cny": float(row["cash_cny"]),
                "imported_at": row["imported_at"],
                "bridge_status": row["bridge_status"],
                "holdings_count": int(row["holdings_count"]),
                "trades_count": int(row["trades_count"]),
            }
            for row in rows
        ]

    def evaluate(
        self,
        account_label: str,
        bars: pl.DataFrame,
        ledger: PaperLedger | None,
        snapshot_id: str,
    ) -> BrokerPortfolioEvalResponse:
        with self._connect() as conn:
            account = conn.execute(
                "SELECT broker, cash_cny, imported_at, bridge_status FROM broker_accounts WHERE account_label=?",
                (account_label,),
            ).fetchone()
            if account is None:
                raise KeyError(account_label)
            holding_rows = conn.execute(
                "SELECT symbol, name, shares, available_shares, avg_cost, market_price, market_value, "
                "unrealized_pnl, source FROM broker_holdings WHERE account_label=? ORDER BY symbol",
                (account_label,),
            ).fetchall()
            trade_rows = conn.execute(
                "SELECT trade_id, trade_date, symbol, name, side, shares, price, amount, fee "
                "FROM broker_trades WHERE account_label=? ORDER BY trade_date, trade_id",
                (account_label,),
            ).fetchall()
        quotes = _index_bars(bars)
        consensus, support, meta = _strategy_consensus(ledger)
        cash = float(account["cash_cny"])
        drafts: list[dict[str, object]] = []
        for row in holding_rows:
            symbol = str(row["symbol"])
            quote = quotes.get(symbol)
            shares = int(row["shares"])
            avg_cost = float(row["avg_cost"])
            fallback_price = row["market_price"]
            if fallback_price is None:
                fallback_price = avg_cost
            latest_price = float(quote["close"]) if quote and quote["close"] > 0 else float(fallback_price or 0.0)
            pre_close = float(quote["pre_close"]) if quote and quote["pre_close"] and quote["pre_close"] > 0 else None
            market_value = shares * latest_price
            daily_pnl = shares * (latest_price - pre_close) if pre_close else 0.0
            daily_return = (latest_price / pre_close - 1.0) * 100.0 if pre_close else 0.0
            unrealized = shares * (latest_price - avg_cost)
            unrealized_return = (latest_price / avg_cost - 1.0) * 100.0 if avg_cost > 0 else 0.0
            votes = support.get(symbol, [])
            target = float(consensus.get(symbol, 0.0))
            drafts.append(
                {
                    "symbol": symbol,
                    "name": str(row["name"] or ""),
                    "asset_type": _asset_type(symbol, quote["asset_type"] if quote else None),
                    "shares": shares,
                    "available_shares": int(row["available_shares"]) if row["available_shares"] is not None else shares,
                    "avg_cost": avg_cost,
                    "latest_price": latest_price,
                    "latest_date": quote["trade_date"] if quote else None,
                    "market_value": market_value,
                    "daily_pnl": daily_pnl,
                    "daily_return_pct": daily_return,
                    "unrealized_pnl": unrealized,
                    "unrealized_return_pct": unrealized_return,
                    "vol_20d_ann_pct": quote["vol"] if quote else None,
                    "mom_20d_pct": quote["mom"] if quote else None,
                    "strategy_votes": len(votes),
                    "supporting_strategies": list(votes),
                    "consensus_target_weight_pct": target,
                    "returns": quote["returns"] if quote else [],
                }
            )
        holdings_mv = sum(float(item["market_value"]) for item in drafts)
        total_equity = holdings_mv + cash
        for item in drafts:
            weight = float(item["market_value"]) / total_equity * 100.0 if total_equity > 0 else 0.0
            gap = weight - float(item["consensus_target_weight_pct"])
            advice, reason = _action_for_holding(
                votes=int(item["strategy_votes"]),
                weight=weight,
                gap=gap,
                unrealized_return=float(item["unrealized_return_pct"]),
                mom=item["mom_20d_pct"],  # type: ignore[arg-type]
            )
            item["weight_pct"] = weight
            item["weight_gap_pct"] = gap
            item["action_advice"] = advice
            item["advice_reason"] = reason
        diagnoses = [_diagnosis_from_draft(item) for item in drafts]
        diagnoses.sort(key=lambda row: (-row.weight_pct, row.symbol))
        owned = {row.symbol for row in diagnoses}
        buy_new = _buy_new_suggestions(consensus, support, meta, owned, quotes)
        suggestions = _rebalance_suggestions(diagnoses, buy_new)
        weights = [row.weight_pct / 100.0 for row in diagnoses]
        hhi = float(sum(weight * weight for weight in weights))
        top3 = float(sum(sorted((row.weight_pct for row in diagnoses), reverse=True)[:3]))
        total_daily = float(sum(row.daily_pnl for row in diagnoses))
        prev_equity = total_equity - total_daily
        total_unrealized = float(sum(row.unrealized_pnl for row in diagnoses))
        cost_basis = float(sum(row.shares * row.avg_cost for row in diagnoses))
        overlap = _overlap_pct(diagnoses, consensus)
        as_of_candidates = [row.latest_date for row in diagnoses if row.latest_date is not None]
        as_of = max(as_of_candidates) if as_of_candidates else datetime.now(UTC).date()
        port_vol = _portfolio_vol(drafts, total_equity)
        flags = _risk_flags(
            diagnoses,
            hhi=hhi,
            overlap=overlap,
            port_vol=port_vol,
            ledger_compared=ledger is not None and bool(consensus or support),
        )
        return BrokerPortfolioEvalResponse(
            account_label=account_label,
            broker=str(account["broker"]),
            as_of_date=as_of,
            imported_at=str(account["imported_at"]),
            snapshot_id=snapshot_id,
            cash_cny=cash,
            holdings_market_value=holdings_mv,
            total_equity_cny=total_equity,
            total_daily_pnl=total_daily,
            total_daily_return_pct=(total_daily / prev_equity * 100.0) if prev_equity else 0.0,
            total_unrealized_pnl=total_unrealized,
            total_unrealized_return_pct=(total_unrealized / cost_basis * 100.0) if cost_basis else 0.0,
            realized_pnl_from_trades=_fifo_realized(trade_rows),
            positions_count=len(diagnoses),
            trades_count=len(trade_rows),
            concentration_hhi=hhi,
            top3_weight_pct=top3,
            portfolio_vol_20d_ann_pct=port_vol,
            strategy_overlap_pct=overlap,
            risk_flags=flags,
            holdings=diagnoses,
            rebalance_suggestions=suggestions,
            bridge_status=str(account["bridge_status"]),
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn


def _exchange_for_code(code: str) -> str:
    if code.startswith(("92", "8", "4")):
        return "BJ"
    if code.startswith(("5", "6", "9")):
        return "SH"
    if code.startswith(("0", "1", "2", "3")):
        return "SZ"
    return "SH"


def _asset_type(symbol: str, hinted: str | None) -> str:
    if hinted in {"ETF", "STOCK", "OTHER"}:
        return hinted
    code, _, exch = symbol.partition(".")
    if exch == "SH" and code.startswith(("51", "56", "58")):
        return "ETF"
    if exch == "SZ" and code.startswith(("15", "16")):
        return "ETF"
    if _SYMBOL_RE.fullmatch(symbol):
        return "STOCK"
    return "OTHER"


def _norm_header(cell: str) -> str:
    text = str(cell or "").strip().replace(" ", "").replace("\u3000", "")
    text = re.sub(r"（.*?）|\(.*?\)", "", text)
    return text.lower() if text.isascii() else text


def _match_field(cell: str, aliases: dict[str, str]) -> str | None:
    key = _norm_header(cell)
    if not key:
        return None
    if key in aliases:
        return aliases[key]
    contained = [alias for alias in aliases if alias in key]
    if not contained:
        return None
    best = max(contained, key=len)
    return aliases[best]


def _parse_table(
    text: str,
    aliases: dict[str, str],
    *,
    required: tuple[str, ...],
) -> tuple[dict[str, list[int]] | None, list[list[str]]]:
    lines = [line.strip("\ufeff") for line in text.splitlines()]
    lines = [line for line in lines if line.strip() and not line.strip().startswith("#")]
    if not lines:
        return None, []
    delimiter = "\t" if any("\t" in line for line in lines) else "," if any("," in line for line in lines) else "ws"
    parsed_lines = [_split_line(line, delimiter) for line in lines]
    header_at = None
    header: dict[str, list[int]] | None = None
    for index, cells in enumerate(parsed_lines[:40]):
        mapping = _map_header(cells, aliases)
        if all(field in mapping for field in required):
            header_at = index
            header = mapping
            break
    if header is None or header_at is None:
        return None, []
    return header, parsed_lines[header_at + 1 :]


def _split_line(line: str, delimiter: str) -> list[str]:
    if delimiter in {",", "\t"}:
        return next(csv.reader(io.StringIO(line), delimiter=delimiter))
    return [cell for cell in re.split(r"\s+", line.strip()) if cell != ""]


def _map_header(cells: list[str], aliases: dict[str, str]) -> dict[str, list[int]]:
    mapping: dict[str, list[int]] = {}
    for index, cell in enumerate(cells):
        field = _match_field(cell, aliases)
        if field is None:
            continue
        mapping.setdefault(field, []).append(index)
    return mapping


def _cell(cells: list[str], header: dict[str, list[int]], field: str) -> str:
    indexes = header.get(field) or []
    if not indexes:
        return ""
    index = indexes[0]
    if index >= len(cells):
        return ""
    return str(cells[index] or "")


def _sum_cells(cells: list[str], indexes: list[int]) -> float:
    total = 0.0
    for index in indexes:
        if index >= len(cells):
            continue
        value = _num(cells[index])
        if value is not None:
            total += value
    return total


def _num(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text or text in {"--", "—", "-", "N/A", "nan", "None"}:
        return None
    text = (
        text.replace(",", "")
        .replace("，", "")
        .replace("¥", "")
        .replace("￥", "")
        .replace("元", "")
        .replace("%", "")
        .replace("股", "")
        .replace(" ", "")
    )
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value


def _parse_date(raw: str) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{8}", text):
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    cleaned = text.replace(".", "-").replace("/", "-")
    head = cleaned[:10]
    try:
        return date.fromisoformat(head)
    except ValueError:
        return None


def _map_side(raw: str) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    upper = text.upper()
    if any(token in text for token in ("卖出", "证券卖出", "赎回", "卖")) or upper in {"SELL", "S"}:
        return "SELL"
    if any(token in text for token in ("买入", "证券买入", "申购", "买")) or upper in {"BUY", "B"}:
        return "BUY"
    return None


def _is_summary_row(cells: list[str]) -> bool:
    for cell in cells:
        key = _norm_header(cell)
        if key in _SUMMARY_WORDS:
            return True
    return False


def _merge_holdings(rows: list[BrokerHoldingInput]) -> list[BrokerHoldingInput]:
    grouped: dict[str, BrokerHoldingInput] = {}
    order: list[str] = []
    for row in rows:
        symbol = normalize_cn_symbol(row.symbol)
        if not symbol:
            continue
        current = BrokerHoldingInput(
            symbol=symbol,
            name=row.name,
            shares=int(row.shares),
            available_shares=row.available_shares,
            avg_cost=float(row.avg_cost),
            market_price=row.market_price,
            market_value=row.market_value,
            unrealized_pnl=row.unrealized_pnl,
            source=row.source,
        )
        prev = grouped.get(symbol)
        if prev is None:
            grouped[symbol] = current
            order.append(symbol)
            continue
        total_shares = prev.shares + current.shares
        if total_shares <= 0:
            continue
        avg_cost = (prev.avg_cost * prev.shares + current.avg_cost * current.shares) / total_shares
        available = prev.available_shares
        if prev.available_shares is not None or current.available_shares is not None:
            available = int(prev.available_shares or 0) + int(current.available_shares or 0)
        market_value = prev.market_value
        if prev.market_value is not None or current.market_value is not None:
            market_value = float(prev.market_value or 0.0) + float(current.market_value or 0.0)
        unrealized = prev.unrealized_pnl
        if prev.unrealized_pnl is not None or current.unrealized_pnl is not None:
            unrealized = float(prev.unrealized_pnl or 0.0) + float(current.unrealized_pnl or 0.0)
        grouped[symbol] = BrokerHoldingInput(
            symbol=symbol,
            name=current.name or prev.name,
            shares=total_shares,
            available_shares=available,
            avg_cost=avg_cost,
            market_price=current.market_price if current.market_price is not None else prev.market_price,
            market_value=market_value,
            unrealized_pnl=unrealized,
            source=current.source or prev.source,
        )
    return [grouped[symbol] for symbol in order if grouped[symbol].shares > 0]


def _trade_key(row: BrokerTradeInput) -> tuple[object, ...]:
    return (
        row.trade_date.isoformat(),
        normalize_cn_symbol(row.symbol),
        row.side,
        int(row.shares),
        round(float(row.price), 6),
        round(float(row.fee), 4),
        round(float(row.amount or 0.0), 4),
    )


def _merge_trade_sources(structured: list[BrokerTradeInput], parsed: list[BrokerTradeInput]) -> list[BrokerTradeInput]:
    if not structured:
        return list(parsed)
    if not parsed:
        return list(structured)
    seen = {_trade_key(row) for row in structured}
    merged = list(structured)
    for row in parsed:
        key = _trade_key(row)
        if key in seen:
            continue
        seen.add(key)
        merged.append(row)
    return merged


def _normalized_holding(row: BrokerHoldingInput, broker: str) -> BrokerHoldingInput:
    return row.model_copy(update={"symbol": normalize_cn_symbol(row.symbol), "source": row.source or broker})


def _normalized_trade(row: BrokerTradeInput, broker: str) -> BrokerTradeInput:
    return row.model_copy(update={"symbol": normalize_cn_symbol(row.symbol), "source": row.source or broker})


def _load_holding_inputs(conn: sqlite3.Connection, account_label: str) -> list[BrokerHoldingInput]:
    rows = conn.execute(
        "SELECT symbol, name, shares, available_shares, avg_cost, market_price, market_value, unrealized_pnl, source "
        "FROM broker_holdings WHERE account_label=?",
        (account_label,),
    ).fetchall()
    return [
        BrokerHoldingInput(
            symbol=row["symbol"],
            name=row["name"],
            shares=int(row["shares"]),
            available_shares=None if row["available_shares"] is None else int(row["available_shares"]),
            avg_cost=float(row["avg_cost"]),
            market_price=None if row["market_price"] is None else float(row["market_price"]),
            market_value=None if row["market_value"] is None else float(row["market_value"]),
            unrealized_pnl=None if row["unrealized_pnl"] is None else float(row["unrealized_pnl"]),
            source=row["source"],
        )
        for row in rows
    ]


def _existing_trade_keys(conn: sqlite3.Connection, account_label: str) -> set[tuple[object, ...]]:
    rows = conn.execute(
        "SELECT trade_date, symbol, side, shares, price, amount, fee FROM broker_trades WHERE account_label=?",
        (account_label,),
    ).fetchall()
    keys: set[tuple[object, ...]] = set()
    for row in rows:
        keys.add(
            (
                str(row["trade_date"])[:10],
                normalize_cn_symbol(row["symbol"]),
                row["side"],
                int(row["shares"]),
                round(float(row["price"]), 6),
                round(float(row["fee"]), 4),
                round(float(row["amount"] or 0.0), 4),
            )
        )
    return keys


def _as_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _index_bars(bars: pl.DataFrame | None) -> dict[str, dict[str, object]]:
    if bars is None or not isinstance(bars, pl.DataFrame) or bars.is_empty():
        return {}
    renamed = {column: column.lower() for column in bars.columns}
    frame = bars.rename(renamed)
    if "symbol" not in frame.columns or "close" not in frame.columns:
        return {}
    date_col = "trade_date" if "trade_date" in frame.columns else None
    grouped: dict[str, list[dict[str, object]]] = {}
    for record in frame.iter_rows(named=True):
        symbol = normalize_cn_symbol(str(record.get("symbol") or ""))
        close = record.get("close")
        if not symbol or close is None:
            continue
        try:
            close_val = float(close)
        except (TypeError, ValueError):
            continue
        pre = record.get("pre_close")
        try:
            pre_val = None if pre is None else float(pre)
        except (TypeError, ValueError):
            pre_val = None
        asset = record.get("asset_type")
        grouped.setdefault(symbol, []).append(
            {
                "trade_date": _as_date(record.get(date_col)) if date_col else None,
                "close": close_val,
                "pre_close": pre_val,
                "asset_type": None if asset is None else str(asset),
            }
        )
    indexed: dict[str, dict[str, object]] = {}
    for symbol, rows in grouped.items():
        rows.sort(key=lambda item: (item["trade_date"] is None, item["trade_date"] or date.min))
        closes = [float(item["close"]) for item in rows]
        returns: list[tuple[date, float]] = []
        for prev, cur in pairwise(rows):
            prev_close = float(prev["close"])
            if prev_close <= 0 or cur["trade_date"] is None:
                continue
            returns.append((cur["trade_date"], float(cur["close"]) / prev_close - 1.0))  # type: ignore[arg-type]
        window = returns[-20:]
        vol = None
        if len(window) >= 2:
            vol = float(np.std([value for _, value in window], ddof=1) * math.sqrt(252) * 100.0)
        mom = None
        if len(closes) >= 21 and closes[-21] > 0:
            mom = (closes[-1] / closes[-21] - 1.0) * 100.0
        last = rows[-1]
        pre_close = last["pre_close"]
        if (pre_close is None or float(pre_close) <= 0) and len(rows) >= 2:
            pre_close = float(rows[-2]["close"])
        indexed[symbol] = {
            "close": float(last["close"]),
            "pre_close": None if pre_close is None else float(pre_close),
            "trade_date": last["trade_date"],
            "asset_type": last["asset_type"],
            "vol": vol,
            "mom": mom,
            "returns": window,
        }
    return indexed


def _strategy_consensus(
    ledger: PaperLedger | None,
) -> tuple[dict[str, float], dict[str, list[str]], dict[str, dict[str, object]]]:
    if ledger is None:
        return {}, {}, {}
    strategies = [spec for spec in ledger.list_strategies() if spec.active]
    if not strategies:
        return {}, {}, {}
    per_symbol: dict[str, list[float]] = {}
    support: dict[str, list[str]] = {}
    meta: dict[str, dict[str, object]] = {}
    for spec in strategies:
        best: dict[str, object] = {}
        for signal in ledger.get_latest_signals(spec.strategy_id):
            if signal.action == "SELL" or signal.target_weight_pct <= 0:
                continue
            symbol = normalize_cn_symbol(signal.symbol)
            current = best.get(symbol)
            if current is None or signal.target_weight_pct > current.target_weight_pct:  # type: ignore[attr-defined]
                best[symbol] = signal
        for symbol, signal in best.items():
            per_symbol.setdefault(symbol, []).append(float(signal.target_weight_pct))  # type: ignore[attr-defined]
            support.setdefault(symbol, []).append(spec.name or spec.strategy_id)
            meta[symbol] = {
                "name": signal.name,  # type: ignore[attr-defined]
                "asset_type": signal.asset_type,  # type: ignore[attr-defined]
                "ref_close": float(signal.ref_close),  # type: ignore[attr-defined]
            }
    count = len(strategies)
    consensus = {symbol: sum(weights) / count for symbol, weights in per_symbol.items()}
    return consensus, support, meta


def _action_for_holding(
    *,
    votes: int,
    weight: float,
    gap: float,
    unrealized_return: float,
    mom: float | None,
) -> tuple[str, str]:
    weak_mom = mom is not None and mom < -8.0
    unsupported_heavy = votes == 0 and weight >= 25.0
    if votes == 0 and (unrealized_return <= -10.0 or weak_mom or unsupported_heavy):
        reasons: list[str] = []
        if unrealized_return <= -10.0:
            reasons.append("浮亏超过 10%")
        if weak_mom:
            reasons.append("20日动量低于 -8%")
        if unsupported_heavy:
            reasons.append("单票权重达到 25% 且没有策略共识")
        return "EXIT", "无策略投票，" + "、".join(reasons)
    if weight > 25.0 or (gap > 8.0 and votes == 0):
        if weight > 25.0:
            return "TRIM", "单票权重大于 25%，集中度风险"
        return "TRIM", "相对策略共识超配且没有任何策略投票"
    if votes >= 2 and gap < -3.0:
        return "ADD", "至少两套活跃策略共识看多，当前权重低于共识超过 3 个百分点"
    return "KEEP", "未触发退出、减仓或加仓规则"


def _diagnosis_from_draft(item: dict[str, object]) -> BrokerHoldingDiagnosis:
    return BrokerHoldingDiagnosis(
        symbol=str(item["symbol"]),
        name=str(item["name"]),
        asset_type=item["asset_type"],  # type: ignore[arg-type]
        shares=int(item["shares"]),
        available_shares=int(item["available_shares"]),
        avg_cost=float(item["avg_cost"]),
        latest_price=float(item["latest_price"]),
        latest_date=item["latest_date"],  # type: ignore[arg-type]
        market_value=float(item["market_value"]),
        weight_pct=float(item["weight_pct"]),
        daily_pnl=float(item["daily_pnl"]),
        daily_return_pct=float(item["daily_return_pct"]),
        unrealized_pnl=float(item["unrealized_pnl"]),
        unrealized_return_pct=float(item["unrealized_return_pct"]),
        vol_20d_ann_pct=None if item["vol_20d_ann_pct"] is None else float(item["vol_20d_ann_pct"]),
        mom_20d_pct=None if item["mom_20d_pct"] is None else float(item["mom_20d_pct"]),
        strategy_votes=int(item["strategy_votes"]),
        supporting_strategies=list(item["supporting_strategies"]),  # type: ignore[arg-type]
        consensus_target_weight_pct=float(item["consensus_target_weight_pct"]),
        weight_gap_pct=float(item["weight_gap_pct"]),
        action_advice=item["action_advice"],  # type: ignore[arg-type]
        advice_reason=str(item["advice_reason"]),
    )


def _buy_new_suggestions(
    consensus: dict[str, float],
    support: dict[str, list[str]],
    meta: dict[str, dict[str, object]],
    owned: set[str],
    quotes: dict[str, dict[str, object]],
) -> list[BrokerHoldingDiagnosis]:
    suggestions: list[BrokerHoldingDiagnosis] = []
    for symbol, target in consensus.items():
        if symbol in owned or target <= 0:
            continue
        info = meta.get(symbol, {})
        quote = quotes.get(symbol)
        price = float(quote["close"]) if quote and quote["close"] else float(info.get("ref_close") or 0.0)
        asset = _asset_type(symbol, str(info.get("asset_type") or "") or (quote["asset_type"] if quote else None))
        suggestions.append(
            BrokerHoldingDiagnosis(
                symbol=symbol,
                name=str(info.get("name") or ""),
                asset_type=asset,  # type: ignore[arg-type]
                shares=0,
                available_shares=0,
                avg_cost=0.0,
                latest_price=price,
                latest_date=quote["trade_date"] if quote else None,  # type: ignore[arg-type]
                market_value=0.0,
                weight_pct=0.0,
                consensus_target_weight_pct=float(target),
                weight_gap_pct=-float(target),
                strategy_votes=len(support.get(symbol, [])),
                supporting_strategies=list(support.get(symbol, [])),
                action_advice="BUY_NEW",
                advice_reason="活跃策略共识持有、当前账户未持仓",
                vol_20d_ann_pct=None if not quote or quote["vol"] is None else float(quote["vol"]),
                mom_20d_pct=None if not quote or quote["mom"] is None else float(quote["mom"]),
            )
        )
    suggestions.sort(key=lambda row: (-row.consensus_target_weight_pct, -row.strategy_votes, row.symbol))
    return suggestions[:8]


def _rebalance_suggestions(
    holdings: list[BrokerHoldingDiagnosis],
    buy_new: list[BrokerHoldingDiagnosis],
) -> list[BrokerHoldingDiagnosis]:
    buckets = {"EXIT": [], "TRIM": [], "ADD": []}
    for row in holdings:
        if row.action_advice in buckets:
            buckets[row.action_advice].append(row)
    buckets["EXIT"].sort(key=lambda row: (row.unrealized_return_pct, -row.weight_pct, row.symbol))
    buckets["TRIM"].sort(key=lambda row: (-row.weight_pct, row.symbol))
    buckets["ADD"].sort(key=lambda row: (row.weight_gap_pct, row.symbol))
    return [*buckets["EXIT"][:5], *buckets["TRIM"][:5], *buckets["ADD"][:5], *buy_new]


def _overlap_pct(holdings: list[BrokerHoldingDiagnosis], consensus: dict[str, float]) -> float:
    user = {row.symbol: row.weight_pct for row in holdings}
    symbols = set(user) | set(consensus)
    return float(sum(min(user.get(symbol, 0.0), consensus.get(symbol, 0.0)) for symbol in symbols))


def _portfolio_vol(drafts: list[dict[str, object]], total_equity: float) -> float | None:
    if total_equity <= 0:
        return None
    series: list[dict[date, float]] = []
    weights: list[float] = []
    for item in drafts:
        returns = item["returns"]
        if not isinstance(returns, list) or len(returns) < 2:
            continue
        weight = float(item["market_value"]) / total_equity
        if weight <= 0:
            continue
        series.append({day: value for day, value in returns})
        weights.append(weight)
    if not series:
        return None
    common = set(series[0])
    for item in series[1:]:
        common &= set(item)
    ordered = sorted(common)
    weight_arr = np.array(weights, dtype=float)
    if len(ordered) >= 2:
        matrix = np.array([[item[day] for day in ordered] for item in series], dtype=float)
        if matrix.shape[0] == 1:
            var = float(np.var(matrix.reshape(-1), ddof=1)) * float(weight_arr[0] ** 2)
        else:
            cov = np.atleast_2d(np.cov(matrix, ddof=1))
            var = float(weight_arr @ cov @ weight_arr)
    else:
        var = 0.0
        for item, weight in zip(series, weights):
            values = [item[day] for day in sorted(item)]
            var += (weight**2) * float(np.var(values, ddof=1))
    if var < 0:
        var = 0.0
    return float(math.sqrt(var * 252) * 100.0)


def _risk_flags(
    holdings: list[BrokerHoldingDiagnosis],
    *,
    hhi: float,
    overlap: float,
    port_vol: float | None,
    ledger_compared: bool,
) -> list[str]:
    flags: list[str] = []
    if any(row.weight_pct >= 25.0 for row in holdings):
        flags.append("单票集中度超 25%")
    if hhi >= 0.25:
        flags.append("持仓集中度 HHI 偏高")
    if ledger_compared and overlap < 30.0:
        flags.append("与量化策略共识重合度偏低")
    if any(row.unrealized_return_pct <= -10.0 for row in holdings):
        flags.append("浮亏超 10% 未止损警告")
    if port_vol is not None and port_vol > 40.0:
        flags.append("组合年化波动率偏高")
    return flags


def _fifo_realized(trade_rows: list[sqlite3.Row]) -> float:
    books: dict[str, list[list[float]]] = {}
    realized = 0.0
    ordered = sorted(
        trade_rows,
        key=lambda row: (str(row["trade_date"]), 0 if row["side"] == "BUY" else 1, int(row["trade_id"])),
    )
    for row in ordered:
        symbol = str(row["symbol"])
        shares = int(row["shares"])
        if shares <= 0:
            continue
        price = float(row["price"])
        fee = float(row["fee"] or 0.0)
        lots = books.setdefault(symbol, [])
        if row["side"] == "BUY":
            unit = (price * shares + fee) / shares
            lots.append([float(shares), unit])
            continue
        left = shares
        while left > 0 and lots:
            take = min(left, int(lots[0][0]))
            fee_part = fee * (take / shares)
            realized += take * price - fee_part - take * lots[0][1]
            lots[0][0] -= take
            left -= take
            if lots[0][0] <= 1e-9:
                lots.pop(0)
        if left > 0:
            realized += left * price - fee * (left / shares)
    return float(realized)


__all__ = [
    "BrokerPortfolioStore",
    "normalize_cn_symbol",
    "parse_tonghuashun_holdings",
    "parse_tonghuashun_trades",
]
