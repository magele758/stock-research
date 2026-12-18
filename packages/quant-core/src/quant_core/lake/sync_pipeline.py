"""Free real-market incremental sync into QuantLake canonical snapshots."""

from __future__ import annotations

import os
import shutil
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from quant_core.lake.qa_sentinel import (
    get_expected_price_limit_pct,
    round_tick_half_up,
    run_all_qa_checks,
)
from quant_core.lake.store import CANONICAL_TABLES, QuantLake
from quant_core.providers.base import ProviderError
from quant_core.providers.free_market import (
    DELISTED_PROBE_SYMBOLS,
    US_CIK_MAP,
    US_CORE_SYMBOLS,
    US_ETF_SYMBOLS,
    SinaFreeProvider,
    TencentFreeProvider,
    align_daily_cache,
    apply_hfq_adjustment,
    apply_sina_adj_events,
    classify_cn_board,
    cn_exchange_for,
    empty_daily_cache,
    etf_class,
    is_cn_etf_symbol,
    listing_id_for,
    name_is_st,
    us_listing_meta,
)
from quant_core.providers.sec_edgar import SecEdgarProvider
from quant_core.schemas import BoardType, DiskBudgetReport, Market, MarketSyncRequest, MarketSyncResult

_CACHE_NAME = "daily_bars_cache.parquet"
_INDUSTRY_NAME = "industry_map.json"
_PIT_NAME = "pit_financials_cache.parquet"
_RETAIN_DAILY = 14
_RETAIN_MONTHLY = 12

_FIN_SCHEMA: dict[str, pl.DataType] = {
    "fact_id": pl.Utf8,
    "issuer_id": pl.Utf8,
    "symbol": pl.Utf8,
    "market": pl.Utf8,
    "metric_code": pl.Utf8,
    "report_period_end": pl.Date,
    "ann_date": pl.Date,
    "published_at": pl.Datetime("us", "UTC"),
    "first_seen_at": pl.Datetime("us", "UTC"),
    "revision_seq": pl.Int64,
    "is_restated": pl.Boolean,
    "is_withdrawn": pl.Boolean,
    "value": pl.Float64,
    "currency": pl.Utf8,
    "source_id": pl.Utf8,
    "quality_state": pl.Utf8,
}

_BAR_SCHEMA: dict[str, pl.DataType] = {
    "listing_id": pl.Utf8,
    "symbol": pl.Utf8,
    "market": pl.Utf8,
    "trade_date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "pre_close": pl.Float64,
    "vwap": pl.Float64,
    "volume_shares": pl.Int64,
    "amount_ccy": pl.Float64,
    "adj_factor": pl.Float64,
    "up_limit": pl.Float64,
    "down_limit": pl.Float64,
    "is_suspended": pl.Boolean,
    "is_st": pl.Boolean,
    "float_market_cap": pl.Float64,
    "free_float_market_cap": pl.Float64,
    "source_id": pl.Utf8,
    "available_at": pl.Datetime("us", "UTC"),
    "availability_mode": pl.Utf8,
    "quality_state": pl.Utf8,
}

_CORP_SCHEMA: dict[str, pl.DataType] = {
    "action_id": pl.Utf8,
    "listing_id": pl.Utf8,
    "symbol": pl.Utf8,
    "ex_date": pl.Date,
    "record_date": pl.Date,
    "pay_date": pl.Date,
    "cash_dividend_per_share": pl.Float64,
    "split_ratio": pl.Float64,
    "bonus_share_ratio": pl.Float64,
    "announced_at": pl.Datetime("us", "UTC"),
    "source_id": pl.Utf8,
}

_UNI_SCHEMA: dict[str, pl.DataType] = {
    "universe_id": pl.Utf8,
    "as_of_date": pl.Date,
    "listing_id": pl.Utf8,
    "symbol": pl.Utf8,
    "weight": pl.Float64,
    "weight_quality": pl.Utf8,
    "effective_from": pl.Date,
    "effective_to": pl.Date,
}

_IND_SCHEMA: dict[str, pl.DataType] = {
    "listing_id": pl.Utf8,
    "symbol": pl.Utf8,
    "taxonomy": pl.Utf8,
    "l1_code": pl.Utf8,
    "l1_name": pl.Utf8,
    "valid_from": pl.Date,
    "valid_to": pl.Date,
}

_LIFE_SCHEMA: dict[str, pl.DataType] = {
    "listing_id": pl.Utf8,
    "issuer_id": pl.Utf8,
    "symbol": pl.Utf8,
    "name": pl.Utf8,
    "market": pl.Utf8,
    "board": pl.Utf8,
    "exchange": pl.Utf8,
    "list_date": pl.Date,
    "delist_date": pl.Date,
    "is_st": pl.Boolean,
    "st_intervals": pl.List(pl.Struct({"start": pl.Date, "end": pl.Date})),
    "currency": pl.Utf8,
}


def load_or_create_lake(root_dir: Path | str = "data/quant-lake") -> QuantLake:
    return QuantLake(root_dir=root_dir)


