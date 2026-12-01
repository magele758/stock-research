#!/usr/bin/env python3
"""Win4090 MiniQMT read-only bridge.

Pushes holdings and trades to the paper broker-import API.
This process never places, amends, or cancels orders. xtquant order methods are
hard-disabled even if a future edit calls them by mistake.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

import os
DEFAULT_ENDPOINT = os.environ.get("QUANT_HOLDINGS_IMPORT_URL", "http://127.0.0.1:8100/api/v1/paper/holdings/import")
_ORDER_METHODS = (
    "order_stock",
    "order_stock_async",
    "order_stock_sync",
    "cancel_order_stock",
    "cancel_order_stock_async",
    "cancel_order_stock_sysid",
)
_INSTALL_GUIDE = """
MiniQMT / xtquant 还不可用。本脚本是 100% 只读桥，不会下单。

Win4090（Windows 11）安装与用法：
1. 安装券商 MiniQMT / 极简 QMT，登录资金账号，确认 userdata_mini 目录。
   例：C:\\国金QMT交易端模拟\\userdata_mini
2. xtquant 随 QMT 发行，不在 PyPI。把安装目录下的 xtquant 加入 PYTHONPATH，
   或直接使用券商自带 Python。
3. 只读连一次（查询资产、持仓、成交后 POST，不下单）：
   python scripts\\miniqmt_readonly_bridge.py --qmt-path C:\\...\\userdata_mini --account-id 资金账号 --once
4. 没有 QMT 时，用同花顺导出表演练：
   python scripts/miniqmt_readonly_bridge.py --dry-run --sample-ths-csv holdings.csv --once
