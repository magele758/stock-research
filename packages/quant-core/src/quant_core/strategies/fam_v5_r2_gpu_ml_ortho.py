"""V5 Round-2 严格因果滚动截面 ML Alpha：Beta 正交化 + 正交特征扩展 + 多久期国债 carry 袖套。

相对 Round 1 (``fam_v5_gpu_ml_alpha``) 的升级：

* 特征 12 -> 18：新增 OLS 残差 IVOL、残差动量、Baz 多速 EWMA 趋势、以及三个"市场广度交互"特征
  （rank 特征 x 居中广度，让线性模型在 risk-on / risk-off 间切换因子符号）。
* Beta 正交化：训练标签与最终预测都对滚动 ``beta_60`` 的截面排名做正交投影，
  ML 只能学到与市场 beta 无关的 alpha，不再"追涨 beta"。
* 防御袖套：511360 短融 + 511010/511260/511090 多久期国债，按久期趋势闸门 x 反向波动加权，
  把 risk-off 资金变成可观的 carry。
* 风险预算：更高的目标波动与 risk-on 容量（由 regime 闸门保护熊市）。

因果性：``generate_targets`` 第一行即截断 ``trade_date <= as_of_date``，训练样本满足
``tau + H <= t``（净化隔离），市场收益 / beta / 广度均只用 ``<= t`` 的数据，前缀不变性逐位成立。
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import TargetAllocation
from quant_core.strategies.fam_v5_gpu_ml_alpha import (
    _NEEDED,
    ETF_LIQ_MIN,
    MIN_TAU,
    STOCK_LIQ_MIN,
    TRADING_DAYS,
    Panel,
    V5GpuMlEnsembleStrategy,
    _as_date,
    _clip,
    _ensure_meta,
    _lagged,
    _window,
    compute_features,
    ensemble_predict,
    rank_transform,
    zscore,
)
from quant_core.strategies.fam_v5_gpu_ml_alpha import FEATURE_NAMES as BASE_FEATURES

RAW_EXTRA: tuple[str, ...] = ("ivol60", "resid_mom60", "baz_trend")
INTERACTION_NAMES: tuple[str, ...] = ("mom60_ra_x_breadth", "semivol20_x_breadth", "ivol60_x_breadth")
FEATURE_NAMES: tuple[str, ...] = (*BASE_FEATURES, *RAW_EXTRA, *INTERACTION_NAMES)
N_BASE = len(BASE_FEATURES)
N_RAW = N_BASE + len(RAW_EXTRA)
N_FEATURES = len(FEATURE_NAMES)
_IDX_MOM60 = BASE_FEATURES.index("mom60_ra")
_IDX_SEMIVOL = BASE_FEATURES.index("semivol20")
_IDX_DIST_EMA = BASE_FEATURES.index("dist_ema20")
_IDX_IVOL = N_BASE
_BAZ_PAIRS: tuple[tuple[float, float], ...] = ((4.0, 12.0), (8.0, 24.0), (16.0, 48.0))
_BAZ_WIN = 120
_CASH_BOND = "511360.SH"
_DURATION_BONDS: tuple[str, ...] = ("511010.SH", "511260.SH", "511090.SH")
_BOND_TREND_LAG = 40


def _ewma_weights(com: float) -> np.ndarray:
    alpha = 1.0 / (1.0 + com)
    w = (1.0 - alpha) ** np.arange(_BAZ_WIN - 1, -1, -1)
    return w / w.sum()


_BAZ_WEIGHTS = tuple((_ewma_weights(f), _ewma_weights(s)) for f, s in _BAZ_PAIRS)


# ---------------------------------------------------------------------------
# Causal features (all use columns <= cols)
# ---------------------------------------------------------------------------


def market_return(panel: Panel, member: np.ndarray) -> np.ndarray:
    """Equal-weight return of the risk-ETF members per date (NaN-safe, 0 when no data)."""
    if not member.any():
        return np.zeros(panel.n_t)
    with np.errstate(invalid="ignore"):
        cnt = np.isfinite(panel.ret[member]).sum(axis=0)
        total = np.nansum(panel.ret[member], axis=0)
    return np.where(cnt > 0, total / np.maximum(cnt, 1), 0.0)


def compute_features_v2(
    panel: Panel, cols: np.ndarray, mkt: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(F[S,K,N_RAW], sig60[S,K], amt20[S,K], beta60[S,K])`` from data at or before each column."""
    cols = np.asarray(cols, dtype=np.int64)
    base, sig60, amt20 = compute_features(panel, cols)
    feats = np.full((panel.n_s, cols.shape[0], N_RAW), np.nan)
    feats[:, :, :N_BASE] = base
    rw = _window(panel.ret, cols, 60)
    mw = _window(mkt[None, :], cols, 60)[0]  # (K, 60)
    with np.errstate(invalid="ignore", divide="ignore"):
        rc = rw - rw.mean(axis=2, keepdims=True)
        mc = mw - mw.mean(axis=1, keepdims=True)
        var_m = (mc * mc).sum(axis=1)
        beta = (rc * mc[None]).sum(axis=2) / np.where(var_m > 1e-12, var_m, np.nan)[None, :]
        resid = rw - beta[:, :, None] * mw[None]
        ivol = (rc - beta[:, :, None] * mc[None]).std(axis=2, ddof=2)
        ok = ivol > 1e-9
        feats[:, :, _IDX_IVOL] = np.where(ok, np.log(ivol), np.nan)
        feats[:, :, _IDX_IVOL + 1] = np.where(ok, resid.sum(axis=2) / (ivol * math.sqrt(60.0)), np.nan)
        cw = _window(panel.close, cols, _BAZ_WIN)
        px_sd = cw[:, :, -60:].std(axis=2)
        acc = np.zeros_like(px_sd)
        for w_fast, w_slow in _BAZ_WEIGHTS:
            diff = np.tensordot(cw, w_fast, axes=([2], [0])) - np.tensordot(cw, w_slow, axes=([2], [0]))
            z = diff / np.where(px_sd > 1e-12, px_sd, np.nan)
            acc += z * np.exp(-0.25 * z * z) / 0.89
        feats[:, :, _IDX_IVOL + 2] = acc / len(_BAZ_WEIGHTS)
    feats[~np.isfinite(feats)] = np.nan
    beta = np.where(np.isfinite(beta), beta, np.nan)
    return feats, sig60, amt20, beta