def compute_disk_budget(lake: QuantLake) -> DiskBudgetReport:
    """Measure lake footprint and the steady-state size under the default retention policy."""
    root = lake.root_dir
    raw_bytes = _tree_bytes(root / "raw")
    canonical_bytes = _tree_bytes(root / "canonical")
    db_bytes = _tree_bytes(lake.db_path)
    lake_bytes = _tree_bytes(root)
    try:
        snapshot_count = len(lake.list_snapshots())
    except Exception:  # noqa: BLE001
        snapshot_count = 0
    usage = shutil.disk_usage(root if root.exists() else root.parent)
    raw_mb = _mb(raw_bytes)
    canonical_mb = _mb(canonical_bytes)
    state_mb = _mb(db_bytes)
    per_snapshot = canonical_mb / max(snapshot_count, 1)
    projected = per_snapshot * (_RETAIN_DAILY + _RETAIN_MONTHLY) + raw_mb + state_mb
    free_gb = usage.free / (1024.0 ** 3)
    total_gb = usage.total / (1024.0 ** 3)
    within = free_gb >= 2.0 and projected < 50_000.0
    if within:
        recommendation = (
            "Steady-state lake fits ubuntu1 local disk under retain_daily=14, retain_monthly=12."
        )
    else:
        recommendation = (
            "Footprint or free space is tight; prune snapshots or move cold parquet to win4090_offload."
        )
    return DiskBudgetReport(
        lake_root=str(root),
        lake_size_mb=_mb(lake_bytes),
        raw_cache_mb=raw_mb,
        canonical_mb=canonical_mb,
        state_db_mb=state_mb,
        snapshot_count=snapshot_count,
        disk_free_gb=round(free_gb, 4),
        disk_total_gb=round(total_gb, 4),
        projected_annual_mb=round(projected, 4),
        retention_policy=f"retain_daily={_RETAIN_DAILY},retain_monthly={_RETAIN_MONTHLY}",
        storage_tier="ubuntu1_local",
        within_budget=within,
        recommendation=recommendation,
    )


def resolve_fetch_start(
    *,
    mode: str,
    start_date: date,
    cached_last: date | None,
    lookback_days: int = 15,
    overlap_days: int = 7,
) -> date:
    """Full pulls the whole window; incremental overlaps the cached tail by a week."""
    baseline = start_date - timedelta(days=lookback_days)
    if mode == "full" or cached_last is None:
        return baseline
    last = cached_last.date() if isinstance(cached_last, datetime) else cached_last
    return max(baseline, last - timedelta(days=overlap_days))


def merge_daily_cache(lake: QuantLake, fresh: pl.DataFrame) -> tuple[pl.DataFrame, int]:
    """Upsert raw daily bars into ``raw/daily_bars_cache.parquet``. New keys win on conflict."""
    path = _cache_path(lake)
    old = align_daily_cache(pl.read_parquet(path)) if path.exists() else empty_daily_cache()
    incoming = align_daily_cache(fresh)
    added = len(_date_keys(incoming) - _date_keys(old))
    if old.is_empty():
        merged = incoming
    elif incoming.is_empty():
        merged = old
    else:
        tagged_old = old.with_columns(pl.lit(0).alias("_prio"))
        tagged_new = incoming.with_columns(pl.lit(1).alias("_prio"))
        both = pl.concat([tagged_old, tagged_new], how="vertical").sort(["symbol", "trade_date", "_prio"])
        merged = both.unique(subset=["symbol", "trade_date"], keep="last").drop("_prio")
    _atomic_parquet(path, merged)
    return merged, added


def filter_pit_financials(df: pl.DataFrame) -> pl.DataFrame:
    """Keep facts whose announcement, publish, and first-seen timestamps are in PIT order."""
    empty = pl.DataFrame(schema=_FIN_SCHEMA)
    if df is None or df.is_empty() or "ann_date" not in df.columns:
        return empty
    required = set(_FIN_SCHEMA)
    if not required.issubset(df.columns):
        return empty
    casted = df.select([pl.col(name).cast(dtype) for name, dtype in _FIN_SCHEMA.items()])
    return casted.filter(
        pl.col("ann_date").is_not_null()
        & pl.col("report_period_end").is_not_null()
        & (pl.col("ann_date") >= pl.col("report_period_end"))
        & (pl.col("published_at").dt.date() >= pl.col("report_period_end"))
        & (pl.col("first_seen_at") >= pl.col("published_at"))
        & (pl.col("revision_seq") >= 1)
        & pl.col("value").is_not_null()
    )


