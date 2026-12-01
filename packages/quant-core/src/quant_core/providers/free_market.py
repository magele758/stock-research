"""Free A-share / US daily providers (Tencent + Sina). No synthetic price fallback."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, Iterator
from urllib.parse import unquote

import httpx
import polars as pl

from quant_core.providers.base import ProviderError, ProviderUpstreamError
from quant_core.schemas import BoardType

TENCENT_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
TENCENT_KLINE_FALLBACK_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
SINA_MARKET_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
SINA_60M_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
SINA_US_DAILY_URL = "https://stock.finance.sina.com.cn/usstock/api/json_v2.php/US_MinKService.getDailyK"
SINA_HFQ_URL_TEMPLATE = "https://finance.sina.com.cn/realstock/company/{tc_symbol}/hfq.js"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
}

CASH_ETF_CODES = {"511990", "511880", "511660", "511700"}
CASH_ETF_NAME_KEYS = ("货币", "添益", "日利", "快线")
ETF20_CODES = {"159915", "159949", "159967", "159781", "159782", "159783"}
ETF20_NAME_KEYS = ("科创", "创业", "双创")

US_CORE_SYMBOLS: tuple[str, ...] = (
    "SPY", "QQQ", "IWM", "DIA", "TLT", "IEF", "SHY", "GLD", "SLV", "USO",
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLY", "XLU", "SMH", "SOXX", "ARKK",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "LLY",
    "JPM", "V", "MA", "UNH", "XOM", "COST", "HD", "PG", "JNJ", "ABBV",
    "WMT", "ORCL", "CRM", "AMD", "NFLX", "QCOM", "INTC", "CSCO", "PEP", "KO",
    "MCD", "DIS", "BA", "CAT", "GS", "MS", "BLK", "C", "BAC", "WFC",
)

US_ETF_SYMBOLS = {
    "SPY", "QQQ", "IWM", "DIA", "TLT", "IEF", "SHY", "GLD", "SLV", "USO",
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLY", "XLU", "SMH", "SOXX", "ARKK",
}

US_CIK_MAP: dict[str, str] = {
    "AAPL": "0000320193",
    "MSFT": "0000789019",
    "NVDA": "0001045810",
    "AMZN": "0001018724",
    "GOOGL": "0001652044",
    "META": "0001326801",
    "TSLA": "0001318605",
    "JPM": "0000019617",
    "V": "0001403161",
    "XOM": "0000034088",
    "WMT": "0000104169",
    "LLY": "0000059478",
    "COST": "0000909832",
    "ORCL": "0001341439",
    "AMD": "0000002488",
}

DELISTED_PROBE_SYMBOLS: tuple[str, ...] = (
    "600297.SH",
    "000040.SZ",
    "600696.SH",
    "000976.SZ",
    "600807.SH",
    "002656.SZ",
    "600387.SH",
    "000669.SZ",
    "002427.SZ",
    "002501.SZ",
)

# NYSE-listed names in the curated core. Everything else in US_CORE is NASDAQ.
_NYSE_SYMBOLS = {
    "SPY", "DIA", "TLT", "IEF", "SHY", "GLD", "SLV", "USO",
    "XLF", "XLE", "XLV", "XLI", "XLP", "XLY", "XLU",
    "JPM", "V", "MA", "UNH", "XOM", "HD", "PG", "JNJ", "ABBV",
    "WMT", "ORCL", "CRM", "DIS", "BA", "CAT", "GS", "MS", "BLK",
    "C", "BAC", "WFC", "KO", "LLY", "MCD",
}

_GICS: dict[str, tuple[str, str]] = {
    "AAPL": ("45", "Information Technology"),
    "MSFT": ("45", "Information Technology"),
    "NVDA": ("45", "Information Technology"),
    "AVGO": ("45", "Information Technology"),
    "AMD": ("45", "Information Technology"),
    "ORCL": ("45", "Information Technology"),
    "CRM": ("45", "Information Technology"),
    "CSCO": ("45", "Information Technology"),
    "INTC": ("45", "Information Technology"),
    "QCOM": ("45", "Information Technology"),
    "AMZN": ("25", "Consumer Discretionary"),
    "TSLA": ("25", "Consumer Discretionary"),
    "HD": ("25", "Consumer Discretionary"),
    "MCD": ("25", "Consumer Discretionary"),
    "NFLX": ("50", "Communication Services"),
    "DIS": ("50", "Communication Services"),
    "GOOGL": ("50", "Communication Services"),
    "META": ("50", "Communication Services"),
    "JPM": ("40", "Financials"),
    "V": ("40", "Financials"),
    "MA": ("40", "Financials"),
    "GS": ("40", "Financials"),
    "MS": ("40", "Financials"),
    "BLK": ("40", "Financials"),
    "C": ("40", "Financials"),
    "BAC": ("40", "Financials"),
    "WFC": ("40", "Financials"),
    "LLY": ("35", "Health Care"),
    "UNH": ("35", "Health Care"),
    "JNJ": ("35", "Health Care"),
    "ABBV": ("35", "Health Care"),
    "XOM": ("10", "Energy"),
    "PG": ("30", "Consumer Staples"),
    "KO": ("30", "Consumer Staples"),
    "PEP": ("30", "Consumer Staples"),
    "COST": ("30", "Consumer Staples"),
    "WMT": ("30", "Consumer Staples"),
    "BA": ("20", "Industrials"),
    "CAT": ("20", "Industrials"),
}

DAILY_CACHE_COLUMNS: tuple[str, ...] = (
    "symbol",
    "market",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume_shares",
    "amount_ccy",
    "hfq_close",
    "source_id",
)

_CACHE_DTYPES: dict[str, pl.DataType] = {
    "symbol": pl.Utf8,
    "market": pl.Utf8,
    "trade_date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume_shares": pl.Int64,
    "amount_ccy": pl.Float64,
    "hfq_close": pl.Float64,
    "source_id": pl.Utf8,
}


def empty_daily_cache() -> pl.DataFrame:
    return pl.DataFrame(schema=_CACHE_DTYPES)


def listing_id_for(symbol: str, market: str) -> str:
    if market == "US_EQ":
        return f"US_{symbol}"
    return f"CN_{symbol}"


def to_tencent_symbol(symbol: str) -> str:
    sym = symbol.strip()
    if re.fullmatch(r"(sh|sz|bj)\d{6}", sym.lower()):
        return sym.lower()
    match = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", sym.upper())
    if not match:
        raise ProviderError(f"unsupported CN symbol: {symbol}")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}[match.group(2)]
    return f"{prefix}{match.group(1)}"


def from_tencent_symbol(tc_symbol: str) -> str:
    match = re.fullmatch(r"(sh|sz|bj)(\d{6})", tc_symbol.lower())
    if not match:
        raise ProviderError(f"unsupported tencent symbol: {tc_symbol}")
    exch = {"sh": "SH", "sz": "SZ", "bj": "BJ"}[match.group(1)]
    return f"{match.group(2)}.{exch}"


def guess_cn_exchange(code: str) -> str:
    if code.startswith(("92", "8", "4")):
        return "BJ"
    if code.startswith(("5", "6", "9")):
        return "SH"
    if code.startswith(("0", "1", "2", "3")):
        return "SZ"
    return "SH"


def normalize_cn_symbol(item: dict[str, Any] | str) -> str | None:
    if isinstance(item, str):
        item = {"symbol": item}
    raw_sym = str(item.get("symbol") or "").strip().lower()
    code = str(item.get("code") or item.get("secucode") or "").strip()
    match = re.fullmatch(r"(sh|sz|bj)(\d{6})", raw_sym)
    if match:
        return from_tencent_symbol(raw_sym)
    match = re.fullmatch(r"(\d{6})\.(sh|sz|bj)", raw_sym)
    if match:
        return f"{match.group(1)}.{match.group(2).upper()}"
    if re.fullmatch(r"\d{6}", code):
        return f"{code}.{guess_cn_exchange(code)}"
    if re.fullmatch(r"\d{6}", raw_sym):
        return f"{raw_sym}.{guess_cn_exchange(raw_sym)}"
    return None


def is_cash_etf(symbol: str, name: str = "") -> bool:
    code = symbol.split(".")[0]
    if code in CASH_ETF_CODES:
        return True
    return any(key in (name or "") for key in CASH_ETF_NAME_KEYS)


def is_cn_etf_symbol(symbol: str) -> bool:
    code, _, exch = symbol.partition(".")
    if exch == "SH" and code.startswith(("51", "56", "58")):
        return True
    if exch == "SZ" and code.startswith(("15", "16")):
        return True
    return False


def classify_cn_board(symbol: str, name: str, max_abs_move: float, *, etf: bool) -> BoardType:
    code = symbol.split(".")[0]
    if etf or is_cn_etf_symbol(symbol):
        if (
            code.startswith("588")
            or code in ETF20_CODES
            or any(key in (name or "") for key in ETF20_NAME_KEYS)
            or max_abs_move > 0.105
        ):
            return BoardType.ETF_20
        return BoardType.ETF
    if code.startswith(("688", "689")):
        return BoardType.STAR
    if code.startswith(("300", "301")):
        return BoardType.CHINEXT
    if code.startswith(("92", "8", "4")):
        return BoardType.BSE
    return BoardType.MAIN


def cn_exchange_for(symbol: str, board: BoardType) -> str:
    if symbol.endswith(".BJ") or board == BoardType.BSE:
        return "BSE"
    if symbol.endswith(".SZ"):
        return "SZSE"
    return "SSE"


def name_is_st(name: str) -> bool:
    return "ST" in (name or "").upper().replace(" ", "")


def us_listing_meta(symbol: str) -> tuple[BoardType, str, str, str]:
    """Return board, exchange, gics code, gics name."""
    sym = symbol.upper()
    board = BoardType.NYSE if sym in _NYSE_SYMBOLS else BoardType.NASDAQ
    exchange = "NYSE" if board == BoardType.NYSE else "NASDAQ"
    gics = _GICS.get(sym)
    if gics is None:
        if sym in US_ETF_SYMBOLS:
            gics = ("ETF", "ETF")
        else:
            gics = ("00", "Unclassified")
    return board, exchange, gics[0], gics[1]


def etf_class(name: str) -> tuple[str, str]:
    text = name or ""
    if any(key in text for key in ("国债", "政金债", "短融", "城投债", "信用债", "可转债", "公司债", "债")):
        return "ETF_BOND", "ETF_BOND"
    if any(key in text for key in ("黄金", "上海金", "豆粕", "有色", "能源化工", "商品", "白银", "原油")):
        return "ETF_COMMODITY", "ETF_COMMODITY"
    if any(key in text for key in ("纳指", "纳斯达克", "标普", "恒生", "港股", "日经", "德国", "法国", "沙特", "海外", "中概", "跨境", "QDII")):
        return "ETF_CROSS_BORDER", "ETF_CROSS_BORDER"
    if any(key in text for key in ("红利", "低波", "央企", "价值")):
        return "ETF_DIVIDEND", "ETF_DIVIDEND"
    if any(key in text for key in ("沪深300", "中证500", "中证1000", "上证50", "创业板", "科创", "A50", "A500", "中证2000", "深证", "双创")):
        return "ETF_BROAD", "ETF_BROAD"
    return "ETF_SECTOR", "ETF_SECTOR"


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip().replace(",", "")
    if text in {"", "-", "--", "null", "None", "nan"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    text = text[:10].replace("/", "-")
    try:
        if "-" not in text and len(text) >= 8 and text[:8].isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        return date.fromisoformat(text)
    except ValueError:
        return None


def _loads_jsonish(text: str) -> Any:
    body = text.strip().lstrip("\ufeff")
    if not body:
        raise ProviderUpstreamError("empty upstream body")
    if body[0] not in "[{":
        left = body.find("(")
        right = body.rfind(")")
        if left >= 0 and right > left:
            body = body[left + 1 : right].strip()
        elif "=" in body:
            body = body.split("=", 1)[1].strip().rstrip(";")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        try:
            return json.loads(body.replace("'", '"'))
        except json.JSONDecodeError as exc:
            raise ProviderUpstreamError(f"invalid json: {exc}") from exc


def _decode_body(content: bytes, *, prefer_gb: bool = False) -> str:
    if prefer_gb:
        return content.decode("gb18030", errors="replace")
    for encoding in ("utf-8", "gb18030"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def parse_tencent_kline_payload(payload: dict[str, Any] | str, tc_symbol: str, *, hfq: bool) -> list[list[Any]]:
    """Return raw kline rows for one Tencent symbol. Row layout is ``[date, open, close, high, low, volume_lots]``."""
    if isinstance(payload, str):
        payload = _loads_jsonish(payload)
    if not isinstance(payload, dict):
        return []
    code = payload.get("code")
    if code not in (0, "0", None):
        raise ProviderUpstreamError(f"tencent kline code={code} symbol={tc_symbol}")
    data = payload.get("data") or {}
    node: Any = None
    if isinstance(data, dict):
        node = data.get(tc_symbol) or data.get(tc_symbol.lower()) or data.get(tc_symbol.upper())
        if node is None:
            for key, value in data.items():
                if str(key).lower() == tc_symbol.lower():
                    node = value
                    break
    if not isinstance(node, dict):
        return []
    if hfq:
        keys = ("hfqday", "hfq", "day")
    else:
        keys = ("day", "qfqday")
    for key in keys:
        rows = node.get(key)
        if isinstance(rows, list):
            return rows
    return []


def parse_tencent_bar_row(row: list[Any] | tuple[Any, ...]) -> dict[str, Any] | None:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    trade_date = _parse_date(row[0])
    open_ = _to_float(row[1])
    close = _to_float(row[2])
    high = _to_float(row[3])
    low = _to_float(row[4])
    lots = _to_float(row[5])
    if trade_date is None or None in (open_, close, high, low) or lots is None:
        return None
    volume_shares = int(round(float(lots) * 100))
    if volume_shares < 0:
        volume_shares = 0
    amount = _to_float(row[6]) if len(row) > 6 else None
    return {
        "trade_date": trade_date,
        "open": float(open_),
        "high": float(high),
        "low": float(low),
        "close": float(close),
        "volume_shares": volume_shares,
        "amount_ccy": amount,
    }


def parse_tencent_quotes(text: str) -> dict[str, dict[str, Any]]:
    """Parse ``qt.gtimg.cn`` batch quote text (already decoded). Caps are 亿 and scaled by 1e8."""
    out: dict[str, dict[str, Any]] = {}
    for match in re.finditer(r'v_((?:sh|sz|bj)\d+)="([^"]*)"', text, flags=re.IGNORECASE):
        tc_symbol, body = match.group(1), match.group(2)
        try:
            symbol = from_tencent_symbol(tc_symbol)
        except ProviderError:
            continue
        parts = body.split("~")
        name = parts[1].strip() if len(parts) > 1 else ""
        float_yi = _to_float(parts[44]) if len(parts) > 44 else None
        total_yi = _to_float(parts[45]) if len(parts) > 45 else None
        out[symbol] = {
            "name": name,
            "float_market_cap": float_yi * 1e8 if float_yi and float_yi > 0 else None,
            "total_market_cap": total_yi * 1e8 if total_yi and total_yi > 0 else None,
            "is_st": name_is_st(name),
        }
    return out


def parse_sina_hq_list(text: str) -> list[dict[str, Any]]:
    payload = _loads_jsonish(text) if isinstance(text, str) else text
    if payload is None:
        return []
    if isinstance(payload, dict):
        for key in ("data", "items", "result"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            return []
    if not isinstance(payload, list):
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        symbol = normalize_cn_symbol(item)
        if symbol is None or symbol in seen:
            continue
        seen.add(symbol)
        name = str(item.get("name") or item.get("symbol_name") or "")
        rows.append({"symbol": symbol, "name": name})
    return rows


def extract_industry_nodes(payload: Any) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            code = None
            for key in ("node", "id", "code", "symbol"):
                value = node.get(key)
                if isinstance(value, str) and value.startswith("new_"):
                    code = value
                    break
            if code:
                name = str(node.get("name") or node.get("title") or code)
                found.append((code, name))
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            if (
                len(node) >= 2
                and isinstance(node[0], str)
                and node[0].startswith("new_")
                and isinstance(node[1], str)
            ):
                found.append((node[0], node[1]))
            for value in node:
                _walk(value)

    _walk(payload)
    dedup: dict[str, str] = {}
    for code, name in found:
        dedup.setdefault(code, name)
    return list(dedup.items())


def parse_sina_us_daily(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, str):
        payload = _loads_jsonish(payload)
    if isinstance(payload, dict):
        payload = payload.get("data") or payload.get("kline") or payload.get("result") or []
    if not isinstance(payload, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in payload:
        amount = None
        if isinstance(item, dict):
            trade_date = _parse_date(item.get("d") or item.get("date") or item.get("day"))
            open_ = _to_float(item.get("o") if item.get("o") is not None else item.get("open"))
            high = _to_float(item.get("h") if item.get("h") is not None else item.get("high"))
            low = _to_float(item.get("l") if item.get("l") is not None else item.get("low"))
            close = _to_float(item.get("c") if item.get("c") is not None else item.get("close"))
            volume = _to_float(item.get("v") if item.get("v") is not None else item.get("volume") or item.get("vol"))
            amount = _to_float(item.get("a") if item.get("a") is not None else item.get("amount"))
        elif isinstance(item, (list, tuple)) and len(item) >= 5:
            trade_date = _parse_date(item[0])
            open_ = _to_float(item[1])
            close = _to_float(item[2]) if len(item) > 4 else _to_float(item[4] if len(item) > 4 else None)
            # list layout varies; prefer explicit dict. Fallback: [date, open, high, low, close, volume]
            if len(item) >= 6:
                open_ = _to_float(item[1])
                high = _to_float(item[2])
                low = _to_float(item[3])
                close = _to_float(item[4])
                volume = _to_float(item[5])
                amount = _to_float(item[6]) if len(item) > 6 else None
            else:
                continue
        else:
            continue
        if trade_date is None or None in (open_, high, low, close):
            continue
        vol = int(round(volume or 0))
        if vol < 0:
            vol = 0
        rows.append(
            {
                "trade_date": trade_date,
                "open": float(open_),
                "high": float(high),
                "low": float(low),
                "close": float(close),
                "volume_shares": vol,
                "amount_ccy": amount,
            }
        )
    return rows


def parse_sina_kline_60m(payload: Any, *, symbol: str) -> list[dict[str, Any]]:
    if isinstance(payload, str):
        payload = _loads_jsonish(payload)
    if isinstance(payload, dict):
        payload = payload.get("data") or payload.get("result") or []
    if not isinstance(payload, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        bar_time = str(item.get("day") or item.get("date") or item.get("d") or "").strip()
        open_ = _to_float(item.get("open") if item.get("open") is not None else item.get("o"))
        high = _to_float(item.get("high") if item.get("high") is not None else item.get("h"))
        low = _to_float(item.get("low") if item.get("low") is not None else item.get("l"))
        close = _to_float(item.get("close") if item.get("close") is not None else item.get("c"))
        volume = _to_float(item.get("volume") if item.get("volume") is not None else item.get("v"))
        amount = _to_float(item.get("amount") if item.get("amount") is not None else item.get("a"))
        if not bar_time or None in (open_, high, low, close):
            continue
        rows.append(
            {
                "symbol": symbol,
                "listing_id": listing_id_for(symbol, "CN_A"),
                "market": "CN_A",
                "bar_time": bar_time,
                "open": float(open_),
                "high": float(high),
                "low": float(low),
                "close": float(close),
                "volume": float(volume or 0.0),
                "amount": float(amount or 0.0),
                "source_id": "sina_free",
            }
        )
    return rows


def parse_sina_hfq_js(text: str) -> list[dict[str, Any]]:
    """Parse Sina official piecewise-constant multiplicative hfq.js factor table for CN stocks & ETFs."""
    if not text or "=" not in text:
        return []
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return []
    try:
        payload = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    events: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        d_str = str(item.get("d") or "").strip()[:10]
        if len(d_str) != 10:
            continue
        if "u" in item or "s" in item:
            s_val = _to_float(item.get("s"))
            u_val = _to_float(item.get("u"))
            if s_val is not None and s_val > 0 and u_val is not None:
                events.append({"d": d_str, "kind": "etf", "s": float(s_val), "u": float(u_val)})
        else:
            f_val = _to_float(item.get("f"))
            if f_val is not None and f_val > 0:
                events.append({"d": d_str, "kind": "factor", "f": float(f_val)})
    events.sort(key=lambda x: x["d"])
    return events


def apply_sina_adj_events(
    cache_df: pl.DataFrame,
    adj_events: dict[str, list[dict[str, Any]]],
) -> pl.DataFrame:
    """Replace Tencent's additive hfq_close with exact piecewise-constant multiplicative adj_factor * close."""
    if cache_df.is_empty():
        return cache_df
    ordered = cache_df.with_columns(pl.col("trade_date").cast(pl.Date)).sort(["symbol", "trade_date"])
    out_parts: list[pl.DataFrame] = []
    for part in ordered.partition_by("symbol", maintain_order=True):
        symbol = str(part["symbol"][0])
        market = str(part["market"][0])
        if market != "CN_A":
            out_parts.append(part.with_columns(pl.col("close").cast(pl.Float64).alias("hfq_close")))
            continue
        events = adj_events.get(symbol) or []
        if not events:
            out_parts.append(part.with_columns(pl.col("close").cast(pl.Float64).alias("hfq_close")))
            continue
        dates = part["trade_date"].to_list()
        closes = part["close"].to_list()
        kind = events[0].get("kind")
        hfq_vals: list[float] = []
        if kind == "factor":
            parsed = [(_parse_date(e["d"]), float(e["f"])) for e in events if _parse_date(e["d"]) is not None and float(e["f"]) > 0]
            parsed.sort(key=lambda x: x[0])
            idx = 0
            cur_f = 1.0
            for td, cl in zip(dates, closes):
                while idx < len(parsed) and parsed[idx][0] <= td:
                    cur_f = parsed[idx][1]
                    idx += 1
                hfq_vals.append(float(cl) * cur_f)
        else:
            parsed_etf = [
                (_parse_date(e["d"]), float(e["s"]), float(e["u"]))
                for e in events
                if _parse_date(e["d"]) is not None and float(e["s"]) > 0
            ]
            parsed_etf.sort(key=lambda x: x[0])
            idx = 0
            prev_s = 1.0
            prev_u = 0.0
            adj = 1.0
            first_d = dates[0]
            while idx < len(parsed_etf) and parsed_etf[idx][0] <= first_d:
                prev_s = parsed_etf[idx][1]
                prev_u = parsed_etf[idx][2]
                idx += 1
            prev_cl: float | None = None
            for td, cl in zip(dates, closes):
                cl_f = float(cl)
                while idx < len(parsed_etf) and parsed_etf[idx][0] <= td:
                    _, s_new, u_new = parsed_etf[idx]
                    split_k = s_new / prev_s if prev_s > 0 else 1.0
                    delta_u = max(0.0, u_new - prev_u)
                    if prev_cl is not None and prev_cl > 0 and split_k > 0:
                        ex_ref = (prev_cl - delta_u) / split_k
                        if ex_ref > 0.1 * prev_cl:
                            adj *= prev_cl / ex_ref
                    prev_s = s_new
                    prev_u = u_new
                    idx += 1
                hfq_vals.append(cl_f * adj)
                prev_cl = cl_f
        out_parts.append(part.with_columns(pl.Series("hfq_close", hfq_vals, dtype=pl.Float64)))
    return pl.concat(out_parts, how="vertical")