def rank_with_interactions(feats: np.ndarray, base_mask: np.ndarray) -> np.ndarray:
    """(S,K,N_RAW) raw -> (K, N_FEATURES, S) cross-sectional ranks plus breadth interactions.

    ``base_mask`` is (S,K). Breadth is the share of valid names above their EMA20, centred to [-1,1].
    """
    ranked = rank_transform(np.transpose(feats, (1, 2, 0)), base_mask.T[:, None, :])  # (K, N_RAW, S)
    above = np.where(np.isfinite(feats[:, :, _IDX_DIST_EMA]), feats[:, :, _IDX_DIST_EMA] > 0.0, False) & base_mask
    n_valid = np.maximum(base_mask.sum(axis=0), 1)
    centred = 2.0 * above.sum(axis=0) / n_valid - 1.0  # (K,)
    inter = np.stack(
        [ranked[:, _IDX_MOM60, :], ranked[:, _IDX_SEMIVOL, :], ranked[:, _IDX_IVOL, :]], axis=1
    ) * centred[:, None, None]
    return np.concatenate([ranked, inter], axis=1)


def orthogonalize(values: np.ndarray, ref: np.ndarray, valid: np.ndarray, strength: float = 1.0) -> np.ndarray:
    """Remove the cross-sectional projection of ``values`` on ``ref`` (last axis), invalid slots -> 0."""
    m = valid.astype(np.float64)
    n = np.maximum(m.sum(axis=-1, keepdims=True), 1.0)
    v = np.where(valid, values, 0.0)
    v = (v - v.sum(axis=-1, keepdims=True) / n) * m
    r = np.where(valid, ref, 0.0)
    r = (r - r.sum(axis=-1, keepdims=True) / n) * m
    den = (r * r).sum(axis=-1, keepdims=True)
    coef = np.where(den > 1e-12, (v * r).sum(axis=-1, keepdims=True) / np.maximum(den, 1e-12), 0.0)
    return (v - strength * coef * r) * m


