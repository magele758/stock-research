"""Long-only A-share defensive alpha: beta-residualized ranking, cash overlay."""

from datetime import date, timedelta
from math import exp

import numpy as np
import polars as pl

from .base import CausalStrategy, TargetAllocation


_COLUMNS = ("close", "open", "adj_factor", "amount_ccy", "up_limit", "volume_shares")
_LOOKBACK = 70  # 60-session beta plus previous close; 20 warm + 10 breadth history
_LIQUIDITY = 80_000_000


def _rolling_sum(values: np.ndarray, length: int) -> np.ndarray:
    total = np.vstack((np.zeros((1, values.shape[1])), values.cumsum(axis=0)))
    return total[length:] - total[:-length]


def _ols(y: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Column-wise intercept regressions with pairwise-complete observations."""
    valid = np.isfinite(y) & np.isfinite(x[:, None])
    n = valid.sum(axis=0)
    count = np.maximum(n, 1)
    x0 = np.where(valid, x[:, None], 0.0)
    y0 = np.where(valid, y, 0.0)
    xc = np.where(valid, x0 - x0.sum(axis=0) / count, 0.0)
    yc = np.where(valid, y0 - y0.sum(axis=0) / count, 0.0)
    xx = (xc * xc).sum(axis=0)
    beta = np.divide((xc * yc).sum(axis=0), xx, out=np.full(n.shape, np.nan), where=xx > 1e-12)
    resid = yc - beta * xc
    ivol = np.sqrt((resid * resid).sum(axis=0) / np.maximum(n - 2, 1))
    return beta, ivol, xx


def _z(values: np.ndarray) -> np.ndarray:
    lo, hi = np.quantile(values, [0.025, 0.975])
    clipped = np.clip(values, lo, hi)
    return (clipped - clipped.mean()) / max(clipped.std(), 1e-10)


def _neutralize(score: np.ndarray, beta: np.ndarray, beta_se2: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    prior = max(float(beta.var() - beta_se2.mean()), 1e-8)
    shrunk = beta.mean() + prior / (prior + beta_se2) * (beta - beta.mean())
    # Project against both posterior and raw beta; the score has zero slope to either.
    design = np.column_stack((shrunk - shrunk.mean(), beta - beta.mean()))
    score = score - score.mean()
    return score - design @ np.linalg.lstsq(design, score, rcond=None)[0], shrunk


def _features(hist: pl.DataFrame, as_of_date: date) -> dict | None:
    if not set((*_COLUMNS, "asset_type", "symbol", "is_st", "is_suspended")).issubset(hist.columns):
        return None
    dates = hist["trade_date"].unique().sort().tail(_LOOKBACK).to_numpy()
    if len(dates) < 61 or dates[-1] != np.datetime64(as_of_date):
        return None
    stock = hist.filter((pl.col("trade_date") >= dates[0].item()) & (pl.col("asset_type") == "STOCK"))
    if stock.is_empty():
        return None
    symbols, column = np.unique(stock["symbol"].to_numpy(), return_inverse=True)
    row = np.searchsorted(dates, stock["trade_date"].to_numpy())
    grid = np.full((len(_COLUMNS), len(dates), len(symbols)), np.nan)
    grid[:, row, column] = stock.select(_COLUMNS).to_numpy(order="c").T
    close, open_, adj, amount, limit, volume = grid
    active = np.zeros(close.shape, dtype=bool)
    active[row, column] = stock.select(
        (~pl.col("is_st") & ~pl.col("is_suspended")).fill_null(False)
    ).to_series().to_numpy()
    adjusted = np.where((close > 0) & (adj > 0) & np.isfinite(close * adj), close * adj, np.nan)
    adj_open = np.where((open_ > 0) & (adj > 0) & np.isfinite(open_ * adj), open_ * adj, np.nan)
    observed = np.isfinite(adjusted)
    amounts_valid = np.isfinite(amount) & (amount >= 0)
    adv = _rolling_sum(np.where(amounts_valid, amount, 0), 20) / 20
    liquid = (adv >= _LIQUIDITY) & (_rolling_sum(amounts_valid, 20) == 20) & active[19:]
    prices = np.where(observed, adjusted, 0.0)

    def breadth(length: int) -> np.ndarray:
        eligible = liquid[length - 20:] & (_rolling_sum(observed, length) == length)
        above = adjusted[length - 1:] > _rolling_sum(prices, length) / length
        return (eligible & above).sum(axis=1) / np.maximum(eligible.sum(axis=1), 1)

    b20, b60 = breadth(20), breadth(60)
    ret = adjusted[1:] / adjusted[:-1] - 1
    valid_ret = np.isfinite(ret) & active[1:]
    market = np.where(valid_ret, ret, 0).sum(axis=1) / np.maximum(valid_ret.sum(axis=1), 1)
    declines, gains = market[-60:] < 0, market[-60:] > 0
    tradable = (liquid[-1] & (volume[-1] > 0) & (limit[-1] > 0)
                & (close[-1] < 0.995 * limit[-1]) & np.isfinite(ret[-60:]).all(axis=0))
    idx = np.flatnonzero(tradable)
    if idx.size < 25 or min(declines.sum(), gains.sum()) < 8:
        return None
    r = ret[-60:, idx]
    m = market[-60:]
    beta, sigma60, xx = _ols(r, m)
    _, ivol, _ = _ols(r[-20:], m[-20:])
    down, _, _ = _ols(r[declines], m[declines])
    up, _, _ = _ols(r[gains], m[gains])
    gap = np.log(adj_open[-20:, idx] / adjusted[-21:-1, idx])
    day = np.log(adjusted[-20:, idx] / adj_open[-20:, idx])
    tow = (np.clip(gap, -0.06, 0.06) - np.clip(day, -0.06, 0.06)).sum(axis=0)
    keep = (np.isfinite(beta + sigma60 + ivol + down + up + tow) & (ivol > 1e-6))
    if keep.sum() < 25:
        return None
    # Only current breadth can confirm the crossing; hold a confirmed thrust for five sessions.
    thrust = any(b20[j] > 0.60 and b20[j - 1] <= 0.60 and np.min(b20[j - 10:j]) < 0.25
                 for j in range(len(b20) - 5, len(b20)))
    reversal = -np.log(adjusted[-1, idx] / adjusted[-6, idx])
    return dict(symbols=symbols[idx][keep], ivol=ivol[keep], beta=beta[keep],
                beta_se2=(sigma60 * sigma60 / xx)[keep], down=down[keep],
                asym=(up - down)[keep], tow=tow[keep], reversal=reversal[keep],
                b20=float(b20[-1]), b60=float(b60[-1]), thrust=thrust)


class V5R2StockOiBabStrategy(CausalStrategy):
    strategy_id = "strat_v5_r2_stock_oi_bab"
    name = "V5 R2 全天候低残差波动 A 股"
    family = "stock_oi_bab"
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    rebalance_cadence = "1D"
    description = "A-share defensive ranking with a causal breadth cash overlay."
    indicator_summary = "OLS IVOL20, conditional betas60, adjusted TOW20, B60/B20 thrust."
    execution_rules = "T+1 open; liquid non-ST stocks; 8% stop; unallocated capital remains cash."
    math_derivation = "Rank on beta-residualized z(-IVOL), z(-beta_down), z(beta_up-beta_down), and z(TOW)."

    @classmethod
    def default_params(cls) -> dict:
        return {"top_n": 32, "breadth_mid": 0.50, "breadth_scale": 0.095, "reversal_weight": 0.8}

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        return True

    def generate_targets(
        self, bars: pl.DataFrame, as_of_date: date, current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        feat = _features(hist.filter(pl.col("trade_date") >= as_of_date - timedelta(days=145)), as_of_date)
        if feat is None:
            return []
        return self._allocate(feat, current_weights or {})

    def _allocate(self, f: dict, current: dict[str, float]) -> list[TargetAllocation]:
        b20, b60 = f["b20"], f["b60"]
        breadth = 0.65 * b60 + 0.35 * b20
        x = (breadth - float(self.params["breadth_mid"])) / max(float(self.params["breadth_scale"]), 0.01)
        gross = 0.95 / (1 + exp(-max(-40, min(40, x))))
        if f["thrust"]:
            gross = max(gross, 0.70)
        elif gross < 0.05:
            return []
        defensive = 1 - gross / 0.95
        score = (0.45 * _z(-f["ivol"]) + defensive * (0.30 * _z(-f["down"]) + 0.15 * _z(f["asym"]))
                 + 0.25 * _z(f["tow"]) + float(self.params["reversal_weight"]) * _z(f["reversal"]))
        score, shrink = _neutralize(score, f["beta"], f["beta_se2"])
        n = int(np.clip(self.params["top_n"], 25, 40))
        held = np.isin(f["symbols"], sorted(current))
        names = np.argsort(-(score + held * 0.45), kind="stable")[:n]
        weights = 1.0 / f["ivol"][names]
        weights *= gross / weights.sum()
        return [TargetAllocation(
            symbol=str(f["symbols"][i]), target_weight=float(w), asset_type="STOCK",
            score=float(score[i]), limit_guard_pct=0.095, stop_loss_pct=0.08,
            indicators={"ivol20": float(f["ivol"][i]), "beta60": float(f["beta"][i]),
                        "beta_shrunk60": float(shrink[i]), "beta_down60": float(f["down"][i]),
                        "beta_asym60": float(f["asym"][i]), "tow20": float(f["tow"][i]),
                        "breadth20": b20, "breadth60": b60, "thrust": float(f["thrust"]), "gross": gross},
        ) for i, w in zip(names, weights, strict=True)]


STRATEGY_CLASS = V5R2StockOiBabStrategy