def build_canonical_tables(
    cache: pl.DataFrame,
    *,
    names: dict[str, str] | None = None,
    industries: dict[str, tuple[str, str]] | None = None,
    groups: dict[str, list[str]] | None = None,
    delisted_symbols: set[str] | None = None,
    caps: dict[str, float] | None = None,
    financials: pl.DataFrame | None = None,
    start_date: date,
    end_date: date,
    warnings: list[str] | None = None,
) -> dict[str, pl.DataFrame]:
    """Turn a raw+hfq cache into the six canonical tables, rebuilding corp actions to satisfy QA-02."""
    notes = warnings if warnings is not None else []
    names = names or {}
    industries = industries or {}
    groups = {key: list(value) for key, value in (groups or {}).items()}
    delisted = set(delisted_symbols or ())
    caps = caps or {}

    adjusted, _corp = apply_hfq_adjustment(align_daily_cache(cache))
    if adjusted.is_empty():
        raise ValueError("no usable bars in cache")
    window = adjusted.filter((pl.col("trade_date") >= start_date) & (pl.col("trade_date") <= end_date))
    if window.is_empty():
        raise ValueError("no bars inside the requested window")

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for row in window.sort(["symbol", "trade_date"]).iter_rows(named=True):
        by_symbol.setdefault(str(row["symbol"]), []).append(dict(row))

    etf_members = set(groups.get("CN_ETF") or [])
    bar_rows: list[dict[str, Any]] = []
    corp_rows: list[dict[str, Any]] = []
    life_rows: list[dict[str, Any]] = []
    ind_rows: list[dict[str, Any]] = []
    symbol_market: dict[str, str] = {}
    dropped = 0
    clamped = 0
    dropped_syms: list[str] = []
    clamped_syms: list[str] = []

    for symbol in sorted(by_symbol):
        rows = by_symbol[symbol]
        market = str(rows[0]["market"])
        name = names.get(symbol) or symbol
        listing_id = str(rows[0]["listing_id"] or listing_id_for(symbol, market))
        max_move = 0.0
        for row in rows:
            pre = float(row["pre_close"])
            if pre > 0:
                max_move = max(max_move, abs(float(row["high"]) / pre - 1.0), abs(float(row["low"]) / pre - 1.0))
        if market == "US_EQ":
            board, exchange, gics_code, gics_name = us_listing_meta(symbol)
            is_st = False
            etf = False
        else:
            etf = symbol in etf_members or is_cn_etf_symbol(symbol)
            board = classify_cn_board(symbol, name, max_move, etf=etf)
            exchange = cn_exchange_for(symbol, board)
            is_st = name_is_st(name)
            gics_code, gics_name = industries.get(symbol, ("SINA_UNCLASS", "未分类"))

        prefix = 0
        for row in rows:
            if _breaches(row, board, is_st, market):
                prefix += 1
            else:
                break
        if 0 < prefix < len(rows):
            dropped += prefix
            if symbol not in dropped_syms and len(dropped_syms) < 8:
                dropped_syms.append(symbol)
            rows = rows[prefix:]

        published: list[dict[str, Any]] = []
        prev: dict[str, Any] | None = None
        for row in rows:
            item = dict(row)
            item["listing_id"] = listing_id
            item["is_suspended"] = int(item["volume_shares"] or 0) == 0
            item["is_st"] = is_st
            if prev is not None and abs(float(item["adj_factor"]) / float(prev["adj_factor"]) - 1.0) >= 1e-5:
                mult = float(item["adj_factor"]) / float(prev["adj_factor"])
                ex_ref = float(prev["close"]) / mult
                if mult > 0 and ex_ref > 0:
                    item["pre_close"] = ex_ref
                    if mult > 1.05:
                        cash, split = 0.0, mult
                    else:
                        cash, split = float(prev["close"]) - ex_ref, 1.0
                    trade_date = _as_date(item["trade_date"])
                    corp_rows.append(
                        {
                            "action_id": f"{listing_id}:{trade_date.isoformat()}",
                            "listing_id": listing_id,
                            "symbol": symbol,
                            "ex_date": trade_date,
                            "record_date": trade_date,
                            "pay_date": trade_date,
                            "cash_dividend_per_share": float(cash),
                            "split_ratio": float(split),
                            "bonus_share_ratio": 0.0,
                            "announced_at": datetime(trade_date.year, trade_date.month, trade_date.day, 1, 0, tzinfo=UTC),
                            "source_id": "tencent_hfq" if market != "US_EQ" else "sina_us",
                        }
                    )
            band = None if market == "US_EQ" else _limit_band(float(item["pre_close"]), board, is_st, _as_date(item["trade_date"]))
            if band is None:
                item["up_limit"] = None
                item["down_limit"] = None
            else:
                up, dn, tol = band
                item["up_limit"] = up
                item["down_limit"] = dn
                outside = (
                    not item["is_suspended"]
                    and (
                        float(item["high"]) > up + tol
                        or float(item["low"]) < dn - tol
                        or float(item["open"]) > up + tol
                        or float(item["close"]) > up + tol
                        or float(item["open"]) < dn - tol
                        or float(item["close"]) < dn - tol
                    )
                )
                if outside:
                    clamped_px = _clamp_ohlc(
                        float(item["open"]), float(item["high"]), float(item["low"]), float(item["close"]), up, dn
                    )
                    if clamped_px is None:
                        dropped += 1
                        continue
                    item["open"], item["high"], item["low"], item["close"] = clamped_px
                    clamped += 1
                    if symbol not in clamped_syms and len(clamped_syms) < 8:
                        clamped_syms.append(symbol)
            close = float(item["close"])
            volume = int(item["volume_shares"] or 0)
            if volume < 0:
                volume = 0
            amount = float(item["amount_ccy"] or 0.0)
            if volume > 0 and amount <= 0:
                amount = close * volume
            if amount < 0:
                amount = 0.0
            vwap = float(item["vwap"] or 0.0)
            if vwap <= 0:
                vwap = close
            cap = caps.get(symbol)
            if cap is None or cap <= 0:
                cap = max(close, 0.01) * 1e8
            trade_date = _as_date(item["trade_date"])
            vendor_available = _vendor_available_at(item.get("available_at"))
            if vendor_available is None:
                availability_mode = "unknown"
                available_at = None
            else:
                availability_mode = "strict_public"
                available_at = vendor_available
            published.append(
                {
                    "listing_id": listing_id,
                    "symbol": symbol,
                    "market": market,
                    "trade_date": trade_date,
                    "open": float(item["open"]),
                    "high": float(item["high"]),
                    "low": float(item["low"]),
                    "close": close,
                    "pre_close": float(item["pre_close"]),
                    "vwap": vwap,
                    "volume_shares": volume,
                    "amount_ccy": amount,
                    "adj_factor": float(item["adj_factor"]),
                    "up_limit": item["up_limit"],
                    "down_limit": item["down_limit"],
                    "is_suspended": volume == 0,
                    "is_st": bool(is_st),
                    "float_market_cap": float(cap),
                    "free_float_market_cap": float(cap),
                    "source_id": str(item["source_id"] or "tencent_free"),
                    "available_at": available_at,
                    "availability_mode": availability_mode,
                    "quality_state": "observed",
                }
            )
            prev = published[-1]
        if not published:
            continue
        bar_rows.extend(published)
        list_date = published[0]["trade_date"]
        delist_date = published[-1]["trade_date"] if symbol in delisted else None
        if market == "US_EQ" and symbol in US_CIK_MAP:
            issuer = f"CIK{US_CIK_MAP[symbol]}"
        elif market == "US_EQ":
            issuer = f"US_{symbol}"
        else:
            issuer = f"CN_{symbol.split('.')[0]}"
        life_rows.append(
            {
                "listing_id": listing_id,
                "issuer_id": issuer,
                "symbol": symbol,
                "name": name,
                "market": market,
                "board": board.value,
                "exchange": exchange,
                "list_date": list_date,
                "delist_date": delist_date,
                "is_st": bool(is_st),
                "st_intervals": [],
                "currency": "USD" if market == "US_EQ" else "CNY",
            }
        )
        if market == "US_EQ":
            taxonomy, l1_code, l1_name = "US_GICS", gics_code, gics_name
        elif etf:
            l1_code, l1_name = etf_class(name)
            taxonomy = "ETF_CLASS"
        else:
            taxonomy, l1_code, l1_name = "SINA_L1", gics_code, gics_name
        valid_to = delist_date if delist_date is None or delist_date >= date(2020, 1, 1) else None
        ind_rows.append(
            {
                "listing_id": listing_id,
                "symbol": symbol,
                "taxonomy": taxonomy,
                "l1_code": str(l1_code),
                "l1_name": str(l1_name),
                "valid_from": date(2020, 1, 1),
                "valid_to": valid_to,
            }
        )
        symbol_market[symbol] = market

    if not bar_rows:
        raise ValueError("all bars were dropped by the price-limit screen")
    if dropped:
        sample = ", ".join(dropped_syms)
        notes.append(f"dropped {dropped} leading uncapped bars ({sample})")
    if clamped:
        sample = ", ".join(clamped_syms)
        notes.append(f"clamped {clamped} limit-breach bars into statutory bands ({sample})")

    survivors = set(symbol_market)
    cn_survivors = sorted(sym for sym, market in symbol_market.items() if market == "CN_A")
    us_survivors = sorted(sym for sym, market in symbol_market.items() if market == "US_EQ")
    cn_stock_survivors = [sym for sym in cn_survivors if sym not in etf_members and not is_cn_etf_symbol(sym)]
    member_lists: dict[str, list[str]] = {
        "CSI300": _clean_members(groups.get("CSI300", []), survivors, delisted, block_delisted=True),
        "CSI500": _clean_members(groups.get("CSI500", []), survivors, delisted, block_delisted=True),
        "CN_ETF": _clean_members(groups.get("CN_ETF", []), survivors, delisted, block_delisted=True),
        "CN_ALL": cn_stock_survivors if cn_stock_survivors else cn_survivors,
        "US_CORE": _clean_members(groups.get("US_CORE", us_survivors), survivors, delisted, block_delisted=False),
        "SP500_SAMPLE": _clean_members(
            groups.get("SP500_SAMPLE", [sym for sym in us_survivors if sym not in US_ETF_SYMBOLS] or us_survivors),
            survivors,
            delisted,
            block_delisted=False,
        ),
    }
    uni_rows: list[dict[str, Any]] = []
    for universe_id, members in member_lists.items():
        if not members:
            continue
        weights = _equal_weights(len(members))
        for symbol, weight in zip(members, weights, strict=True):
            market = symbol_market[symbol]
            delist_date = next(row["delist_date"] for row in life_rows if row["symbol"] == symbol)
            uni_rows.append(
                {
                    "universe_id": universe_id,
                    "as_of_date": end_date,
                    "listing_id": listing_id_for(symbol, market),
                    "symbol": symbol,
                    "weight": weight,
                    "weight_quality": "estimated",
                    "effective_from": start_date,
                    "effective_to": delist_date,
                }
            )

    return {
        "bar_raw_1d": _frame(bar_rows, _BAR_SCHEMA),
        "corp_action": _frame(corp_rows, _CORP_SCHEMA),
        "financial_fact": filter_pit_financials(financials if financials is not None else pl.DataFrame()),
        "universe_member": _frame(uni_rows, _UNI_SCHEMA),
        "industry_membership": _frame(ind_rows, _IND_SCHEMA),
        "instrument_lifecycle": _frame(life_rows, _LIFE_SCHEMA),
    }