def build_training_set(
    panel: Panel,
    taus: np.ndarray,
    horizons: tuple[int, ...],
    member: np.ndarray,
    liq_min: np.ndarray,
    t_limit: int,
    mkt: np.ndarray,
    ortho: float = 1.0,
) -> dict[str, Any]:
    """Rank-feature / beta-orthogonal label samples at ``taus``; label ``h`` needs ``tau + h <= t_limit``."""
    feats, sig60, amt20, beta = compute_features_v2(panel, taus, mkt)
    base = (
        member[:, None]
        & np.isfinite(sig60)
        & np.isfinite(feats[:, :, _IDX_MOM60])
        & np.isfinite(beta)
        & (amt20 >= liq_min[:, None])
        & np.isfinite(panel.close[:, taus])
    )
    base_ks = base.T
    x = rank_with_interactions(feats, base)
    beta_rank = rank_transform(beta.T, base_ks)
    per_h: dict[int, dict[str, np.ndarray]] = {}
    for h in horizons:
        end = np.minimum(taus + h, panel.n_t - 1)
        with np.errstate(invalid="ignore", divide="ignore"):
            fwd = panel.close[:, end] / panel.close[:, taus] - 1.0
        ok = base & np.isfinite(fwd) & ((taus + h) <= t_limit)[None, :]
        fwd_ks, ok_ks = fwd.T, ok.T
        y_rank = orthogonalize(rank_transform(fwd_ks, ok_ks), beta_rank, ok_ks, ortho)
        with np.errstate(invalid="ignore", divide="ignore"):
            scaled = np.clip(fwd_ks / (sig60.T * math.sqrt(h)), -3.0, 3.0)
        scaled = np.where(ok_ks & np.isfinite(scaled), scaled, np.nan)
        fin = np.isfinite(scaled)
        y_sc = orthogonalize(np.where(fin, scaled, 0.0), beta_rank, fin, ortho)
        per_h[h] = {"valid": fin, "y_rank": y_rank, "y_scaled": y_sc, "fwd": fwd_ks}
    return {"x": x, "taus": taus, "base": base_ks, "per_h": per_h}


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


