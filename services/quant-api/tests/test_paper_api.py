"""Paper ledger routes, disk budget and free-market sync delegation."""

from __future__ import annotations

import re
from pathlib import Path

import fakes
import pytest
from fastapi.testclient import TestClient
from quant_api import deps, jobs
from quant_api.main import app
from quant_core.schemas import DiskBudgetReport, MarketSyncResult, PaperStrategySpec
from quant_core.strategies.base import CausalStrategy, TargetAllocation


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QUANT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("QUANT_DATA_ROOT", str(tmp_path / "quant-lake"))
    store = jobs.StateStore(tmp_path / "state" / "api.db")
    jobs.set_store(store)
    mgr = jobs.JobManager(store, max_workers=2)
    jobs.set_manager(mgr)
    lake = fakes.FakeLake(tmp_path)
    deps.set_overrides(lake=lake, engines=fakes.make_engines())
    yield lake
    mgr.shutdown()
    deps.reset()
    jobs.set_store(None)
    jobs.set_manager(None)


@pytest.fixture()
def client(env):
    with TestClient(app) as c:
        yield c


class _TinyStrategy(CausalStrategy):
    strategy_id = "strat_test_tiny"
    name = "Tiny"
    family = "test"
    description = "hermetic paper strategy"
    universe_id = "CSI500"
    asset_class = "CN_ETF"
    rebalance_cadence = "1D"

    def should_rebalance(self, trading_dates, idx):  # noqa: ANN001
        return True

    def generate_targets(self, bars, as_of_date, current_weights=None):  # noqa: ANN001
        symbol = bars["symbol"][0]
        return [
            TargetAllocation(
                symbol=symbol,
                target_weight=0.2,
                asset_type="ETF",
                score=1.5,
                indicators={"mom_score": 0.4},
                rationale="hermetic signal",
            )
        ]


def _spec() -> PaperStrategySpec:
    return PaperStrategySpec(
        strategy_id="strat_test_tiny",
        name="Tiny",
        family="test",
        description="hermetic paper strategy",
        universe_id="CSI500",
        asset_class="CN_ETF",
        rebalance_cadence="1D",
        start_date=fakes.DAYS[0],
    )


def test_empty_paper_surface_is_clean(client):
    dash = client.get("/api/v1/paper/dashboard")
    assert dash.status_code == 200, dash.text
    body = dash.json()
    assert body["snapshot_id"] == fakes.SNAP_ID
    assert body["strategies"] == [] and body["total_nav"] == 0.0
    assert body["total_daily_pnl"] == 0.0 and body["total_cum_pnl"] == 0.0
    assert body["overall_buy_fill_rate_pct"] == 0.0
    assert body["actionable_signals"] == [] and body["recent_orders"] == []

    missing = client.get("/api/v1/paper/strategies/missing-strategy")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"

    ranks = client.get("/api/v1/paper/rankings")
    assert ranks.status_code == 200
    assert ranks.json()["rankings"] == {} or all(v == [] for v in ranks.json()["rankings"].values())
    signals = client.get("/api/v1/paper/signals")
    assert signals.status_code == 200 and signals.json() == {"count": 0, "signals": []}
    assert client.get("/api/v1/paper/dashboard?top_n=0").status_code == 422
    assert client.get("/api/v1/paper/rankings?top_n=101").status_code == 422
    assert client.get("/api/v1/paper/signals?strategy_id=missing-strategy").status_code == 404