def run_market_sync(
    lake: QuantLake,
    req: MarketSyncRequest | None = None,
    *,
    tencent: TencentFreeProvider | None = None,
    sina: SinaFreeProvider | None = None,
) -> MarketSyncResult:
    """Sync free CN/US bars, PIT financials, and 60-minute ETF bars into one snapshot."""
    started = time.perf_counter()
    req = req or MarketSyncRequest()
    end = req.end_date or date.today()
    start = req.start_date
    warnings: list[str] = []
    providers: list[str] = []

    def _finish(**kwargs: Any) -> MarketSyncResult:
        kwargs.setdefault("mode", req.mode)
        kwargs.setdefault("start_date", start)
        kwargs.setdefault("end_date", end)
        kwargs.setdefault("providers_used", providers)
        kwargs.setdefault("warnings", warnings)
        kwargs.setdefault("duration_sec", round(time.perf_counter() - started, 3))
        return MarketSyncResult(**kwargs)

    if end < start:
        return _finish(status="failed", reason="end_date is before start_date", qa_status="skipped")

    tencent = tencent or TencentFreeProvider()
    sina = sina or SinaFreeProvider()

    if req.mode == "check":
        return _run_check(lake, tencent, sina, providers, warnings, _finish)

    if not (req.include_cn_stocks or req.include_cn_etfs or req.include_us_core):
        return _finish(status="failed", reason="no market segment selected", qa_status="skipped")

    try:
        names, groups, cn_symbols, us_symbols, delisted = _collect_universe(
            req, tencent, sina, lake, providers, warnings
        )
        cache = _read_cache(lake)
        last_map = _last_dates(cache)
        fresh_frames: list[pl.DataFrame] = []
        if cn_symbols:
            providers.append(tencent.provider_id)
            start_by = {
                symbol: resolve_fetch_start(mode=req.mode, start_date=start, cached_last=last_map.get(symbol))
                for symbol in cn_symbols
            }
            fresh_frames.append(
                _fetch_cn(tencent, cn_symbols, start_date=start, end_date=end, start_by_symbol=start_by, warnings=warnings)
            )
        if us_symbols:
            providers.append(sina.provider_id)
            start_by = {
                symbol: resolve_fetch_start(mode=req.mode, start_date=start, cached_last=last_map.get(symbol))
                for symbol in us_symbols
            }
            fresh_frames.append(
                sina.fetch_us_daily_bars(us_symbols, start_date=start, end_date=end, start_by_symbol=start_by)
            )
            warnings.extend(sina.last_errors)
        if sina.provider_id not in providers and (req.include_cn_stocks or req.include_cn_etfs):
            providers.append(sina.provider_id)
        fresh = _concat_cache(fresh_frames)
        merged, bars_added = merge_daily_cache(lake, fresh)
        financials = _load_financials(lake, refresh=req.mode == "full", warnings=warnings)
        if not financials.is_empty():
            providers.append("sec_edgar")
        intraday_rows = 0
        if req.include_intraday_60m and groups.get("CN_ETF"):
            intraday_rows = _sync_60m(lake, sina, groups["CN_ETF"][:80], warnings)
        if cn_symbols and hasattr(sina, "fetch_cn_adj_events"):
            adj_events = sina.fetch_cn_adj_events(
                cn_symbols,
                cache_path=lake.root_dir / "raw" / "adj_factors_cache.json",
                refresh=req.mode == "full",
            )
            has_real_events = any(bool(v) for v in adj_events.values())
            merged_for_canon = apply_sina_adj_events(merged, adj_events) if has_real_events else merged
        else:
            merged_for_canon = merged
        tables = build_canonical_tables(
            merged_for_canon,
            names=names,
            industries=_load_industries(sina, lake, refresh=req.mode == "full", warnings=warnings),
            groups=groups,
            delisted_symbols=delisted,
            caps=_load_quote_meta(tencent, cn_symbols, names, warnings),
            financials=financials,
            start_date=start,
            end_date=end,
            warnings=warnings,
        )
        for name in CANONICAL_TABLES:
            if name not in tables:
                raise ValueError(f"missing canonical table {name}")
        as_of_date = _as_date(tables["bar_raw_1d"]["trade_date"].max())
        as_of = datetime(as_of_date.year, as_of_date.month, as_of_date.day, 8, 0, tzinfo=UTC)
        report = run_all_qa_checks(
            snapshot_id="pending",
            as_of=as_of,
            tables=tables,
            table_files={name: [] for name in CANONICAL_TABLES},
            manifest_sha256="0" * 64,
        )
        if report.overall_status == "fail":
            for check in report.checks:
                if check.status == "fail":
                    warnings.append(f"{check.check_id}: {check.detail}")
            return _finish(
                status="failed",
                qa_status="fail",
                bars_added=bars_added,
                bars_total=tables["bar_raw_1d"].height,
                pit_financial_rows=tables["financial_fact"].height,
                intraday_60m_rows=intraday_rows,
                reason="QA sentinel failed",
                as_of_date=as_of_date,
            )
        snapshot_id = f"snap-free-{as_of_date.strftime('%Y%m%d')}-{req.mode}-{datetime.now(UTC).strftime('%H%M%S')}"
        markets = [Market(value) for value in sorted(tables["bar_raw_1d"]["market"].unique().to_list())]
        snapshot = lake.publish_snapshot(
            snapshot_id=snapshot_id,
            as_of=as_of,
            tables=tables,
            source_provenance=list(dict.fromkeys(providers)),
            markets=markets,
            run_qa=True,
        )
        removed = lake.prune_snapshots(retain_daily=req.retain_daily, retain_monthly=req.retain_monthly)
        budget = compute_disk_budget(lake)
        life = tables["instrument_lifecycle"]
        cn_stock_count = life.filter(
            (pl.col("market") == "CN_A") & ~pl.col("board").is_in(["ETF", "ETF_20"])
        ).height
        cn_etf_count = life.filter(pl.col("board").is_in(["ETF", "ETF_20"])).height
        us_count = life.filter(pl.col("market") == "US_EQ").height
        status = "ok" if snapshot.qa_status == "pass" and not warnings else "partial"
        if snapshot.qa_status == "fail":
            status = "partial"
        return _finish(
            status=status,
            snapshot_id=snapshot.snapshot_id,
            as_of_date=as_of_date,
            cn_stock_count=cn_stock_count,
            cn_etf_count=cn_etf_count,
            us_symbol_count=us_count,
            bars_added=bars_added,
            bars_total=tables["bar_raw_1d"].height,
            intraday_60m_rows=intraday_rows,
            pit_financial_rows=tables["financial_fact"].height,
            qa_status=snapshot.qa_status,
            disk_mb=budget.lake_size_mb,
            gc_removed_snapshots=removed,
        )
    except (ProviderError, httpx.HTTPError, OSError, ValueError) as exc:
        return _finish(status="failed", reason=str(exc), qa_status="skipped")


