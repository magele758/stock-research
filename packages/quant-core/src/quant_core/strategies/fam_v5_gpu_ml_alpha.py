"""V5 严格因果滚动截面 ML Alpha（Ridge + Huber + ICIR 集成，可选载入 GPU 预训练权重）。

在调仓日 ``t`` 只用满足 ``tau + H <= t`` 的历史截面样本训练（purged embargo），
因此任何 ``t`` 之后的标签都不会进入模型。训练、特征、状态闸门全部在
``trade_date <= as_of_date`` 的数据切片内用 NumPy 完成，结果与前缀数据逐位一致。
GPU 训练脚本 ``scripts/train_gpu_alpha.py`` 复用本模块的特征函数，
产出的 walk-forward 权重以 ``valid_from`` 分折，只有 ``valid_from <= as_of`` 的折才会被读取。
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

FEATURE_NAMES: tuple[str, ...] = (
    "mom5_ra",
    "mom20_ra",
    "mom60_ra",
    "mom120_ra",
    "on_id_spread20",
    "fip60",
    "vol_ratio_10_60",
    "semivol20",
    "amihud20",
    "dist_high60",
    "dist_ema20",
    "rel_volume5_60",
)
N_FEATURES = len(FEATURE_NAMES)
MIN_TAU = 60  # 最短特征回看（60D 波动率）
TRADING_DAYS = 252.0
ETF_LIQ_MIN = 30e6
STOCK_LIQ_MIN = 80e6
DEFAULT_WEIGHTS_PATH = "data/models/gpu_alpha_walkforward.json"
_PREFERRED_BONDS: tuple[str, ...] = ("511360.SH", "511010.SH")
_NEEDED = [
    "symbol",
    "name",
    "trade_date",
    "open",
    "close",
    "adj_factor",
    "volume_shares",
    "amount_ccy",
    "up_limit",
    "is_suspended",
    "is_st",
    "industry_l1",
    "asset_type",
]
_EMA_SPAN = 20
_EMA_LAGS = 60


def _ensure_meta(frame: pl.DataFrame) -> pl.DataFrame:
    """Add ``asset_type`` / ``industry_l1`` when a lake panel omits them (symbol-pattern inference)."""
    extra: list[pl.Expr] = []
    if "asset_type" not in frame.columns:
        is_etf = pl.col("symbol").str.contains(r"^(5\d{5}\.SH|159\d{3}\.SZ)$")
        extra.append(pl.when(is_etf).then(pl.lit("ETF")).otherwise(pl.lit("STOCK")).alias("asset_type"))
    if "industry_l1" not in frame.columns:
        extra.append(pl.lit("").alias("industry_l1"))
    return frame.with_columns(extra) if extra else frame


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


# ---------------------------------------------------------------------------
# Dense panel + causal features
# ---------------------------------------------------------------------------


class Panel:
    """Dense (symbol x date) matrices built only from the rows handed in."""

    def __init__(self, hist: pl.DataFrame) -> None:
        sym = hist.get_column("symbol")
        dts = hist.get_column("trade_date")
        self.symbols = sym.unique().sort()
        self.dates = dts.unique().sort()
        si = self.symbols.search_sorted(sym).to_numpy()
        ti = self.dates.search_sorted(dts).to_numpy()
        n_s, n_t = self.symbols.len(), self.dates.len()
        self.n_s, self.n_t = n_s, n_t

        def dense(values: np.ndarray, fill: float = np.nan) -> np.ndarray:
            out = np.full((n_s, n_t), fill, dtype=np.float64)
            out[si, ti] = values
            return out

        factor = hist.get_column("adj_factor").cast(pl.Float64).to_numpy()
        close = hist.get_column("close").cast(pl.Float64).to_numpy()
        open_ = hist.get_column("open").cast(pl.Float64).to_numpy()
        ok = np.isfinite(factor) & (factor > 0) & np.isfinite(close) & (close > 0)
        self.close = dense(np.where(ok, close * factor, np.nan))
        self.open = dense(np.where(ok & np.isfinite(open_) & (open_ > 0), open_ * factor, np.nan))
        self.volume = dense(hist.get_column("volume_shares").cast(pl.Float64).fill_null(0.0).to_numpy())
        self.amount = dense(hist.get_column("amount_ccy").cast(pl.Float64).fill_null(0.0).to_numpy())
        ret = np.full((n_s, n_t), np.nan)
        if n_t > 1:
            ret[:, 1:] = self.close[:, 1:] / self.close[:, :-1] - 1.0
        self.ret = ret
        with np.errstate(invalid="ignore", divide="ignore"):
            self.overnight = np.log(self.open / np.concatenate([np.full((n_s, 1), np.nan), self.close[:, :-1]], axis=1))
            self.intraday = np.log(self.close / self.open)


def _window(mat: np.ndarray, cols: np.ndarray, width: int) -> np.ndarray:
    """(S, K, width) chronological windows ending at ``cols`` (inclusive); invalid cols are NaN."""
    idx = cols[:, None] - np.arange(width - 1, -1, -1)[None, :]
    out = mat[:, np.clip(idx, 0, None)].copy()
    out[:, cols < width - 1, :] = np.nan
    return out


def _lagged(mat: np.ndarray, cols: np.ndarray, lag: int) -> np.ndarray:
    idx = cols - lag
    out = mat[:, np.clip(idx, 0, None)].copy()
    out[:, idx < 0] = np.nan
    return out


def compute_features(panel: Panel, cols: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(F[S,K,NF], sig60[S,K], amt20[S,K])`` using only data at or before each column."""
    cols = np.asarray(cols, dtype=np.int64)
    close_t = panel.close[:, cols]
    rw = _window(panel.ret, cols, 60)
    with np.errstate(invalid="ignore", divide="ignore"):
        sig60 = rw.std(axis=2, ddof=1)
        sig10 = rw[:, :, -10:].std(axis=2, ddof=1)
        feats = np.full((panel.n_s, cols.shape[0], N_FEATURES), np.nan)
        ok_sig = sig60 > 1e-9
        mom60 = np.zeros_like(sig60)
        for slot, lag in enumerate((5, 20, 60, 120)):
            mom = close_t / _lagged(panel.close, cols, lag) - 1.0
            if lag == 60:
                mom60 = mom
            feats[:, :, slot] = np.where(ok_sig, mom / (sig60 * math.sqrt(lag)), np.nan)
        spread = _window(panel.overnight - panel.intraday, cols, 20)
        feats[:, :, 4] = spread.mean(axis=2)
        frac_neg = (rw < 0).mean(axis=2)
        frac_pos = (rw > 0).mean(axis=2)
        fip = np.sign(mom60) * (frac_neg - frac_pos)
        feats[:, :, 5] = np.where(np.isfinite(rw).all(axis=2), fip, np.nan)
        feats[:, :, 6] = np.where(ok_sig & (sig10 > 1e-9), np.log(sig10 / sig60), np.nan)
        r20 = rw[:, :, -20:]
        feats[:, :, 7] = np.sqrt(np.mean(np.minimum(r20, 0.0) ** 2, axis=2))
        amt20_w = _window(panel.amount, cols, 20)
        amt20 = amt20_w.mean(axis=2)
        illiq = np.abs(r20) / np.maximum(amt20_w, 1.0)
        feats[:, :, 8] = np.log1p(1e9 * illiq.mean(axis=2))
        cw = _window(panel.close, cols, 60)
        feats[:, :, 9] = close_t / cw.max(axis=2) - 1.0
        alpha = 2.0 / (_EMA_SPAN + 1.0)
        wts = (1.0 - alpha) ** np.arange(_EMA_LAGS - 1, -1, -1)
        wts = wts / wts.sum()
        ema = np.tensordot(_window(panel.close, cols, _EMA_LAGS), wts, axes=([2], [0]))
        feats[:, :, 10] = close_t / ema - 1.0
        v5 = _window(panel.volume, cols, 60)
        feats[:, :, 11] = np.log((v5[:, :, -5:].mean(axis=2) + 1.0) / (v5.mean(axis=2) + 1.0))
    feats[~np.isfinite(feats)] = np.nan
    return feats, sig60, amt20


