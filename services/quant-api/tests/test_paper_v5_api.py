"""V5 action advisor and Tonghuashun portfolio diagnosis routes."""

from __future__ import annotations

from pathlib import Path

import fakes
import pytest
from fastapi.testclient import TestClient
from quant_api import deps, jobs, service
from quant_api.catalog import MCP_TOOL_CATALOG, MCP_TOOL_NAMES
from quant_api.main import app
from quant_core.schemas import ActionAdvisorResponse, BrokerPortfolioEvalResponse, PaperStrategySpec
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


def test_v5_catalog_lists_advisor_and_ths_tools():
    assert len(MCP_TOOL_CATALOG) == 27 and len(MCP_TOOL_NAMES) == 27
    assert MCP_TOOL_NAMES[-3:] == ["quant_action_plan", "quant_ths_import", "quant_ths_evaluate"]
    by_name = {row["name"]: row for row in MCP_TOOL_CATALOG}
    assert by_name["quant_action_plan"]["domain"] == "Q6"
    assert by_name["quant_action_plan"]["side_effect"] == "READ"
    assert by_name["quant_ths_import"]["domain"] == "Q6"
    assert by_name["quant_ths_import"]["side_effect"] == "WRITE"
    assert by_name["quant_ths_evaluate"]["domain"] == "Q6"
    assert by_name["quant_ths_evaluate"]["side_effect"] == "READ"


def test_advisor_ths_import_evaluate_and_accounts(client, monkeypatch):
    monkeypatch.setattr(
        "quant_core.strategies.registry.get_paper_strategy_specs",
        lambda qualifications=None: [(_spec(), _TinyStrategy())],
    )
    assert client.get("/api/v1/paper/holdings/evaluate").status_code == 404
    assert client.get("/api/v1/paper/holdings/profiles").json() == []

    cold = client.get("/api/v1/paper/advisor")
    assert cold.status_code == 200, cold.text
    assert cold.json()["budget_cny"] == 100_000.0
    assert cold.json()["snapshot_id"] == fakes.SNAP_ID

    start = fakes.DAYS[-4].isoformat()
    end = fakes.DAYS[-1].isoformat()
    stepped = client.post("/api/v1/paper/step", json={"start_date": start, "end_date": end, "reset": True})
    assert stepped.status_code == 200, stepped.text

    signals = client.get("/api/v1/paper/signals").json()["signals"]
    voted = next(row["symbol"] for row in signals if row["action"] != "SELL" and row["target_weight_pct"] > 0)
    other = next(sym for sym in fakes.SYMBOLS if sym != voted)
    voted_code, other_code = voted.split(".")[0], other.split(".")[0]
    holdings = (
        "证券代码\t证券名称\t股票余额\t可用余额\t成本价\t市价\t市值\t浮动盈亏\n"
        f'="{voted_code}"\t共识票\t100\t100\t10.00\t12.00\t1,200\t200\n'
        f'="{other_code}"\t重仓亏损\t20000\t18000\t500.00\t12.00\t240,000\t-9,760,000\n'
        "合计\t\t20100\t\t\t\t241,200\t-9,759,800\n"
    )
    trades = (
        "成交日期\t证券代码\t证券名称\t业务名称\t成交数量\t成交均价\t成交金额\t手续费\n"
        f"2026-02-02\t{voted_code}\t共识票\t证券买入\t100\t10\t1000\t1.5\n"
        f"2026-02-03\t{other_code}\t重仓亏损\t证券买入\t20000\t500\t10000000\t5\n"
    )
    imported = client.post(
        "/api/v1/paper/holdings/import",
        json={
            "account_label": "tonghuashun_main",
            "broker": "tonghuashun",
            "cash_cny": 8000,
            "holdings_text": holdings,
            "trades_text": trades,
            "replace_existing": True,
        },
    )
    assert imported.status_code == 200, imported.text
    body = BrokerPortfolioEvalResponse.model_validate(imported.json())
    assert body.account_label == "tonghuashun_main"
    assert body.broker == "tonghuashun"
    assert body.snapshot_id == fakes.SNAP_ID
    assert body.positions_count == 2
    assert body.trades_count == 2
    assert body.cash_cny == 8000
    assert {row.symbol for row in body.holdings} == {voted, other}
    assert 0 < body.strategy_overlap_pct < 30
    assert any("单票集中度超 25%" in flag for flag in body.risk_flags)
    assert any("HHI" in flag for flag in body.risk_flags)
    assert any("浮亏" in flag for flag in body.risk_flags)
    assert any("重合度偏低" in flag for flag in body.risk_flags)
    loser = next(row for row in body.holdings if row.symbol == other)
    assert loser.weight_pct >= 25
    assert loser.unrealized_return_pct <= -10
    voted_row = next(row for row in body.holdings if row.symbol == voted)
    assert voted_row.strategy_votes >= 1

    again = client.get("/api/v1/paper/holdings/evaluate")
    assert again.status_code == 200, again.text
    assert again.json()["positions_count"] == 2
    assert client.get("/api/v1/paper/holdings/evaluate", params={"account_label": "missing"}).status_code == 404

    accounts = client.get("/api/v1/paper/holdings/profiles")
    assert accounts.status_code == 200, accounts.text
    assert accounts.json() == [
        {
            "account_label": "tonghuashun_main",
            "broker": "tonghuashun",
            "cash_cny": 8000.0,
            "imported_at": body.imported_at,
            "bridge_status": "imported_snapshot",
            "holdings_count": 2,
            "trades_count": 2,
        }
    ]

    advisor = client.get("/api/v1/paper/advisor", params={"budget_cny": 200000, "max_items": 12})
    assert advisor.status_code == 200, advisor.text
    plan = ActionAdvisorResponse.model_validate(advisor.json())
    assert plan.budget_cny == 200000
    assert plan.snapshot_id == fakes.SNAP_ID
    assert plan.weather.regime_label in {"STRESS", "DEFENSIVE", "NEUTRAL", "RISK_ON"}
    assert plan.summary_headline
    assert plan.as_of_date <= fakes.DAYS[-1]

    direct = service.paper_advisor(budget_cny=200_000, max_items=12)
    assert isinstance(direct, ActionAdvisorResponse)
    assert direct.budget_cny == 200_000
    listed = service.QuantApiService().broker_accounts()
    assert listed[0]["account_label"] == "tonghuashun_main"
    assert listed[0]["holdings_count"] == 2