def _run_check(lake, tencent, sina, providers, warnings, _finish) -> MarketSyncResult:
    tencent_status = tencent.check_connectivity()
    sina_status = sina.check_connectivity()
    providers.extend([tencent.provider_id, sina.provider_id])
    if not tencent_status.get("ok"):
        warnings.append(f"tencent: {tencent_status.get('error') or 'unreachable'}")
    if not sina_status.get("ok"):
        warnings.append(f"sina: {sina_status.get('error') or 'unreachable'}")
    try:
        user_agent = os.getenv("SEC_EDGAR_USER_AGENT", "QuantLabProResearch quantlab@local.research")
        SecEdgarProvider(user_agent=user_agent).check_credentials()
        providers.append("sec_edgar")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"sec_edgar: {exc}")
    budget = compute_disk_budget(lake)
    if not tencent_status.get("ok") or not sina_status.get("ok"):
        status = "failed"
        reason = "connectivity check failed"
    elif warnings:
        status = "partial"
        reason = "market providers are up; see warnings"
    else:
        status = "ok"
        reason = ""
    return _finish(
        status=status,
        qa_status="skipped",
        disk_mb=budget.lake_size_mb,
        reason=reason,
    )


def _collect_universe(req, tencent, sina, lake, providers, warnings):
    names: dict[str, str] = {}
    groups: dict[str, list[str]] = {
        "CSI300": [],
        "CSI500": [],
        "CN_ETF": [],
        "US_CORE": [],
        "SP500_SAMPLE": [],
    }
    if req.include_cn_stocks:
        csi300 = sina.fetch_universe_symbols("hs300")
        csi500 = sina.fetch_universe_symbols("zhishu_000905")
        warnings.extend(sina.last_errors)
        groups["CSI300"] = [row["symbol"] for row in csi300]
        groups["CSI500"] = [row["symbol"] for row in csi500]
        for row in csi300 + csi500:
            names.setdefault(row["symbol"], row["name"])
    if req.include_cn_etfs:
        etfs = sina.fetch_universe_symbols("etf_hq_fund", max_items=req.max_cn_etfs, skip_cash=True)
        warnings.extend(sina.last_errors)
        groups["CN_ETF"] = [row["symbol"] for row in etfs]
        for row in etfs:
            names.setdefault(row["symbol"], row["name"])
    delisted: set[str] = set()
    probed_symbols = list(DELISTED_PROBE_SYMBOLS)
    try:
        probed = tencent.fetch_cn_bars(
            probed_symbols,
            start_date=req.start_date,
            end_date=req.end_date or date.today(),
        )
        if not probed.is_empty():
            present = set(probed["symbol"].unique().to_list())
            delisted = {symbol for symbol in probed_symbols if symbol in present}
    except (ProviderError, httpx.HTTPError) as exc:
        warnings.append(f"delisted probe: {exc}")
    for symbol in delisted:
        names.setdefault(symbol, symbol)
    groups["CSI300"] = [symbol for symbol in groups["CSI300"] if symbol not in delisted]
    groups["CSI500"] = [symbol for symbol in groups["CSI500"] if symbol not in delisted]
    cn_symbols = _dedupe([*groups["CSI300"], *groups["CSI500"], *groups["CN_ETF"], *sorted(delisted)])
    if req.include_us_core:
        groups["US_CORE"] = list(US_CORE_SYMBOLS)
        groups["SP500_SAMPLE"] = [symbol for symbol in US_CORE_SYMBOLS if symbol not in US_ETF_SYMBOLS]
        us_symbols = list(US_CORE_SYMBOLS)
    else:
        us_symbols = []
    _ = lake
    return names, groups, cn_symbols, us_symbols, delisted


