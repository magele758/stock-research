#!/usr/bin/env python3
"""Sync free CN A-share / ETF / US core bars into the QuantLake."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_QUANT_CORE_SRC = _REPO_ROOT / "packages" / "quant-core" / "src"
if str(_QUANT_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(_QUANT_CORE_SRC))

from quant_core.lake.sync_pipeline import load_or_create_lake, run_market_sync  # noqa: E402
from quant_core.schemas import MarketSyncRequest  # noqa: E402


def _parse_date(value: str) -> date:
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Free real-market incremental sync into QuantLake")
    parser.add_argument("--mode", choices=["check", "incremental", "full"], default="incremental")
    parser.add_argument("--start-date", type=_parse_date, default=date(2024, 2, 1))
    parser.add_argument("--end-date", type=_parse_date, default=None)
    parser.add_argument("--lake-dir", default="data/quant-lake")
    parser.add_argument("--max-cn-etfs", type=int, default=200)
    parser.add_argument("--no-60m", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    request = MarketSyncRequest(
        mode=args.mode,
        start_date=args.start_date,
        end_date=args.end_date,
        include_intraday_60m=not args.no_60m,
        max_cn_etfs=args.max_cn_etfs,
    )
    lake = load_or_create_lake(args.lake_dir)
    try:
        result = run_market_sync(lake, request)
    except Exception as exc:  # noqa: BLE001
        print(f"sync failed: {exc}", file=sys.stderr)
        return 1
    payload = result.model_dump(mode="json")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"status={result.status} qa={result.qa_status} snapshot={result.snapshot_id} "
            f"bars={result.bars_total} added={result.bars_added} pit={result.pit_financial_rows} "
            f"disk_mb={result.disk_mb:.2f} warnings={len(result.warnings)}"
        )
        if result.reason:
            print(result.reason)
        for warning in result.warnings[:12]:
            print(f"warning: {warning}")
    return 0 if result.status != "failed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