def rank_transform(values: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """Cross-sectional uniform rank in [-0.5, 0.5] over the last axis; invalid slots become 0."""
    keyed = np.where(valid & np.isfinite(values), values, np.inf)
    order = np.argsort(keyed, axis=-1, kind="stable")
    rank = np.argsort(order, axis=-1, kind="stable").astype(np.float64)
    n = (valid & np.isfinite(values)).sum(axis=-1, keepdims=True).astype(np.float64)
    out = rank / np.maximum(n - 1.0, 1.0) - 0.5
    return np.where(valid & np.isfinite(values), out, 0.0)


def ridge_fit(x: np.ndarray, y: np.ndarray, lam: float, sample_w: np.ndarray | None = None) -> np.ndarray:
    n = max(x.shape[0], 1)
    if sample_w is None:
        gram = x.T @ x / n
        rhs = x.T @ y / n
    else:
        gram = (x * sample_w[:, None]).T @ x / n
        rhs = (x * sample_w[:, None]).T @ y / n
    gram = gram + lam * np.eye(x.shape[1])
    return np.linalg.solve(gram, rhs)


def huber_ridge_fit(x: np.ndarray, y: np.ndarray, lam: float, iters: int = 4, c: float = 1.345) -> np.ndarray:
    beta = ridge_fit(x, y, lam)
    for _ in range(iters):
        resid = y - x @ beta
        scale = 1.4826 * float(np.median(np.abs(resid - np.median(resid))))
        if scale < 1e-9:
            break
        wts = np.minimum(1.0, c * scale / np.maximum(np.abs(resid), 1e-12))
        beta = ridge_fit(x, y, lam, wts)
    return beta


def zscore(values: np.ndarray, valid: np.ndarray) -> np.ndarray:
    out = np.zeros(values.shape[0], dtype=np.float64)
    sample = values[valid]
    if sample.size < 3:
        return out
    sd = float(sample.std())
    if sd < 1e-12:
        return out
    out[valid] = (sample - sample.mean()) / sd
    return out


def rank_ic(pred: np.ndarray, label: np.ndarray, valid: np.ndarray) -> float:
    if int(valid.sum()) < 8:
        return float("nan")
    a = rank_transform(pred, valid)[valid]
    b = rank_transform(label, valid)[valid]
    denom = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / denom) if denom > 1e-12 else float("nan")