def test_paper_step_dashboard_and_signal_sheet(client, monkeypatch):
    monkeypatch.setattr(
        "quant_core.strategies.registry.get_paper_strategy_specs",
        lambda qualifications=None: [(_spec(), _TinyStrategy())],
    )
    start = fakes.DAYS[-4].isoformat()
    end = fakes.DAYS[-1].isoformat()
    stepped = client.post("/api/v1/paper/step", json={"start_date": start, "end_date": end, "reset": True})
    assert stepped.status_code == 200, stepped.text
    summary = stepped.json()
    assert summary["snapshot_id"] == fakes.SNAP_ID
    assert summary["reset"] is True
    assert summary["strategies"]["strat_test_tiny"]["processed"] >= 1

    dash = client.get("/api/v1/paper/dashboard?top_n=5")
    assert dash.status_code == 200, dash.text
    body = dash.json()
    assert body["total_nav"] > 0
    assert body["strategies"][0]["spec"]["strategy_id"] == "strat_test_tiny"
    assert body["snapshot_id"] == fakes.SNAP_ID

    detail = client.get("/api/v1/paper/strategies/strat_test_tiny")
    assert detail.status_code == 200, detail.text
    assert detail.json()["overview"]["nav"] > 0
    assert client.get("/api/v1/paper/strategies/nope").status_code == 404

    signals = client.get("/api/v1/paper/signals")
    assert signals.status_code == 200, signals.text
    sheet = signals.json()
    assert sheet["count"] >= 1
    row = sheet["signals"][0]
    assert row["strategy_id"] == "strat_test_tiny"
    assert row["action"] in {"BUY", "SELL", "HOLD"}
    assert "ref_close" in row and "target_weight_pct" in row
    held = client.get("/api/v1/paper/signals?action=HOLD")
    assert held.status_code == 200
    assert all(item["action"] == "HOLD" for item in held.json()["signals"])
    assert client.get("/api/v1/paper/signals?action=nope").status_code == 422

    ranks = client.get("/api/v1/paper/rankings?scope=all&top_n=5")
    assert ranks.status_code == 200, ranks.text
    assert ranks.json()["as_of_date"]
    assert "strategy_ranking_cum" in ranks.json()["rankings"]
    assert client.post("/api/v1/paper/step", json={"snapshot_id": "snap-x"}).status_code == 404


def test_disk_budget_and_free_market_sync(client, monkeypatch):
    report = DiskBudgetReport(
        lake_root="data/quant-lake",
        lake_size_mb=1.5,
        raw_cache_mb=0.2,
        canonical_mb=0.4,
        state_db_mb=0.1,
        snapshot_count=1,
        disk_free_gb=20.0,
        disk_total_gb=100.0,
        projected_annual_mb=30.0,
        retention_policy="retain_daily=14,retain_monthly=12",
        within_budget=True,
        recommendation="fits",
    )
    seen: dict[str, object] = {}

    def fake_budget(lake):
        seen["lake"] = lake
        return report

    def fake_sync(lake, req=None, **kwargs):
        seen["req"] = req
        return MarketSyncResult(
            status="ok",
            mode=req.mode,
            start_date=req.start_date,
            end_date=req.end_date or req.start_date,
            snapshot_id=fakes.SNAP_ID,
            reason="mocked",
            bars_added=3,
            qa_status="skipped",
        )

    monkeypatch.setattr("quant_core.lake.sync_pipeline.compute_disk_budget", fake_budget)
    monkeypatch.setattr("quant_core.lake.sync_pipeline.run_market_sync", fake_sync)

    budget = client.get("/api/v1/data/disk-budget")
    assert budget.status_code == 200, budget.text
    assert DiskBudgetReport.model_validate(budget.json()).lake_size_mb == 1.5
    assert seen["lake"] is not None

    synced = client.post(
        "/api/v1/data/sync",
        json={
            "provider": "free_market",
            "mode": "check",
            "start_date": "2024-02-01",
            "max_cn_etfs": 50,
            "include_intraday_60m": False,
        },
    )
    assert synced.status_code == 200, synced.text
    body = synced.json()
    assert body["status"] == "ok" and body["bars_added"] == 3 and body["mode"] == "check"
    req = seen["req"]
    assert req.max_cn_etfs == 50 and req.include_intraday_60m is False
    assert req.start_date.isoformat() == "2024-02-01"

    legacy = client.post("/api/v1/data/sync", json={"provider": "tushare", "mode": "check"})
    assert legacy.status_code == 200
    assert legacy.json()["provider"] == "tushare" and legacy.json()["synthetic_fallback"] is False
    assert seen["req"].max_cn_etfs == 50  # legacy provider did not call the free-market pipeline
    assert client.post("/api/v1/data/sync", json={"provider": "nope"}).status_code == 422
    assert client.post("/api/v1/data/sync", json={"provider": "free_market", "max_cn_etfs": 10}).status_code == 422


def test_paper_sources_have_no_personal_paths():
    root = Path(__file__).resolve().parents[3]
    files = [
        "services/quant-api/src/quant_api/routes.py",
        "services/quant-api/src/quant_api/service.py",
        "services/quant-api/src/quant_api/catalog.py",
        "services/quant-mcp/src/quant_mcp/server.py",
        "services/quant-mcp/src/quant_mcp/tools.py",
        "services/quant-api/tests/test_paper_api.py",
    ]
    home = "/" + "Users/"
    pats = [home, r"/home/\w+", r"\.ts\.net\b", r"sk-[A-Za-z0-9]{16,}"]
    for rel in files:
        text = (root / rel).read_text(encoding="utf-8")
        for pat in pats:
            assert not re.search(pat, text), f"{rel} matches {pat}"
