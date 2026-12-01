"""Cross-asset defensive dual-momentum rotation across six ETF sleeves.

Signals use only bars with ``trade_date <= as_of_date``. Sleeve membership is
the causal liquidity leader inside each ``industry_l1`` bucket; failed risk-on
sleeves hand their risk-parity weight to gold and policy-bank / treasury bonds.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_RISK_SLEEVES: tuple[str, ...] = (
    "ETF_BROAD",
    "ETF_DIVIDEND",
    "ETF_CROSS_BORDER",
    "ETF_SECTOR",
)
_STICK_RATIO = 0.75
_COLS = (
    "symbol",
    "name",
    "industry_l1",
    "trade_date",
    "close",
    "adj_factor",
    "amount_ccy",
    "is_suspended",
)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _safe_bond_name(name: str) -> bool:
    text = name or ""
    if "科创债" in text:
        return False
    return any(token in text for token in ("国债", "政金债", "短融"))


def _gold_name(name: str) -> bool:
    text = name or ""
    return "黄金" in text and "黄金股" not in text


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


class _Panel:
    """Dense adj-price and amount grid built only from rows already in ``hist``.

    Dates and symbols grow forward. A later ``as_of`` appends the tail; an
    earlier ``as_of`` only reads ``rows_through`` and never sees columns past
    that date. One row per symbol-date in this research panel, so a scatter
    assigns amount and count instead of reducing duplicates.
    """

    def __init__(self) -> None:
        self.cap_s = 256
        self.cap_t = 512
        self.n_s = 0
        self.n_t = 0
        self.adj = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.amt = np.zeros((self.cap_s, self.cap_t), dtype=np.float64)
        self.cnt = np.zeros((self.cap_s, self.cap_t), dtype=np.int16)
        self.sus = np.zeros((self.cap_s, self.cap_t), dtype=bool)
        self.symbols: list[str] = []
        self.sym_i: dict[str, int] = {}
        self.dates: list[date] = []
        self.date_i: dict[date, int] = {}
        self.names: dict[str, str] = {}
        self.industry: dict[str, str] = {}
        self.n_rows = 0
        self.rows_through = np.zeros(0, dtype=np.int64)

    @property
    def last(self) -> date | None:
        return self.dates[-1] if self.dates else None

    def t_max(self, as_of: date) -> int:
        dates = self.dates
        lo = 0
        hi = len(dates) - 1
        ans = -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if dates[mid] <= as_of:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

    def _grow(self, need_s: int, need_t: int) -> None:
        cap_s = self.cap_s
        cap_t = self.cap_t
        while cap_s < need_s:
            cap_s *= 2
        while cap_t < need_t:
            cap_t *= 2
        if cap_s == self.cap_s and cap_t == self.cap_t:
            return
        adj = np.full((cap_s, cap_t), np.nan, dtype=np.float64)
        amt = np.zeros((cap_s, cap_t), dtype=np.float64)
        cnt = np.zeros((cap_s, cap_t), dtype=np.int16)
        sus = np.zeros((cap_s, cap_t), dtype=bool)
        adj[: self.n_s, : self.n_t] = self.adj[: self.n_s, : self.n_t]
        amt[: self.n_s, : self.n_t] = self.amt[: self.n_s, : self.n_t]
        cnt[: self.n_s, : self.n_t] = self.cnt[: self.n_s, : self.n_t]
        sus[: self.n_s, : self.n_t] = self.sus[: self.n_s, : self.n_t]
        self.adj, self.amt, self.cnt, self.sus = adj, amt, cnt, sus
        self.cap_s, self.cap_t = cap_s, cap_t

    def _add_symbol(self, symbol: str) -> int:
        idx = self.sym_i.get(symbol)
        if idx is not None:
            return idx
        idx = self.n_s
        self._grow(idx + 1, max(self.cap_t, 1))
        self.sym_i[symbol] = idx
        self.symbols.append(symbol)
        self.n_s = idx + 1
        return idx

    def _add_date(self, day: date) -> int:
        idx = self.date_i.get(day)
        if idx is not None:
            return idx
        if self.dates and day <= self.dates[-1]:
            raise ValueError("panel dates must grow forward")
        idx = self.n_t
        self._grow(max(self.cap_s, 1), idx + 1)
        self.date_i[day] = idx
        self.dates.append(day)
        self.n_t = idx + 1
        return idx

    def ingest(self, frame: pl.DataFrame) -> None:
        if frame.is_empty():
            return
        meta = frame.select("symbol", "name", "industry_l1").unique(subset=["symbol"], keep="first")
        for symbol, name, industry in meta.iter_rows():
            self._add_symbol(symbol)
            if symbol not in self.names:
                self.names[symbol] = name or ""
                self.industry[symbol] = industry or ""
        date_vals = [_as_date(value) for value in frame.get_column("trade_date").to_list()]
        new_days = sorted({day for day in date_vals if day not in self.date_i})
        for day in new_days:
            self._add_date(day)
        symbols = frame.get_column("symbol").to_list()
        n = len(symbols)
        si = np.empty(n, dtype=np.int32)
        ti = np.empty(n, dtype=np.int32)
        sym_i = self.sym_i
        date_i = self.date_i
        for i, symbol in enumerate(symbols):
            si[i] = sym_i[symbol]
            ti[i] = date_i[date_vals[i]]
        close = frame.get_column("close").to_numpy()
        factor = frame.get_column("adj_factor").to_numpy()
        amount = frame.get_column("amount_ccy").fill_null(0.0).to_numpy()
        suspended = frame.get_column("is_suspended").fill_null(False).to_numpy().astype(bool, copy=False)
        close_f = np.asarray(close, dtype=np.float64)
        factor_f = np.asarray(factor, dtype=np.float64)
        amount_f = np.nan_to_num(np.asarray(amount, dtype=np.float64), nan=0.0)
        valid = np.isfinite(close_f) & np.isfinite(factor_f) & (close_f > 0.0) & (factor_f > 0.0)
        if bool(valid.any()):
            self.adj[si[valid], ti[valid]] = close_f[valid] * factor_f[valid]
        self.amt[si, ti] = amount_f
        self.cnt[si, ti] = 1
        self.sus[si, ti] = suspended
        present = self.cnt[: self.n_s, : self.n_t]
        self.rows_through = np.cumsum(present.sum(axis=0, dtype=np.int64))
        self.n_rows = int(self.rows_through[-1]) if self.n_t else 0


class CrossAssetDefensiveEtfStrategy(CausalStrategy):
    """Gary Antonacci dual momentum with diagonal risk parity and a risk-off shield."""

    strategy_id = "strat_02_etf_macro_def"
    name = "跨资产宏观防御轮动"
    family = "fam_etf_defensive"
    description = (
        "在宽基、红利、跨境、行业、黄金、利率债六类 ETF 中按 20 日成交额挑选代表，"
        "用 20/60 日风险调整动量与 EMA40 趋势做绝对动量闸门，失败权重转入黄金与国债。"
    )
    universe_id = "CN_ETF"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "10D+防御日切"
    indicator_summary = "\n".join(
        [
            "买入-流动性：调仓日只在 trade_date<=as_of 的最近 20 个交易日里，按 amount_ccy 合计最高者代表该袖套；黄金只要名称含黄金且不含黄金股，债券只要国债/政金债/短融且排除科创债。",
            "买入-相对动量：宽基、红利、跨境、行业四类风险袖套按 1/Vol60 做对角风险平价，预算为 gross_cap * risk_frac；得分 0.5*(Mom20/Vol10+Mom60/Vol60) 只用于排序解释，权重不靠得分再归一。",
            "买入-绝对动量：复权价高于 EMA40，且 Mom60>0，且 Vol10/Vol60 不超过 vol_spike_max，三者同时成立才保留风险仓；黄金同样要过这三关才接收防御资金。",
            "买入-防御底仓：未分配给合格风险袖套的权重进入防御池，按 gold_frac 分给合格黄金，其余给利率债；组合非债波动（相关系数按 1）超过 target_vol 时，超出部分当场转入债券。",
            "卖出-趋势破位：两次定期调仓之间每个交易日重算闸门，风险袖套或黄金一旦趋势跌破、慢动量转负或波动比飙升，下一交易日开盘将其权重切到仍合格的黄金与国债。",
            "卖出-不追高：开盘相对前收涨超 limit_guard_pct 的买入作废；总权重不超过 min(gross_cap, 0.97)，剩余为现金。",
        ]
    )
    execution_rules = (
        "T 日收盘形成目标权重，T+1 开盘成交；定期换代表为每 rebalance_every_n_days 个交易日，"
        "闸门破位则下一个交易日立即减仓。单票权重为 0 时不挂单。ETF 不计印花税。"
    )
    math_derivation = (
        "Adj=Close*AdjFactor; Mom_k=Adj_t/Adj_{t-k}-1; "
        "Vol_w=sqrt(252)*stdev_{w}(Adj return); EMA_alpha=2/(s+1); "
        "Pass=1{Adj>EMA}1{Mom_slow>0}1{Vol_fast/Vol_slow<=spike}; "
        "w_i=(1/Vol_slow,i)/sum(1/Vol)*gross*risk_frac if Pass else 0; "
        "failed and core residual -> gold_frac*Gold + (1-gold_frac)*Bond; "
        "if sum_{nonbond} w*Vol > target_vol then scale non-bond down and top up Bond."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._panel: _Panel | None = None

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "liq_window": 20,
            "mom_fast": 20,
            "mom_slow": 60,
            "ema_span": 40,
            "vol_fast": 10,
            "vol_slow": 60,
            "vol_spike_max": 1.8,
            "rebalance_every_n_days": 10,
            "risk_frac": 0.40,
            "gold_frac": 0.68,
            "gross_cap": 0.94,
            "target_vol": 0.16,
            "limit_guard_pct": 0.08,
            "warmup_days": 80,
            "defend_daily": True,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        if bool(self.params.get("defend_daily", True)):
            return True
        step = int(self.params.get("rebalance_every_n_days", 10))
        return idx % max(step, 1) == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        spec = self._spec()
        panel, t_max = self._resolve(hist, _as_date(as_of_date))
        if t_max < 0:
            return []
        n_dates = t_max + 1
        need = max(spec["mom_slow"], spec["vol_slow"], spec["ema_span"], spec["liq_window"]) + 2
        if n_dates <= max(spec["warmup_days"], need):
            return []
        as_of = _as_date(as_of_date)
        if panel.dates[t_max] != as_of and panel.dates[t_max] > as_of:
            return []
        step = spec["rebalance_every_n_days"]
        now = t_max
        cadence_idx = now - (now % step)
        reps = self._reps(panel, cadence_idx, spec, current_weights)
        if reps["BOND"] is None and reps["GOLD"] is None and not any(reps[key] for key in _RISK_SLEEVES):
            return []
        symbols = [sym for sym in reps.values() if sym]
        px = self._prices(panel, symbols, t_max)
        frozen, info = self._allocate(reps, px, cadence_idx, spec)
        if now != cadence_idx:
            frozen = self._apply_defensive_cut(reps, px, now, frozen, spec)
        guard = spec["limit_guard_pct"]
        targets: list[TargetAllocation] = []
        for symbol, weight in sorted(frozen.items()):
            if weight <= 1e-6 or symbol not in info:
                continue
            feat = info[symbol]
            live = self._feature(px[symbol], now, spec) if now != cadence_idx else feat
            shown = live or feat
            targets.append(
                TargetAllocation(
                    symbol=symbol,
                    target_weight=float(weight),
                    asset_type="ETF",
                    score=float(shown["score"]),
                    limit_guard_pct=guard,
                    indicators={
                        "mom_fast": float(shown["mom_fast"]),
                        "mom_slow": float(shown["mom_slow"]),
                        "vol_fast": float(shown["vol_fast"]),
                        "vol_slow": float(shown["vol_slow"]),
                        "vol_ratio": float(shown["vol_ratio"]),
                        "ema_dist": float(shown["ema_dist"]),
                        "passed": 1.0 if shown["passed"] else 0.0,
                    },
                    rationale=shown["rationale"],
                )
            )
        return targets

    def _resolve(self, hist: pl.DataFrame, as_of: date) -> tuple[_Panel, int]:
        n = hist.height
        panel = self._panel
        if panel is not None and panel.n_t > 0:
            if n == panel.n_rows and panel.last is not None and as_of >= panel.last:
                return panel, panel.n_t - 1
            if panel.last is not None and as_of < panel.last:
                t_max = panel.t_max(as_of)
                if t_max >= 0 and int(panel.rows_through[t_max]) == n:
                    return panel, t_max
            if panel.last is not None and as_of > panel.last and n > panel.n_rows:
                extra = hist.filter(pl.col("trade_date") > panel.last)
                if extra.height > 0 and extra.height + panel.n_rows == n:
                    try:
                        panel.ingest(extra.select(*_COLS))
                    except ValueError:
                        panel = None
                    else:
                        t_max = panel.t_max(as_of)
                        if t_max >= 0 and int(panel.rows_through[t_max]) == n:
                            return panel, t_max
                        panel = None
        built = _Panel()
        built.ingest(hist.select(*_COLS))
        self._panel = built
        return built, built.t_max(as_of)

    def _spec(self) -> dict[str, Any]:
        p = self.params
        mom_fast = max(int(p.get("mom_fast", 20)), 5)
        mom_slow = max(int(p.get("mom_slow", 60)), mom_fast + 5)
        vol_fast = max(int(p.get("vol_fast", 10)), 5)
        vol_slow = max(int(p.get("vol_slow", 60)), vol_fast + 5)
        return {
            "liq_window": max(int(p.get("liq_window", 20)), 5),
            "mom_fast": mom_fast,
            "mom_slow": mom_slow,
            "ema_span": max(int(p.get("ema_span", 40)), 5),
            "vol_fast": vol_fast,
            "vol_slow": vol_slow,
            "vol_spike_max": _clip(float(p.get("vol_spike_max", 1.8)), 1.05, 4.0),
            "rebalance_every_n_days": max(int(p.get("rebalance_every_n_days", 10)), 1),
            "risk_frac": _clip(float(p.get("risk_frac", 0.40)), 0.0, 0.85),
            "gold_frac": _clip(float(p.get("gold_frac", 0.68)), 0.0, 1.0),
            "gross_cap": _clip(float(p.get("gross_cap", 0.94)), 0.20, 0.97),
            "target_vol": _clip(float(p.get("target_vol", 0.16)), 0.02, 0.50),
            "limit_guard_pct": _clip(float(p.get("limit_guard_pct", 0.08)), 0.01, 0.20),
            "warmup_days": max(int(p.get("warmup_days", 80)), 20),
        }

    def _reps(
        self,
        panel: _Panel,
        cadence_idx: int,
        spec: dict[str, Any],
        current_weights: dict[str, float] | None,
    ) -> dict[str, str | None]:
        window = spec["liq_window"]
        start = max(0, cadence_idx - window + 1)
        min_hist = max(spec["mom_slow"], spec["vol_slow"]) + 1
        n_s = panel.n_s
        n_obs = panel.cnt[:n_s, : cadence_idx + 1].sum(axis=1)
        amount = panel.amt[:n_s, start : cadence_idx + 1].sum(axis=1)
        alive = (panel.cnt[:n_s, cadence_idx] > 0) & (~panel.sus[:n_s, cadence_idx]) & (n_obs >= min_hist)
        held = {sym for sym, weight in (current_weights or {}).items() if weight > 0.01}
        buckets: dict[str, list[tuple[str, float]]] = {key: [] for key in (*_RISK_SLEEVES, "GOLD", "BOND")}
        risk = set(_RISK_SLEEVES)
        for si in np.flatnonzero(alive):
            symbol = panel.symbols[si]
            industry = panel.industry.get(symbol, "")
            name = panel.names.get(symbol, "")
            amt = float(amount[si])
            if industry in risk:
                buckets[industry].append((symbol, amt))
            elif industry == "ETF_COMMODITY" and _gold_name(name):
                buckets["GOLD"].append((symbol, amt))
            elif industry == "ETF_BOND" and _safe_bond_name(name):
                buckets["BOND"].append((symbol, amt))
        return {key: _pick_symbol(cands, held) for key, cands in buckets.items()}

    def _prices(self, panel: _Panel, symbols: list[str], t_max: int) -> dict[str, np.ndarray]:
        end = t_max + 1
        out: dict[str, np.ndarray] = {}
        sym_i = panel.sym_i
        adj = panel.adj
        for symbol in symbols:
            out[symbol] = adj[sym_i[symbol], :end]
        return out

    def _feature(self, px: np.ndarray, t: int, spec: dict[str, Any]) -> dict[str, Any] | None:
        mom_fast = spec["mom_fast"]
        mom_slow = spec["mom_slow"]
        vol_fast = spec["vol_fast"]
        vol_slow = spec["vol_slow"]
        if t < mom_slow or t < vol_slow or not np.isfinite(px[t]):
            return None
        prev_fast = px[t - mom_fast]
        prev_slow = px[t - mom_slow]
        if not np.isfinite(prev_fast) or not np.isfinite(prev_slow) or prev_fast <= 0 or prev_slow <= 0:
            return None
        rets = px[1 : t + 1] / px[:t] - 1.0
        fast_block = rets[t - vol_fast : t]
        slow_block = rets[t - vol_slow : t]
        if not (np.isfinite(fast_block).all() and np.isfinite(slow_block).all()):
            return None
        vol_f = float(np.std(fast_block, ddof=1) * np.sqrt(252.0))
        vol_s = float(np.std(slow_block, ddof=1) * np.sqrt(252.0))
        if vol_f <= 1e-8 or vol_s <= 1e-8:
            return None
        ema = _ema_at(px, t, spec["ema_span"])
        if not np.isfinite(ema) or ema <= 0:
            return None
        mom_f = float(px[t] / prev_fast - 1.0)
        mom_s = float(px[t] / prev_slow - 1.0)
        ratio = vol_f / vol_s
        trend = bool(px[t] > ema)
        spike = bool(ratio > spec["vol_spike_max"])
        score = 0.5 * (mom_f / vol_f) + 0.5 * (mom_s / vol_s)
        passed = bool(trend and mom_s > 0.0 and not spike and score > 0.0)
        if passed:
            rationale = "绝对动量通过，按风险平价持有"
        elif spike:
            rationale = "短长波动比飙升，权重转入黄金与利率债"
        elif not trend:
            rationale = "复权价跌破 EMA，权重转入黄金与利率债"
        else:
            rationale = "慢动量不为正，权重转入黄金与利率债"
        return {
            "passed": passed,
            "score": float(score),
            "vol": vol_s,
            "mom_fast": mom_f,
            "mom_slow": mom_s,
            "vol_fast": vol_f,
            "vol_slow": vol_s,
            "vol_ratio": float(ratio),
            "ema_dist": float(px[t] / ema - 1.0),
            "rationale": rationale,
        }

    def _allocate(
        self,
        reps: dict[str, str | None],
        px: dict[str, np.ndarray],
        t: int,
        spec: dict[str, Any],
    ) -> tuple[dict[str, float], dict[str, dict[str, Any]]]:
        info: dict[str, dict[str, Any]] = {}
        feats: dict[str, dict[str, Any] | None] = {}
        for key, symbol in reps.items():
            if not symbol:
                feats[key] = None
                continue
            feat = self._feature(px[symbol], t, spec)
            feats[key] = feat
            if feat is not None:
                info[symbol] = feat
        gross = spec["gross_cap"]
        risk_budget = gross * spec["risk_frac"]
        usable_vol: list[float] = []
        order: list[tuple[str, str | None, dict[str, Any] | None]] = []
        for key in _RISK_SLEEVES:
            feat = feats[key]
            symbol = reps[key]
            order.append((key, symbol, feat))
            if symbol and feat is not None:
                usable_vol.append(feat["vol"])
        weights: dict[str, float] = {}
        pool = gross
        if usable_vol:
            raw_map: dict[str, float] = {}
            inv = np.array([1.0 / max(feat["vol"], 1e-4) for _, symbol, feat in order if symbol and feat is not None])
            inv = inv / inv.sum() * risk_budget
            cursor = 0
            for key, symbol, feat in order:
                if not symbol or feat is None:
                    continue
                raw_map[key] = float(inv[cursor])
                cursor += 1
            pool = gross - risk_budget
            for key, symbol, feat in order:
                raw = raw_map.get(key, 0.0)
                if symbol and feat is not None and feat["passed"]:
                    weights[symbol] = weights.get(symbol, 0.0) + raw
                else:
                    pool += raw
        gold = reps["GOLD"]
        bond = reps["BOND"]
        gold_feat = feats["GOLD"]
        gold_ok = gold is not None and gold_feat is not None and gold_feat["passed"]
        _pour(weights, pool, gold if gold_ok else None, bond, spec["gold_frac"])
        _apply_vol_target(weights, info, bond, spec["target_vol"])
        total = sum(weights.values())
        if total > gross > 0:
            scale = gross / total
            weights = {symbol: weight * scale for symbol, weight in weights.items()}
        weights = {symbol: weight for symbol, weight in weights.items() if weight > 1e-6}
        return weights, info

    def _apply_defensive_cut(
        self,
        reps: dict[str, str | None],
        px: dict[str, np.ndarray],
        t: int,
        frozen: dict[str, float],
        spec: dict[str, Any],
    ) -> dict[str, float]:
        live: dict[str, dict[str, Any] | None] = {}
        for key, symbol in reps.items():
            live[key] = self._feature(px[symbol], t, spec) if symbol else None
        target = dict(frozen)
        moved = 0.0
        for key in _RISK_SLEEVES:
            symbol = reps[key]
            feat = live[key]
            ok = bool(feat and feat["passed"])
            if symbol and symbol in target and not ok:
                moved += target.pop(symbol)
        gold = reps["GOLD"]
        gold_ok = bool(gold and live["GOLD"] and live["GOLD"]["passed"])
        if gold and gold in target and not gold_ok:
            moved += target.pop(gold)
        if moved > 0:
            _pour(target, moved, gold if gold_ok else None, reps["BOND"], spec["gold_frac"])
        return {symbol: weight for symbol, weight in target.items() if weight > 1e-6}


def _pick_symbol(cands: list[tuple[str, float]], held: set[str]) -> str | None:
    if not cands:
        return None
    leader_symbol, leader_amt = max(cands, key=lambda item: (item[1], item[0]))
    # Tie on amount: max() with symbol as second key prefers the larger symbol.
    # Re-pick the lexicographically smallest symbol among equal amounts.
    best_amt = max(amt for _, amt in cands)
    leaders = sorted(symbol for symbol, amt in cands if abs(amt - best_amt) <= 1e-6)
    leader_symbol = leaders[0]
    leader_amt = best_amt
    sticky = [
        (symbol, amt)
        for symbol, amt in cands
        if symbol in held and amt + 1e-6 >= _STICK_RATIO * leader_amt
    ]
    if sticky:
        sticky_amt = max(amt for _, amt in sticky)
        sticky_names = sorted(symbol for symbol, amt in sticky if abs(amt - sticky_amt) <= 1e-6)
        return sticky_names[0]
    return leader_symbol


def _pour(
    weights: dict[str, float],
    pool: float,
    gold: str | None,
    bond: str | None,
    gold_frac: float,
) -> None:
    if pool <= 1e-12:
        return
    if gold:
        gold_w = pool * gold_frac
        bond_w = pool - gold_w
        weights[gold] = weights.get(gold, 0.0) + gold_w
        if bond and bond_w > 1e-12:
            weights[bond] = weights.get(bond, 0.0) + bond_w
        elif bond_w > 1e-12:
            weights[gold] = weights.get(gold, 0.0) + bond_w
        return
    if bond:
        weights[bond] = weights.get(bond, 0.0) + pool


def _apply_vol_target(
    weights: dict[str, float],
    info: dict[str, dict[str, Any]],
    bond: str | None,
    target_vol: float,
) -> None:
    if target_vol <= 0 or not weights:
        return
    nonbond_vol = 0.0
    for symbol, weight in weights.items():
        if symbol == bond:
            continue
        vol = info.get(symbol, {}).get("vol", 0.0)
        nonbond_vol += weight * float(vol)
    if nonbond_vol <= target_vol or nonbond_vol <= 1e-12:
        return
    scale = target_vol / nonbond_vol
    freed = 0.0
    for symbol in list(weights):
        if symbol == bond:
            continue
        freed += weights[symbol] * (1.0 - scale)
        weights[symbol] *= scale
    if bond and freed > 0:
        weights[bond] = weights.get(bond, 0.0) + freed


def _ema_at(px: np.ndarray, t: int, span: int) -> float:
    alpha = 2.0 / (span + 1.0)
    ema = np.nan
    for i in range(t + 1):
        value = px[i]
        if not np.isfinite(value):
            continue
        ema = value if not np.isfinite(ema) else alpha * value + (1.0 - alpha) * ema
    return float(ema)


__all__ = ["CrossAssetDefensiveEtfStrategy"]