class V5R2GpuMlOrthoStrategy(V5GpuMlEnsembleStrategy):
    """Beta-orthogonal purged walk-forward ML alpha with multi-duration sovereign carry sleeve."""

    strategy_id = "strat_v5_r2_gpu_ml_ortho"
    name = "V5-R2 Beta正交滚动ML截面Alpha+多久期国债Carry"
    family = "fam_v5_r2_gpu_ml_ortho"
    universe_id = "CN_ETF"
    description = (
        "Round-2：在流动性合格的非债券 ETF 截面上，每个调仓日只用 tau+H<=t 的净化历史样本训练 "
        "Ridge+Huber+ICIR 集成；特征加入 OLS 残差 IVOL、残差动量、Baz 多速 EWMA 趋势与市场广度交互；"
        "标签与预测均对滚动 beta_60 正交，ML 不再追逐纯市场 beta；risk-on 容量更高，"
        "其余仓位按久期趋势闸门在 511360/511010/511260/511090 间做反向波动加权的多久期国债 carry。"
    )
    indicator_summary = "\n".join(
        [
            "买入-样本池：trade_date<=as_of 的非债券 ETF，剔除停牌、ST、收盘>=涨停价*0.995，20日均成交额>=3000万。",
            "买入-基础特征(τ日收盘可得)：5/20/60/120日风险调整动量、20日隔夜减日内价差(TOW ON-ID)、FIP平滑度、波动比、下行半波动、Amihud、距60日高点、距EMA20、相对成交量。",
            "买入-正交特征：对等权风险ETF收益做60日OLS得beta_60，残差波动ln(IVOL60)、残差动量sum(e)/(IVOL*sqrt60)、Baz多速EWMA趋势mean[z*exp(-z^2/4)/0.89]；mom60/semivol/ivol 分别乘以居中市场广度(2*breadth-1)得到三个交互特征。",
            "买入-标签：y=cs_rank(P_{τ+H}/P_τ-1) 对 cs_rank(beta_60) 做截面正交投影，H=10，仅使用 τ+H<=t 的样本。",
            "买入-模型：Ridge + Huber-IRLS + ICIR线性合成的多窗口多周期集成，预测z再对beta_60排名正交(corr(pred,beta)=0)。",
            "买入-选股：正交预测 z>0 的前 top_n 只，按 1/σ60 反向波动加权，单票不超过 max_weight，持仓缓冲 rank_buffer。",
            "风控-状态闸门：风险ETF等权指数的趋势分/回撤分/EMA20广度分与伪样本外RankIC置信度取最弱环节，risk 仓位=gross_cap*regime，再按 target_vol 缩放。",
            "防御-多久期国债：余下仓位中 511360 短融 + 511010/511260/511090 按40日久期趋势闸门 x 反向波动加权(久期占比<=dur_cap)，其余留在短融。",
            "卖出：5日调仓日目标权重变为0的持仓次日开盘卖出；开盘高开超过 limit_guard_pct 的买入作废。",
        ]
    )
    execution_rules = (
        "T日收盘生成目标，T+1开盘成交；每5个交易日调仓；ETF无印花税；"
        "高开超过 limit_guard_pct 不追；总权重<=gross_cap；训练标签严格 tau+H<=t；beta/广度只用<=t数据。"
    )
    math_derivation = (
        "P=Close*AdjFactor; r=P_t/P_{t-1}-1; m_t=mean_i r_{i,t} (risk ETFs); "
        "beta_60=Cov_60(r,m)/Var_60(m); e=r-beta*m; IVOL=std_60(e); resid_mom=sum_60(e)/(IVOL*sqrt60); "
        "baz=mean_k [z_k*exp(-z_k^2/4)/0.89], z_k=(EWMA_{f_k}(P)-EWMA_{s_k}(P))/std_60(P) (Baz et al. 2015); "
        "TOW=mean_20[ln(O_t/C_{t-1})-ln(C_t/O_t)]; x^int=rank(x)*(2*breadth-1); "
        "X=rank_cs(x)-0.5; y=rank_cs(P_{tau+H}/P_tau-1)-0.5; y_perp=y-<y,b>/<b,b>*b with b=center(rank_cs(beta_60)); "
        "training set T_t={tau: tau+H<=t} (Lopez de Prado 2018 purged embargo); "
        "beta_ridge=(X'X/N+lambda I)^-1 X'y/N; Huber IRLS w=min(1,1.345*s/|e|); ICIR composite (Grinold-Kahn); "
        "score=mean_m z(X beta_m), score_perp=score-<score,b>/<b,b>*b => corr_cs(score_perp,beta_60)=0; "
        "L_GPU=-Corr(y_hat,y_rank)+lambda_beta*Corr(y_hat,beta_60)^2+lambda_l2*||theta||^2 (scripts/train_gpu_alpha.py); "
        "regime=min(trend,dd,breadth)*(0.6+0.4*ic_conf); w_i=gross*regime/sigma_i/sum(1/sigma) capped by max_weight, "
        "vol-scaled to target_vol; bond sleeve w_j ∝ s_j/sigma_j, s_j=clip((z40_j+0.5)/1.5,0,1) over 511010/511260/511090 "
        "(duration carry, Moskowitz-Ooi-Pedersen 2012; Koijen-Moskowitz-Pedersen-Vrugt 2018 carry)."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "horizon": 10,
            "train_days": 240,
            "train_stride": 2,
            "ridge_lambda": 0.5,
            "top_n": 80,
            "rank_buffer": 20,
            "max_weight": 0.15,
            "gross_cap": 0.97,
            "canary_dd": 0.10,
            "breadth_floor": 0.0,
            "target_vol": 0.10,
            "rebalance_every_n_days": 5,
            "min_train_dates": 12,
            "trend_ma": 40,
            "trend_band": 0.02,
            "beta_ortho": 1.0,
            "tilt": 1.0,
            "trade_band": 0.5,
            "dur_cap": 0.9,
            "universe": "etf",
        }

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        hist = _ensure_meta(hist)
        if any(name not in hist.columns for name in _NEEDED):
            return []
        as_of = _as_date(as_of_date)
        p = self.params
        horizon = max(int(p.get("horizon", 10)), 2)
        stride = max(int(p.get("train_stride", 2)), 1)
        train_days = max(int(p.get("train_days", 240)), 20)
        span = 120 + 2 * horizon + train_days + 30
        cutoff = as_of - timedelta(days=int(span * 1.6) + 30)
        use_stocks = str(p.get("universe", "etf")) == "all"
        hist = hist.filter(pl.col("trade_date") >= cutoff).select(_NEEDED)
        if use_stocks:
            recent = hist.get_column("trade_date").unique().sort().tail(20)
            liquid = (
                hist.filter(pl.col("trade_date").is_in(recent) & (pl.col("asset_type") == "STOCK"))
                .group_by("symbol")
                .agg(pl.col("amount_ccy").mean().alias("amt"))
                .filter(pl.col("amt") >= STOCK_LIQ_MIN)
                .get_column("symbol")
            )
            hist = hist.filter((pl.col("asset_type") == "ETF") | pl.col("symbol").is_in(liquid))
        else:
            hist = hist.filter(pl.col("asset_type") == "ETF")
        if hist.is_empty():
            return []
        panel = Panel(hist)
        t = panel.n_t - 1
        if panel.dates[t] != as_of:
            return []

        last = hist.filter(pl.col("trade_date") == as_of).sort("symbol")
        meta_pos = panel.symbols.search_sorted(last.get_column("symbol")).to_numpy()
        n_s = panel.n_s
        industry = np.full(n_s, "", dtype=object)
        names = np.full(n_s, "", dtype=object)
        is_etf = np.zeros(n_s, dtype=bool)
        buyable = np.zeros(n_s, dtype=bool)
        industry[meta_pos] = last.get_column("industry_l1").fill_null("").to_numpy()
        names[meta_pos] = last.get_column("name").fill_null("").to_numpy()
        is_etf[meta_pos] = (last.get_column("asset_type") == "ETF").to_numpy()
        up = last.get_column("up_limit").cast(pl.Float64).fill_null(0.0).to_numpy()
        raw_close = last.get_column("close").cast(pl.Float64).to_numpy()
        flags = (
            ~last.get_column("is_suspended").fill_null(True) & ~last.get_column("is_st").fill_null(True)
        ).to_numpy()
        buyable[meta_pos] = flags & ((up <= 0) | (raw_close < up * 0.995))
        is_bond = np.array(
            [str(ind) == "ETF_BOND" or "债" in str(nm) or "短融" in str(nm) for ind, nm in zip(industry, names)]
        )
        is_stock = np.zeros(n_s, dtype=bool)
        is_stock[meta_pos] = (last.get_column("asset_type") == "STOCK").to_numpy()
        member = (is_etf & ~is_bond) | (is_stock if use_stocks else False)
        liq_min = np.where(is_stock, STOCK_LIQ_MIN, ETF_LIQ_MIN)

        horizons = tuple(sorted({max(horizon // 2, 2), horizon, horizon * 2}))
        taus = t - horizons[0] - stride * np.arange(max(train_days // stride, 1))
        taus = taus[taus >= MIN_TAU][::-1].astype(np.int64)
        if taus.shape[0] < int(p.get("min_train_dates", 12)):
            return self._defensive_only(panel, last, names, industry, is_bond, buyable, t, "训练样本不足，持有防御袖套")
        mkt = market_return(panel, member)
        ortho = _clip(float(p.get("beta_ortho", 1.0)), 0.0, 1.0)
        self._index_ret = mkt
        ts = build_training_set(panel, taus, horizons, member, liq_min, t, mkt, ortho)

        f_now, sig_now, amt_now, beta_now = compute_features_v2(panel, np.array([t], dtype=np.int64), mkt)
        valid_now = (
            member
            & buyable
            & np.isfinite(sig_now[:, 0])
            & np.isfinite(f_now[:, 0, _IDX_MOM60])
            & np.isfinite(beta_now[:, 0])
            & (amt_now[:, 0] >= liq_min)
            & np.isfinite(panel.close[:, t])
        )
        member_now = (
            member
            & np.isfinite(sig_now[:, 0])
            & np.isfinite(f_now[:, 0, _IDX_MOM60])
            & np.isfinite(beta_now[:, 0])
            & (amt_now[:, 0] >= liq_min)
        )
        if int(valid_now.sum()) < 12:
            return self._defensive_only(panel, last, names, industry, is_bond, buyable, t, "可买截面不足，持有防御袖套")
        x_now = rank_with_interactions(f_now, member_now[:, None])[0].T  # (S, NF)

        windows = (train_days, max(train_days // 2, 20))
        pred, info = ensemble_predict(
            ts, x_now, valid_now, float(p.get("ridge_lambda", 0.05)), horizon, stride, windows
        )
        beta_rank_now = rank_transform(beta_now[:, 0], member_now)
        pred = zscore(orthogonalize(pred, beta_rank_now, valid_now, ortho), valid_now)
        resid_corr = self._corr(pred, beta_now[:, 0], valid_now)
        info["beta_corr"] = resid_corr
        pred = np.where(valid_now, pred, -np.inf)

        regime, reg = self._regime(panel, f_now[:, 0, :N_BASE], member_now, t, info)
        gross = _clip(float(p.get("gross_cap", 0.97)), 0.2, 0.99)
        risk_budget = gross * regime
        picks = self._pick(pred, valid_now, panel, names, current_weights)
        weights: dict[int, float] = {}
        vol_scale = 1.0
        if picks.size > 0 and risk_budget > 0.02:
            sig = np.maximum(sig_now[picks, 0], 1e-4)
            tilt = np.maximum(1.0 + float(p.get("tilt", 1.0)) * pred[picks], 0.05)
            raw = tilt / sig
            raw = raw / raw.sum()
            max_w = _clip(float(p.get("max_weight", 0.15)), 0.05, 1.0)
            base = np.minimum(raw * risk_budget, max_w)
            win = panel.ret[picks, t - 59 : t + 1]
            if np.isfinite(win).all() and base.sum() > 0:
                cov = np.atleast_2d(np.cov(win))
                pvol = math.sqrt(max(float(base @ cov @ base), 0.0) * TRADING_DAYS)
                pvol = max(pvol, self._ewma_vol(base @ win))
                tv = _clip(float(p.get("target_vol", 0.10)), 0.02, 0.6)
                if pvol > tv > 0:
                    vol_scale = tv / pvol
            base = base * vol_scale
            weights = {int(i): float(w) for i, w in zip(picks, base) if w > 1e-4}
        risk_total = sum(weights.values())
        out: list[TargetAllocation] = []
        syms = panel.symbols
        for i, w in sorted(weights.items(), key=lambda kv: str(syms[kv[0]])):
            ind = {
                "pred_z": float(pred[i]),
                "beta60": float(beta_now[i, 0]),
                "mom60_ra": float(f_now[i, 0, _IDX_MOM60]),
                "ivol60": float(f_now[i, 0, _IDX_IVOL]),
                "baz_trend": float(f_now[i, 0, _IDX_IVOL + 2]),
                "sigma60": float(sig_now[i, 0]),
                "regime": float(regime),
                "vol_scale": float(vol_scale),
            }
            for key in ("ic_oos", "n_train", "beta_corr"):
                if key in info and np.isfinite(info[key]):
                    ind[key] = float(info[key])
            out.append(
                TargetAllocation(
                    symbol=str(syms[i]),
                    target_weight=float(w),
                    asset_type="STOCK" if is_stock[i] else "ETF",
                    score=float(pred[i]),
                    limit_guard_pct=0.06 if is_stock[i] else 0.04,
                    indicators=ind,
                    rationale=(
                        f"beta正交预测z={pred[i]:.2f}(corr_beta={resid_corr:+.2f})，"
                        f"状态闸门{regime:.2f}、波动缩放{vol_scale:.2f}，入选前{len(picks)}"
                    ),
                )
            )
        defensive = max(gross - risk_total, 0.0)
        out.extend(self._bond_sleeve(panel, last, names, industry, is_bond, buyable, t, defensive, regime, reg))
        return self._no_trade_band(out, current_weights, gross)

    # -- helpers

    def _no_trade_band(
        self,
        targets: list[TargetAllocation],
        current_weights: dict[str, float] | None,
        gross: float,
    ) -> list[TargetAllocation]:
        """Hold the current weight when the new target is within ``trade_band`` (relative) to cut turnover."""
        band = float(self.params.get("trade_band", 0.3))
        if band <= 0 or not current_weights:
            return targets
        kept: list[TargetAllocation] = []
        for tgt in targets:
            cur = current_weights.get(tgt.symbol)
            if isinstance(cur, (int, float)) and cur > 1e-4 and abs(tgt.target_weight - cur) <= max(band * tgt.target_weight, 0.003):
                tgt = replace(tgt, target_weight=float(cur))
            kept.append(tgt)
        total = sum(t.target_weight for t in kept)
        if total > gross:
            kept = [replace(t, target_weight=t.target_weight * gross / total) for t in kept]
        return kept

    @staticmethod
    def _ewma_vol(port_ret: np.ndarray, lam: float = 0.94) -> float:
        """RiskMetrics EWMA annualised vol of a causal daily return window (oldest first)."""
        var = float(port_ret[0] ** 2)
        for r in port_ret[1:]:
            var = lam * var + (1.0 - lam) * float(r) ** 2
        return math.sqrt(max(var, 0.0) * TRADING_DAYS)

    def _regime(
        self,
        panel: Panel,
        f_now: np.ndarray,
        member_now: np.ndarray,
        t: int,
        info: dict[str, float],
    ) -> tuple[float, dict[str, float]]:
        """Smooth risk-on gate on the equal-weight risk-ETF index: SMA trend x drawdown x breadth."""
        p = self.params
        rows = np.flatnonzero(member_now)
        ma = max(int(p.get("trend_ma", 40)), 5)
        if rows.size < 8 or t < max(ma, 60) + 1:
            return 0.0, {}
        mean_ret = self._index_ret
        level = np.cumprod(1.0 + mean_ret[: t + 1][-max(ma, 60) :])
        band = max(float(p.get("trend_band", 0.02)), 1e-3)
        trend = _clip(float(level[-1] / level[-ma:].mean() - 1.0) / band, 0.0, 1.0)
        dd = 1.0 - float(level[-1]) / float(level[-60:].max())
        canary = max(float(p.get("canary_dd", 0.10)), 1e-3)
        dd_s = _clip(1.0 - dd / canary, 0.0, 1.0)
        breadth_raw = float(np.mean(f_now[rows, _IDX_DIST_EMA] > 0.0))
        floor = float(p.get("breadth_floor", 0.0))
        breadth = _clip((breadth_raw - floor) / 0.2, 0.0, 1.0)
        regime = trend * dd_s * breadth
        return float(regime), {"trend": trend, "dd": dd_s, "breadth": breadth, "breadth_raw": breadth_raw}

    @staticmethod
    def _corr(pred: np.ndarray, beta: np.ndarray, valid: np.ndarray) -> float:
        sel = valid & np.isfinite(beta)
        if int(sel.sum()) < 8:
            return float("nan")
        a, b = pred[sel], beta[sel]
        den = float(a.std() * b.std())
        return float(((a - a.mean()) * (b - b.mean())).mean() / den) if den > 1e-12 else float("nan")

    def _pick(
        self,
        pred: np.ndarray,
        valid: np.ndarray,
        panel: Panel,
        names: np.ndarray,
        current_weights: dict[str, float] | None,
    ) -> np.ndarray:
        """Top ``top_n`` by orthogonal score (enhanced-index style: negative-score names may stay at a small tilt)."""
        top_n = max(int(self.params.get("top_n", 20)), 1)
        buffer = max(int(self.params.get("rank_buffer", 10)), 0)
        idx = np.flatnonzero(valid & np.isfinite(pred))
        if idx.size == 0:
            return idx
        syms = panel.symbols.to_numpy()
        order = idx[np.lexsort((syms[idx], -pred[idx]))]
        held = {s for s, w in (current_weights or {}).items() if isinstance(w, (int, float)) and w > 1e-4}
        chosen = [int(i) for rank, i in enumerate(order) if str(syms[i]) in held and rank < top_n + buffer][:top_n]
        for i in order:
            if len(chosen) >= top_n:
                break
            if int(i) not in chosen:
                chosen.append(int(i))
        return np.asarray(sorted(chosen, key=lambda i: (-pred[i], str(syms[i]))), dtype=np.int64)

    def _bond_symbols(
        self,
        panel: Panel,
        names: np.ndarray,
        is_bond: np.ndarray,
        buyable: np.ndarray,
        t: int,
    ) -> list[int]:
        pos = {s: i for i, s in enumerate(panel.symbols.to_list())}
        sleeve = [
            pos[s]
            for s in (_CASH_BOND, *_DURATION_BONDS)
            if s in pos and buyable[pos[s]] and np.isfinite(panel.close[pos[s], t])
        ]
        if sleeve:
            return sleeve
        return super()._bond_symbols(panel, names, is_bond, buyable, t)

    def _bond_sleeve(
        self,
        panel: Panel,
        last: pl.DataFrame,
        names: np.ndarray,
        industry: np.ndarray,
        is_bond: np.ndarray,
        buyable: np.ndarray,
        t: int,
        weight: float,
        regime: float,
        reg: dict[str, float],
    ) -> list[TargetAllocation]:
        if weight <= 1e-4:
            return []
        sleeve = self._bond_symbols(panel, names, is_bond, buyable, t)
        if not sleeve:
            return []
        syms = panel.symbols.to_list()
        dur_cap = _clip(float(self.params.get("dur_cap", 0.9)), 0.0, 1.0)
        shares: dict[int, float] = {}
        score_sum = 0.0
        dur_idx = [i for i in sleeve if syms[i] in _DURATION_BONDS]
        raw: dict[int, float] = {}
        for i in dur_idx:
            row = panel.ret[i, max(t - 59, 1) : t + 1]
            sd = float(np.nanstd(row, ddof=1)) if np.isfinite(row).sum() > 20 else float("nan")
            lag_px = panel.close[i, t - _BOND_TREND_LAG] if t >= _BOND_TREND_LAG else float("nan")
            if not (np.isfinite(sd) and sd > 1e-6 and np.isfinite(lag_px) and lag_px > 0):
                continue
            z40 = (panel.close[i, t] / lag_px - 1.0) / (sd * math.sqrt(_BOND_TREND_LAG))
            score = _clip((z40 + 0.5) / 1.5, 0.0, 1.0)
            if score > 0:
                raw[i] = score / sd
                score_sum += score
        if raw:
            dur_total = dur_cap * score_sum / max(len(dur_idx), 1)
            norm = sum(raw.values())
            shares = {i: dur_total * v / norm for i, v in raw.items()}
        cash_idx = [i for i in sleeve if i not in dur_idx]
        cash_share = 1.0 - sum(shares.values())
        if cash_idx:
            for i in cash_idx:
                shares[i] = shares.get(i, 0.0) + cash_share / len(cash_idx)
        else:
            norm = sum(shares.values())
            shares = {i: v / norm for i, v in shares.items()} if norm > 0 else {}
        result = []
        for i, share in shares.items():
            if share * weight <= 1e-4:
                continue
            result.append(
                TargetAllocation(
                    symbol=str(panel.symbols[i]),
                    target_weight=float(share * weight),
                    asset_type="ETF",
                    score=0.0,
                    limit_guard_pct=0.01,
                    indicators={"regime": float(regime), "bond_share": float(share), **{k: float(v) for k, v in reg.items()}},
                    rationale=f"多久期国债carry袖套：状态闸门{regime:.2f}，久期趋势x反向波动加权",
                )
            )
        return sorted(result, key=lambda a: a.symbol)


STRATEGY_CLASS = V5R2GpuMlOrthoStrategy

__all__ = [
    "FEATURE_NAMES",
    "N_FEATURES",
    "STRATEGY_CLASS",
    "V5R2GpuMlOrthoStrategy",
    "build_training_set",
    "compute_features_v2",
    "market_return",
    "orthogonalize",
    "rank_with_interactions",
]