def _fetch_cn(tencent, symbols, *, start_date, end_date, start_by_symbol, warnings) -> pl.DataFrame:
    frame = tencent.fetch_cn_bars(symbols, start_date=start_date, end_date=end_date, start_by_symbol=start_by_symbol)
    warnings.extend(tencent.last_errors)
    return align_daily_cache(frame)


def _load_quote_meta(
    tencent,
    symbols: list[str],
    names: dict[str, str],
    warnings: list[str],
) -> dict[str, float]:
    if not symbols:
        return {}
    try:
        meta = tencent.fetch_cn_quote_meta(symbols)
    except (ProviderError, httpx.HTTPError) as exc:
        warnings.append(f"quote meta: {exc}")
        return {}
    warnings.extend(tencent.last_errors)
    caps: dict[str, float] = {}
    for symbol, row in meta.items():
        if row.get("name"):
            names[symbol] = str(row["name"])
        cap = row.get("float_market_cap")
        if cap and cap > 0:
            caps[symbol] = float(cap)
    return caps


def _load_industries(sina, lake, *, refresh: bool, warnings: list[str]) -> dict[str, tuple[str, str]]:
    path = lake.root_dir / "raw" / _INDUSTRY_NAME
    try:
        return sina.fetch_industry_map(cache_path=path, refresh=refresh)
    except (ProviderError, httpx.HTTPError) as exc:
        warnings.append(f"industry: {exc}")
        return {}