def build_training_set(
    panel: Panel,
    taus: np.ndarray,
    horizons: tuple[int, ...],
    member: np.ndarray,
    liq_min: np.ndarray,
    t_limit: int,
) -> dict[str, Any]:
    """Rank-feature / label samples at ``taus``.

    A label for horizon ``h`` is valid only when ``tau + h <= t_limit`` (purged embargo), so
    the forward window ``(tau, tau + h]`` never reaches beyond the signal date.
    """
    feats, sig60, amt20 = compute_features(panel, taus)
    base = (
        member[:, None]
        & np.isfinite(sig60)
        & np.isfinite(feats[:, :, 2])
        & (amt20 >= liq_min[:, None])
        & np.isfinite(panel.close[:, taus])
    )
    base_ks = base.T
    ranked = rank_transform(np.transpose(feats, (1, 2, 0)), base_ks[:, None, :])
    per_h: dict[int, dict[str, np.ndarray]] = {}
    for h in horizons:
        end = np.minimum(taus + h, panel.n_t - 1)
        with np.errstate(invalid="ignore", divide="ignore"):
            fwd = panel.close[:, end] / panel.close[:, taus] - 1.0
        ok = base & np.isfinite(fwd) & ((taus + h) <= t_limit)[None, :]
        fwd_ks, ok_ks = fwd.T, ok.T
        y_rank = rank_transform(fwd_ks, ok_ks)
        with np.errstate(invalid="ignore", divide="ignore"):
            scaled = np.clip(fwd_ks / (sig60.T * math.sqrt(h)), -3.0, 3.0)
        scaled = np.where(ok_ks & np.isfinite(scaled), scaled, np.nan)
        fin = np.isfinite(scaled)
        centre = np.where(fin, scaled, 0.0).sum(axis=1, keepdims=True) / np.maximum(fin.sum(axis=1, keepdims=True), 1)
        y_sc = np.where(fin, scaled - centre, 0.0)
        per_h[h] = {"valid": ok_ks & np.isfinite(scaled), "y_rank": y_rank, "y_scaled": y_sc, "fwd": fwd_ks}
    return {"x": ranked, "taus": taus, "base": base_ks, "per_h": per_h}