5. 循环推送：加上 --interval-sec 60，去掉 --once。
""".strip()


def _refuse_order_flags(argv: list[str]) -> None:
    blocked = [arg for arg in argv if arg.startswith("--order") or arg in {"--buy", "--sell", "--cancel"}]
    if blocked:
        raise SystemExit(f"read-only bridge refused order flags: {' '.join(blocked)}")


def _lock_readonly(trader: object) -> None:
    """Replace order/cancel callables so this process cannot submit orders."""

    def _blocked(name: str):
        def _inner(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError(f"read-only bridge refused {name}")

        return _inner

    for name in _ORDER_METHODS:
        setattr(trader, name, _blocked(name))


def _field(obj: object, *names: str, default: object = None) -> object:
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _trade_day(value: object) -> str | None:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) >= 13 and len(digits) <= 16:
        digits = digits[:8]
    if len(digits) >= 8:
        compact = digits[:8]
        return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    return None


def _map_xt_side(trade: object) -> str | None:
    raw = _field(trade, "order_type", "trade_type", "offset_flag", "side", "direction")
    text = str(raw or "").strip().upper()
    if raw in {23, 0} or text in {"23", "BUY", "B", "STOCK_BUY"} or "买" in str(raw or ""):
        return "BUY"
    if raw in {24, 1} or text in {"24", "SELL", "S", "STOCK_SELL"} or "卖" in str(raw or ""):
        return "SELL"
    return None


def payload_from_sample(path: str, *, account_label: str, cash_cny: float) -> dict[str, Any]:
    with open(path, encoding="utf-8-sig") as handle:
        text = handle.read()
    head = text.lstrip("\ufeff")[:400]
    is_trades = any(token in head for token in ("成交日期", "发生日期", "买卖标志", "业务名称"))
    body: dict[str, Any] = {
        "account_label": account_label,
        "broker": "tonghuashun",
        "holdings_text": "" if is_trades else text,
        "trades_text": text if is_trades else "",
        "holdings": [],
        "trades": [],
        "cash_cny": cash_cny,
        "replace_existing": True,
    }
    return body


def payload_from_xt(
    *,
    qmt_path: str,
    account_id: str,
    session_id: int,
    account_label: str,
    cash_cny: float | None,
) -> dict[str, Any]:
    try:
        from xtquant.xttrader import XtQuantTrader, XtQuantTraderCallback
        from xtquant.xttype import StockAccount
    except ImportError:
        print(_INSTALL_GUIDE, file=sys.stderr)
        raise SystemExit(2) from None

    class _Callback(XtQuantTraderCallback):
        def on_disconnected(self) -> None:
            print("miniqmt disconnected (read-only bridge will retry if looping)")

    trader = XtQuantTrader(qmt_path, int(session_id))
    trader.register_callback(_Callback())
    trader.start()
    try:
        account = StockAccount(account_id, "STOCK")
        connected = trader.connect()
        if connected not in (0, None):
            raise RuntimeError(f"xtquant connect returned {connected}")
        subscribe = getattr(trader, "subscribe", None)
        if callable(subscribe):
            subscribe(account)
        _lock_readonly(trader)
        asset = trader.query_stock_asset(account)
        positions = trader.query_stock_positions(account) or []
        trades = trader.query_stock_trades(account) or []
    finally:
        stop = getattr(trader, "stop", None)
        if callable(stop):
            stop()

    holdings: list[dict[str, Any]] = []
    for pos in positions:
        shares = _as_int(_field(pos, "volume", "can_use_volume", default=0))
        if shares <= 0:
            continue
        market_price = _as_float(_field(pos, "last_price", "current_price", default=0.0))
        market_value = _as_float(_field(pos, "market_value", default=0.0))
        holdings.append(
            {
                "symbol": str(_field(pos, "stock_code", "symbol", default="")),
                "name": str(_field(pos, "instrument_name", "stock_name", default="") or ""),
                "shares": shares,
                "available_shares": _as_int(_field(pos, "can_use_volume", default=shares), shares),
                "avg_cost": _as_float(_field(pos, "avg_price", "open_price", default=0.0)),
                "market_price": market_price or None,
                "market_value": market_value or None,
                "source": "miniqmt",
            }
        )
    trade_rows: list[dict[str, Any]] = []
    for trade in trades:
        side = _map_xt_side(trade)
        shares = _as_int(_field(trade, "traded_volume", "volume", default=0))
        price = _as_float(_field(trade, "traded_price", "price", default=0.0))
        trade_date = _trade_day(_field(trade, "traded_time", "trade_time", "traded_date"))
        if side is None or shares <= 0 or price <= 0 or trade_date is None:
            continue
        amount = _as_float(_field(trade, "traded_amount", "amount", default=price * shares))
        fee = _as_float(_field(trade, "commission", "fee", default=0.0))
        trade_rows.append(
            {
                "trade_date": trade_date,
                "symbol": str(_field(trade, "stock_code", "symbol", default="")),
                "name": str(_field(trade, "instrument_name", "stock_name", default="") or ""),
                "side": side,
                "shares": shares,
                "price": price,
                "amount": amount,
                "fee": fee,
                "source": "miniqmt",
            }
        )
    cash = cash_cny if cash_cny is not None else _as_float(_field(asset, "cash", "available_cash", default=0.0))
    return {
        "account_label": account_label,
        "broker": "miniqmt",
        "holdings_text": "",
        "trades_text": "",
        "holdings": holdings,
        "trades": trade_rows,
        "cash_cny": cash,
        "replace_existing": True,
    }


def post_payload(endpoint: str, payload: dict[str, Any], timeout: float) -> str:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _run_once(args: argparse.Namespace) -> int:
    print("READ-ONLY: querying positions/trades only, order APIs are disabled")
    if args.sample_ths_csv:
        payload = payload_from_sample(args.sample_ths_csv, account_label=args.account_label, cash_cny=args.cash_cny or 0.0)
    else:
        if not args.qmt_path or not args.account_id:
            print(_INSTALL_GUIDE, file=sys.stderr)
            print("live mode needs --qmt-path and --account-id", file=sys.stderr)
            return 2
        payload = payload_from_xt(
            qmt_path=args.qmt_path,
            account_id=args.account_id,
            session_id=args.session_id or int(time.time()) % 1_000_000,
            account_label=args.account_label,
            cash_cny=args.cash_cny,
        )
    summary = {
        "account_label": payload["account_label"],
        "broker": payload["broker"],
        "holdings": len(payload["holdings"]) or (1 if payload["holdings_text"] else 0),
        "trades": len(payload["trades"]) or (1 if payload["trades_text"] else 0),
        "endpoint": args.endpoint,
    }
    print(json.dumps(summary, ensure_ascii=False))
    if args.dry_run and not args.push:
        print(json.dumps(payload, ensure_ascii=False)[:4000])
        return 0
    try:
        body = post_payload(args.endpoint, payload, args.timeout)
    except urllib.error.URLError as exc:
        print(f"POST {args.endpoint} failed: {exc}", file=sys.stderr)
        return 1
    print(body[:2000])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Win4090 MiniQMT read-only bridge (never places orders). 只读，禁止下单。",
        epilog=_INSTALL_GUIDE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="paper broker import URL")
    parser.add_argument("--account-label", default="win4090_miniqmt")
    parser.add_argument("--qmt-path", default="", help="MiniQMT userdata_mini directory")
    parser.add_argument("--account-id", default="", help="stock account id")
    parser.add_argument("--session-id", type=int, default=0)
    parser.add_argument("--interval-sec", type=float, default=60.0)
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--once", action="store_true", help="query and push a single snapshot")
    parser.add_argument("--dry-run", action="store_true", help="do not connect xtquant; use --sample-ths-csv")
    parser.add_argument("--sample-ths-csv", default="", help="Tonghuashun holdings or trades export")
    parser.add_argument("--cash-cny", type=float, default=None)
    parser.add_argument("--push", action="store_true", help="with --dry-run, still POST the sample payload")
    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    _refuse_order_flags(args_list)
    args = build_parser().parse_args(args_list)
    if args.dry_run and not args.sample_ths_csv:
        print("dry-run requires --sample-ths-csv", file=sys.stderr)
        print(_INSTALL_GUIDE, file=sys.stderr)
        return 2
    while True:
        code = _run_once(args)
        if args.once or code == 2:
            return code
        if code != 0 and args.dry_run:
            return code
        time.sleep(max(1.0, float(args.interval_sec)))


if __name__ == "__main__":
    raise SystemExit(main())
