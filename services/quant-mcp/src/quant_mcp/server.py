"""Pro-Quant MCP server.

    python -m quant_mcp.server --transport streamable-http --host 127.0.0.1 --port 8101
    python -m quant_mcp.server --transport stdio

Uses MCP Python SDK v2 (`mcp.server.mcpserver.MCPServer`, formerly FastMCP).
Set `QUANT_MCP_BEARER_TOKEN` to require `Authorization: Bearer <token>` on the HTTP transport.
"""

from __future__ import annotations

import argparse
import functools
import hmac
import json
import os
import sys
from collections import Counter
from collections.abc import Callable
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from quant_api import deps
from quant_api.catalog import MCP_TOOL_NAMES
from quant_core.schemas import BrokerImportRequest

from . import envelope as E
from . import tools as T

INSTRUCTIONS = (
    "Pro-Quant deterministic quant research tools (PIT data lake, factor lab, CPCV/DSR gate, Barra CNE6, "
    "cvxpy optimizer, A-share microstructure backtest, shadow drift, glossary, formal verification, regime and "
    "capacity analysis, cluster research ledger, paper leaderboard, free-market sync, action plan and local "
    "holdings import; 27 tools). "
    "Every response is a McpEnvelope JSON <= 8 KiB; "
    "large tables are returned as quant-artifact:// references. Long jobs: pass async_mode=true and poll by calling "
    "the same tool with job_id. No live broker connection or order placement. Never present outputs as "
    "investment advice."
)

# Appended when catalog.py (owned by the API worker) has not published them yet.
V5_TOOL_NAMES = ["quant_action_plan", "quant_ths_import", "quant_ths_evaluate"]