def stack_rows(x: np.ndarray, valid: np.ndarray, y: np.ndarray, rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    xs = np.transpose(x[rows], (0, 2, 1))  # (k, S, NF)
    mask = valid[rows]
    return xs[mask], y[rows][mask]


def _fit_members(x: np.ndarray, lab: dict[str, np.ndarray], rows: np.ndarray, lam: float) -> list[np.ndarray]:
    """Ridge(rank label), Huber-IRLS(vol-scaled label), ICIR composite coefficient vectors."""
    valid = lab["valid"]
    xa, yr = stack_rows(x, valid, lab["y_rank"], rows)
    if xa.shape[0] < 200:
        return []
    _, ys = stack_rows(x, valid, lab["y_scaled"], rows)
    ic_mat = np.einsum("kfs,ks->kf", x[rows], np.where(valid[rows], lab["y_rank"][rows], 0.0))
    ic_mat = ic_mat / np.maximum(valid[rows].sum(axis=1, keepdims=True), 1) * 12.0
    icir = ic_mat.mean(axis=0) / (ic_mat.std(axis=0) + 0.35)
    return [ridge_fit(xa, yr, lam), huber_ridge_fit(xa, ys, lam), icir / (np.abs(icir).sum() + 1e-9)]


def ensemble_predict(
    ts: dict[str, Any],
    x_now: np.ndarray,
    valid_now: np.ndarray,
    lam: float,
    mid_h: int,
    stride: int,
    windows: tuple[int, ...],
) -> tuple[np.ndarray, dict[str, float]]:
    """Multi-horizon x multi-window x (Ridge, Huber, ICIR) ensemble -> z-scored score at ``t``."""
    taus = ts["taus"]
    t_ref = int(taus[-1])
    info: dict[str, float] = {}
    zs: list[np.ndarray] = []
    n_rows = 0
    for h, lab in ts["per_h"].items():
        for win in windows:
            rows = np.flatnonzero(taus >= t_ref - win)
            for beta in _fit_members(ts["x"], lab, rows, lam):
                zs.append(zscore(x_now @ beta, valid_now))
            if win == windows[0]:
                n_rows = max(n_rows, int(lab["valid"][rows].sum()))
    info["n_train"] = float(n_rows)
    if not zs or int(valid_now.sum()) < 10:
        return np.zeros(x_now.shape[0]), info
    pred = np.mean(zs, axis=0)
    # Pseudo-OOS confidence: fit on older taus, score the newest third (labels purged by horizon).
    lab = ts["per_h"][mid_h]
    ok_rows = np.flatnonzero(lab["valid"].sum(axis=1) >= 8)
    if ok_rows.size >= 12:
        n_eval = max(ok_rows.size // 3, 4)
        eval_rows = ok_rows[-n_eval:]
        fit_rows = ok_rows[taus[ok_rows] + mid_h <= taus[eval_rows[0]]]
        if fit_rows.size >= 8:
            xf, yf = stack_rows(ts["x"], lab["valid"], lab["y_rank"], fit_rows)
            if xf.shape[0] >= 150:
                beta = ridge_fit(xf, yf, lam)
                ics = [
                    rank_ic(ts["x"][r].T @ beta, lab["fwd"][r], lab["valid"][r]) for r in eval_rows
                ]
                ics = [v for v in ics if np.isfinite(v)]
                if ics:
                    info["ic_oos"] = float(np.mean(ics))
    return pred, info


# ---------------------------------------------------------------------------
# Optional GPU walk-forward artifact (NumPy inference only)
# ---------------------------------------------------------------------------

_ARTIFACT_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}


def load_walkforward_artifact(path: str) -> dict[str, Any] | None:
    """Load ``data/models/gpu_alpha_walkforward.json`` if present (cached by mtime)."""
    try:
        file = Path(path)
        if not file.is_file():
            return None
        stamp = file.stat().st_mtime
        cached = _ARTIFACT_CACHE.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        payload = json.loads(file.read_text(encoding="utf-8"))
        folds = payload.get("folds") or []
        if not folds or list(payload.get("feature_names", [])) != list(FEATURE_NAMES):
            payload = None
        else:
            payload["folds"] = sorted(folds, key=lambda fold: str(fold["valid_from"]))
        _ARTIFACT_CACHE[path] = (stamp, payload)
        return payload
    except Exception:
        return None


def _mat(value: Any) -> np.ndarray:
    return np.asarray(value, dtype=np.float64)


def _resmlp_forward(model: dict[str, Any], x: np.ndarray) -> np.ndarray:
    h = np.maximum(x @ _mat(model["w_in"]) + _mat(model["b_in"]), 0.0)
    for block in model["blocks"]:
        inner = np.maximum(h @ _mat(block["w1"]) + _mat(block["b1"]), 0.0)
        h = h + inner @ _mat(block["w2"]) + _mat(block["b2"])
    out = h @ _mat(model["w_out"]) + _mat(model["b_out"])
    return out.reshape(out.shape[0], -1)[:, 0]


def artifact_predict(
    artifact: dict[str, Any],
    as_of: date,
    x_now: np.ndarray,
    valid: np.ndarray,
) -> np.ndarray | None:
    """Z-scored mean of the seed nets in the newest fold with ``valid_from <= as_of``.

    ``x_now`` is (S, NF) rank features. Fold model ``resmlp``:
    ``h=relu(x W_in+b_in); h += relu(h W1+b1) W2+b2`` per block; ``y=h W_out+b_out``.
    """
    chosen = None
    for fold in artifact["folds"]:
        if _as_date(fold["valid_from"]) <= as_of:
            chosen = fold
    if chosen is None:
        return None
    nets = chosen.get("models") or ([chosen["model"]] if "model" in chosen else [])
    if not nets:
        return None
    return np.mean([zscore(_resmlp_forward(net, x_now), valid) for net in nets], axis=0)


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


class V5GpuMlEnsembleStrategy(CausalStrategy):
    """Purged walk-forward cross-sectional ML alpha with causal regime shield."""

    strategy_id = "strat_v5_08_gpu_ml_alpha"
    name = "V5 严格因果滚动ML截面Alpha集成"
    family = "fam_v5_gpu_ml_alpha"
    description = (
        "在流动性合格的 ETF 截面上，每个调仓日只用满足 tau+H<=t 的历史样本（H日净化隔离）"
        "训练 Ridge + Huber + ICIR 三模型集成，预测未来 H 日截面排名；"
        "叠加等权风险 ETF 指数趋势/回撤/广度闸门与滚动伪样本外 IC 置信度，"
        "弱信号或风险恶化时把仓位转入 511360 短融与 511010 国债 ETF。"
        "可选读取 RTX 4090 上训练的 PyTorch/LightGBM walk-forward 权重（按 valid_from 分折）。"
    )
    universe_id = "CN_ETF_LIQUID"
    asset_class = "CN_MULTI"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = "\n".join(
        [
            "买入-样本池：trade_date<=as_of 的非债券 ETF（宽基/行业/红利/跨境/商品），剔除停牌、ST、收盘>=涨停价*0.995，20日均成交额>=3000万。",
            "买入-特征(τ日收盘可得)：5/20/60/120日风险调整动量 R_k/(σ60√k)、20日隔夜减日内价差、60日FIP平滑度、波动比 ln(σ10/σ60)、20日下行半波动、Amihud非流动性、距60日高点、距EMA20、5日/60日相对成交量；全部在截面内转为[-0.5,0.5]均匀排名。",
            "买入-标签：y=cs_rank(P_{τ+H}/P_τ-1)，H=10；训练只使用 τ+H<=t 的样本，训练窗口取最近 train_days 个交易日、步长 train_stride。",
            "买入-模型：Ridge(排名标签) + Huber-IRLS Ridge(波动缩放标签) + ICIR线性合成，三者截面z分数等权平均；若存在 PyTorch/LightGBM walk-forward 权重文件且 valid_from<=as_of 则并入集成。",
            "买入-选股：预测 z>0 的前 top_n 只，按 1/σ60 反向波动加权，单票不超过 max_weight；已持仓且排名仍在 top_n+rank_buffer 内者保留。",
            "风控-状态闸门：风险ETF等权指数相对60日均线的趋势分、距60日高点回撤分、站上EMA20的广度分、伪样本外 RankIC 置信度，取最弱环节乘以权重缩放得到 regime∈[0,1]。",
            "风控-防御：risk 仓位=gross_cap*regime，再按目标波动率 target_vol 缩放；其余仓位转入 511360.SH/511010.SH（缺失时取流动性最高的国债/短融ETF）。",
            "卖出：5日调仓日目标权重变为0的持仓次日开盘卖出；开盘高开超过 limit_guard_pct 的买入作废。",
        ]
    )
    execution_rules = (
        "T日收盘生成目标，T+1开盘成交；每5个交易日调仓；ETF无印花税；"
        "高开超过 limit_guard_pct 不追；总权重<=gross_cap，剩余为现金；训练标签严格 tau+H<=t。"
    )
    math_derivation = (
        "P=Close*AdjFactor; r_t=P_t/P_{t-1}-1; sigma60=std_60(r); "
        "x_{i,tau,1..4}=(P_tau/P_{tau-k}-1)/(sigma60*sqrt(k)), k in {5,20,60,120}; "
        "x_5=mean_20[ln(O_t/C_{t-1})-ln(C_t/O_t)]; x_6=sign(R60)*(frac_neg-frac_pos); "
        "x_7=ln(std_10/std_60); x_8=sqrt(mean_20 min(r,0)^2); x_9=ln(1+1e9*mean_20|r|/Amt); "
        "x_10=P/max_60(P)-1; x_11=P/EMA_20-1; x_12=ln(mean_5 Vol/mean_60 Vol); "
        "X=rank_cs(x)-0.5 (uniform on [-0.5,0.5]); y_{i,tau}=rank_cs(P_{tau+H}/P_tau-1)-0.5; "
        "Training set T_t={tau: tau+H<=t} (purged embargo, Lopez de Prado 2018 ch.7); "
        "beta_ridge=(X'X/N+lambda I)^-1 X'y/N (Hoerl-Kennard 1970); "
        "Huber IRLS w_i=min(1,1.345*s/|e_i|), s=1.4826*MAD(e) (Huber 1964); "
        "IC_f(tau)=corr_cs(X_f,y), ICIR_f=mean(IC_f)/(std(IC_f)+0.35), b_icir=ICIR/sum|ICIR| (Grinold-Kahn); "
        "score_i=mean_m z(X_{i,t} beta_m); "
        "regime=min(trend,dd,breadth)*(0.6+0.4*ic_conf), trend=clip((I_t/SMA60(I)-1+0.01)/0.02,0,1), "
        "dd=clip(1-(1-I_t/max_60 I)/canary_dd,0,1); "
        "w_i=gross*regime*(1/sigma60_i)/sum(1/sigma60) scaled by min(1,target_vol/sqrt(w'Sigma w*252)); "
        "remainder -> 511360.SH/511010.SH (Moskowitz-Ooi-Pedersen 2012 TSMOM; Jegadeesh-Titman 1993; Gu-Kelly-Xiu 2020)."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "horizon": 10,
            "train_days": 240,
            "train_stride": 2,
            "ridge_lambda": 0.05,
            "top_n": 20,
            "rank_buffer": 10,
            "max_weight": 0.15,
            "gross_cap": 0.97,
            "canary_dd": 0.05,
            "breadth_floor": 0.35,
            "target_vol": 0.07,
            "min_ic": 0.0,
            "rebalance_every_n_days": 5,
            "min_train_dates": 12,
            "universe": "etf",
            "use_pretrained": True,
            "pretrained_path": DEFAULT_WEIGHTS_PATH,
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
            ~last.get_column("is_suspended").fill_null(True)
            & ~last.get_column("is_st").fill_null(True)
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
        ts = build_training_set(panel, taus, horizons, member, liq_min, t)

        now_cols = np.array([t], dtype=np.int64)
        f_now, sig_now, amt_now = compute_features(panel, now_cols)
        valid_now = (
            member
            & buyable
            & np.isfinite(sig_now[:, 0])
            & np.isfinite(f_now[:, 0, 2])
            & (amt_now[:, 0] >= liq_min)
            & np.isfinite(panel.close[:, t])
        )
        member_now = (
            member
            & np.isfinite(sig_now[:, 0])
            & np.isfinite(f_now[:, 0, 2])
            & (amt_now[:, 0] >= liq_min)
        )
        x_now = rank_transform(f_now[:, 0, :].T, member_now[None, :]).T  # (S, NF)
        if int(valid_now.sum()) < 12:
            return self._defensive_only(panel, last, names, industry, is_bond, buyable, t, "可买截面不足，持有防御袖套")

        windows = (train_days, max(train_days // 2, 20))
        pred, info = ensemble_predict(
            ts, x_now, valid_now, float(p.get("ridge_lambda", 0.05)), horizon, stride, windows
        )
        if bool(p.get("use_pretrained", True)):
            artifact = load_walkforward_artifact(str(p.get("pretrained_path", DEFAULT_WEIGHTS_PATH)))
            if artifact is not None:
                extra = artifact_predict(artifact, as_of, x_now, valid_now)
                if extra is not None:
                    pred = 0.5 * pred + 0.5 * zscore(extra, valid_now)
                    info["pretrained"] = 1.0
        pred = np.where(valid_now, pred, -np.inf)

        regime, reg = self._regime(panel, f_now[:, 0, :], member_now, t, info)
        gross = _clip(float(p.get("gross_cap", 0.97)), 0.2, 0.99)
        risk_budget = gross * regime
        picks = self._pick(pred, valid_now, panel, names, current_weights)
        weights: dict[int, float] = {}
        vol_scale = 1.0
        if picks.size > 0 and risk_budget > 0.02:
            sig = np.maximum(sig_now[picks, 0], 1e-4)
            raw = 1.0 / sig
            raw = raw / raw.sum()
            max_w = _clip(float(p.get("max_weight", 0.30)), 0.05, 1.0)
            base = np.minimum(raw * risk_budget, max_w)
            win = panel.ret[picks, t - 59 : t + 1]
            if np.isfinite(win).all() and base.sum() > 0:
                cov = np.cov(win)
                cov = np.atleast_2d(cov)
                pvol = math.sqrt(max(float(base @ cov @ base), 0.0) * TRADING_DAYS)
                tv = _clip(float(p.get("target_vol", 0.12)), 0.02, 0.6)
                if pvol > tv > 0:
                    vol_scale = tv / pvol
            base = base * vol_scale
            weights = {int(i): float(w) for i, w in zip(picks, base) if w > 1e-4}
        risk_total = sum(weights.values())
        out: list[TargetAllocation] = []
        syms = panel.symbols
        ind_names = FEATURE_NAMES
        for i, w in sorted(weights.items(), key=lambda kv: str(syms[kv[0]])):
            ind = {
                "pred_z": float(pred[i]),
                "mom20_ra": float(f_now[i, 0, 1]),
                "mom60_ra": float(f_now[i, 0, 2]),
                "sigma60": float(sig_now[i, 0]),
                "regime": float(regime),
                "vol_scale": float(vol_scale),
            }
            for key in ("ic_oos", "n_train", "pretrained"):
                if key in info and np.isfinite(info[key]):
                    ind[key] = float(info[key])
            ind[ind_names[5]] = float(f_now[i, 0, 5])
            out.append(
                TargetAllocation(
                    symbol=str(syms[i]),
                    target_weight=float(w),
                    asset_type="STOCK" if is_stock[i] else "ETF",
                    score=float(pred[i]),
                    limit_guard_pct=0.06 if is_stock[i] else 0.04,
                    indicators=ind,
                    rationale=(
                        f"滚动净化训练(tau+{horizon}<=t)集成预测z={pred[i]:.2f}，"
                        f"状态闸门{regime:.2f}、波动缩放{vol_scale:.2f}，入选前{len(picks)}"
                    ),
                )
            )
        defensive = max(gross - risk_total, 0.0)
        out.extend(self._bond_sleeve(panel, last, names, industry, is_bond, buyable, t, defensive, regime, reg))
        return out

    # -- helpers ----------------------------------------------------------

    def _pick(
        self,
        pred: np.ndarray,
        valid: np.ndarray,
        panel: Panel,
        names: np.ndarray,
        current_weights: dict[str, float] | None,
    ) -> np.ndarray:
        p = self.params
        top_n = max(int(p.get("top_n", 6)), 1)
        buffer = max(int(p.get("rank_buffer", 3)), 0)
        idx = np.flatnonzero(valid & (pred > 0.0))
        if idx.size == 0:
            return idx
        syms = panel.symbols.to_numpy()
        order = idx[np.lexsort((syms[idx], -pred[idx]))]
        held = {s for s, w in (current_weights or {}).items() if isinstance(w, (int, float)) and w > 1e-4}
        keep = [i for rank, i in enumerate(order) if str(syms[i]) in held and rank < top_n + buffer]
        chosen = keep[:top_n]
        for i in order:
            if len(chosen) >= top_n:
                break
            if int(i) not in chosen:
                chosen.append(int(i))
        return np.asarray(sorted(chosen, key=lambda i: (-pred[i], str(syms[i]))), dtype=np.int64)

    def _regime(
        self,
        panel: Panel,
        f_now: np.ndarray,
        member_now: np.ndarray,
        t: int,
        info: dict[str, float],
    ) -> tuple[float, dict[str, float]]:
        p = self.params
        rows = np.flatnonzero(member_now)
        if rows.size < 8 or t < 61:
            return 0.0, {}
        r = panel.ret[rows, t - 119 : t + 1] if t >= 119 else panel.ret[rows, 1 : t + 1]
        with np.errstate(invalid="ignore"):
            mean_ret = np.nanmean(r, axis=0)
        mean_ret = np.where(np.isfinite(mean_ret), mean_ret, 0.0)
        level = np.cumprod(1.0 + mean_ret)
        sma60 = float(level[-60:].mean())
        trend = _clip((float(level[-1]) / sma60 - 1.0 + 0.01) / 0.02, 0.0, 1.0)
        dd = 1.0 - float(level[-1]) / float(level[-60:].max())
        canary = max(float(p.get("canary_dd", 0.06)), 1e-3)
        dd_s = _clip(1.0 - dd / canary, 0.0, 1.0)
        breadth_raw = float(np.mean(f_now[rows, 10] > 0.0))
        floor = float(p.get("breadth_floor", 0.35))
        breadth = _clip((breadth_raw - floor) / 0.2, 0.0, 1.0)
        ic = info.get("ic_oos")
        min_ic = float(p.get("min_ic", 0.0))
        ic_conf = 0.5 if ic is None or not np.isfinite(ic) else _clip(0.5 + (ic - min_ic) / 0.06, 0.0, 1.0)
        regime = min(trend, dd_s, breadth) * (0.6 + 0.4 * ic_conf)
        return float(regime), {
            "trend": trend,
            "dd": dd_s,
            "breadth": breadth,
            "breadth_raw": breadth_raw,
            "ic_conf": ic_conf,
        }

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
        each = weight / len(sleeve)
        result = []
        for i in sleeve:
            result.append(
                TargetAllocation(
                    symbol=str(panel.symbols[i]),
                    target_weight=float(each),
                    asset_type="ETF",
                    score=0.0,
                    limit_guard_pct=0.01,
                    indicators={"regime": float(regime), **{k: float(v) for k, v in reg.items()}},
                    rationale=f"防御袖套：状态闸门{regime:.2f}，弱信号/风险恶化部分转入短融与国债ETF",
                )
            )
        return sorted(result, key=lambda a: a.symbol)

    def _bond_symbols(
        self,
        panel: Panel,
        names: np.ndarray,
        is_bond: np.ndarray,
        buyable: np.ndarray,
        t: int,
    ) -> list[int]:
        syms = panel.symbols.to_list()
        pos = {s: i for i, s in enumerate(syms)}
        chosen = [pos[s] for s in _PREFERRED_BONDS if s in pos and buyable[pos[s]] and np.isfinite(panel.close[pos[s], t])]
        if chosen:
            return chosen
        cands = []
        for i in np.flatnonzero(is_bond & buyable):
            label = str(names[i])
            if any(token in label for token in ("国债", "短融", "政金债")) and "科创债" not in label:
                cands.append((float(panel.amount[i, max(t - 19, 0) : t + 1].mean()), syms[i], int(i)))
        cands.sort(key=lambda row: (-row[0], row[1]))
        return [row[2] for row in cands[:2]]

    def _defensive_only(
        self,
        panel: Panel,
        last: pl.DataFrame,
        names: np.ndarray,
        industry: np.ndarray,
        is_bond: np.ndarray,
        buyable: np.ndarray,
        t: int,
        why: str,
    ) -> list[TargetAllocation]:
        gross = _clip(float(self.params.get("gross_cap", 0.97)), 0.2, 0.99)
        return self._bond_sleeve(panel, last, names, industry, is_bond, buyable, t, gross, 0.0, {})


STRATEGY_CLASS = V5GpuMlEnsembleStrategy

__all__ = [
    "FEATURE_NAMES",
    "N_FEATURES",
    "STRATEGY_CLASS",
    "Panel",
    "V5GpuMlEnsembleStrategy",
    "artifact_predict",
    "build_training_set",
    "compute_features",
    "ensemble_predict",
    "load_walkforward_artifact",
    "rank_ic",
    "rank_transform",
    "ridge_fit",
    "stack_rows",
    "zscore",
]
