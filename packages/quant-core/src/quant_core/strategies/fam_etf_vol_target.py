"""Family 08 — A-share ETF upside/downside semi-variance and volatility targeting.

Signals use only bars with ``trade_date <= as_of_date``. Targets are for the
next session open. Adjusted prices are ``close * adj_factor``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_EPS = 1e-12
_CLV_WINDOW = 10
_ADV_WINDOW = 20
_MAX_PER_INDUSTRY = 2
_MAX_CORR = 0.82
_W_ASYM = 1.0
_W_SORTINO = 6.0
_W_CLV = 0.35
_LIMIT_GUARD = 0.09
_DEPLOY_CAP = 0.99
_TRADING_DAYS = 252
_TREASURY_KEYS = ("国债", "政金", "国开")


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _is_treasury(name: str) -> bool:
    if "可转债" in name:
        return False
    return any(key in name for key in _TREASURY_KEYS)


def _safe_corr(left: np.ndarray, right: np.ndarray) -> float:
    if left.size < 12 or right.size < 12 or left.size != right.size:
        return 0.0
    x = left - left.mean()
    y = right - right.mean()
    dx = float(np.sqrt(np.dot(x, x)))
    dy = float(np.sqrt(np.dot(y, y)))
    if dx < 1e-12 or dy < 1e-12:
        return 1.0
    return float(np.dot(x, y) / (dx * dy))


def _pair_corr(left: _Snap, right: _Snap) -> float:
    days = sorted(set(left.ret_map) & set(right.ret_map))
    if len(days) < 12:
        return 0.0
    a = np.asarray([left.ret_map[day] for day in days], dtype=np.float64)
    b = np.asarray([right.ret_map[day] for day in days], dtype=np.float64)
    return _safe_corr(a, b)


def _percentile(values: np.ndarray) -> np.ndarray:
    n = int(values.size)
    if n == 0:
        return values
    order = values.argsort().argsort().astype(np.float64)
    return order / max(n - 1, 1)


@dataclass
class _Snap:
    symbol: str
    name: str
    industry: str
    adv: float
    suspended: bool
    asym: float
    sortino: float
    clv: float
    n_ret: int
    asset_vol: float
    rets: np.ndarray
    ret_dates: tuple[date, ...]
    score: float = 0.0
    eligible: bool = False
    ret_map: dict[date, float] = field(default_factory=dict)


def _snap_from_rows(symbol: str, rows: list[dict[str, Any]], lookback: int) -> _Snap | None:
    if len(rows) < 3:
        return None
    close = np.asarray([float(row.get("close") or 0.0) for row in rows], dtype=np.float64)
    high = np.asarray([float(row.get("high") or row.get("close") or 0.0) for row in rows], dtype=np.float64)
    low = np.asarray([float(row.get("low") or row.get("close") or 0.0) for row in rows], dtype=np.float64)
    adj = np.asarray([float(row.get("adj_factor") or 1.0) for row in rows], dtype=np.float64)
    amount = np.asarray([float(row.get("amount_ccy") or np.nan) for row in rows], dtype=np.float64)
    adj = np.where(adj > 0.0, adj, 1.0)
    adj_close = close * adj
    prev = adj_close[:-1]
    last_px = adj_close[1:]
    rets_full = np.full(last_px.shape, np.nan, dtype=np.float64)
    good = prev > 0.0
    rets_full[good] = last_px[good] / prev[good] - 1.0
    ret_dates_full = tuple(_as_date(row["trade_date"]) for row in rows[1:])
    window = rets_full[-lookback:]
    ret_dates = ret_dates_full[-lookback:]
    finite = window[np.isfinite(window)]
    n_ret = int(finite.size)
    if n_ret >= 2:
        pos = np.clip(finite, 0.0, None)
        neg = np.clip(finite, None, 0.0)
        rs_pos = float(np.dot(pos, pos))
        rs_neg = float(np.dot(neg, neg))
        mu = float(finite.mean())
        asym = (rs_pos - rs_neg) / (rs_pos + rs_neg + _EPS)
        sortino = mu / float(np.sqrt(rs_neg / n_ret + _EPS))
        asset_vol = float(np.std(finite, ddof=1))
        if not np.isfinite(asset_vol) or asset_vol < 1e-8:
            asset_vol = 1e-8
    else:
        rs_pos = rs_neg = mu = 0.0
        asym = 0.0
        sortino = 0.0
        asset_vol = 1e-8
    span = min(_CLV_WINDOW, close.size)
    hh = high[-span:]
    ll = low[-span:]
    cc = close[-span:]
    clv = (2.0 * cc - hh - ll) / (hh - ll + _EPS)
    clv = clv[np.isfinite(clv)]
    clv_m = float(clv.mean()) if clv.size else 0.0
    adv_slice = amount[-_ADV_WINDOW:]
    adv_slice = adv_slice[np.isfinite(adv_slice)]
    adv = float(adv_slice.mean()) if adv_slice.size else 0.0
    last = rows[-1]
    ret_map = {
        day: float(value)
        for day, value in zip(ret_dates, window, strict=True)
        if np.isfinite(value)
    }
    return _Snap(
        symbol=symbol,
        name=str(last.get("name") or ""),
        industry=str(last.get("industry_l1") or "UNKNOWN"),
        adv=adv,
        suspended=bool(last.get("is_suspended")),
        asym=float(asym) if np.isfinite(asym) else 0.0,
        sortino=float(sortino) if np.isfinite(sortino) else 0.0,
        clv=clv_m if np.isfinite(clv_m) else 0.0,
        n_ret=n_ret,
        asset_vol=asset_vol,
        rets=window,
        ret_dates=ret_dates,
        ret_map=ret_map,
    )


def _assign_scores(snaps: list[_Snap], mode: str, w_asym: float, w_sortino: float, w_clv: float) -> None:
    eligible = [snap for snap in snaps if snap.eligible]
    if mode == "rank" and eligible:
        asym = _percentile(np.asarray([snap.asym for snap in eligible], dtype=np.float64))
        sortino = _percentile(np.asarray([snap.sortino for snap in eligible], dtype=np.float64))
        clv = _percentile(np.asarray([snap.clv for snap in eligible], dtype=np.float64))
        for snap, a, s, c in zip(eligible, asym, sortino, clv, strict=True):
            snap.score = float(0.40 * a + 0.40 * s + 0.20 * c)
        return
    for snap in snaps:
        if not snap.eligible:
            snap.score = float("-inf")
            continue
        if mode == "sortino":
            snap.score = snap.sortino
        elif mode == "prod":
            clv_term = 1.0 + float(np.clip(snap.clv, -0.5, 1.0))
            snap.score = max(snap.sortino, 0.0) * (1.0 + snap.asym) * clv_term
        else:
            snap.score = w_asym * snap.asym + w_sortino * snap.sortino + w_clv * snap.clv


def _portfolio_vol(chosen: list[_Snap], raw: np.ndarray) -> float:
    if not chosen:
        return 0.0
    maps = [snap.ret_map for snap in chosen]
    common: set[date] = set.intersection(*(set(item) for item in maps))
    if len(common) >= 8:
        days = sorted(common)
        matrix = np.column_stack([[snap.ret_map[day] for day in days] for snap in chosen])
    else:
        days = sorted(set().union(*(set(item) for item in maps)))
        if len(days) < 5:
            return 0.0
        cols = []
        for snap in chosen:
            cols.append([snap.ret_map.get(day, 0.0) for day in days])
        matrix = np.column_stack(cols)
    if matrix.shape[0] < 5:
        return 0.0
    portfolio = matrix @ raw
    sigma = float(np.std(portfolio, ddof=1))
    if not np.isfinite(sigma) or sigma < 1e-8:
        return 0.0
    return sigma * float(np.sqrt(_TRADING_DAYS))


class EtfAsymmetricVolTargetStrategy(CausalStrategy):
    """Upside/downside semi-variance tilt with a volatility-targeted ETF sleeve.

    Risky names are liquid non-bond ETFs whose recent variance is upside-dominated
    and whose drift per unit of downside deviation is positive. Sleeve gross
    exposure is ``min(cap, target_vol / realized_vol)``. Unallocated budget is
    parked in the most liquid treasury / policy-bank ETF.
    """

    strategy_id = "strat_08_etf_vol_target"
    name = "ETF非对称波动率目标仓位"
    family = "fam_etf_vol_target"
    description = (
        "用上行/下行半方差不对称、Sortino 斜率与收盘位置，在流动性充足的 A 股 ETF 上做行业分散选择，"
        "再按目标波动缩放风险袖套，剩余预算配置国债/政金债 ETF。"
    )
    universe_id = "CN_ETF"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = """
AsymVol=(RS+ - RS-)/(RS+ + RS- + eps)，RS+ 为 N 日正收益平方和，RS- 为 N 日负收益平方和
SortinoSlope=mean(r)/sqrt(RS-/N)，r 使用 adj_close=close*adj_factor 的简单收益
CLV10 为过去 10 日 (2*C-H-L)/(H-L+eps) 的均值
风险候选：非 ETF_BOND、20 日均成交额不低于门槛、AsymVol>0、SortinoSlope>0、当日未停牌
组合：按分数取 Top-K，同一 industry_l1 最多 2 只，与已选相关不低于 0.82 的标的跳过
仓位：g=min(0.99, target_vol/组合年化实现波动)，袖套内逆波动加权；剩余权重买入当日成交额最高的国债/政金/国开 ETF
卖出：调仓日未进入目标组合的持仓权重降为 0，次一交易日开盘执行
"""
    execution_rules = (
        "信号在 T 日收盘后生成，T+1 开盘成交；单边佣金 5bp、滑点 8bp 由审计回测扣除；"
        "开盘涨幅超过 9% 或一字涨停不追；ETF 不收印花税；默认每 5 个交易日再平衡。"
    )
    math_derivation = (
        "r_t=Padj_t/Padj_{t-1}-1, Padj=close*adj_factor. "
        "RS+=sum_t max(r_t,0)^2, RS-=sum_t min(r_t,0)^2 over N sessions. "
        "AsymVol=(RS+-RS-)/(RS++RS-+eps) in (-1,1). "
        "SortinoSlope=mean(r)/sqrt(RS-/N+eps). "
        "CLV_t=(2C_t-H_t-L_t)/(H_t-L_t+eps), CLV10=mean of last 10 CLV. "
        "Score=1.0*AsymVol+6.0*SortinoSlope+0.35*CLV10, require AsymVol>0 and SortinoSlope>0. "
        "Select Top K with <=2 names per industry_l1 and pairwise corr<0.82. "
        "raw weights proportional to 1/sigma_i, sum to 1. "
        "sigma_p=std(R raw)*sqrt(252), g=min(0.99, target_vol/sigma_p). "
        "w_i=g*raw_i, w_bond=0.99-g in the most liquid 国债/政金/国开 ETF."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        step = max(int(self.params.get("rebalance_every_n_days", 5)), 1)
        self.rebalance_cadence = f"{step}D"

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "lookback_n": 36,
            "top_k": 5,
            "target_vol": 0.12,
            "rebalance_every_n_days": 5,
            "min_amount": 40_000_000.0,
            "score_mode": "blend",
            "weight_scheme": "inv_vol",
        }

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        del current_weights
        if hist.is_empty():
            return []
        if "asset_type" in hist.columns:
            hist = hist.filter(pl.col("asset_type") == "ETF")
        if hist.is_empty() or "symbol" not in hist.columns:
            return []

        lookback = max(int(self.params.get("lookback_n", 36)), 8)
        top_k = max(int(self.params.get("top_k", 5)), 1)
        target_vol = float(self.params.get("target_vol", 0.12))
        min_amount = float(self.params.get("min_amount", 40_000_000.0))
        score_mode = str(self.params.get("score_mode", "blend"))
        weight_scheme = str(self.params.get("weight_scheme", "inv_vol"))
        asym_min = float(self.params.get("asym_min", 0.0))
        max_corr = float(self.params.get("max_corr", _MAX_CORR))
        max_per = max(int(self.params.get("max_per_industry", _MAX_PER_INDUSTRY)), 1)
        w_asym = float(self.params.get("w_asym", _W_ASYM))
        w_sortino = float(self.params.get("w_sortino", _W_SORTINO))
        w_clv = float(self.params.get("w_clv", _W_CLV))
        if target_vol <= 0.0:
            target_vol = 0.12

        need = max(lookback, _ADV_WINDOW, _CLV_WINDOW) + 2
        signal_date = _as_date(as_of_date)
        columns = [
            column
            for column in (
                "symbol",
                "name",
                "trade_date",
                "high",
                "low",
                "close",
                "adj_factor",
                "amount_ccy",
                "industry_l1",
                "is_suspended",
            )
            if column in hist.columns
        ]
        tail = (
            hist.select(columns)
            .drop_nulls(subset=["symbol", "trade_date", "close"])
            .sort(["symbol", "trade_date"])
            .group_by("symbol", maintain_order=True)
            .tail(need)
        )
        if tail.is_empty():
            return []

        grouped: dict[str, list[dict[str, Any]]] = {}
        for record in tail.to_dicts():
            grouped.setdefault(str(record["symbol"]), []).append(record)

        snaps: list[_Snap] = []
        for symbol, rows in grouped.items():
            rows.sort(key=lambda item: _as_date(item["trade_date"]))
            if _as_date(rows[-1]["trade_date"]) != signal_date:
                continue
            snap = _snap_from_rows(symbol, rows, lookback)
            if snap is None:
                continue
            risky = snap.industry != "ETF_BOND" and not _is_treasury(snap.name)
            snap.eligible = bool(
                risky
                and not snap.suspended
                and snap.n_ret >= lookback - 1
                and snap.adv >= min_amount
                and snap.asym > asym_min
                and snap.sortino > 0.0
            )
            snaps.append(snap)
        if not snaps:
            return []

        _assign_scores(snaps, score_mode, w_asym, w_sortino, w_clv)
        ranked = sorted(
            (snap for snap in snaps if snap.eligible and np.isfinite(snap.score)),
            key=lambda snap: (-snap.score, snap.symbol),
        )
        chosen: list[_Snap] = []
        industry_count: dict[str, int] = {}
        for snap in ranked:
            if industry_count.get(snap.industry, 0) >= max_per:
                continue
            blocked = False
            for held in chosen:
                if _pair_corr(snap, held) >= max_corr:
                    blocked = True
                    break
            if blocked:
                continue
            chosen.append(snap)
            industry_count[snap.industry] = industry_count.get(snap.industry, 0) + 1
            if len(chosen) >= top_k:
                break

        raw = np.zeros(len(chosen), dtype=np.float64)
        if chosen:
            if weight_scheme == "equal":
                raw[:] = 1.0 / len(chosen)
            else:
                inv = np.asarray([1.0 / max(snap.asset_vol, 1e-8) for snap in chosen], dtype=np.float64)
                total_inv = float(inv.sum())
                raw = inv / total_inv if total_inv > 0.0 else np.full(len(chosen), 1.0 / len(chosen))
        port_vol = _portfolio_vol(chosen, raw) if chosen else 0.0
        if port_vol <= 1e-8:
            scale = _DEPLOY_CAP if chosen else 0.0
        else:
            scale = min(_DEPLOY_CAP, target_vol / port_vol)
        if not np.isfinite(scale) or scale < 0.0:
            scale = 0.0
        scale = min(scale, _DEPLOY_CAP)

        targets: list[TargetAllocation] = []
        risky_sum = 0.0
        for snap, weight_raw in zip(chosen, raw, strict=True):
            weight = float(scale * weight_raw)
            if weight <= 1e-6:
                continue
            risky_sum += weight
            targets.append(
                _allocation(
                    snap,
                    weight,
                    port_vol=port_vol,
                    risk_scale=scale,
                )
            )

        bond_weight = max(0.0, _DEPLOY_CAP - risky_sum)
        bond = _pick_bond(snaps)
        if bond is not None and bond_weight > 1e-6:
            targets.append(
                _allocation(
                    bond,
                    bond_weight,
                    port_vol=port_vol,
                    risk_scale=scale,
                    bond=True,
                )
            )
        return targets


def _pick_bond(snaps: list[_Snap]) -> _Snap | None:
    bonds = [
        snap
        for snap in snaps
        if snap.industry == "ETF_BOND"
        and _is_treasury(snap.name)
        and not snap.suspended
        and snap.adv > 0.0
        and snap.n_ret >= 10
    ]
    if not bonds:
        return None
    bonds.sort(key=lambda snap: (-snap.adv, snap.symbol))
    return bonds[0]


def _allocation(
    snap: _Snap,
    weight: float,
    *,
    port_vol: float,
    risk_scale: float,
    bond: bool = False,
) -> TargetAllocation:
    weight = float(min(max(weight, 0.0), 1.0))
    indicators = {
        "asym_vol": 0.0 if bond else float(snap.asym),
        "sortino_slope": 0.0 if bond else float(snap.sortino),
        "clv_10": 0.0 if bond else float(snap.clv),
        "adv20": float(snap.adv),
        "asset_vol": float(snap.asset_vol),
        "port_vol_ann": float(port_vol),
        "risk_scale": float(risk_scale),
    }
    if bond:
        rationale = f"波动预算剩余 {weight:.1%} 配置流动性最好的国债/政金/国开 ETF {snap.name}"
        score = 0.0
    else:
        rationale = (
            f"{snap.name} AsymVol={snap.asym:.3f} SortinoSlope={snap.sortino:.3f} "
            f"CLV10={snap.clv:.3f}，行业 {snap.industry}"
        )
        score = float(snap.score)
    return TargetAllocation(
        symbol=snap.symbol,
        target_weight=weight,
        asset_type="ETF",
        score=score,
        limit_guard_pct=_LIMIT_GUARD,
        indicators=indicators,
        rationale=rationale,
    )


__all__ = ["EtfAsymmetricVolTargetStrategy"]