def _svc() -> Any:
    """QuantApiService instance. Methods are wired in parallel by the API worker."""
    from quant_api import service as svc_mod

    factory = getattr(svc_mod, "get_quant_service", None) or getattr(svc_mod, "get_service", None)
    if callable(factory):
        return factory()
    cls = getattr(svc_mod, "QuantApiService", None)
    if cls is None:
        raise deps.ServiceUnavailable("QuantApiService is not wired", code="DATA_STALE")
    try:
        return cls()
    except TypeError:
        return cls(deps.get_lake())


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _dump(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return json.loads(json.dumps(value, default=str))
    raise TypeError(f"unexpected payload type {type(value).__name__}")


def _degraded(rid: str, sid: str, as_of: str, summary: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    return E.ok_envelope(rid, snapshot_id=sid, as_of=as_of, summary=summary, status="degraded"), summary


def _alloc_row(row: Any) -> dict[str, Any]:
    return {
        "rank": _field(row, "rank"),
        "symbol": _field(row, "symbol"),
        "name": _field(row, "name"),
        "asset_type": _field(row, "asset_type"),
        "action_bucket": _field(row, "action_bucket"),
        "consensus_weight_pct": _field(row, "consensus_weight_pct"),
        "suggested_amount_cny": _field(row, "suggested_amount_cny"),
        "suggested_shares": _field(row, "suggested_shares"),
        "ref_close": _field(row, "ref_close"),
        "limit_guard_price": _field(row, "limit_guard_price"),
        "stop_loss_price": _field(row, "stop_loss_price"),
        "plain_rationale": _field(row, "plain_rationale") or "",
    }


def _order_row(row: Any) -> dict[str, Any]:
    return {
        "strategy_id": _field(row, "strategy_id"),
        "symbol": _field(row, "symbol"),
        "name": _field(row, "name"),
        "action": _field(row, "action"),
        "target_weight_pct": _field(row, "target_weight_pct"),
        "ref_close": _field(row, "ref_close"),
        "limit_guard_price": _field(row, "limit_guard_price"),
        "stop_loss_price": _field(row, "stop_loss_price"),
        "rationale": _field(row, "rationale") or "",
    }


def _holding_row(row: Any) -> dict[str, Any]:
    return {
        "symbol": _field(row, "symbol"),
        "name": _field(row, "name"),
        "shares": _field(row, "shares"),
        "avg_cost": _field(row, "avg_cost"),
        "latest_price": _field(row, "latest_price"),
        "market_value": _field(row, "market_value"),
        "weight_pct": _field(row, "weight_pct"),
        "daily_pnl": _field(row, "daily_pnl"),
        "unrealized_pnl": _field(row, "unrealized_pnl"),
        "unrealized_return_pct": _field(row, "unrealized_return_pct"),
        "strategy_votes": _field(row, "strategy_votes"),
        "consensus_target_weight_pct": _field(row, "consensus_target_weight_pct"),
        "action_advice": _field(row, "action_advice"),
        "advice_reason": _field(row, "advice_reason") or "",
    }


def _portfolio_summary(payload: Any) -> dict[str, Any]:
    holdings = [_holding_row(row) for row in (_field(payload, "holdings") or [])]
    counts = Counter(str(row.get("action_advice") or "") for row in holdings)
    counts.pop("", None)
    return {
        "account_label": _field(payload, "account_label"),
        "broker": _field(payload, "broker"),
        "as_of_date": _iso(_field(payload, "as_of_date")),
        "imported_at": _field(payload, "imported_at"),
        "cash_cny": _field(payload, "cash_cny"),
        "holdings_market_value": _field(payload, "holdings_market_value"),
        "total_equity_cny": _field(payload, "total_equity_cny"),
        "total_daily_pnl": _field(payload, "total_daily_pnl"),
        "total_daily_return_pct": _field(payload, "total_daily_return_pct"),
        "total_unrealized_pnl": _field(payload, "total_unrealized_pnl"),
        "total_unrealized_return_pct": _field(payload, "total_unrealized_return_pct"),
        "realized_pnl_from_trades": _field(payload, "realized_pnl_from_trades"),
        "positions_count": _field(payload, "positions_count"),
        "trades_count": _field(payload, "trades_count"),
        "concentration_hhi": _field(payload, "concentration_hhi"),
        "top3_weight_pct": _field(payload, "top3_weight_pct"),
        "strategy_overlap_pct": _field(payload, "strategy_overlap_pct"),
        "risk_flags": list(_field(payload, "risk_flags") or [])[:8],
        "actions": dict(counts),
        "holdings": holdings[:12],
    }


def quant_action_plan(budget_cny: float = 100000.0, as_of_date: str | None = None, max_items: int = 12) -> str:
    def impl(rid: str) -> tuple[Any, dict[str, Any] | None]:
        sid, as_of = T._snap(None)
        when = T._d(as_of_date)
        n = max(1, min(int(max_items), 100))
        try:
            plan = _svc().paper_advisor(budget_cny=float(budget_cny), as_of_date=when, max_items=n)
        except (deps.NotFound, deps.InvalidArgument):
            raise
        except Exception as exc:  # noqa: BLE001 - unwired service or empty lake stays a degraded envelope
            return _degraded(rid, sid, as_of, {
                "available": False,
                "reason": f"{type(exc).__name__}: {exc}"[:400],
                "budget_cny": float(budget_cny),
                "max_items": n,
            })
        full = _dump(plan)
        art = E.spill_json(rid, "action_plan", full)
        weather = _field(plan, "weather")
        allocs = [_alloc_row(row) for row in (_field(plan, "fresh_allocations") or [])]
        orders = [_order_row(row) for row in (_field(plan, "tomorrow_orders") or [])]
        summary = {
            "as_of_date": _iso(_field(plan, "as_of_date")),
            "next_exec_date": _iso(_field(plan, "next_exec_date")),
            "snapshot_id": _field(plan, "snapshot_id") or sid,
            "budget_cny": _field(plan, "budget_cny"),
            "summary_headline": _field(plan, "summary_headline") or "",
            "cash_reserve_pct": _field(plan, "cash_reserve_pct"),
            "cash_reserve_cny": _field(plan, "cash_reserve_cny"),
            "risk_warnings": list(_field(plan, "risk_warnings") or [])[:8],
            "weather": {
                "regime_label": _field(weather, "regime_label"),
                "risk_budget_pct": _field(weather, "risk_budget_pct"),
                "headline": _field(weather, "headline") or "",
                "rationale": _field(weather, "rationale") or "",
                "defensive_allocation_pct": _field(weather, "defensive_allocation_pct"),
            },
            "allocation_count": len(allocs),
            "allocations": allocs[:12],
            "tomorrow_order_count": len(orders),
            "tomorrow_orders": orders[:12],
        }
        snap = summary["snapshot_id"] or sid
        return (
            E.ok_envelope(
                rid, snapshot_id=snap, as_of=summary["as_of_date"] or as_of, summary=summary,
                preview=allocs[: E.PREVIEW_MAX_ROWS], artifact=art,
            ),
            full,
        )

    return T.run_tool("quant_action_plan", impl)


def quant_ths_import(
    holdings_text: str = "",
    trades_text: str = "",
    cash_cny: float = 0.0,
    account_label: str = "tonghuashun_main",
    broker: str = "tonghuashun",
    replace_existing: bool = True,
) -> str:
    def impl(rid: str) -> tuple[Any, dict[str, Any] | None]:
        sid, as_of = T._snap(None)
        req = BrokerImportRequest(
            account_label=account_label,
            broker=broker,  # type: ignore[arg-type]
            holdings_text=holdings_text or "",
            trades_text=trades_text or "",
            cash_cny=float(cash_cny),
            replace_existing=bool(replace_existing),
        )
        try:
            payload = _svc().broker_import(req)
        except (deps.NotFound, deps.InvalidArgument):
            raise
        except Exception as exc:  # noqa: BLE001
            return _degraded(rid, sid, as_of, {
                "available": False,
                "reason": f"{type(exc).__name__}: {exc}"[:400],
                "account_label": account_label,
                "broker": broker,
            })
        return _portfolio_envelope(rid, sid, as_of, payload, "ths_import")

    return T.run_tool("quant_ths_import", impl)


def quant_ths_evaluate(account_label: str = "tonghuashun_main") -> str:
    def impl(rid: str) -> tuple[Any, dict[str, Any] | None]:
        sid, as_of = T._snap(None)
        try:
            payload = _svc().broker_evaluate(account_label=account_label)
        except (deps.NotFound, deps.InvalidArgument):
            raise
        except Exception as exc:  # noqa: BLE001
            return _degraded(rid, sid, as_of, {
                "available": False,
                "reason": f"{type(exc).__name__}: {exc}"[:400],
                "account_label": account_label,
            })
        return _portfolio_envelope(rid, sid, as_of, payload, "ths_evaluate")

    return T.run_tool("quant_ths_evaluate", impl)


def _portfolio_envelope(
    rid: str, sid: str, as_of: str, payload: Any, artifact_name: str,
) -> tuple[Any, dict[str, Any]]:
    full = _dump(payload)
    art = E.spill_json(rid, artifact_name, full)
    summary = _portfolio_summary(payload)
    snap = _field(payload, "snapshot_id") or sid
    rows = summary["holdings"]
    return (
        E.ok_envelope(
            rid, snapshot_id=snap, as_of=summary["as_of_date"] or as_of, summary=summary,
            preview=rows[: E.PREVIEW_MAX_ROWS], artifact=art,
        ),
        full,
    )


# (tool name, implementation, description)
_REGISTRY: list[tuple[str, Callable[..., str], str]] = [
    ("quant_data_health", T.tool_data_health,
     "PIT data lake health: 7 QA Sentinel checks, per-dataset freshness/coverage, fact_fingerprint. Summary only; full report in artifact."),
    ("quant_query_pit_panel", T.tool_query_pit_panel,
     "Query the point-in-time daily bar panel. Returns column stats (count/null_pct/p05/p50/p95) + preview_limit<=20 rows; full panel is a parquet artifact."),
    ("quant_universe_constituents", T.tool_universe_constituents,
     "Historical universe constituents at as_of_date (count, weight quality, top weights, industry weights, changes vs 30d). include_symbols=true writes the full list to an artifact."),
    ("quant_eval_factor", T.tool_eval_factor,
     "Evaluate a builtin/registered/custom-expression factor: RankIC, ICIR, NW t, deciles, turnover, half-life, library correlation, admission gate. AST-guarded (no shift(-k))."),
    ("quant_factor_correlation", T.tool_factor_correlation,
     "Cross-sectional factor correlation: top high-correlation pairs and max |rho|; full matrix in artifact."),
    ("quant_submit_factor_hypothesis", T.tool_submit_factor_hypothesis,
     "Register a candidate factor hypothesis (AST check, expr_hash dedupe, trial count) and evaluate it. async_mode=true returns status=accepted + job_id in <1s; poll with job_id. Requires approval."),
    ("quant_run_cpcv_gate", T.tool_run_cpcv_gate,
     "CPCV + Deflated Sharpe + PBO overfitting gate for an experiment/hypothesis/factor id. Long-running: async_mode=true returns job_id in <1s; poll with job_id."),
    ("quant_list_experiments", T.tool_list_experiments,
     "Compact experiment registry table (limit<=100): DSR, PBO, OOS/IS, trial count m, verdict."),
    ("quant_barra_exposure", T.tool_barra_exposure,
     "Barra CNE6 style exposures vs limits, top industry deviations, predicted TE and risk shares."),
    ("quant_optimize_portfolio", T.tool_optimize_portfolio,
     "cvxpy portfolio optimization under Barra/industry/turnover constraints (pass `constraints` dict to retune). Returns solve status, expected net excess, TE, turnover, top-15 target weights. Proposal only; no orders."),
    ("quant_run_backtest", T.tool_run_backtest,
     "A-share microstructure backtest (event|screening): T+1, price limits, suspension, PoV impact, fees. async_mode=true returns job_id in <1s; poll with job_id."),
    ("quant_attribution_tearsheet", T.tool_attribution_tearsheet,
     "Brinson-Fachler and Barra attribution plus friction breakdown for a completed backtest (run_id or job_id)."),
    ("quant_shadow_drift_check", T.tool_shadow_drift_check,
     "Shadow portfolio drift: implementation shortfall, fill rate, factor decay/kill-switch, read-only authority manifest."),
    # --- V3.0 ---
    ("quant_glossary_lookup", T.tool_glossary_lookup,
     "Institutional quant glossary lookup by term_id or keyword (formula, threshold, pitfalls, related terms, Bot interpretation prompt rendered with context_values). Works without a data snapshot."),
    ("quant_formal_verify", T.tool_formal_verify,
     "Formal verification proof ledger (T1 causality/prefix-invariance, T2 scale/coverage, T3 PIT/conservation, T4 bootstrap CI/CPCV/BH-FDR/SPA/param cliff) with proof_sha256. async_mode=true returns job_id in <1s; poll with job_id."),
    ("quant_regime_analysis", T.tool_regime_analysis,
     "Cross-dimension regime analysis (market/volatility/cap/industry/style): Regime Consistency Score, single-dimension dominance warning, per-bucket excess vs baseline."),
    ("quant_capacity_analysis", T.tool_capacity_analysis,
     "AUM capacity frontier (sqrt-impact, PoV): net excess/IR per AUM, half-alpha and breakeven AUM, liquidity bottlenecks. Uncalibrated scenario analysis."),
    ("quant_dispatch_research", T.tool_dispatch_research,
     "Dispatch a research study to engine_sandbox or a cluster dev worker (tombstone dedupe, parent lineage, math_derivation). async_mode=true (default) returns study_id + job_id fast; poll with quant_get_research_study. Requires approval."),
    ("quant_get_research_study", T.tool_get_research_study,
     "Research study status/verdict, 8-suite proof headline, diagnosis, improvement count and last N events (include_events_tail); full detail in artifact."),
    ("quant_list_research_studies", T.tool_list_research_studies,
     "List research ledger: view=studies|lineage|tombstones|baselines|clusters with query/verdict/parent_study_id filters (limit<=100)."),
    ("quant_publish_research_finding", T.tool_publish_research_finding,
     "Write back an external worker finding. Worker-claimed metrics are never trusted: the server re-runs formal verification before any VERIFIED verdict. Requires approval."),
    # --- V4.0 ---
    ("quant_paper_leaderboard", T.tool_paper_leaderboard,
     "Paper ledger leaderboard for the live simulated strategies: NAV, daily PnL, cumulative return since Feb 2026, Sharpe, max drawdown and fill rate, plus top daily and cumulative gainers and losers. Full dashboard is an artifact."),
    ("quant_paper_signals", T.tool_paper_signals,
     "Next-session signal sheet: symbol, name, action, target weight, reference close, limit guard, stop, expected fill chance, top indicator readings and rationale."),
    ("quant_sync_market_data", T.tool_sync_market_data,
     "Sync or check free-market (or legacy provider) bars. Returns the sync summary plus the current disk-budget headline. Requires approval. Never fabricates prices."),
    # --- V5.0 action advisor + local Tonghuashun holdings (no live broker, no orders) ---
    ("quant_action_plan", quant_action_plan,
     "Today's fresh allocation plan: market-regime weather, suggested RMB and shares, limit-guard prices, and next-session delta orders. Proposal only; no orders are sent."),
    ("quant_ths_import", quant_ths_import,
     "Import Tonghuashun/MiniQMT CSV/TSV holdings and trade logs into the private local ledger and return a full mark-to-market evaluation. No live broker connection."),
    ("quant_ths_evaluate", quant_ths_evaluate,
     "Evaluate saved Tonghuashun/MiniQMT holdings against latest QuantLake prices and audited strategy consensus: P&L, HHI, overlap, and KEEP/ADD/TRIM/EXIT/BUY_NEW actions."),
]


def _threaded(fn: Callable[..., str]) -> Callable[..., Any]:
    """Run blocking compute in a worker thread so the event loop (and other MCP calls) stay responsive."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    return wrapper


def build_server() -> MCPServer:
    server = MCPServer("pro-quant", instructions=INSTRUCTIONS, version="0.3.0")
    for name, fn, desc in _REGISTRY:
        server.add_tool(_threaded(fn), name=name, description=desc, structured_output=False)
    registered = [n for n, _, _ in _REGISTRY]
    catalog = list(MCP_TOOL_NAMES)
    if registered != catalog:
        # API catalog publish can land slightly later; V5 names are still served.
        missing = [name for name in V5_TOOL_NAMES if name not in catalog]
        assert not (set(V5_TOOL_NAMES) & set(catalog)) and catalog + missing == registered, (
            f"tool registry drift: {registered} != {catalog}"
        )
    return server


class BearerAuthMiddleware:
    """Minimal ASGI guard: require `Authorization: Bearer <token>` on every HTTP request."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v for k, v in scope.get("headers", [])}
        supplied = headers.get("authorization", b"").decode()
        ok = supplied.lower().startswith("bearer ") and hmac.compare_digest(supplied[7:].strip().encode(), self._token)
        if ok:
            await self.app(scope, receive, send)
            return
        body = json.dumps({"error": "unauthorized", "message": "missing or invalid bearer token"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"), (b"www-authenticate", b'Bearer realm="quant-mcp"'),
            (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def build_http_app(server: MCPServer, token: str | None = None, host: str = "127.0.0.1") -> Any:
    app = server.streamable_http_app(streamable_http_path="/mcp", host=host)
    token = token if token is not None else os.environ.get("QUANT_MCP_BEARER_TOKEN", "").strip()
    return BearerAuthMiddleware(app, token) if token else app


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="quant_mcp.server", description=__doc__)
    p.add_argument("--transport", choices=["streamable-http", "stdio"], default="streamable-http")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8101)
    args = p.parse_args(argv)
    server = build_server()
    if args.transport == "stdio":
        # stdout is the protocol channel: logs must go to stderr only.
        server.run("stdio")
        return
    import uvicorn

    os.environ.setdefault("QUANT_MCP_PORT", str(args.port))
    app = build_http_app(server, host=args.host)
    auth = "bearer auth ON" if os.environ.get("QUANT_MCP_BEARER_TOKEN") else "no auth (loopback only)"
    print(f"quant-mcp listening on http://{args.host}:{args.port}/mcp ({auth})", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
