#!/usr/bin/env python3
"""Daily market sync and paper-trading operations pipeline.

Incremental by default: one sync step plus a one-session paper step.
Writes a Markdown and JSON report. An optional webhook is best-effort.
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
_QUANT_CORE_SRC = _REPO_ROOT / "packages" / "quant-core" / "src"
if str(_QUANT_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(_QUANT_CORE_SRC))

import polars as pl  # noqa: E402

from quant_core.lake.store import QuantLake  # noqa: E402
from quant_core.lake.sync_pipeline import compute_disk_budget, run_market_sync  # noqa: E402
from quant_core.paper import PaperLedger, PaperTradingEngine  # noqa: E402
from quant_core.schemas import MarketSyncRequest  # noqa: E402
from quant_core.strategies.registry import get_paper_strategy_specs  # noqa: E402

LOG = logging.getLogger("quantlab.daily")
SHANGHAI = ZoneInfo("Asia/Shanghai")
REQUIRED_UNIVERSES = ("CN_ETF", "CN_ALL", "CSI300", "CSI500", "US_CORE")
WEBHOOK_ENV_KEYS = ("QUANTLAB_DAILY_WEBHOOK_URL", "FEISHU_WEBHOOK_URL")


def _parse_date(value: str) -> date:
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    default_lake = os.environ.get("QUANT_LAKE_DIR", "data/quant-lake")
    parser = argparse.ArgumentParser(
        description="Daily incremental QuantLake sync and paper-trading report",
    )
    parser.add_argument("--mode", choices=("incremental", "full"), default="incremental")
    parser.add_argument("--lake-dir", default=default_lake)
    parser.add_argument("--start-date", type=_parse_date, default=date(2024, 2, 1))
    parser.add_argument("--sim-start-date", type=_parse_date, default=date(2026, 2, 2))
    parser.add_argument(
        "--reset-paper",
        action="store_true",
        help="Replay paper trading from --sim-start-date. Default is a one-day incremental step.",
    )
    parser.add_argument("--skip-sync", action="store_true")
    parser.add_argument("--skip-paper", action="store_true")
    parser.add_argument("--report-dir", default="data/reports/daily")
    parser.add_argument("--json", action="store_true", help="Also print the report JSON to stdout")
    return parser


def _dump(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _dump(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_dump(item) for item in value]
    return value


def _public_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(Path.cwd().resolve()))
    except ValueError:
        return path.name


def _webhook_url() -> str:
    for key in WEBHOOK_ENV_KEYS:
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return ""


def _load_universes(specs: list[Any]) -> list[str]:
    ordered = list(REQUIRED_UNIVERSES)
    seen = set(ordered)
    for spec, _strategy in specs:
        universe_id = str(getattr(spec, "universe_id", "") or "")
        if universe_id and universe_id not in seen:
            ordered.append(universe_id)
            seen.add(universe_id)
    return ordered


def _load_bars(lake: QuantLake, universe_ids: list[str], snapshot_id: str) -> dict[str, pl.DataFrame]:
    from quant_core.paper.engine import ensure_asset_type

    bars: dict[str, pl.DataFrame] = {}
    for universe_id in universe_ids:
        query_universe = "CN_ETF" if universe_id == "CN_ETF_LIQUID" else universe_id
        try:
            frame = ensure_asset_type(lake.load_bars(query_universe, snapshot_id=snapshot_id))
        except (FileNotFoundError, ValueError) as exc:
            LOG.warning("bars unavailable universe=%s snapshot=%s error=%s", universe_id, snapshot_id, exc)
            frame = pl.DataFrame()
        bars[universe_id] = frame
        LOG.info("bars universe=%s rows=%s snapshot=%s", universe_id, frame.height, snapshot_id)
    return bars


def _disk_budget(lake: QuantLake, warnings: list[str]) -> Any | None:
    try:
        return compute_disk_budget(lake)
    except NotImplementedError:
        warnings.append("disk budget helper is not implemented yet; report continues without it")
        LOG.warning("compute_disk_budget is not implemented; continuing without a disk budget")
        return None


def _dashboard(ledger: PaperLedger, snapshot_id: str, disk_budget: Any | None) -> Any:
    """Call get_dashboard with disk_budget when that parameter exists.

    The published ledger currently stores disk_budget on the response and does
    not accept it as an argument. Attach the measured budget after the call.
    """
    params = inspect.signature(ledger.get_dashboard).parameters
    kwargs: dict[str, Any] = {"snapshot_id": snapshot_id}
    if "disk_budget" in params:
        kwargs["disk_budget"] = disk_budget
    dashboard = ledger.get_dashboard(**kwargs)
    if disk_budget is not None and getattr(dashboard, "disk_budget", None) is None:
        copier = getattr(dashboard, "model_copy", None)
        if callable(copier):
            dashboard = copier(update={"disk_budget": disk_budget})
    return dashboard


def _leaderboard(dashboard: Any) -> list[dict[str, Any]]:
    rows = []
    for overview in getattr(dashboard, "strategies", []) or []:
        spec = overview.spec
        rows.append(
            {
                "strategy_id": spec.strategy_id,
                "name": spec.name,
                "universe_id": spec.universe_id,
                "daily_pnl": overview.daily_pnl,
                "daily_return_pct": overview.daily_return_pct,
                "cum_pnl": overview.cum_pnl,
                "cum_return_pct": overview.cum_return_pct,
                "sharpe": overview.sharpe,
                "max_dd_pct": overview.max_dd_pct,
                "buy_fill_rate_pct": overview.buy_fill_rate_pct,
                "nav": overview.nav,
                "as_of_date": overview.as_of_date.isoformat(),
            }
        )
    rows.sort(key=lambda item: (-float(item["cum_pnl"]), item["strategy_id"]))
    for index, row in enumerate(rows, start=1):
        row["rank"] = index
    return rows


def _ranking_rows(items: list[Any]) -> list[dict[str, Any]]:
    rows = []
    for item in items or []:
        raw = _dump(item)
        rows.append(
            {
                "rank": raw.get("rank"),
                "strategy_id": raw.get("strategy_id"),
                "strategy_name": raw.get("strategy_name"),
                "symbol": raw.get("symbol"),
                "name": raw.get("name"),
                "asset_type": raw.get("asset_type"),
                "trade_date": raw.get("trade_date"),
                "daily_pnl": raw.get("daily_pnl"),
                "daily_return_pct": raw.get("daily_return_pct"),
                "cum_pnl": raw.get("cum_pnl"),
                "cum_return_pct": raw.get("cum_return_pct"),
                "market_value": raw.get("market_value"),
                "weight_pct": raw.get("weight_pct"),
            }
        )
    return rows


def _signal_rows(dashboard: Any) -> list[dict[str, Any]]:
    rows = []
    for signal in getattr(dashboard, "actionable_signals", []) or []:
        if signal.action not in {"BUY", "SELL"}:
            continue
        rows.append(
            {
                "strategy_id": signal.strategy_id,
                "strategy_name": signal.strategy_name,
                "symbol": signal.symbol,
                "name": signal.name,
                "asset_type": signal.asset_type,
                "action": signal.action,
                "signal_date": signal.signal_date.isoformat(),
                "expected_exec_date": signal.expected_exec_date.isoformat(),
                "target_weight_pct": signal.target_weight_pct,
                "current_weight_pct": signal.current_weight_pct,
                "ref_close": signal.ref_close,
                "limit_guard_price": signal.limit_guard_price,
                "stop_loss_price": signal.stop_loss_price,
                "take_profit_price": signal.take_profit_price,
                "expected_buyability_pct": signal.expected_buyability_pct,
                "score": signal.score,
                "indicator_readings": dict(signal.indicator_readings or {}),
                "rationale": signal.rationale,
            }
        )
    return rows


def _money(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.2f}"


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2f}%"


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.{digits}f}"


def _price(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.4f}"


def _limit_cell(row: dict[str, Any]) -> str:
    guard = row.get("limit_guard_price")
    ref = row.get("ref_close") or 0
    if guard is None:
        return "—"
    if ref:
        gap = (float(guard) / float(ref) - 1.0) * 100.0
        return f"{float(guard):.4f} ({gap:+.2f}% vs close)"
    return f"{float(guard):.4f}"


def _indicators(readings: dict[str, Any]) -> str:
    if not readings:
        return "—"
    parts = [f"{key}={value:.4g}" if isinstance(value, float) else f"{key}={value}" for key, value in readings.items()]
    return ", ".join(parts)


def _md_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    if not rows:
        return ["_None._", ""]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    return lines


def _sync_section(sync: dict[str, Any] | None, budget: dict[str, Any] | None, skipped: bool) -> list[str]:
    lines = ["## Data Sync & Disk Budget Summary", ""]
    if skipped:
        lines.extend(["Sync skipped (`--skip-sync`).", ""])
    elif not sync:
        lines.extend(["Sync did not return a result.", ""])
    else:
        removed = sync.get("gc_removed_snapshots") or []
        removed_text = ", ".join(removed) if removed else "none"
        lines.extend(
            [
                f"- Mode: `{sync.get('mode')}`",
                f"- Status: `{sync.get('status')}`",
                f"- Snapshot: `{sync.get('snapshot_id') or '—'}`",
                f"- Window: {sync.get('start_date')} → {sync.get('end_date')}",
                f"- As of: {sync.get('as_of_date') or '—'}",
                f"- Counts: CN stocks {sync.get('cn_stock_count', 0)}, "
                f"CN ETFs {sync.get('cn_etf_count', 0)}, US {sync.get('us_symbol_count', 0)}",
                f"- Bars added / total: {sync.get('bars_added', 0)} / {sync.get('bars_total', 0)}",
                f"- 60m rows: {sync.get('intraday_60m_rows', 0)}; PIT financial rows: {sync.get('pit_financial_rows', 0)}",
                f"- QA: `{sync.get('qa_status')}`",
                f"- Disk: {_num(sync.get('disk_mb'))} MB",
                f"- GC removed snapshots: {removed_text}",
                f"- Duration: {_num(sync.get('duration_sec'))}s",
                "",
            ]
        )
        providers = sync.get("providers_used") or []
        if providers:
            lines.append("- Providers: " + ", ".join(f"`{name}`" for name in providers))
            lines.append("")
        for warning in sync.get("warnings") or []:
            lines.append(f"- Sync warning: {warning}")
        if sync.get("warnings"):
            lines.append("")
        if sync.get("reason"):
            lines.extend([f"- Reason: {sync.get('reason')}", ""])
    if budget:
        lines.extend(
            [
                "### Disk budget",
                "",
                f"- Lake: {_num(budget.get('lake_size_mb'))} MB "
                f"(raw {_num(budget.get('raw_cache_mb'))} / canonical {_num(budget.get('canonical_mb'))} / "
                f"state {_num(budget.get('state_db_mb'))})",
                f"- Snapshots: {budget.get('snapshot_count')}",
                f"- Host free / total: {_num(budget.get('disk_free_gb'))} / {_num(budget.get('disk_total_gb'))} GB",
                f"- Projected annual: {_num(budget.get('projected_annual_mb'))} MB",
                f"- Retention: {budget.get('retention_policy')}",
                f"- Tier: `{budget.get('storage_tier')}`; within budget: `{budget.get('within_budget')}`",
                f"- Recommendation: {budget.get('recommendation') or '—'}",
                "",
            ]
        )
    else:
        lines.extend(["Disk budget unavailable.", ""])
    return lines


def _leaderboard_section(rows: list[dict[str, Any]], skipped: bool) -> list[str]:
    lines = ["## 5-Strategy Paper Trading Leaderboard", ""]
    lines.append("Today's PnL, cumulative PnL since February 2026, Sharpe, max drawdown, and buy fill rate.")
    lines.append("")
    if skipped:
        lines.extend(["Paper trading skipped (`--skip-paper`).", ""])
        return lines
    table = _md_table(
        ["Rank", "Strategy", "Today PnL", "Cum PnL", "Sharpe", "MaxDD", "Buy Fill"],
        [
            [
                str(row["rank"]),
                f"{row['name']} (`{row['strategy_id']}`)",
                _money(row["daily_pnl"]),
                _money(row["cum_pnl"]),
                _num(row["sharpe"], 3),
                _pct(row["max_dd_pct"]),
                _pct(row["buy_fill_rate_pct"]),
            ]
            for row in rows
        ],
    )
    lines.extend(table)
    return lines


def _pnl_section(title: str, gainers: list[dict[str, Any]], losers: list[dict[str, Any]], field: str) -> list[str]:
    lines = [f"## {title}", ""]

    def _body(subtitle: str, items: list[dict[str, Any]]) -> list[str]:
        block = [f"### {subtitle}", ""]
        block.extend(
            _md_table(
                ["Rank", "Strategy", "Symbol", "Name", "PnL", "Return"],
                [
                    [
                        str(item.get("rank") or "—"),
                        str(item.get("strategy_name") or item.get("strategy_id") or "—"),
                        str(item.get("symbol") or "—"),
                        str(item.get("name") or "—"),
                        _money(item.get(field)),
                        _pct(item.get("daily_return_pct" if field == "daily_pnl" else "cum_return_pct")),
                    ]
                    for item in items
                ],
            )
        )
        return block

    lines.extend(_body("Top gainers", gainers))
    lines.extend(_body("Top losers", losers))
    return lines


def _signal_section(rows: list[dict[str, Any]], skipped: bool) -> list[str]:
    lines = ["## Next-Session Actionable Buy/Sell Signal Sheet", ""]
    lines.append("明日可执行买卖指标清单。限价保护 uses the engine limit-guard price versus the signal close.")
    lines.append("")
    if skipped:
        lines.extend(["Paper trading skipped.", ""])
        return lines
    table_rows = []
    for row in rows:
        table_rows.append(
            [
                row["action"],
                row["expected_exec_date"],
                f"{row['strategy_name']} (`{row['strategy_id']}`)",
                f"{row['symbol']} {row['name']}",
                _pct(row["target_weight_pct"]),
                _price(row["ref_close"]),
                _limit_cell(row),
                f"SL {_price(row['stop_loss_price'])} / TP {_price(row['take_profit_price'])}",
                _indicators(row["indicator_readings"]),
                (row.get("rationale") or "—").replace("|", "/"),
            ]
        )
    lines.extend(
        _md_table(
            ["Side", "Exec", "Strategy", "Symbol", "Target W", "Ref Close", "Limit Guard", "SL / TP", "Indicators", "Rationale"],
            table_rows,
        )
    )
    return lines


def render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        f"# QuantLab Daily Report — {payload['report_date']}",
        "",
        f"Generated at {payload['generated_at']}.",
        "",
    ]
    if payload.get("warnings"):
        lines.append("## Warnings")
        lines.append("")
        for warning in payload["warnings"]:
            lines.append(f"- {warning}")
        lines.append("")
    lines.extend(_sync_section(payload.get("sync"), payload.get("disk_budget"), payload.get("skip_sync", False)))
    paper = payload.get("paper") or {}
    lines.extend(_leaderboard_section(paper.get("leaderboard") or [], payload.get("skip_paper", False)))
    if not payload.get("skip_paper"):
        totals = paper.get("totals") or {}
        if totals:
            lines.extend(
                [
                    f"Book NAV {_money(totals.get('total_nav'))} "
                    f"(day {_money(totals.get('total_daily_pnl'))}, "
                    f"cum {_money(totals.get('total_cum_pnl'))}, "
                    f"buy fill {_pct(totals.get('overall_buy_fill_rate_pct'))}).",
                    "",
                ]
            )
        lines.extend(
            _pnl_section(
                "Daily Top Gainers & Top Losers (当日盈收/亏损排序)",
                paper.get("daily_gainers") or [],
                paper.get("daily_losers") or [],
                "daily_pnl",
            )
        )
        lines.extend(
            _pnl_section(
                "Cumulative Top Gainers & Top Losers (2月以来累计盈收/亏损排序)",
                paper.get("cum_gainers") or [],
                paper.get("cum_losers") or [],
                "cum_pnl",
            )
        )
    else:
        lines.extend(
            [
                "## Daily Top Gainers & Top Losers (当日盈收/亏损排序)",
                "",
                "Paper trading skipped.",
                "",
                "## Cumulative Top Gainers & Top Losers (2月以来累计盈收/亏损排序)",
                "",
                "Paper trading skipped.",
                "",
            ]
        )
    lines.extend(_signal_section(paper.get("actionable_signals") or [], payload.get("skip_paper", False)))
    return "\n".join(lines).rstrip() + "\n"


def _report_date(sync: dict[str, Any] | None, dashboard: Any) -> date:
    if dashboard is not None and getattr(dashboard, "as_of_date", None):
        return dashboard.as_of_date
    if sync and sync.get("as_of_date"):
        raw = sync["as_of_date"]
        if isinstance(raw, date) and not isinstance(raw, datetime):
            return raw
        return date.fromisoformat(str(raw)[:10])
    return datetime.now(SHANGHAI).date()


def _build_payload(
    *,
    sync_result: Any | None,
    dashboard: Any | None,
    paper_summary: dict[str, Any] | None,
    disk_budget: Any | None,
    warnings: list[str],
    skip_sync: bool,
    skip_paper: bool,
    report_date: date,
) -> dict[str, Any]:
    sync = _dump(sync_result)
    budget = _dump(disk_budget if disk_budget is not None else getattr(dashboard, "disk_budget", None))
    paper: dict[str, Any] | None = None
    if dashboard is not None:
        paper = {
            "as_of_date": dashboard.as_of_date.isoformat(),
            "snapshot_id": dashboard.snapshot_id,
            "sim_start_date": dashboard.sim_start_date.isoformat(),
            "totals": {
                "total_initial_capital": dashboard.total_initial_capital,
                "total_nav": dashboard.total_nav,
                "total_daily_pnl": dashboard.total_daily_pnl,
                "total_daily_return_pct": dashboard.total_daily_return_pct,
                "total_cum_pnl": dashboard.total_cum_pnl,
                "total_cum_return_pct": dashboard.total_cum_return_pct,
                "overall_buy_fill_rate_pct": dashboard.overall_buy_fill_rate_pct,
            },
            "leaderboard": _leaderboard(dashboard),
            "daily_gainers": _ranking_rows(dashboard.position_daily_gainers),
            "daily_losers": _ranking_rows(dashboard.position_daily_losers),
            "cum_gainers": _ranking_rows(dashboard.position_cum_gainers),
            "cum_losers": _ranking_rows(dashboard.position_cum_losers),
            "actionable_signals": _signal_rows(dashboard),
            "run_summary": _dump(paper_summary),
        }
    elif skip_paper:
        paper = None
    return {
        "report_date": report_date.isoformat(),
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "skip_sync": skip_sync,
        "skip_paper": skip_paper,
        "warnings": list(warnings),
        "sync": sync,
        "disk_budget": budget,
        "paper": paper,
    }


def _write_reports(report_dir: Path, payload: dict[str, Any]) -> tuple[Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = report_dir / payload["report_date"]
    md_path = stem.with_suffix(".md")
    json_path = stem.with_suffix(".json")
    payload["report_files"] = {"md": _public_path(md_path), "json": _public_path(json_path)}
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    LOG.info("report md=%s json=%s", payload["report_files"]["md"], payload["report_files"]["json"])
    return md_path, json_path


def _summary_text(payload: dict[str, Any]) -> str:
    sync = payload.get("sync") or {}
    paper = payload.get("paper") or {}
    totals = paper.get("totals") or {}
    board = paper.get("leaderboard") or []
    top = board[0]["strategy_id"] if board else "—"
    signals = paper.get("actionable_signals") or []
    lines = [
        f"QuantLab daily {payload['report_date']}",
        (
            f"Sync {sync.get('status', 'skipped')} snap={sync.get('snapshot_id') or '—'} "
            f"qa={sync.get('qa_status', '—')} disk_mb={sync.get('disk_mb', '—')} "
            f"bars+={sync.get('bars_added', '—')}"
        ),
        (
            f"Paper nav={_money(totals.get('total_nav')) if totals else '—'} "
            f"day={_money(totals.get('total_daily_pnl')) if totals else '—'} "
            f"cum={_money(totals.get('total_cum_pnl')) if totals else '—'} "
            f"fill={_pct(totals.get('overall_buy_fill_rate_pct')) if totals else '—'}"
        ),
        f"Leader {top}; actionable signals {len(signals)}",
    ]
    if payload.get("warnings"):
        lines.append("Warnings: " + "; ".join(payload["warnings"][:3]))
    return "\n".join(lines)


def _post_webhook(url: str, payload: dict[str, Any]) -> None:
    text = _summary_text(payload)
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if "feishu" in host or "lark" in host:
        body: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"QuantLab Daily {payload['report_date']}"},
                    "template": "blue",
                },
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text}}],
            },
        }
    else:
        body = {"text": text, "report_date": payload["report_date"]}
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=raw,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read(1024)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        LOG.warning("webhook delivery failed (pipeline continues): %s", type(exc).__name__)


def _log_sync(result: Any) -> None:
    removed = list(getattr(result, "gc_removed_snapshots", []) or [])
    LOG.info(
        "sync snapshot_id=%s status=%s cn_stock=%s cn_etf=%s us=%s bars_added=%s bars_total=%s "
        "qa=%s disk_mb=%.2f gc_removed=%s",
        result.snapshot_id,
        result.status,
        result.cn_stock_count,
        result.cn_etf_count,
        result.us_symbol_count,
        result.bars_added,
        result.bars_total,
        result.qa_status,
        result.disk_mb,
        ",".join(removed) if removed else "none",
    )


def _sync_failed(result: Any) -> bool:
    return result.status == "failed" or result.qa_status == "fail"


def run_pipeline(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    warnings: list[str] = []
    exit_code = 0
    lake = QuantLake(root_dir=args.lake_dir)
    sync_result = None
    dashboard = None
    paper_summary = None
    disk_budget = None

    if not args.skip_sync:
        request = MarketSyncRequest(mode=args.mode, start_date=args.start_date)
        sync_result = run_market_sync(lake, request)
        _log_sync(sync_result)
        for warning in sync_result.warnings:
            warnings.append(str(warning))
        if _sync_failed(sync_result):
            exit_code = 1
            warnings.append(f"market sync hard failure status={sync_result.status} qa={sync_result.qa_status}")

    need_snapshot = not args.skip_paper
    latest = None
    if need_snapshot or sync_result is None:
        try:
            latest = lake.get_latest_snapshot()
        except (FileNotFoundError, OSError) as exc:
            if need_snapshot:
                raise RuntimeError(f"no QuantLake snapshot available for paper trading: {exc}") from exc
            warnings.append(f"latest snapshot unavailable: {exc}")

    if not args.skip_paper:
        if latest is None:
            raise RuntimeError("paper trading requires a published snapshot")
        specs = get_paper_strategy_specs()
        if not specs:
            warnings.append("no registered paper strategies")
        universe_ids = _load_universes(specs)
        bars = _load_bars(lake, universe_ids, latest.snapshot_id)
        ledger = PaperLedger(lake.db_path)
        engine = PaperTradingEngine(ledger)
        paper_summary = engine.run_backfill_or_step(
            specs,
            bars,
            start_date=args.sim_start_date,
            reset=args.reset_paper,
        )
        LOG.info(
            "paper as_of=%s strategies=%s reset=%s",
            paper_summary.get("as_of_date"),
            len(paper_summary.get("strategies") or {}),
            args.reset_paper,
        )
        disk_budget = _disk_budget(lake, warnings)
        dashboard = _dashboard(ledger, latest.snapshot_id, disk_budget)
    elif disk_budget is None and not args.skip_sync:
        disk_budget = _disk_budget(lake, warnings)

    report_day = _report_date(_dump(sync_result), dashboard)
    payload = _build_payload(
        sync_result=sync_result,
        dashboard=dashboard,
        paper_summary=paper_summary,
        disk_budget=disk_budget,
        warnings=warnings,
        skip_sync=args.skip_sync,
        skip_paper=args.skip_paper,
        report_date=report_day,
    )
    return payload, exit_code


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    args = build_parser().parse_args(argv)
    try:
        payload, exit_code = run_pipeline(args)
    except Exception as exc:
        LOG.error("daily pipeline failed: %s", exc)
        failure = {
            "report_date": datetime.now(SHANGHAI).date().isoformat(),
            "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "skip_sync": args.skip_sync,
            "skip_paper": args.skip_paper,
            "warnings": [f"hard failure: {type(exc).__name__}: {exc}"],
            "sync": None,
            "disk_budget": None,
            "paper": None,
        }
        try:
            _write_reports(Path(args.report_dir), failure)
        except OSError:
            LOG.error("failed to write the failure report")
        if args.json:
            print(json.dumps(failure, ensure_ascii=False, indent=2))
        return 1

    _write_reports(Path(args.report_dir), payload)
    url = _webhook_url()
    if url:
        _post_webhook(url, payload)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    LOG.info("daily pipeline exit=%s", exit_code)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
