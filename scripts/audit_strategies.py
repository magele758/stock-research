#!/usr/bin/env python3
"""Audit registered causal strategies on a frozen in-sample window.

Refuses an IS end on or after 2026-02-01 unless `--allow-oos-override` is set.
That date is the paper-trading / OOS boundary and must not leak into qualification.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_QUANT_CORE_SRC = _REPO_ROOT / "packages" / "quant-core" / "src"
if str(_QUANT_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(_QUANT_CORE_SRC))

from quant_core.strategies.audit import (  # noqa: E402
    check_portfolio_diversity,
    oos_window_forbidden,
    qualify_strategy,
)
from quant_core.strategies.registry import discover_builtin_strategies  # noqa: E402


def _parse_date(value: str) -> date:
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Anti-lookahead qualification audit for causal strategies")
    parser.add_argument("--lake-dir", default="data/quant-lake")
    parser.add_argument("--snapshot-id", default=None)
    parser.add_argument("--is-start", type=_parse_date, default=date(2024, 2, 1))
    parser.add_argument("--is-end", type=_parse_date, default=date(2026, 1, 31))
    parser.add_argument("--modules", default="all", help="all, or comma-separated strategy_id / family / module names")
    parser.add_argument("--no-perturbation", action="store_true")
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--md-out", default=None)
    parser.add_argument("--allow-oos-override", action="store_true")
    return parser


def select_strategies(modules: str) -> dict[str, type]:
    registry = discover_builtin_strategies()
    if modules.strip().lower() == "all":
        return dict(registry)
    tokens = {token.strip() for token in modules.split(",") if token.strip()}
    selected: dict[str, type] = {}
    for strategy_id, cls in registry.items():
        family = str(getattr(cls, "family", ""))
        module_name = str(getattr(cls, "__module__", ""))
        stem = module_name.rsplit(".", 1)[-1]
        if tokens & {strategy_id, family, module_name, stem}:
            selected[strategy_id] = cls
    return selected


def _json_ready(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    if hasattr(value, "item") and callable(value.item):
        try:
            return value.item()
        except Exception:
            return value
    return value


def _render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# Strategy qualification audit",
        "",
        f"- IS window: `{payload['is_start']}` → `{payload['is_end']}`",
        f"- Snapshot: `{payload.get('snapshot_id') or 'latest'}`",
        "",
        "| strategy | qualified | sharpe | max DD % | fill % | PBO | DSR | reasons |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for row in payload["strategies"]:
        reasons = "; ".join(row.get("rejection_reasons") or []) or "—"
        lines.append(
            "| {strategy_id} | {qualified} | {is_sharpe:.3f} | {is_max_dd_pct:.2f} | {buy_fill_rate_pct:.1f} | {cpcv_pbo:.3f} | {dsr:.3f} | {reasons} |".format(
                reasons=reasons.replace("|", "/"),
                **row,
            )
        )
    diversity = payload.get("diversity") or {}
    lines.extend(
        [
            "",
            "## Portfolio diversity",
            "",
            f"- max pairwise corr: `{diversity.get('max_pairwise_corr')}`",
            f"- mean pairwise corr: `{diversity.get('mean_pairwise_corr')}`",
            f"- ensemble Sharpe: `{diversity.get('ensemble_sharpe')}`",
            f"- ensemble ann return %: `{diversity.get('ensemble_ann_return_pct')}`",
            f"- ensemble max DD %: `{diversity.get('ensemble_max_dd_pct')}`",
            f"- ensemble Calmar: `{diversity.get('ensemble_calmar')}`",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.is_start > args.is_end:
        print("IS start is after IS end.", file=sys.stderr)
        return 2
    if oos_window_forbidden(args.is_end, args.allow_oos_override):
        print(
            "Refusing --is-end >= 2026-02-01 (paper-trading OOS boundary). "
            "Pass --allow-oos-override to proceed.",
            file=sys.stderr,
        )
        return 2

    from quant_core.lake.store import QuantLake

    selected = select_strategies(args.modules)
    lake = QuantLake(args.lake_dir)
    history_start = args.is_start - timedelta(days=400)
    bars_by_universe: dict[str, Any] = {}
    reports = []
    returns_by_strategy: dict[str, list[float]] = {}
    details: dict[str, Any] = {}

    for strategy_id, cls in sorted(selected.items()):
        universe = str(getattr(cls, "universe_id", "") or "")
        try:
            if universe not in bars_by_universe:
                bars_by_universe[universe] = lake.load_bars(
                    universe_id=universe,
                    start_date=history_start,
                    end_date=args.is_end,
                    snapshot_id=args.snapshot_id,
                )
            report, detail = qualify_strategy(
                cls,
                dict(getattr(cls(), "params", {}) or {}),
                bars_by_universe[universe],
                is_start=args.is_start,
                is_end=args.is_end,
                run_perturbation=not args.no_perturbation,
            )
        except Exception as exc:
            print(f"{strategy_id}: ERROR {exc}", file=sys.stderr)
            details[strategy_id] = {"error": str(exc)}
            continue
        reports.append(report.model_dump(mode="json"))
        returns_by_strategy[strategy_id] = list(detail["open_backtest"]["daily_returns"])
        details[strategy_id] = {
            "static_findings": detail["static_findings"],
            "prefix_reasons": detail["prefix_reasons"],
            "perturbation": detail["perturbation"],
            "vwap_sharpe": detail["vwap_sharpe"],
            "sharpe": detail["open_backtest"]["sharpe"],
            "qualified": report.qualified,
        }
        status = "PASS" if report.qualified else "FAIL"
        print(
            f"{status} {strategy_id} sharpe={report.is_sharpe:.3f} "
            f"dd={report.is_max_dd_pct:.2f} pbo={report.cpcv_pbo:.3f}"
        )

    diversity = check_portfolio_diversity(returns_by_strategy)
    payload = {
        "is_start": args.is_start.isoformat(),
        "is_end": args.is_end.isoformat(),
        "snapshot_id": args.snapshot_id,
        "modules": args.modules,
        "strategies": reports,
        "details": _json_ready(details),
        "diversity": _json_ready(diversity),
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.md_out:
        Path(args.md_out).write_text(_render_markdown(payload), encoding="utf-8")
    if not selected:
        print("No strategies matched --modules.", file=sys.stderr)
    if reports and any(not row["qualified"] for row in reports):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