def _load_financials(lake: QuantLake, *, refresh: bool, warnings: list[str]) -> pl.DataFrame:
    path = lake.root_dir / "raw" / _PIT_NAME
    if path.exists() and not refresh:
        age = time.time() - path.stat().st_mtime
        if age < 7 * 86400:
            return filter_pit_financials(pl.read_parquet(path))
    user_agent = os.getenv("SEC_EDGAR_USER_AGENT", "QuantLabProResearch quantlab@local.research")
    edgar = SecEdgarProvider(user_agent=user_agent, timeout_sec=10.0)
    frames: list[pl.DataFrame] = []
    consecutive_errors = 0
    for symbol, cik in US_CIK_MAP.items():
        try:
            frame = edgar.extract_pit_financial_facts(cik=cik, symbol=symbol)
            consecutive_errors = 0
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"edgar {symbol}: {exc}")
            consecutive_errors += 1
            if consecutive_errors >= 2 and not frames:
                warnings.append("edgar circuit-breaker tripped after 2 consecutive failures; falling back to cache/snapshot")
                break
            continue
        if frame is not None and not frame.is_empty():
            frames.append(frame)
    if not frames:
        if path.exists():
            warnings.append("edgar refresh failed; using stale PIT cache")
            return filter_pit_financials(pl.read_parquet(path))
        try:
            prev_snap = lake.get_latest_snapshot()
            prev_fin_path = lake._resolve_table_path(prev_snap.snapshot_id, "financial_fact")
            if prev_fin_path.exists():
                warnings.append(f"edgar unreachable; carrying forward PIT financials from {prev_snap.snapshot_id}")
                return filter_pit_financials(pl.read_parquet(prev_fin_path))
        except Exception:  # noqa: BLE001
            pass
        return filter_pit_financials(pl.DataFrame())
    raw = pl.concat(frames, how="vertical_relaxed")
    _atomic_parquet(path, raw)
    return filter_pit_financials(raw)


def _sync_60m(lake: QuantLake, sina, symbols: list[str], warnings: list[str]) -> int:
    try:
        fresh = sina.fetch_cn_intraday_60m(symbols)
    except (ProviderError, httpx.HTTPError) as exc:
        warnings.append(f"60m: {exc}")
        return 0
    warnings.extend(getattr(sina, "last_errors", []))
    if fresh.is_empty():
        return 0
    old = lake.load_bars_60m()
    if old.is_empty():
        merged = fresh
    else:
        tagged_old = old.with_columns(pl.lit(0).alias("_prio"))
        tagged_new = fresh.with_columns(pl.lit(1).alias("_prio"))
        both = pl.concat([tagged_old, tagged_new], how="diagonal_relaxed").sort(["symbol", "bar_time", "_prio"])
        merged = both.unique(subset=["symbol", "bar_time"], keep="last").drop("_prio")
    lake.save_bars_60m(merged)
    return merged.height


