#!/usr/bin/env python3
"""Purged walk-forward trainer for ``V5R2GpuMlOrthoStrategy`` (RTX 4090 D ready, CPU fallback).

Models, all trained on the same 18 causal rank features as the strategy:
  * Ridge (beta-orthogonal rank label)
  * LightGBM (beta-orthogonal rank label)
  * compact PyTorch ``ResMLP + GRU`` (well below 1.2 GB VRAM) trained with the differentiable
    beta-orthogonal Rank-IC loss
        L = -Corr(y_hat, y_rank) + lambda_beta * Corr(y_hat, beta_60)^2 + lambda_l2 * ||theta||^2
    (Corr is the per-date cross-sectional Pearson correlation of ranks; the rank label is uniform in [-.5,.5]).

Strict purged walk-forward (``--purge 10 --embargo 2``): a fold's training sample at ``tau`` is used
only if ``tau + purge + embargo <= test_start``. Bars after ``--is-end`` (hard cap 2026-01-30,
OOS starts 2026-02-01) are never loaded. For every fold the report logs purged OOS RankIC / ICIR and the
cross-sectional beta-leakage correlation ``Corr(y_hat, beta_60)`` of each model, plus GPU name and peak VRAM.

Examples:
    python scripts/train_gpu_alpha.py --fast-smoke --out /tmp/gpu_alpha_smoke.json     # CPU sanity run
    python scripts/train_gpu_alpha.py --is-end 2026-01-30 --device cuda                # 4090 box
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "packages" / "quant-core" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from quant_core.strategies.fam_v5_gpu_ml_alpha import (  # noqa: E402
    ETF_LIQ_MIN,
    MIN_TAU,
    Panel,
    rank_transform,
    ridge_fit,
    zscore,
)
from quant_core.strategies.fam_v5_r2_gpu_ml_ortho import (  # noqa: E402
    _IDX_MOM60,
    FEATURE_NAMES,
    N_FEATURES,
    compute_features_v2,
    market_return,
    orthogonalize,
    rank_with_interactions,
)

OOS_BOUNDARY = date(2026, 2, 1)
DEFAULT_BARS = "data/research_is_202402_202601.parquet"
DEFAULT_OUT = "data/reports/gpu_alpha_eval.json"
TOP_K = 20
SEQ_LEN = 20
FEATURE_CHUNK = 48


# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------


def _torch_or_none() -> Any:
    try:
        import torch

        return torch
    except Exception:
        return None


def resolve_device(requested: str) -> tuple[Any, dict[str, Any]]:
    torch = _torch_or_none()
    info: dict[str, Any] = {"torch": None, "device": "cpu", "name": "cpu", "cuda_available": False}
    if torch is None:
        return None, info
    info["torch"] = torch.__version__
    cuda_ok = bool(torch.cuda.is_available())
    info["cuda_available"] = cuda_ok
    choice = "cuda" if requested == "auto" and cuda_ok else ("cpu" if requested == "auto" else requested)
    if choice == "cuda" and not cuda_ok:
        print("[device] CUDA requested but unavailable -> CPU", flush=True)
        choice = "cpu"
    if choice == "mps" and not (getattr(torch.backends, "mps", None) and torch.backends.mps.is_available()):
        choice = "cpu"
    info["device"] = choice
    if choice == "cuda":
        props = torch.cuda.get_device_properties(0)
        info.update(
            name=torch.cuda.get_device_name(0),
            vram_total_mb=round(props.total_memory / 1024**2, 1),
            cuda_version=torch.version.cuda,
            capability=f"{props.major}.{props.minor}",
        )
        free, total = torch.cuda.mem_get_info(0)
        info["vram_free_mb_at_start"] = round(free / 1024**2, 1)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False
    else:
        info["name"] = choice
    return torch.device(choice), info


def vram_peak_mb(torch: Any, device: Any) -> dict[str, float] | None:
    if torch is None or device is None or device.type != "cuda":
        return None
    return {
        "allocated_mb": round(torch.cuda.max_memory_allocated(device) / 1024**2, 2),
        "reserved_mb": round(torch.cuda.max_memory_reserved(device) / 1024**2, 2),
    }


# ---------------------------------------------------------------------------
# Data (IS only)
# ---------------------------------------------------------------------------


def load_bars(args: argparse.Namespace) -> pl.DataFrame:
    if args.bars:
        frame = pl.read_parquet(args.bars)
    else:
        from quant_core.lake.store import QuantLake

        frame = QuantLake(args.lake_dir).load_bars(
            universe_id=args.universe_id, start_date=args.is_start, end_date=args.is_end, snapshot_id=args.snapshot_id
        )
    frame = frame.with_columns(pl.col("trade_date").cast(pl.Date))
    frame = frame.filter((pl.col("trade_date") >= args.is_start) & (pl.col("trade_date") <= args.is_end))
    if frame.is_empty():
        raise SystemExit("no bars inside the IS window")
    if frame.get_column("trade_date").max() >= OOS_BOUNDARY:
        raise SystemExit(f"refusing to train: bars reach >= {OOS_BOUNDARY}")
    if "asset_type" not in frame.columns:
        etf = pl.col("symbol").str.contains(r"^(5\d{5}\.SH|159\d{3}\.SZ)$")
        frame = frame.with_columns(pl.when(etf).then(pl.lit("ETF")).otherwise(pl.lit("STOCK")).alias("asset_type"))
    return frame.filter(pl.col("asset_type") == "ETF")


def build_dataset(frame: pl.DataFrame, horizon: int) -> dict[str, Any]:
    """Rank features x (K,NF,S), beta-orthogonal label, raw forward returns for every tau >= MIN_TAU."""
    panel = Panel(frame.select("symbol", "trade_date", "open", "close", "adj_factor", "volume_shares", "amount_ccy"))
    last = frame.filter(pl.col("trade_date") == panel.dates[-1]).sort("symbol")
    pos = panel.symbols.search_sorted(last.get_column("symbol")).to_numpy()
    names = last.get_column("name").fill_null("").to_list() if "name" in last.columns else [""] * last.height
    ind = last.get_column("industry_l1").fill_null("").to_list() if "industry_l1" in last.columns else [""] * last.height
    member = np.zeros(panel.n_s, dtype=bool)
    member[pos] = np.asarray([not (i == "ETF_BOND" or "债" in n or "短融" in n) for i, n in zip(ind, names)])
    mkt = market_return(panel, member)
    taus = np.arange(MIN_TAU, panel.n_t, dtype=np.int64)
    chunks = [taus[i : i + FEATURE_CHUNK] for i in range(0, taus.size, FEATURE_CHUNK)]
    xs, bases, betas, sigs = [], [], [], []
    for cols in chunks:
        feats, sig60, amt20, beta = compute_features_v2(panel, cols, mkt)
        base = (
            member[:, None]
            & np.isfinite(sig60)
            & np.isfinite(feats[:, :, _IDX_MOM60])
            & np.isfinite(beta)
            & (amt20 >= ETF_LIQ_MIN)
            & np.isfinite(panel.close[:, cols])
        )
        xs.append(rank_with_interactions(feats, base))
        bases.append(base)
        betas.append(beta)
        sigs.append(sig60)
    x = np.concatenate(xs, axis=0)  # (K, NF, S)
    base = np.concatenate(bases, axis=1).T  # (K, S)
    beta = np.concatenate(betas, axis=1).T
    end = np.minimum(taus + horizon, panel.n_t - 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        fwd = (panel.close[:, end] / panel.close[:, taus] - 1.0).T
    ok = base & np.isfinite(fwd) & ((taus + horizon) <= panel.n_t - 1)[:, None]
    y_rank = rank_transform(fwd, ok)
    beta_rank = rank_transform(beta, base)
    y_orth = orthogonalize(y_rank, beta_rank, ok, 1.0)
    beta_z = np.stack([zscore(np.where(base[k], beta[k], 0.0), base[k]) for k in range(base.shape[0])])
    return {
        "panel": panel, "taus": taus, "x": x, "valid": ok, "base": base, "fwd": fwd,
        "y_rank": y_rank, "y_orth": y_orth, "beta": beta, "beta_z": beta_z, "beta_rank": beta_rank, "horizon": horizon,
    }


def make_folds(ds: dict[str, Any], purge: int, embargo: int, n_folds: int, test_days: int, min_train: int) -> list[dict[str, Any]]:
    taus, valid = ds["taus"], ds["valid"]
    usable = np.flatnonzero(valid.sum(axis=1) >= 8)
    if usable.size < min_train + test_days:
        raise SystemExit("not enough labelled cross-sections for walk-forward folds")
    last_row = int(usable[-1])
    folds: list[dict[str, Any]] = []
    for k in range(n_folds):
        end = last_row - (n_folds - 1 - k) * test_days
        start = end - test_days + 1
        train = np.flatnonzero(taus + purge + embargo <= taus[start])
        train = train[valid[train].sum(axis=1) >= 8]
        test = np.arange(start, end + 1)
        test = test[valid[test].sum(axis=1) >= 8]
        if train.size >= min_train and test.size:
            folds.append({"fold": len(folds), "train": train, "test": test})
    if not folds:
        raise SystemExit("no purged walk-forward fold satisfied --min-train-days")
    return folds


# ---------------------------------------------------------------------------
# Torch model: ResMLP (current rank features) + GRU (last SEQ_LEN days of rank features)
# ---------------------------------------------------------------------------


def build_net(torch: Any, hidden: int, blocks: int, gru_hidden: int, dropout: float) -> Any:
    nn = torch.nn

    class Block(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.norm = nn.LayerNorm(hidden)
            self.fc1 = nn.Linear(hidden, hidden)
            self.fc2 = nn.Linear(hidden, hidden)
            self.drop = nn.Dropout(dropout)

        def forward(self, h: Any) -> Any:
            return h + self.fc2(self.drop(torch.relu(self.fc1(self.norm(h)))))

    class ResMlpGru(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.inp = nn.Linear(N_FEATURES, hidden)
            self.blocks = nn.ModuleList([Block() for _ in range(blocks)])
            self.gru = nn.GRU(N_FEATURES, gru_hidden, batch_first=True)
            self.head = nn.Sequential(nn.Linear(hidden + gru_hidden, hidden), nn.GELU(), nn.Linear(hidden, 1))

        def forward(self, seq: Any) -> Any:  # seq: (B, S, L, NF) -> (B, S)
            b, s, length, nf = seq.shape
            h = torch.relu(self.inp(seq[:, :, -1, :]))
            for block in self.blocks:
                h = block(h)
            _, g = self.gru(seq.reshape(b * s, length, nf))
            z = torch.cat([h, g[-1].reshape(b, s, -1)], dim=-1)
            return self.head(z).squeeze(-1)

    return ResMlpGru()


def gather_seq(xt: Any, idx: Any, torch: Any) -> Any:
    """(K,S,NF) tensor + date indices (B,) -> (B,S,L,NF) causal windows ending at each date."""
    offs = torch.arange(SEQ_LEN - 1, -1, -1, device=idx.device)
    rows = (idx[:, None] - offs[None, :]).clamp(min=0)  # (B, L)
    return xt[rows].permute(0, 2, 1, 3)


def beta_orth_rank_ic_loss(torch: Any, pred: Any, y: Any, beta: Any, mask: Any, lam_beta: float) -> tuple[Any, Any, Any]:
    """-mean_d Corr(y_hat,y_rank) + lam_beta*mean_d Corr(y_hat,beta_60)^2 (L2 term is added by the caller)."""
    m = mask.float()
    n = m.sum(dim=1, keepdim=True).clamp(min=2.0)

    def centred(v: Any) -> Any:
        return (v - (v * m).sum(dim=1, keepdim=True) / n) * m

    def corr(a: Any, b: Any) -> Any:
        return (a * b).sum(dim=1) / (a.norm(dim=1) * b.norm(dim=1) + 1e-8)

    pc = centred(pred)
    ic = corr(pc, centred(y))
    leak = corr(pc, centred(beta))
    return -ic.mean() + lam_beta * (leak**2).mean(), ic, leak


def train_net(torch: Any, device: Any, ds: dict[str, Any], tensors: dict[str, Any], fit: np.ndarray, val: np.ndarray,
              args: argparse.Namespace, seed: int) -> tuple[Any, dict[str, Any]]:
    torch.manual_seed(seed)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(seed)
    net = build_net(torch, args.hidden, args.blocks, args.gru_hidden, args.dropout).to(device)
    params = [p for n, p in net.named_parameters() if p.dim() > 1]
    opt = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=0.0)
    xt, y, mask, beta = tensors["xt"], tensors["y"], tensors["mask"], tensors["beta"]
    fit_t = torch.as_tensor(fit, device=device)
    val_t = torch.as_tensor(val, device=device)
    best, best_state, stale, epoch = 1e9, None, 0, 0
    for epoch in range(args.epochs):
        net.train()
        perm = fit_t[torch.randperm(fit_t.numel(), device=device)]
        for lo in range(0, perm.numel(), args.batch_dates):
            idx = perm[lo : lo + args.batch_dates]
            loss, _, _ = beta_orth_rank_ic_loss(torch, net(gather_seq(xt, idx, torch)), y[idx], beta[idx], mask[idx], args.lambda_beta)
            loss = loss + args.lambda_l2 * sum((p**2).sum() for p in params)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
        net.eval()
        with torch.no_grad():
            vloss, vic, vleak = beta_orth_rank_ic_loss(torch, net(gather_seq(xt, val_t, torch)), y[val_t], beta[val_t], mask[val_t], args.lambda_beta)
        score = float(vloss.item())
        if score < best - 1e-5:
            best, stale = score, 0
            best_state = {k: v.detach().clone() for k, v in net.state_dict().items()}
        else:
            stale += 1
            if stale >= args.patience:
                break
    if best_state is not None:
        net.load_state_dict(best_state)
    net.eval()
    return net, {"val_loss": best, "val_ic": float(vic.mean().item()), "val_beta_corr": float(vleak.mean().item()), "epochs_run": epoch + 1}


def net_predict(torch: Any, nets: list[Any], tensors: dict[str, Any], rows: np.ndarray, device: Any) -> np.ndarray:
    idx = torch.as_tensor(rows, device=device)
    with torch.no_grad():
        out = [n(gather_seq(tensors["xt"], idx, torch)).detach().cpu().numpy() for n in nets]
    return np.mean(out, axis=0)


# ---------------------------------------------------------------------------
# Tabular models + evaluation
# ---------------------------------------------------------------------------


def stack_rows(ds: dict[str, Any], rows: np.ndarray, label: str) -> tuple[np.ndarray, np.ndarray]:
    xs = np.transpose(ds["x"][rows], (0, 2, 1))
    mask = ds["valid"][rows]
    return xs[mask], ds[label][rows][mask]


def fit_lightgbm(ds: dict[str, Any], rows: np.ndarray, args: argparse.Namespace, seed: int) -> Any | None:
    try:
        import lightgbm as lgb
    except Exception:
        return None
    warnings.filterwarnings("ignore", message="X does not have valid feature names")
    x, y = stack_rows(ds, rows, "y_orth")
    model = lgb.LGBMRegressor(
        n_estimators=args.lgb_trees, learning_rate=0.03, num_leaves=15, min_child_samples=80, subsample=0.8,
        subsample_freq=1, colsample_bytree=0.8, reg_lambda=5.0, random_state=seed, deterministic=True,
        force_row_wise=True, verbose=-1, n_jobs=args.n_jobs,
    )
    model.fit(x, y)
    return model


def _pearson(a: np.ndarray, b: np.ndarray) -> float:
    if a.size < 8 or a.std() < 1e-12 or b.std() < 1e-12:
        return float("nan")
    return float(np.corrcoef(a, b)[0, 1])


def eval_scores(ds: dict[str, Any], rows: np.ndarray, scores: np.ndarray) -> dict[str, float]:
    """Per-date RankIC vs raw forward return, orthogonal-alpha IC, beta leakage and top-K spread."""
    ics, ric, leaks, spreads = [], [], [], []
    for i, r in enumerate(rows):
        v = ds["valid"][r]
        if v.sum() < 8:
            continue
        pr = rank_transform(scores[i], v)[v]
        ics.append(_pearson(pr, rank_transform(ds["fwd"][r], v)[v]))
        ric.append(_pearson(pr, ds["y_orth"][r][v]))
        leaks.append(_pearson(scores[i][v], ds["beta"][r][v]))
        idx = np.flatnonzero(v)
        if idx.size >= TOP_K * 2:
            top = idx[np.argsort(-scores[i][idx], kind="stable")[:TOP_K]]
            spreads.append(float(ds["fwd"][r][top].mean() - ds["fwd"][r][idx].mean()))
    a, b, c = (np.asarray([x for x in arr if np.isfinite(x)]) for arr in (ics, ric, leaks))
    if a.size == 0:
        return {"rank_ic": float("nan"), "icir": float("nan"), "hit": float("nan"), "ortho_ic": float("nan"),
                "beta_corr": float("nan"), "beta_corr_abs": float("nan"), "top_spread_pct": float("nan"), "n_dates": 0}
    return {
        "rank_ic": float(a.mean()),
        "icir": float(a.mean() / (a.std(ddof=1) + 1e-9)) if a.size > 1 else float("nan"),
        "hit": float((a > 0).mean()),
        "ortho_ic": float(b.mean()) if b.size else float("nan"),
        "beta_corr": float(c.mean()) if c.size else float("nan"),
        "beta_corr_abs": float(np.abs(c).mean()) if c.size else float("nan"),
        "top_spread_pct": float(np.mean(spreads) * 100.0) if spreads else float("nan"),
        "n_dates": int(a.size),
    }


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return v if np.isfinite(v) else None
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Beta-orthogonal purged walk-forward GPU trainer (V5-R2)")
    p.add_argument("--bars", default=DEFAULT_BARS, help="research parquet; '' reads QuantLake instead")
    p.add_argument("--lake-dir", default="data/quant-lake")
    p.add_argument("--snapshot-id", default=None)
    p.add_argument("--universe-id", default="CN_ETF_LIQUID")
    p.add_argument("--is-start", type=date.fromisoformat, default=date(2024, 2, 1))
    p.add_argument("--is-end", type=date.fromisoformat, default=date(2026, 1, 30))
    p.add_argument("--horizon", type=int, default=10)
    p.add_argument("--purge", type=int, default=10)
    p.add_argument("--embargo", type=int, default=2)
    p.add_argument("--n-folds", type=int, default=6)
    p.add_argument("--test-days", type=int, default=40)
    p.add_argument("--min-train-days", type=int, default=100)
    p.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu", "mps"])
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--hidden", type=int, default=96)
    p.add_argument("--blocks", type=int, default=2)
    p.add_argument("--gru-hidden", type=int, default=32)
    p.add_argument("--dropout", type=float, default=0.1)
    p.add_argument("--lr", type=float, default=2e-3)
    p.add_argument("--lambda-beta", type=float, default=2.0, help="weight of Corr(y_hat, beta_60)^2")
    p.add_argument("--lambda-l2", type=float, default=1e-4, help="weight of ||theta||^2")
    p.add_argument("--epochs", type=int, default=80)
    p.add_argument("--patience", type=int, default=10)
    p.add_argument("--batch-dates", type=int, default=16)
    p.add_argument("--ridge-lambda", type=float, default=0.5)
    p.add_argument("--lgb-trees", type=int, default=300)
    p.add_argument("--n-jobs", type=int, default=4)
    p.add_argument("--no-lightgbm", action="store_true")
    p.add_argument("--no-mlp", action="store_true")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--fast-smoke", action="store_true", help="tiny CPU-friendly run: 2 folds, 1 seed, few epochs/trees")
    p.add_argument("--out", default=DEFAULT_OUT)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.is_end >= OOS_BOUNDARY:
        raise SystemExit(f"--is-end {args.is_end} must be < {OOS_BOUNDARY}; 2026-02+ is OOS and never used")
    if args.fast_smoke:
        args.n_folds, args.test_days, args.seeds, args.epochs, args.patience = 2, 20, 1, 3, 2
        args.hidden, args.gru_hidden, args.lgb_trees, args.min_train_days = 32, 16, 40, 60
    if args.purge < args.horizon:
        raise SystemExit("--purge must be >= --horizon so that training labels never overlap the test window")
    t_start = time.time()
    torch = _torch_or_none()
    device, dev_info = (None, {"device": "cpu", "name": "cpu"})
    if not args.no_mlp:
        device, dev_info = resolve_device(args.device)
        if torch is None:
            print("[device] torch missing -> MLP+GRU skipped, Ridge/LightGBM only", flush=True)
    print(f"[device] {dev_info}", flush=True)
    use_net = torch is not None and device is not None and not args.no_mlp
    if use_net and device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)

    frame = load_bars(args)
    ds = build_dataset(frame, args.horizon)
    panel, taus = ds["panel"], ds["taus"]
    print(f"[data] rows={frame.height} symbols={panel.n_s} dates={panel.n_t} {panel.dates[0]}..{panel.dates[-1]} "
          f"liquid-names/date={ds['valid'].sum(axis=1).mean():.0f} features={N_FEATURES}", flush=True)
    folds = make_folds(ds, args.purge, args.embargo, args.n_folds, args.test_days, args.min_train_days)

    tensors: dict[str, Any] = {}
    if use_net:
        f32 = lambda a: torch.as_tensor(np.ascontiguousarray(a, dtype=np.float32), device=device)  # noqa: E731
        tensors = {
            "xt": f32(np.transpose(ds["x"], (0, 2, 1))),  # (K, S, NF)
            "y": f32(ds["y_rank"]),
            "beta": f32(ds["beta_z"]),
            "mask": torch.as_tensor(ds["valid"], device=device),
        }

    fold_reports: list[dict[str, Any]] = []
    pooled: dict[str, list[float]] = {}
    pooled_leak: dict[str, list[float]] = {}
    for fold in folds:
        t0 = time.time()
        tr, te = fold["train"], fold["test"]
        test_start = int(taus[te[0]])
        purge_ok = bool(int(taus[tr].max()) + args.purge + args.embargo <= test_start)
        assert purge_ok, "purged embargo violated: tau + purge + embargo must be <= test_start"
        x_te = np.transpose(ds["x"][te], (0, 2, 1))  # (k, S, NF)
        scores: dict[str, np.ndarray] = {}
        xtr, ytr = stack_rows(ds, tr, "y_orth")
        scores["ridge"] = x_te @ ridge_fit(xtr, ytr, args.ridge_lambda)
        if not args.no_lightgbm:
            gbm = fit_lightgbm(ds, tr, args, args.seed + fold["fold"])
            if gbm is not None:
                scores["lightgbm"] = np.stack([gbm.predict(x_te[i]) for i in range(x_te.shape[0])])
        model_info: dict[str, Any] = {}
        if use_net:
            n_val = max(int(tr.size * 0.15), 4)
            val_rows = tr[-n_val:]
            fit_rows = tr[taus[tr] + args.purge + args.embargo <= taus[val_rows[0]]]
            nets = []
            for s in range(args.seeds):
                net, meta = train_net(torch, device, ds, tensors, fit_rows, val_rows, args, args.seed + 100 * fold["fold"] + s)
                nets.append(net)
                model_info[f"net_seed{s}"] = meta
            scores["resmlp_gru"] = net_predict(torch, nets, tensors, te, device)
        valid_te = ds["valid"][te]
        zs = {k: np.stack([zscore(v[i], valid_te[i]) for i in range(v.shape[0])]) for k, v in scores.items()}
        blend = np.mean(list(zs.values()), axis=0)
        beta_rank_te = ds["beta_rank"][te]
        scores["ensemble"] = blend
        scores["ensemble_ortho"] = np.stack(
            [zscore(orthogonalize(blend[i], beta_rank_te[i], valid_te[i], 1.0), valid_te[i]) for i in range(blend.shape[0])]
        )
        metrics = {name: eval_scores(ds, te, sc) for name, sc in scores.items()}
        for name, sc in scores.items():
            for i, r in enumerate(te):
                v = ds["valid"][r]
                if v.sum() >= 8:
                    ic = _pearson(rank_transform(sc[i], v)[v], rank_transform(ds["fwd"][r], v)[v])
                    lk = _pearson(sc[i][v], ds["beta"][r][v])
                    if np.isfinite(ic):
                        pooled.setdefault(name, []).append(ic)
                    if np.isfinite(lk):
                        pooled_leak.setdefault(name, []).append(lk)
        rep = {
            "fold": fold["fold"],
            "train_range": [str(panel.dates[int(taus[tr].min())]), str(panel.dates[int(taus[tr].max())])],
            "test_range": [str(panel.dates[int(taus[te[0]])]), str(panel.dates[int(taus[te[-1]])])],
            "n_train_dates": int(tr.size),
            "n_train_samples": int(xtr.shape[0]),
            "purge_check": {"max_train_tau_plus_purge_plus_embargo": int(taus[tr].max()) + args.purge + args.embargo,
                            "test_start": test_start, "ok": purge_ok},
            "metrics": metrics,
            "models": model_info,
            "seconds": round(time.time() - t0, 2),
            "vram_peak_mb": vram_peak_mb(torch, device),
        }
        fold_reports.append(rep)
        line = " ".join(f"{k}={v['rank_ic']:+.3f}/b{v['beta_corr']:+.2f}" for k, v in metrics.items())
        print(f"[fold {fold['fold']}] test {rep['test_range'][0]}..{rep['test_range'][1]} OOS RankIC/beta_corr {line} "
              f"({rep['seconds']}s, vram={rep['vram_peak_mb']})", flush=True)

    summary = {}
    for name, vals in pooled.items():
        a = np.asarray(vals)
        lk = np.asarray(pooled_leak.get(name, [np.nan]))
        summary[name] = {
            "rank_ic": float(a.mean()),
            "icir": float(a.mean() / (a.std(ddof=1) + 1e-9)),
            "hit": float((a > 0).mean()),
            "beta_corr": float(np.nanmean(lk)),
            "beta_corr_abs": float(np.nanmean(np.abs(lk))),
            "n_dates": int(a.size),
        }
    report = {
        "created_at": datetime.now(UTC).isoformat(),
        "strategy_id": "strat_v5_r2_gpu_ml_ortho",
        "oos_policy": "bars with trade_date >= 2026-02-01 are never loaded; train tau needs tau+purge+embargo<=test_start",
        "device": dev_info,
        "gpu_name": dev_info.get("name") if dev_info.get("device") == "cuda" else None,
        "vram_peak_mb": vram_peak_mb(torch, device),
        "loss": "L = -Corr(y_hat, y_rank) + lambda_beta*Corr(y_hat, beta_60)^2 + lambda_l2*||theta||^2",
        "config": {k: str(v) if isinstance(v, (date, Path)) else v for k, v in vars(args).items()},
        "data": {"rows": frame.height, "n_symbols": panel.n_s, "n_dates": panel.n_t, "first_date": str(panel.dates[0]),
                 "last_date": str(panel.dates[-1]), "features": list(FEATURE_NAMES)},
        "folds": fold_reports,
        "summary_oos": summary,
        "elapsed_seconds": round(time.time() - t_start, 2),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(_jsonable(report), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[done] {out} summary={json.dumps(_jsonable(summary), ensure_ascii=False)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