def sanitize_ohlc(open_: float, high: float, low: float, close: float) -> tuple[float, float, float, float] | None:
    try:
        o, h, l, c = float(open_), float(high), float(low), float(close)
    except (TypeError, ValueError):
        return None
    if min(o, h, l, c) <= 0:
        return None
    if any(v != v or v in (float("inf"), float("-inf")) for v in (o, h, l, c)):
        return None
    h = max(h, o, c)
    l = min(l, o, c)
    if l <= 0 or h < l:
        return None
    return o, h, l, c


def apply_hfq_adjustment(df: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Stabilize ``hfq_close / close`` into adj_factor and emit QA-02 corp actions.

    Drift below 5e-4 keeps the previous factor. A larger jump sets
    ``ex_ref = prev_raw_close / (adj_t / prev_adj)`` and ``pre_close = ex_ref``.
    ``mult > 1.05`` is stored as a split; otherwise as a cash dividend.
    """
    if df.is_empty():
        return df, _empty_corp()
    required = {"symbol", "market", "trade_date", "open", "high", "low", "close", "hfq_close"}
    missing = required.difference(df.columns)
    if missing:
        raise ProviderError(f"apply_hfq_adjustment missing columns: {sorted(missing)}")

    bar_rows: list[dict[str, Any]] = []
    corp_rows: list[dict[str, Any]] = []
    ordered = df.with_columns(pl.col("trade_date").cast(pl.Date)).sort(["symbol", "trade_date"])
    for part in ordered.partition_by("symbol", maintain_order=True):
        symbol = str(part["symbol"][0])
        market = str(part["market"][0])
        listing_id = listing_id_for(symbol, market)
        prev_adj: float | None = None
        prev_raw_close: float | None = None
        seen_dates: set[date] = set()
        for raw in part.iter_rows(named=True):
            trade_date = raw["trade_date"]
            if isinstance(trade_date, datetime):
                trade_date = trade_date.date()
            if trade_date in seen_dates:
                continue
            ohlc = sanitize_ohlc(raw["open"], raw["high"], raw["low"], raw["close"])
            if ohlc is None:
                continue
            open_, high, low, close = ohlc
            hfq_close = _to_float(raw.get("hfq_close"))
            if hfq_close is None or hfq_close <= 0:
                hfq_close = close
            ratio = hfq_close / close
            if ratio <= 0:
                continue
            if prev_adj is None or prev_raw_close is None:
                adj = ratio
                pre_close = close
            else:
                drift = abs(ratio / prev_adj - 1.0)
                if drift < 5e-4:
                    adj = prev_adj
                    pre_close = prev_raw_close
                else:
                    adj = ratio
                    mult = adj / prev_adj
                    ex_ref = prev_raw_close / mult
                    if mult <= 0 or ex_ref <= 0:
                        adj = prev_adj
                        pre_close = prev_raw_close
                    else:
                        pre_close = ex_ref
                        if mult > 1.05:
                            split_ratio, cash = mult, 0.0
                        else:
                            split_ratio, cash = 1.0, prev_raw_close - ex_ref
                        corp_rows.append(
                            {
                                "action_id": f"{listing_id}:{trade_date.isoformat()}",
                                "listing_id": listing_id,
                                "symbol": symbol,
                                "ex_date": trade_date,
                                "record_date": trade_date,
                                "pay_date": trade_date,
                                "cash_dividend_per_share": float(cash),
                                "split_ratio": float(split_ratio),
                                "bonus_share_ratio": 0.0,
                                "announced_at": datetime(trade_date.year, trade_date.month, trade_date.day, 1, 0, tzinfo=UTC),
                                "source_id": "tencent_hfq" if market != "US_EQ" else "sina_us",
                            }
                        )
            volume = int(raw.get("volume_shares") or 0)
            if volume < 0:
                volume = 0
            amount = _to_float(raw.get("amount_ccy"))
            if volume > 0 and (amount is None or amount <= 0):
                amount = close * volume
            if amount is None or amount < 0:
                amount = 0.0
            vwap = (amount / volume) if volume > 0 else close
            if vwap <= 0:
                vwap = close
            seen_dates.add(trade_date)
            bar_rows.append(
                {
                    "listing_id": listing_id,
                    "symbol": symbol,
                    "market": market,
                    "trade_date": trade_date,
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "pre_close": float(pre_close),
                    "vwap": float(vwap),
                    "volume_shares": volume,
                    "amount_ccy": float(amount),
                    "adj_factor": float(adj),
                    "is_suspended": volume == 0,
                    "hfq_close": float(hfq_close),
                    "source_id": str(raw.get("source_id") or ("sina_us" if market == "US_EQ" else "tencent_free")),
                }
            )
            prev_adj = float(adj)
            prev_raw_close = close
    return _bars_frame(bar_rows), _corp_frame(corp_rows)


def _bars_frame(rows: list[dict[str, Any]]) -> pl.DataFrame:
    schema = {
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
        "is_suspended": pl.Boolean,
        "hfq_close": pl.Float64,
        "source_id": pl.Utf8,
    }
    if not rows:
        return pl.DataFrame(schema=schema)
    return pl.DataFrame(rows, schema=schema)


def _empty_corp() -> pl.DataFrame:
    return _corp_frame([])


def _corp_frame(rows: list[dict[str, Any]]) -> pl.DataFrame:
    schema = {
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
    if not rows:
        return pl.DataFrame(schema=schema)
    return pl.DataFrame(rows, schema=schema)


def align_daily_cache(df: pl.DataFrame) -> pl.DataFrame:
    if df.is_empty():
        return empty_daily_cache()
    exprs = []
    for name, dtype in _CACHE_DTYPES.items():
        if name in df.columns:
            exprs.append(pl.col(name).cast(dtype))
        else:
            exprs.append(pl.lit(None, dtype=dtype).alias(name))
    out = df.select(exprs)
    return out.filter(pl.col("symbol").is_not_null() & pl.col("trade_date").is_not_null())


class _HttpClientMixin:
    timeout_sec: float
    max_attempts: int
    backoff_sec: float
    _external_client: httpx.Client | None

    def _headers_for(self, url: str) -> dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        if "sina" in url:
            headers["Referer"] = "https://finance.sina.com.cn/"
        elif "gtimg" in url:
            headers["Referer"] = "https://gu.qq.com/"
        return headers

    @contextmanager
    def _session(self) -> Iterator[httpx.Client]:
        if self._external_client is not None:
            yield self._external_client
            return
        with httpx.Client(timeout=self.timeout_sec, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
            yield client

    def _get_bytes(self, client: httpx.Client, url: str, *, prefer_gb: bool = False) -> str:
        delay = self.backoff_sec
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = client.get(url, headers=self._headers_for(url))
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt >= self.max_attempts:
                    break
                if delay > 0:
                    time.sleep(delay)
                delay = min(delay * 2, 8.0)
                continue
            status = response.status_code
            if status == 429 or status >= 500:
                last_exc = ProviderUpstreamError(f"HTTP {status} for {unquote(str(response.url))}")
                if attempt >= self.max_attempts:
                    break
                if delay > 0:
                    time.sleep(delay)
                delay = min(delay * 2, 8.0)
                continue
            if status >= 400:
                raise ProviderUpstreamError(f"HTTP {status} for {unquote(str(response.url))}")
            return _decode_body(response.content, prefer_gb=prefer_gb)
        raise ProviderUpstreamError(f"request failed: {url}") from last_exc

    def _parallel(self, fn, items: list[Any]) -> tuple[list[Any], list[tuple[Any, Exception]]]:
        if not items:
            return [], []
        workers = max(1, min(self.max_concurrency, len(items)))
        results: list[Any] = []
        errors: list[tuple[Any, Exception]] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fn, item): item for item in items}
            for future in as_completed(futures):
                item = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:  # noqa: BLE001 — per-symbol isolation
                    errors.append((item, exc))
        return results, errors


class TencentFreeProvider(_HttpClientMixin):
    """A-share raw + hfq daily bars and batch quote metadata from Tencent."""

    provider_id = "tencent_free"

    def __init__(
        self,
        *,
        timeout_sec: float = 15.0,
        max_concurrency: int = 8,
        client: httpx.Client | None = None,
        max_attempts: int = 3,
        backoff_sec: float = 0.4,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.max_concurrency = max_concurrency
        self._external_client = client
        self.max_attempts = max_attempts
        self.backoff_sec = backoff_sec
        self.last_errors: list[str] = []
        self.last_corp_actions: pl.DataFrame = _empty_corp()

    def check_connectivity(self) -> dict[str, Any]:
        try:
            meta = self.fetch_cn_quote_meta(["600519.SH"])
            sample = meta.get("600519.SH") or {}
            return {"ok": bool(sample.get("name")), "provider": self.provider_id, "sample": sample}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "provider": self.provider_id, "error": str(exc)}

    def fetch_cn_bars(
        self,
        symbols: list[str],
        *,
        start_date: date,
        end_date: date,
        start_by_symbol: dict[str, date] | None = None,
    ) -> pl.DataFrame:
        """Raw OHLCV plus hfq-derived adj_factor. ``hfq_close`` is retained for cache recompute."""
        self.last_errors = []
        ordered = _dedupe(symbols)
        if not ordered or end_date < start_date:
            self.last_corp_actions = _empty_corp()
            return empty_daily_cache()
        starts = start_by_symbol or {}

        def _one(symbol: str) -> pl.DataFrame:
            sym_start = starts.get(symbol, start_date)
            if sym_start > end_date:
                return empty_daily_cache()
            tc_symbol = to_tencent_symbol(symbol)
            with self._session() as client:
                raw_rows = self._paged_kline(client, tc_symbol, sym_start, end_date, hfq=False)
                try:
                    hfq_rows = self._paged_kline(client, tc_symbol, sym_start, end_date, hfq=True)
                except (ProviderError, httpx.HTTPError):
                    hfq_rows = []
            return _join_raw_hfq(symbol, raw_rows, hfq_rows, sym_start, end_date)

        frames, errors = self._parallel(_one, ordered)
        for symbol, exc in errors:
            self.last_errors.append(f"{symbol}: {exc}")
        usable = [frame for frame in frames if frame is not None and not frame.is_empty()]
        if not usable:
            if errors:
                raise ProviderUpstreamError(self.last_errors[0]) from errors[0][1]
            self.last_corp_actions = _empty_corp()
            return empty_daily_cache()
        raw = pl.concat([align_daily_cache(frame) for frame in usable], how="vertical")
        adjusted, corp = apply_hfq_adjustment(raw)
        self.last_corp_actions = corp
        return adjusted if not adjusted.is_empty() else raw

    def fetch_cn_quote_meta(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        self.last_errors = []
        ordered = _dedupe(symbols)
        merged: dict[str, dict[str, Any]] = {}
        if not ordered:
            return merged

        def _one(batch: list[str]) -> dict[str, dict[str, Any]]:
            url = TENCENT_QUOTE_URL + ",".join(batch)
            with self._session() as client:
                text = self._get_bytes(client, url, prefer_gb=True)
            return parse_tencent_quotes(text)

        batches = list(_chunk([to_tencent_symbol(sym) for sym in ordered], 50))
        results, errors = self._parallel(_one, batches)
        for _batch, exc in errors:
            self.last_errors.append(f"quote: {exc}")
        for part in results:
            merged.update(part)
        if not merged and errors:
            raise ProviderUpstreamError(str(errors[0][1])) from errors[0][1]
        return merged

    def _paged_kline(
        self,
        client: httpx.Client,
        tc_symbol: str,
        start: date,
        end: date,
        *,
        hfq: bool,
    ) -> list[dict[str, Any]]:
        cursor_end = end
        pages = 0
        prev_min: date | None = None
        collected: dict[date, dict[str, Any]] = {}
        while pages < 6 and cursor_end >= start:
            url = _kline_url(tc_symbol, start, cursor_end, hfq=hfq)
            text = self._get_bytes(client, url)
            payload_rows = parse_tencent_kline_payload(text, tc_symbol, hfq=hfq)
            parsed = [row for row in (parse_tencent_bar_row(item) for item in payload_rows) if row is not None]
            if not parsed:
                break
            for row in parsed:
                if start <= row["trade_date"] <= end:
                    collected[row["trade_date"]] = row
            min_d = min(row["trade_date"] for row in parsed)
            if len(parsed) < 800 or min_d <= start:
                break
            if prev_min is not None and min_d >= prev_min:
                break
            prev_min = min_d
            cursor_end = min_d - timedelta(days=1)
            pages += 1
        return [collected[key] for key in sorted(collected)]


class SinaFreeProvider(_HttpClientMixin):
    """Sina universe, industry, 60-minute and US daily endpoints."""

    provider_id = "sina_free"

    def __init__(
        self,
        *,
        timeout_sec: float = 15.0,
        max_concurrency: int = 10,
        client: httpx.Client | None = None,
        max_attempts: int = 3,
        backoff_sec: float = 0.4,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.max_concurrency = max_concurrency
        self._external_client = client
        self.max_attempts = max_attempts
        self.backoff_sec = backoff_sec
        self.last_errors: list[str] = []

    def check_connectivity(self) -> dict[str, Any]:
        try:
            rows = self.fetch_universe_symbols("hs300", max_items=5)
            return {"ok": len(rows) > 0, "provider": self.provider_id, "sample_count": len(rows)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "provider": self.provider_id, "error": str(exc)}

    def fetch_universe_symbols(
        self,
        node: str,
        *,
        max_items: int | None = None,
        simple: bool | None = None,
        skip_cash: bool = False,
    ) -> list[dict[str, Any]]:
        self.last_errors = []
        use_simple = node == "etf_hq_fund" if simple is None else simple
        kept: list[dict[str, Any]] = []
        seen: set[str] = set()
        with self._session() as client:
            for page in range(1, 41):
                url = _sina_node_url(node, page, simple=use_simple)
                text = self._get_bytes(client, url)
                batch = parse_sina_hq_list(text)
                if not batch:
                    break
                for item in batch:
                    if item["symbol"] in seen:
                        continue
                    if skip_cash and is_cash_etf(item["symbol"], item["name"]):
                        continue
                    seen.add(item["symbol"])
                    kept.append(item)
                    if max_items is not None and len(kept) >= max_items:
                        return kept
                if len(batch) < 80:
                    break
        return kept

    def fetch_industry_map(
        self,
        *,
        cache_path: Any = None,
        refresh: bool = False,
    ) -> dict[str, tuple[str, str]]:
        self.last_errors = []
        cached = _read_industry_cache(cache_path) if cache_path is not None and not refresh else None
        if cached is not None:
            return cached
        try:
            live = self._fetch_industry_map_live()
        except (ProviderError, httpx.HTTPError) as exc:
            self.last_errors.append(f"industry: {exc}")
            stale = _read_industry_cache(cache_path, allow_stale=True) if cache_path is not None else None
            return stale or {}
        if live and cache_path is not None:
            _write_industry_cache(cache_path, live)
        return live

    def fetch_cn_adj_events(
        self,
        symbols: list[str],
        *,
        cache_path: Any = None,
        refresh: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch official Sina piecewise-constant multiplicative hfq.js tables (cached 7 days)."""
        from pathlib import Path

        self.last_errors = []
        ordered = _dedupe(symbols)
        cached: dict[str, list[dict[str, Any]]] = {}
        cpath = Path(cache_path) if cache_path is not None else None
        if cpath is not None and cpath.exists():
            try:
                blob = json.loads(cpath.read_text(encoding="utf-8"))
                fetched_at = float(blob.get("fetched_at", 0.0))
                if not refresh and (time.time() - fetched_at) < 7 * 86400:
                    cached = dict(blob.get("events") or {})
            except Exception:
                cached = {}
        missing = [sym for sym in ordered if sym not in cached]
        if not missing:
            return cached

        def _one(symbol: str) -> tuple[str, list[dict[str, Any]]]:
            tc_sym = to_tencent_symbol(symbol)
            url = SINA_HFQ_URL_TEMPLATE.format(tc_symbol=tc_sym)
            with self._session() as client:
                resp = client.get(url, headers=self._headers_for(url))
                if resp.status_code != 200:
                    return symbol, []
                return symbol, parse_sina_hfq_js(_decode_body(resp.content))

        workers = min(16, max(1, len(missing)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_one, sym): sym for sym in missing}
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    s, ev = fut.result()
                    cached[s] = ev
                except Exception as exc:  # noqa: BLE001
                    self.last_errors.append(f"hfq {sym}: {exc}")

        if cpath is not None and cached:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            tmp = cpath.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({"fetched_at": time.time(), "events": cached}, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(cpath)
        return cached

    def fetch_cn_intraday_60m(self, symbols: list[str], *, datalen: int = 1024) -> pl.DataFrame:
        self.last_errors = []
        ordered = _dedupe(symbols)
        if not ordered:
            return pl.DataFrame()

        def _one(symbol: str) -> list[dict[str, Any]]:
            sina_sym = to_tencent_symbol(symbol)
            url = f"{SINA_60M_URL}?symbol={sina_sym}&scale=60&ma=no&datalen={int(datalen)}"
            with self._session() as client:
                text = self._get_bytes(client, url)
            return parse_sina_kline_60m(text, symbol=symbol)

        results, errors = self._parallel(_one, ordered)
        for symbol, exc in errors:
            self.last_errors.append(f"60m {symbol}: {exc}")
        rows = [row for part in results for row in part]
        if not rows:
            return pl.DataFrame()
        return pl.DataFrame(rows)

    def fetch_us_daily_bars(
        self,
        symbols: list[str],
        *,
        start_date: date,
        end_date: date,
        start_by_symbol: dict[str, date] | None = None,
    ) -> pl.DataFrame:
        self.last_errors = []
        ordered = _dedupe([sym.upper() for sym in symbols])
        starts = start_by_symbol or {}
        if not ordered or end_date < start_date:
            return empty_daily_cache()

        def _one(symbol: str) -> pl.DataFrame:
            sym_start = starts.get(symbol, start_date)
            url = f"{SINA_US_DAILY_URL}?symbol={symbol.lower()}&___qn=3"
            with self._session() as client:
                text = self._get_bytes(client, url)
            parsed = parse_sina_us_daily(text)
            rows = []
            for row in parsed:
                if row["trade_date"] < sym_start or row["trade_date"] > end_date:
                    continue
                rows.append(
                    {
                        "symbol": symbol,
                        "market": "US_EQ",
                        "trade_date": row["trade_date"],
                        "open": row["open"],
                        "high": row["high"],
                        "low": row["low"],
                        "close": row["close"],
                        "volume_shares": int(row["volume_shares"]),
                        "amount_ccy": row["amount_ccy"] if row["amount_ccy"] is not None else row["close"] * max(row["volume_shares"], 0),
                        "hfq_close": row["close"],
                        "source_id": "sina_us",
                    }
                )
            if not rows:
                return empty_daily_cache()
            return align_daily_cache(pl.DataFrame(rows))

        frames, errors = self._parallel(_one, ordered)
        for symbol, exc in errors:
            self.last_errors.append(f"{symbol}: {exc}")
        usable = [frame for frame in frames if not frame.is_empty()]
        if not usable:
            if errors:
                raise ProviderUpstreamError(self.last_errors[0]) from errors[0][1]
            return empty_daily_cache()
        return pl.concat(usable, how="vertical")

    def _fetch_industry_map_live(self) -> dict[str, tuple[str, str]]:
        with self._session() as client:
            text = self._get_bytes(client, f"{SINA_MARKET_URL}/Market_Center.getHQNodes")
            nodes = extract_industry_nodes(_loads_jsonish(text))
        nodes = [n for n in nodes if n[0].startswith("new_")][:48] or nodes[:48]
        mapping: dict[str, tuple[str, str]] = {}
        deadline = time.monotonic() + 30.0

        def _one(node: tuple[str, str]) -> list[tuple[str, str, str]]:
            if time.monotonic() > deadline:
                return []
            code, name = node
            rows: list[tuple[str, str, str]] = []
            with httpx.Client(timeout=6.0, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
                for page in range(1, 5):
                    if time.monotonic() > deadline:
                        break
                    url = _sina_node_url(code, page, simple=False)
                    try:
                        resp = client.get(url, headers=self._headers_for(url))
                        if resp.status_code != 200:
                            break
                        batch = parse_sina_hq_list(_decode_body(resp.content))
                    except Exception:
                        break
                    if not batch:
                        break
                    for item in batch:
                        rows.append((item["symbol"], code, name))
                    if len(batch) < 80:
                        break
            return rows

        workers = min(4, max(1, len(nodes)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_one, node): node for node in nodes}
            for future in as_completed(futures):
                try:
                    for symbol, code, name in future.result():
                        mapping.setdefault(symbol, (code, name))
                except Exception as exc:  # noqa: BLE001
                    self.last_errors.append(f"industry node: {exc}")
        return mapping


def _join_raw_hfq(
    symbol: str,
    raw_rows: list[dict[str, Any]],
    hfq_rows: list[dict[str, Any]],
    start: date,
    end: date,
) -> pl.DataFrame:
    hfq_map = {row["trade_date"]: row["close"] for row in hfq_rows if start <= row["trade_date"] <= end}
    cache_rows = []
    for row in raw_rows:
        trade_date = row["trade_date"]
        if trade_date < start or trade_date > end:
            continue
        cache_rows.append(
            {
                "symbol": symbol,
                "market": "CN_A",
                "trade_date": trade_date,
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume_shares": int(row["volume_shares"]),
                "amount_ccy": row["amount_ccy"] if row["amount_ccy"] is not None else row["close"] * max(int(row["volume_shares"]), 0),
                "hfq_close": float(hfq_map.get(trade_date, row["close"])),
                "source_id": "tencent_free",
            }
        )
    if not cache_rows:
        return empty_daily_cache()
    return align_daily_cache(pl.DataFrame(cache_rows))


def _kline_url(tc_symbol: str, start: date, end: date, *, hfq: bool) -> str:
    tail = "800,hfq" if hfq else "800,"
    return (
        f"{TENCENT_KLINE_URL}?param={tc_symbol},day,{start.isoformat()},{end.isoformat()},{tail}"
    )


def _sina_node_url(node: str, page: int, *, simple: bool) -> str:
    endpoint = "Market_Center.getHQNodeDataSimple" if simple else "Market_Center.getHQNodeData"
    sort = "amount" if simple else "symbol"
    asc = 0 if simple else 1
    return f"{SINA_MARKET_URL}/{endpoint}?page={page}&num=80&sort={sort}&asc={asc}&node={node}"


def _dedupe(symbols: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for symbol in symbols:
        key = symbol.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _chunk(items: list[Any], size: int) -> Iterator[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def _read_industry_cache(path: Any, *, allow_stale: bool = False) -> dict[str, tuple[str, str]] | None:
    from pathlib import Path

    file_path = Path(path)
    if not file_path.exists():
        return None
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
        fetched = datetime.fromisoformat(payload["fetched_at"])
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=UTC)
        fresh = datetime.now(UTC) - fetched <= timedelta(days=7)
        mapping = payload.get("map") or {}
        if not mapping:
            return None
        if fresh or allow_stale:
            return {str(key): (str(value[0]), str(value[1])) for key, value in mapping.items()}
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    return None


def _write_industry_cache(path: Any, mapping: dict[str, tuple[str, str]]) -> None:
    from pathlib import Path

    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": datetime.now(UTC).isoformat(),
        "map": {key: [value[0], value[1]] for key, value in mapping.items()},
    }
    file_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


__all__ = [
    "DELISTED_PROBE_SYMBOLS",
    "SinaFreeProvider",
    "TencentFreeProvider",
    "US_CIK_MAP",
    "US_CORE_SYMBOLS",
    "US_ETF_SYMBOLS",
    "align_daily_cache",
    "apply_hfq_adjustment",
    "classify_cn_board",
    "empty_daily_cache",
    "etf_class",
    "extract_industry_nodes",
    "is_cash_etf",
    "is_cn_etf_symbol",
    "listing_id_for",
    "name_is_st",
    "parse_sina_hq_list",
    "parse_sina_kline_60m",
    "parse_sina_us_daily",
    "parse_tencent_kline_payload",
    "parse_tencent_quotes",
    "us_listing_meta",
]