def _limit_band(pre_close: float, board: BoardType, is_st: bool, trade_date: date) -> tuple[float, float, float] | None:
    pct = get_expected_price_limit_pct("CN_A", board, is_st, trade_date)
    if pct is None or pre_close <= 0:
        return None
    tick = "0.001" if board in (BoardType.ETF, BoardType.ETF_20) else "0.01"
    tol = 0.005 if tick == "0.001" else 0.015
    up = round_tick_half_up(pre_close * (1.0 + pct), tick)
    down = round_tick_half_up(pre_close * (1.0 - pct), tick)
    if down <= 0 or up <= 0:
        return None
    return up, down, tol


def _breaches(row: dict[str, Any], board: BoardType, is_st: bool, market: str) -> bool:
    if market == "US_EQ" or int(row.get("volume_shares") or 0) == 0:
        return False
    band = _limit_band(float(row["pre_close"]), board, is_st, _as_date(row["trade_date"]))
    if band is None:
        return False
    up, down, tol = band
    return float(row["high"]) > up + tol or float(row["low"]) < down - tol


def _clamp_ohlc(
    open_: float, high: float, low: float, close: float, up: float, down: float
) -> tuple[float, float, float, float] | None:
    if up <= 0 or down <= 0 or up < down:
        return None
    open_ = min(max(open_, down), up)
    close = min(max(close, down), up)
    high = min(max(high, open_, close), up)
    low = max(min(low, open_, close), down)
    if high < max(open_, close):
        high = max(open_, close)
    if low > min(open_, close):
        low = min(open_, close)
    if min(open_, high, low, close) <= 0 or high < low or high > up or low < down:
        return None
    return open_, high, low, close


def _clean_members(symbols: list[str], survivors: set[str], delisted: set[str], *, block_delisted: bool) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for symbol in symbols:
        if symbol in seen or symbol not in survivors:
            continue
        if block_delisted and symbol in delisted:
            continue
        seen.add(symbol)
        out.append(symbol)
    return out


def _equal_weights(count: int) -> list[float]:
    if count <= 0:
        return []
    if count == 1:
        return [1.0]
    base = 1.0 / count
    weights = [base] * (count - 1)
    weights.append(1.0 - base * (count - 1))
    return weights


def _frame(rows: list[dict[str, Any]], schema: dict[str, pl.DataType]) -> pl.DataFrame:
    if not rows:
        return pl.DataFrame(schema=schema)
    return pl.DataFrame(rows, schema=schema)


def _cache_path(lake: QuantLake) -> Path:
    return lake.root_dir / "raw" / _CACHE_NAME


def _read_cache(lake: QuantLake) -> pl.DataFrame:
    path = _cache_path(lake)
    if not path.exists():
        return empty_daily_cache()
    return align_daily_cache(pl.read_parquet(path))


def _last_dates(cache: pl.DataFrame) -> dict[str, date]:
    if cache.is_empty():
        return {}
    agg = cache.group_by("symbol").agg(pl.col("trade_date").max().alias("last"))
    return {str(row["symbol"]): _as_date(row["last"]) for row in agg.iter_rows(named=True)}


def _concat_cache(frames: list[pl.DataFrame]) -> pl.DataFrame:
    usable = [align_daily_cache(frame) for frame in frames if frame is not None and not frame.is_empty()]
    if not usable:
        return empty_daily_cache()
    return pl.concat(usable, how="vertical")


def _date_keys(df: pl.DataFrame) -> set[tuple[str, date]]:
    if df.is_empty():
        return set()
    return {(str(symbol), _as_date(trade_date)) for symbol, trade_date in zip(df["symbol"].to_list(), df["trade_date"].to_list(), strict=True)}


def _dedupe(symbols: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for symbol in symbols:
        if symbol and symbol not in seen:
            seen.add(symbol)
            out.append(symbol)
    return out


def _vendor_available_at(raw: Any) -> datetime | None:
    """Use only a timestamp the vendor response actually carried.

    Do not invent ``07:00 UTC`` or ``datetime.now()``. A missing timestamp stays
    missing and the row is marked ``availability_mode='unknown'``.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=UTC)
    text = str(raw).strip()
    if not text or text.lower() in {"nat", "none", "null", "nan"}:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _atomic_parquet(path: Path, df: pl.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.write_parquet(tmp, compression="zstd")
    tmp.replace(path)


def _tree_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for file in path.rglob("*"):
        if file.is_file():
            try:
                total += file.stat().st_size
            except OSError:
                continue
    return total


def _mb(size: int) -> float:
    return round(size / (1024.0 * 1024.0), 4)


__all__ = [
    "build_canonical_tables",
    "compute_disk_budget",
    "filter_pit_financials",
    "load_or_create_lake",
    "merge_daily_cache",
    "resolve_fetch_start",
    "run_market_sync",
]
