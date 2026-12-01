"""Canonical Pydantic v2 domain, API, and MCP contracts for Pro-Quant V2.0.

All workers (quant-lake, quant-engines, quant-api-mcp) MUST import and reuse
these shared schemas so every service, test, and frontend endpoint aligns 100%.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Market(str, Enum):
    CN_A = "CN_A"
    US_EQ = "US_EQ"


class BoardType(str, Enum):
    MAIN = "MAIN"
    CHINEXT = "CHINEXT"
    STAR = "STAR"
    BSE = "BSE"
    ETF = "ETF"
    ETF_20 = "ETF_20"
    NASDAQ = "NASDAQ"
    NYSE = "NYSE"


class AvailabilityMode(str, Enum):
    STRICT_PUBLIC = "strict_public"
    RECORDED_REPLAY = "recorded_replay"


class BacktestEngineMode(str, Enum):
    SCREENING = "screening"
    EVENT = "event"


class GateVerdict(str, Enum):
    PASS = "pass"
    REJECT = "reject"
    INCONCLUSIVE = "inconclusive"


class OptObjective(str, Enum):
    MEAN_VARIANCE = "mean_variance"
    MIN_VAR = "min_var"
    MAX_SHARPE = "max_sharpe"
    RISK_PARITY = "risk_parity"


class QualityState(str, Enum):
    OBSERVED = "observed"
    RECONSTRUCTED = "reconstructed"
    STALE = "stale"
    UNKNOWN = "unknown"


class McpErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    DATA_STALE = "DATA_STALE"
    FORBIDDEN = "FORBIDDEN"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    INFEASIBLE = "INFEASIBLE"
    NOT_FOUND = "NOT_FOUND"
    TIMEOUT = "TIMEOUT"
    PROOF_FAILED = "PROOF_FAILED"
    DUPLICATE_TOMBSTONE = "DUPLICATE_TOMBSTONE"
    CLUSTER_UNAVAILABLE = "CLUSTER_UNAVAILABLE"


INSTITUTIONAL_GATES: dict[str, float] = {
    "rank_ic_min": 0.03,
    "icir_ann_min": 1.50,
    "nw_t_stat_min": 3.00,
    "daily_turnover_max": 0.15,
    "max_corr_library": 0.70,
    "monotonicity_min": 0.90,
    "min_coverage": 0.80,
    "cpcv_pbo_max": 0.25,
    "dsr_min": 0.95,
    "oos_is_ratio_min": 0.50,
    "bh_fdr_q_max": 0.05,
    "spa_p_max": 0.05,
    "param_cliff_drop_max": 0.30,
    "prefix_invariance_tol": 1e-10,
    "closure_error_bp_max": 1.0,
    "barra_style_hard_limit": 0.50,
    "single_dim_dominance_max": 0.60,
}


# ---------------------------------------------------------------------------
# Q1 · PIT Data Lake & QA Sentinel Entities
# ---------------------------------------------------------------------------


class InstrumentLifecycle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listing_id: str
    issuer_id: str
    symbol: str
    name: str
    market: Market
    board: BoardType
    exchange: str
    list_date: date
    delist_date: date | None = None
    is_st: bool = False
    st_intervals: list[tuple[date, date | None]] = Field(default_factory=list)
    currency: str = "CNY"


class MarketBarRaw(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listing_id: str
    symbol: str
    market: Market
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    pre_close: Decimal
    vwap: Decimal
    volume_shares: int
    amount_ccy: Decimal
    adj_factor: Decimal
    up_limit: Decimal | None = None
    down_limit: Decimal | None = None
    is_suspended: bool = False
    is_st: bool = False
    float_market_cap: Decimal
    free_float_market_cap: Decimal | None = None
    source_id: str
    available_at: datetime
    quality_state: QualityState = QualityState.OBSERVED


class CorpAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str
    listing_id: str
    symbol: str
    ex_date: date
    record_date: date
    pay_date: date
    cash_dividend_per_share: Decimal = Decimal(0)
    split_ratio: Decimal = Decimal(1)  # e.g., 2.0 for 2-for-1 split
    bonus_share_ratio: Decimal = Decimal(0)  # e.g., 0.5 for 10送5
    announced_at: datetime
    source_id: str


class PitFinancialFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact_id: str
    issuer_id: str
    symbol: str
    market: Market
    metric_code: str  # revenue, net_profit_deducted, roe_ttm, ocf, equity, total_debt, eps
    report_period_end: date
    ann_date: date
    published_at: datetime
    first_seen_at: datetime
    revision_seq: int = 1
    is_restated: bool = False
    is_withdrawn: bool = False
    value: Decimal
    currency: str = "CNY"
    source_id: str
    quality_state: QualityState = QualityState.OBSERVED


class UniverseMember(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_id: str  # CSI300, CSI500, CSI1000, CN_ALL, SP500_SAMPLE
    as_of_date: date
    listing_id: str
    symbol: str
    weight: float | None = None
    weight_quality: Literal["official", "estimated", "partial", "missing"] = "official"
    effective_from: date
    effective_to: date | None = None


class IndustryMembership(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listing_id: str
    symbol: str
    taxonomy: str = "SW2021"
    l1_code: str
    l1_name: str
    valid_from: date
    valid_to: date | None = None


class QualityCheckItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_id: str
    name: str
    status: Literal["pass", "warn", "fail"]
    detail: str
    affected_count: int = 0
    sample_symbols: list[str] = Field(default_factory=list)


class DatasetSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    as_of: datetime
    markets: list[Market]
    created_at: datetime
    manifest_sha256: str
    table_counts: dict[str, int]
    qa_status: Literal["pass", "warn", "fail"]
    delisted_count: int = 0
    source_provenance: list[str] = Field(default_factory=list)


class DatasetTableStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset: str
    freq: str
    primary_source: str
    backup_source: str
    coverage_pct: float
    latest_date: str
    pit_status: Literal["pass", "warn", "fail"]
    row_count: int
    disk_mb: float


class DataHealthReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    as_of: datetime
    overall_status: Literal["pass", "warn", "fail"]
    freshness_sec: int
    coverage_pct: float
    stale_datasets: list[str] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    checks: list[QualityCheckItem]
    datasets: list[DatasetTableStatus]
    fact_fingerprint: str


# ---------------------------------------------------------------------------
# Q2 · Alpha Factor Lab & Cross-Sectional Diagnostics
# ---------------------------------------------------------------------------


class PreprocessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    winsorize_mad: bool = True
    mad_k: float = 3.5
    neutralize_industry: bool = True
    neutralize_size: bool = True
    orthogonalize_barra: bool = True
    filter_limit_st: bool = True
    min_coverage: float = 0.80
    standardize: Literal["zscore", "rank"] = "zscore"


class FactorEvalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str = "alpha_vp_corr_20d"
    expression: str | None = None
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    horizons: list[int] = Field(default_factory=lambda: [1, 5, 10, 20])
    preprocess: PreprocessConfig = Field(default_factory=PreprocessConfig)


class FactorEvalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str
    expression: str
    universe_id: str
    snapshot_id: str
    ast_safe: bool
    ast_warnings: list[str] = Field(default_factory=list)
    rank_ic_mean: float
    ic_std: float
    icir_ann: float
    nw_t_stat: float
    ic_win_rate: float
    long_short_ann: float
    top_excess_ann: float
    daily_turnover_oneway: float
    half_life_days: float
    monotonicity_spearman: float
    max_corr_in_library: float
    max_corr_peer: str
    coverage_pct: float
    admission_passed: bool
    gate_checks: list[dict[str, Any]]
    residual_exposures: dict[str, float]
    dates: list[str]
    decile_navs: dict[str, list[float]]  # Q1..Q10 + LS + BENCH
    decile_ann_returns: list[float]  # len 10
    rolling_60d_ic: list[float]
    cum_ic: list[float]
    ic_decay: dict[str, float]  # "1D", "3D", "5D", "10D", "20D", "60D"
    industry_ic: dict[str, float]
    corr_matrix_labels: list[str]
    corr_matrix_values: list[list[float]]
    artifact_uri: str | None = None
    # V3.0 additive statistical & formal verification fields (optional for V2 compatibility)
    rank_ic_ci95: list[float] | None = None
    icir_ci95: list[float] | None = None
    long_short_ci95: list[float] | None = None
    bootstrap_b: int = 0
    prefix_invariance_passed: bool | None = None
    max_prefix_drift: float | None = None
    dimension_slices: list[dict[str, Any]] = Field(default_factory=list)


class FactorCorrRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_ids: list[str]
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    method: Literal["spearman", "pearson"] = "spearman"


class FactorCorrResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_id: str
    snapshot_id: str
    method: str
    labels: list[str]
    matrix: list[list[float]]
    high_corr_pairs: list[dict[str, Any]]
    max_abs_corr: float


class FactorHypothesisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str
    hypothesis: str
    expression: str
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    idempotency_key: str | None = None


class FactorHypothesisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str
    factor_id: str
    expr_hash: str
    ast_safe: bool
    duplicate: bool = False
    status: Literal["pending_approval", "queued", "evaluated", "rejected"]
    trial_id: str
    rejection_reason: str | None = None


# ---------------------------------------------------------------------------
# Q3 · Multi-Factor Models & CPCV/DSR Overfitting Gate
# ---------------------------------------------------------------------------


class ExperimentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    family_id: str
    name: str
    model_type: str
    feature_summary: str
    universe_id: str
    snapshot_id: str
    trial_count_m: int
    is_sharpe: float
    oos_sharpe: float
    oos_is_ratio: float
    cpcv_pbo: float
    dsr: float
    oos_excess_ann: float
    verdict: GateVerdict
    status_badge: str
    created_at: datetime
    notes: str = ""


class CpcvRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    n_splits: int = 6
    k_test: int = 2
    purge_days: int = 5
    embargo_days: int = 10
    trial_count_m: int = 20
    snapshot_id: str | None = None


class CpcvResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    n_splits: int
    k_test: int
    n_combinations: int
    n_oos_paths: int
    purge_days: int
    embargo_days: int
    purge_conflicts: int
    is_sharpe: float
    oos_median_sharpe: float
    oos_is_ratio: float
    pbo: float
    dsr: float
    negative_path_count: int
    path_sharpes: list[float]
    baseline_path_sharpes: list[float]
    walk_forward_folds: list[dict[str, Any]]
    verdict: GateVerdict
    gate_details: list[dict[str, Any]]
    # V3.0 additive multiple-testing & parameter cliff fields
    fdr_q_value: float | None = None
    spa_p_value: float | None = None
    fdr_items: list[dict[str, Any]] = Field(default_factory=list)
    param_sensitivity: list[dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Q4 · Barra CNE6 Risk Model & cvxpy Portfolio Optimization
# ---------------------------------------------------------------------------


class BarraExposureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str = "EXP-0427"
    universe_id: str = "CSI500"
    snapshot_id: str | None = None


class BarraStyleExposure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor: str
    pre_opt: float
    post_opt: float
    limit: float
    breached: bool


class IndustryDeviation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    industry: str
    active_weight_pct: float
    limit_pct: float


class BarraExposureResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    universe_id: str
    snapshot_id: str
    as_of: str
    styles: list[BarraStyleExposure]
    industries: list[IndustryDeviation]
    predicted_te_pct: float
    style_risk_share: float
    industry_risk_share: float
    specific_risk_share: float
    psd_min_eigenvalue: float


class OptConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: OptObjective = OptObjective.MAX_SHARPE
    max_stock_weight: float = 0.05
    max_industry_dev: float = 0.03
    turnover_lambda: float = 0.60
    max_turnover_oneway: float = 0.35
    target_te: float = 0.05
    max_size_z: float = 0.50
    max_style_z: float = 0.50
    min_benchmark_weight_sum: float = 0.80


class PortfolioOptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str = "EXP-0427"
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    constraints: OptConstraints = Field(default_factory=OptConstraints)


class TargetWeightItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    name: str
    industry: str
    target_weight_pct: float
    bench_weight_pct: float
    active_weight_pct: float
    est_impact_bps: float
    tradable_status: Literal["OK", "T+1_LOCK", "LIMIT_CAP", "SUSPENDED"] = "OK"


class PortfolioOptResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opt_run_id: str
    experiment_id: str
    universe_id: str
    snapshot_id: str
    solver: str
    solve_status: Literal["optimal", "optimal_inaccurate", "relaxed_optimal", "infeasible"]
    solve_ms: float
    relaxation_notes: list[str] = Field(default_factory=list)
    expected_gross_excess_pct: float
    expected_cost_pct: float
    expected_net_excess_pct: float
    predicted_te_pct: float
    expected_ir: float
    oneway_turnover_pct: float
    annualized_turnover: float
    effective_n_stocks: int
    max_constraint_violation: float
    style_exposures: list[BarraStyleExposure]
    industry_deviations: list[IndustryDeviation]
    top_holdings: list[TargetWeightItem]
    cvxpy_snippet: str
    # V3.0 additive formal invariants & capacity frontier
    invariants: list[dict[str, Any]] = Field(default_factory=list)
    capacity_frontier: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Q5 · Dual-Engine A-Share Microstructure Backtest & Brinson/Barra Attribution
# ---------------------------------------------------------------------------


class MicrostructureConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enforce_t_plus_1: bool = True
    enforce_price_limits: bool = True
    enforce_suspension: bool = True
    max_pov: float = 0.05
    commission_bps: float = 2.5
    stamp_duty_sell_bps: float = 5.0  # 0.05% since 2023-08-28
    transfer_fee_bps: float = 0.1  # 0.001%
    impact_coeff_y: float = 0.45
    rebalance_freq: Literal["daily", "weekly", "monthly"] = "weekly"


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str = "EXP-0427"
    universe_id: str = "CSI500"
    engine: BacktestEngineMode = BacktestEngineMode.EVENT
    snapshot_id: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    initial_cash: float = 10_000_000.0
    microstructure: MicrostructureConfig = Field(default_factory=MicrostructureConfig)


class RejectedOrderRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trade_date: str
    symbol: str
    name: str
    side: Literal["BUY", "SELL"]
    reason: str
    loss_bps: float


class FrictionBreakdown(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gross_excess_pct: float
    commission_pct: float
    stamp_duty_pct: float
    transfer_fee_pct: float
    impact_slippage_pct: float
    limit_suspend_pct: float
    net_excess_pct: float
    total_friction_bps: float


class AttributionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    brinson_allocation_pct: float
    brinson_selection_pct: float
    brinson_interaction_pct: float
    brinson_closure_error_bp: float
    barra_style_pct: float
    barra_industry_pct: float
    barra_specific_alpha_pct: float
    barra_cost_pct: float
    barra_closure_error_bp: float
    barra_style_detail: dict[str, float]


class BacktestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    experiment_id: str
    universe_id: str
    engine: BacktestEngineMode
    snapshot_id: str
    ann_return_pct: float
    bench_ann_return_pct: float
    net_excess_ann_pct: float
    info_ratio: float
    max_drawdown_pct: float
    excess_max_drawdown_pct: float
    calmar: float
    daily_win_rate_pct: float
    profit_loss_ratio: float
    ann_turnover_pct: float
    total_fills: int
    total_rejections: int
    dates: list[str]
    strategy_nav: list[float]
    bench_nav: list[float]
    excess_nav: list[float]
    strategy_dd: list[float]
    excess_dd: list[float]
    friction: FrictionBreakdown
    recent_rejections: list[RejectedOrderRecord]
    attribution: AttributionResult
    artifact_uri: str | None = None
    # V3.0 additive formal invariants & capacity frontier
    invariants: list[dict[str, Any]] = Field(default_factory=list)
    capacity_frontier: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Q6 · Shadow Trading Drift & Factor Decay Sentinel + Authority Gate
# ---------------------------------------------------------------------------


class ShadowDriftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shadow_portfolio_id: str = "SHADOW-CSI500-MAIN"
    universe_id: str = "CSI500"
    window_days: int = 60
    snapshot_id: str | None = None


class FactorDecayItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str
    name: str
    rank_ic_60d: float
    hist_percentile: float
    crowding_index: float
    status: Literal["ACTIVE", "DEGRADING", "KILL-SWITCH"]
    note: str


class RebalanceSignalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    name: str
    side: Literal["BUY", "SELL", "HOLD"]
    delta_weight_pct: float
    est_shares: int
    risk_check: Literal["PASS", "BLOCKED"]


class AuthorityGateManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    generated_at: datetime
    snapshot_id: str
    execution_mode: Literal["READ_ONLY_SIGNAL_EXPORT_ONLY"] = "READ_ONLY_SIGNAL_EXPORT_ONLY"
    broker_connected: Literal[False] = False
    risk_passed: bool
    sha256: str
    signals: list[RebalanceSignalItem]


class ShadowDriftResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shadow_portfolio_id: str
    universe_id: str
    snapshot_id: str
    risk_state: Literal["ok", "alert", "kill", "unknown"]
    median_is_delta_bps: float
    total_is_bps: float
    fill_rate_pct: float
    dates: list[str]
    theoretical_excess_bps: list[float]
    shadow_excess_bps: list[float]
    gap_bps: list[float]
    liquidity_bps: list[float]
    limit_queue_bps: list[float]
    factor_decay: list[FactorDecayItem]
    authority_manifest: AuthorityGateManifest
    fact_fingerprint: str


# ---------------------------------------------------------------------------
# Q7 · Unified MCP Envelope & Async Job Contracts
# ---------------------------------------------------------------------------


class ArtifactRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: str
    format: Literal["parquet", "arrow", "json", "html"]
    rows: int
    sha256: str


class ProvenanceMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    as_of: str
    availability_mode: AvailabilityMode = AvailabilityMode.STRICT_PUBLIC
    coverage_pct: float = 100.0
    warnings: list[str] = Field(default_factory=list)


class McpErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: McpErrorCode
    retryable: bool = False
    message: str


class McpEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0"] = "2.0"
    request_id: str
    status: Literal["ok", "degraded", "accepted", "error"]
    snapshot_id: str | None = None
    as_of: str | None = None
    summary: dict[str, Any] | None = None
    artifact: ArtifactRef | None = None
    preview: list[dict[str, Any]] | None = None
    provenance: ProvenanceMeta | None = None
    job_id: str | None = None
    job_state: Literal["queued", "running", "completed", "failed", "cancelled"] | None = None
    error: McpErrorDetail | None = None


class AsyncJobRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    job_type: str
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    created_at: datetime
    updated_at: datetime
    snapshot_id: str
    progress_pct: int = 0
    summary: dict[str, Any] | None = None
    artifact_uri: str | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Q8 / V3.0 · Glossary SSOT, Formal Verification, Regime, Capacity & Research Ledger
# ---------------------------------------------------------------------------


class GlossaryCategory(str, Enum):
    FACTOR = "factor"
    VALIDATION = "validation"
    RISK = "risk"
    BACKTEST = "backtest"
    DATA = "data"
    SHADOW = "shadow"
    MATH = "math"


class GlossaryTerm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term_id: str
    term: str
    en_name: str
    domain: Literal["Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "MATH"]
    category: GlossaryCategory
    aliases: list[str] = Field(default_factory=list)
    short_tip: str
    formula_latex: str = ""
    formula_lines: list[str] = Field(default_factory=list)
    institutional_threshold: str = ""
    common_pitfalls: list[str] = Field(default_factory=list)
    related_terms: list[str] = Field(default_factory=list)
    bot_prompt_template: str = ""


class GlossaryListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    categories: list[str]
    terms: list[GlossaryTerm]


class InvariantCheckItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    value: str
    tolerance: str
    passed: bool
    detail: str = ""


class ProofCheckItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_id: str
    suite: Literal["T1", "T2", "T3", "T4"]
    label: str
    term_id: str = ""
    status: Literal["pass", "warn", "fail", "insufficient", "not_applicable"]
    statistic: str
    threshold: str
    error_metric: str
    reason_code: str = "OK"
    n_observed: int = 0
    detail: dict[str, Any] = Field(default_factory=dict)
    witness_keys: list[str] = Field(default_factory=list)
    evidence_uri: str | None = None


class MathDerivationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    economic_hypothesis: str
    mechanism: str = ""
    formula_latex: str = ""
    derivation_steps: list[str] = Field(default_factory=list)
    assumptions: list[dict[str, Any]] = Field(default_factory=list)
    boundary_conditions: list[str] = Field(default_factory=list)
    expected_sign: Literal["positive", "negative", "two_sided"] = "positive"
    expected_failure_regimes: list[str] = Field(default_factory=list)


class FormalVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str | None = "alpha_vp_corr_20d"
    expression: str | None = None
    experiment_id: str | None = None
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    prefix_cutoffs: list[float] = Field(default_factory=lambda: [0.45, 0.65, 0.85])
    bootstrap_b: int = 500
    trial_count_m: int = 20
    run_cpcv: bool = True
    seed: int = 42


class FormalProofResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verification_id: str
    target_id: str
    universe_id: str
    snapshot_id: str
    as_of: str
    passed: bool
    verdict: GateVerdict
    proofs_passed: int
    proofs_total: int
    max_prefix_drift: float | None = None
    bootstrap_rank_ic_ci95: list[float] | None = None
    bootstrap_p_value: float | None = None
    bh_fdr_q_value: float | None = None
    spa_p_value: float | None = None
    max_param_cliff_drop_pct: float | None = None
    blocking_failures: list[str] = Field(default_factory=list)
    checks: list[ProofCheckItem] = Field(default_factory=list)
    param_sensitivity: list[dict[str, Any]] = Field(default_factory=list)
    proof_sha256: str
    artifact_uri: str | None = None


class DimensionSliceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dim: Literal["market_regime", "volatility_regime", "market_cap_tier", "sw_industry", "barra_style"]
    bucket: str
    strategy_excess_pct: float
    baseline_return_pct: float
    alpha_vs_baseline_pct: float
    rank_ic: float | None = None
    icir: float | None = None
    win_rate_pct: float = 0.0
    n_days: int = 0
    contribution_pct: float = 0.0
    ci95: list[float] | None = None
    dominant_flag: bool = False


class DimensionBaselineRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline_id: str
    snapshot_id: str
    universe_id: str
    dimension_type: Literal["market_regime", "volatility_regime", "market_cap_tier", "sw_industry", "barra_style"]
    date_range_start: str
    date_range_end: str
    current_state: str = ""
    bucket_definitions: dict[str, Any] = Field(default_factory=dict)
    bucket_stats: list[dict[str, Any]] = Field(default_factory=list)
    baseline_sha256: str
    created_at: str


class RegimeAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str = "alpha_vp_corr_20d"
    expression: str | None = None
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    dimensions: list[str] = Field(
        default_factory=lambda: ["market_regime", "volatility_regime", "market_cap_tier", "sw_industry", "barra_style"]
    )


class RegimeAnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor_id: str
    universe_id: str
    snapshot_id: str
    regime_consistency_score: float | None = None
    single_dim_dominance_flag: bool = False
    dominant_bucket: str | None = None
    dominant_share_pct: float | None = None
    warning_summary: str | None = None
    slices: list[DimensionSliceItem] = Field(default_factory=list)
    baselines: list[DimensionBaselineRecord] = Field(default_factory=list)
    artifact_uri: str | None = None


class CapacityPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aum_cny: float
    gross_excess_pct: float
    net_excess_pct: float
    ir_ann: float
    impact_bps: float
    explicit_cost_bps: float
    pov_pct: float
    fill_rate_pct: float


class CapacityAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str = "EXP-0427"
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    aum_grid_cny: list[float] = Field(
        default_factory=lambda: [1e7, 5e7, 1e8, 5e8, 1e9, 3e9]
    )
    impact_coeff_y: float = 0.45
    max_pov: float = 0.05


class CapacityFrontierResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    universe_id: str
    snapshot_id: str
    calibration_status: Literal["uncalibrated_scenario", "calibrated"] = "uncalibrated_scenario"
    current_aum_cny: float = 1e8
    half_alpha_aum_cny: float | None = None
    breakeven_aum_cny: float | None = None
    binding_bottleneck: str = "none"
    points: list[CapacityPoint] = Field(default_factory=list)
    illiquid_names: list[dict[str, Any]] = Field(default_factory=list)
    artifact_uri: str | None = None


class DiagnosisItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    rule_id: str
    root_cause: str
    severity: Literal["critical", "major", "minor"]
    claim: str
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    guidance: list[str] = Field(default_factory=list)
    constraints_patch: dict[str, Any] | None = None
    child_study_patch: dict[str, Any] | None = None


class ClusterAdapterType(str, Enum):
    LOCAL_SUBPROCESS = "local_subprocess"
    HERDR_HC = "herdr_hc"
    SSH_RUNNER = "ssh_runner"


class ClusterWorkerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cluster_id: str
    display_name: str
    adapter: ClusterAdapterType
    host: str = "localhost"
    agent_cli: Literal["python", "claude", "cursor-agent", "codex"] = "python"
    capabilities: list[str] = Field(default_factory=list)
    max_concurrency: int = 2
    default_timeout_sec: int = 600
    max_timeout_sec: int = 1800
    workspace_root: str = "data/sandboxes"
    lake_mount_mode: Literal["read_only"] = "read_only"
    allowed_command_templates: list[str] = Field(default_factory=lambda: ["run_study_script"])
    enabled: bool = True


class ClusterNodeStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cluster_id: str
    display_name: str
    adapter: str
    agent_cli: str
    status: Literal["online", "degraded", "offline"]
    slots_busy: int = 0
    slots_total: int = 2
    queue_depth: int = 0
    capabilities: list[str] = Field(default_factory=list)
    last_heartbeat: str = ""
    detail: str = ""


StudyStatusLiteral = Literal[
    "DRAFT",
    "QUEUED",
    "DISPATCHED",
    "DEVELOPING",
    "VERIFYING",
    "DIAGNOSING",
    "COMPLETED",
    "FALSIFIED",
    "FAILED",
]
StudyVerdictLiteral = Literal["PENDING", "VERIFIED", "FALSIFIED", "INCONCLUSIVE", "ERROR"]
StudyKindLiteral = Literal["factor", "model", "portfolio_method", "execution_method"]
DispatchModeLiteral = Literal["engine_sandbox", "cluster_dev_worker", "external_publish"]


class ResearchDispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    hypothesis: str
    kind: StudyKindLiteral = "factor"
    parent_study_id: str | None = None
    family_id: str | None = None
    topic_tags: list[str] = Field(default_factory=list)
    dispatch_mode: DispatchModeLiteral = "engine_sandbox"
    target_cluster: str = "engine_sandbox"
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    factor_id: str | None = None
    expression: str | None = None
    math_derivation: MathDerivationSpec | None = None
    preprocess: PreprocessConfig = Field(default_factory=PreprocessConfig)
    constraints: OptConstraints | None = None
    dimensions: list[str] = Field(
        default_factory=lambda: ["market_regime", "volatility_regime", "market_cap_tier", "sw_industry"]
    )
    trial_count_m: int = 20
    bootstrap_b: int = 500
    allow_duplicate: bool = False
    override_rationale: str | None = None
    idempotency_key: str | None = None
    created_by: str = "quant-lead"


class PublishFindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    worker_cluster_id: str = "external-worker"
    factor_id: str | None = None
    candidate_expression: str
    universe_id: str = "CSI500"
    snapshot_id: str | None = None
    math_derivation: MathDerivationSpec | None = None
    worker_claimed_metrics: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""


class StudyEventRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    study_id: str
    seq: int
    stage: str
    event_type: str
    progress_pct: int = 0
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    actor: str = "orchestrator"
    created_at: str


class FalsifiedTombstoneRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tombstone_id: str
    study_id: str | None = None
    factor_id: str
    expression: str
    expr_hash: str
    ast_fingerprint: str
    universe_id: str
    snapshot_id: str
    failure_code: str
    failure_metrics: dict[str, Any] = Field(default_factory=dict)
    lesson_summary: str
    memory_line: str
    created_by: str = "orchestrator"
    created_at: str


class ResearchStudySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    study_id: str
    parent_study_id: str | None = None
    family_id: str
    title: str
    kind: StudyKindLiteral = "factor"
    topic_tags: list[str] = Field(default_factory=list)
    status: StudyStatusLiteral
    verdict: StudyVerdictLiteral
    stage: str = "HYPOTHESIS"
    dispatch_mode: DispatchModeLiteral = "engine_sandbox"
    target_cluster: str = "engine_sandbox"
    universe_id: str = "CSI500"
    snapshot_id: str
    job_id: str | None = None
    oos_sharpe: float | None = None
    rank_ic_mean: float | None = None
    dsr: float | None = None
    pbo: float | None = None
    net_excess_ann_pct: float | None = None
    proofs_passed: int = 0
    proofs_total: int = 0
    created_by: str = "quant-lead"
    created_at: str
    updated_at: str
    completed_at: str | None = None


class ResearchStudyDetail(ResearchStudySummary):
    hypothesis: str = ""
    factor_id: str | None = None
    expression: str | None = None
    math_derivation: MathDerivationSpec | None = None
    formal_proof: FormalProofResult | None = None
    metrics_summary: dict[str, Any] = Field(default_factory=dict)
    dimension_analysis: RegimeAnalysisResult | None = None
    capacity_frontier: CapacityFrontierResult | None = None
    diagnosis: list[DiagnosisItem] = Field(default_factory=list)
    improvement_plan: list[dict[str, Any]] = Field(default_factory=list)
    stages: list[dict[str, Any]] = Field(default_factory=list)
    events: list[StudyEventRecord] = Field(default_factory=list)
    lineage: list[ResearchStudySummary] = Field(default_factory=list)
    notes: list[dict[str, Any]] = Field(default_factory=list)
    tombstone_warnings: list[dict[str, Any]] = Field(default_factory=list)
    fact_fingerprint: str = ""
    artifact_uri: str | None = None


class ResearchDispatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    study: ResearchStudySummary
    job: AsyncJobRecord | None = None
    detail: ResearchStudyDetail | None = None
    tombstone_warnings: list[dict[str, Any]] = Field(default_factory=list)
    duplicate_blocked: bool = False


# ---------------------------------------------------------------------------
# V4.0 · Real Free Market Sync, Strategy Audit & Paper Trading Leaderboard
# ---------------------------------------------------------------------------


class DiskBudgetReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lake_root: str
    lake_size_mb: float
    raw_cache_mb: float
    canonical_mb: float
    state_db_mb: float
    snapshot_count: int
    disk_free_gb: float
    disk_total_gb: float
    projected_annual_mb: float
    retention_policy: str
    storage_tier: Literal["ubuntu1_local", "win4090_offload"] = "ubuntu1_local"
    within_budget: bool = True
    recommendation: str = ""


class MarketSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["incremental", "full", "check"] = "incremental"
    start_date: date = date(2024, 2, 1)
    end_date: date | None = None
    include_cn_stocks: bool = True
    include_cn_etfs: bool = True
    include_us_core: bool = True
    include_intraday_60m: bool = True
    max_cn_etfs: int = Field(default=200, ge=20, le=500)
    retain_daily: int = Field(default=14, ge=3, le=90)
    retain_monthly: int = Field(default=12, ge=1, le=36)


class MarketSyncResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "partial", "failed"]
    mode: Literal["incremental", "full", "check"]
    snapshot_id: str | None = None
    as_of_date: date | None = None
    start_date: date
    end_date: date
    providers_used: list[str] = Field(default_factory=list)
    cn_stock_count: int = 0
    cn_etf_count: int = 0
    us_symbol_count: int = 0
    bars_added: int = 0
    bars_total: int = 0
    intraday_60m_rows: int = 0
    pit_financial_rows: int = 0
    qa_status: Literal["pass", "warn", "fail", "skipped"] = "skipped"
    disk_mb: float = 0.0
    gc_removed_snapshots: list[str] = Field(default_factory=list)
    duration_sec: float = 0.0
    warnings: list[str] = Field(default_factory=list)
    reason: str = ""


class StrategyQualificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_id: str
    name: str
    family: str
    universe_id: str
    granularity: str = "1d"
    rebalance_cadence: str
    is_start: date
    is_end: date
    prefix_invariance_passed: bool
    prefix_max_abs_diff: float
    prefix_dates_tested: int
    buy_fill_rate_pct: float
    unbuyable_limit_up_count: int = 0
    unsellable_limit_down_count: int = 0
    is_ann_return_pct: float
    is_benchmark_ann_pct: float = 0.0
    is_excess_ann_pct: float = 0.0
    is_sharpe: float
    is_sortino: float = 0.0
    is_max_dd_pct: float
    is_calmar: float
    is_win_rate_pct: float
    is_turnover_ann: float
    cpcv_pbo: float
    dsr: float
    vwap_stress_sharpe: float
    param_perturbation_min_ratio: float
    qualified: bool
    rejection_reasons: list[str] = Field(default_factory=list)
    math_formula: str = ""
    indicator_rules: list[str] = Field(default_factory=list)


class PaperStrategySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_id: str
    name: str
    family: str
    description: str
    universe_id: str
    asset_class: Literal["CN_ETF", "CN_STOCK", "CN_MULTI", "US_EQ"]
    granularity: str = "1d"
    rebalance_cadence: str
    initial_capital: float = 1_000_000.0
    start_date: date = date(2026, 2, 2)
    params: dict[str, Any] = Field(default_factory=dict)
    indicator_summary: str = ""
    execution_rules: str = ""
    math_derivation: str = ""
    qualification: StrategyQualificationReport | None = None
    active: bool = True


class PaperPositionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_id: str
    as_of_date: date
    symbol: str
    name: str
    asset_type: Literal["ETF", "STOCK"]
    shares: int
    avg_cost: float
    close_price: float
    prev_close: float
    market_value: float
    weight_pct: float
    daily_pnl: float
    daily_return_pct: float
    unrealized_pnl: float
    unrealized_return_pct: float
    entry_date: date
    holding_days: int
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    signal_score: float = 0.0


class PaperOrderRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    strategy_id: str
    signal_date: date
    exec_date: date
    symbol: str
    name: str
    asset_type: Literal["ETF", "STOCK"]
    side: Literal["BUY", "SELL"]
    target_shares: int
    filled_shares: int
    ref_close: float
    limit_guard_price: float | None = None
    exec_price: float | None = None
    notional: float = 0.0
    commission: float = 0.0
    stamp_duty: float = 0.0
    slippage_cost: float = 0.0
    total_cost: float = 0.0
    realized_pnl: float = 0.0
    status: Literal[
        "FILLED",
        "REJECTED_LIMIT_UP",
        "DEFERRED_LIMIT_DOWN",
        "REJECTED_SUSPENDED",
        "REJECTED_LIQUIDITY",
        "REJECTED_LIMIT_GUARD",
        "SKIPPED_T1",
    ]
    reason: str = ""
    indicators: dict[str, Any] = Field(default_factory=dict)


class PaperDailyNavRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_id: str
    trade_date: date
    nav: float
    cash: float
    market_value: float
    daily_pnl: float
    daily_return_pct: float
    cum_pnl: float
    cum_return_pct: float
    benchmark_return_pct: float = 0.0
    excess_return_pct: float = 0.0
    drawdown_pct: float
    positions_count: int
    turnover_pct: float = 0.0
    trades_filled: int = 0
    trades_rejected: int = 0
    buy_fill_rate_pct: float = 100.0
    realized_pnl_cum: float = 0.0
    unrealized_pnl: float = 0.0


class PaperPnlRankingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rank: int
    scope: Literal["strategy", "position_daily", "position_cum", "symbol_daily", "symbol_cum"]
    direction: Literal["gain", "loss", "all"] = "all"
    strategy_id: str
    strategy_name: str
    symbol: str | None = None
    name: str
    asset_type: Literal["ETF", "STOCK", "STRATEGY"] = "STRATEGY"
    trade_date: date
    daily_pnl: float
    daily_return_pct: float
    cum_pnl: float
    cum_return_pct: float
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    market_value: float = 0.0
    weight_pct: float = 0.0
    sharpe: float | None = None
    max_dd_pct: float | None = None
    win_rate_pct: float | None = None
    buy_fill_rate_pct: float | None = None
    status_tag: str = "ACTIVE"


class PaperDailySignalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_id: str
    strategy_name: str
    signal_date: date
    expected_exec_date: date
    symbol: str
    name: str
    asset_type: Literal["ETF", "STOCK"]
    action: Literal["BUY", "SELL", "HOLD"]
    target_weight_pct: float
    current_weight_pct: float = 0.0
    ref_close: float
    limit_guard_price: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    expected_buyability_pct: float = 99.0
    adv_20d_mn: float = 0.0
    score: float = 0.0
    indicator_readings: dict[str, float] = Field(default_factory=dict)
    rationale: str = ""


class PaperStrategyOverview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: PaperStrategySpec
    as_of_date: date
    nav: float
    initial_capital: float
    daily_pnl: float
    daily_return_pct: float
    cum_pnl: float
    cum_return_pct: float
    ann_return_pct: float
    sharpe: float
    max_dd_pct: float
    win_rate_pct: float
    realized_pnl: float
    unrealized_pnl: float
    positions_count: int
    cash_pct: float
    buy_fill_rate_pct: float
    total_orders: int
    filled_orders: int
    rejected_orders: int
    recent_5d_return_pct: float = 0.0
    recent_20d_return_pct: float = 0.0
    rank_by_cum_pnl: int = 0
    rank_by_daily_pnl: int = 0


class PaperStrategyDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overview: PaperStrategyOverview
    nav_series: list[PaperDailyNavRecord]
    positions: list[PaperPositionRecord]
    orders: list[PaperOrderRecord]
    next_signals: list[PaperDailySignalItem]
    position_gainers: list[PaperPnlRankingItem]
    position_losers: list[PaperPnlRankingItem]


class PaperDashboardResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date
    snapshot_id: str
    sim_start_date: date
    total_initial_capital: float
    total_nav: float
    total_daily_pnl: float
    total_daily_return_pct: float
    total_cum_pnl: float
    total_cum_return_pct: float
    overall_buy_fill_rate_pct: float
    strategies: list[PaperStrategyOverview]
    strategy_ranking_daily: list[PaperPnlRankingItem]
    strategy_ranking_cum: list[PaperPnlRankingItem]
    position_daily_gainers: list[PaperPnlRankingItem]
    position_daily_losers: list[PaperPnlRankingItem]
    position_cum_gainers: list[PaperPnlRankingItem]
    position_cum_losers: list[PaperPnlRankingItem]
    actionable_signals: list[PaperDailySignalItem]
    equity_curves: dict[str, list[dict[str, Any]]]
    recent_orders: list[PaperOrderRecord]
    disk_budget: DiskBudgetReport | None = None


# ---------------------------------------------------------------------------
# V5.0 Action Advisor ("今日买什么") & Broker / Tonghuashun Portfolio Evaluator
# ---------------------------------------------------------------------------


class MarketRegimeWeather(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date
    regime_label: Literal["RISK_ON", "NEUTRAL", "DEFENSIVE", "STRESS"]
    risk_budget_pct: float
    csi300_trend_60d_pct: float = 0.0
    breadth_above_ma60_pct: float = 50.0
    defensive_allocation_pct: float = 0.0
    headline: str
    rationale: str


class ConsensusAllocationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rank: int
    symbol: str
    name: str
    asset_type: Literal["ETF", "STOCK"]
    action_bucket: Literal["CORE_BUY", "DEFENSIVE_CORE", "TACTICAL_BUY", "WATCH"]
    consensus_weight_pct: float
    suggested_amount_cny: float
    suggested_shares: int
    supporting_strategies: list[str] = Field(default_factory=list)
    strategy_votes: int = 1
    ref_close: float
    limit_guard_price: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    expected_buyability_pct: float = 99.0
    adv_20d_mn: float = 0.0
    score: float = 0.0
    plain_rationale: str = ""


class ActionAdvisorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date
    next_exec_date: date
    snapshot_id: str
    budget_cny: float
    weather: MarketRegimeWeather
    fresh_allocations: list[ConsensusAllocationItem] = Field(default_factory=list)
    tomorrow_orders: list[PaperDailySignalItem] = Field(default_factory=list)
    cash_reserve_pct: float = 0.0
    cash_reserve_cny: float = 0.0
    summary_headline: str = ""
    risk_warnings: list[str] = Field(default_factory=list)


class BrokerHoldingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    name: str = ""
    shares: int
    available_shares: int | None = None
    avg_cost: float
    market_price: float | None = None
    market_value: float | None = None
    unrealized_pnl: float | None = None
    source: str = "tonghuashun"


class BrokerTradeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trade_date: date
    symbol: str
    name: str = ""
    side: Literal["BUY", "SELL"]
    shares: int
    price: float
    amount: float | None = None
    fee: float = 0.0
    source: str = "tonghuashun"


class BrokerImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_label: str = "tonghuashun_main"
    broker: Literal["tonghuashun", "miniqmt", "manual"] = "tonghuashun"
    holdings_text: str = ""
    trades_text: str = ""
    holdings: list[BrokerHoldingInput] = Field(default_factory=list)
    trades: list[BrokerTradeInput] = Field(default_factory=list)
    cash_cny: float = 0.0
    replace_existing: bool = True


class BrokerHoldingDiagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    name: str
    asset_type: Literal["ETF", "STOCK", "OTHER"] = "STOCK"
    shares: int
    available_shares: int = 0
    avg_cost: float
    latest_price: float
    latest_date: date | None = None
    market_value: float
    weight_pct: float
    daily_pnl: float = 0.0
    daily_return_pct: float = 0.0
    unrealized_pnl: float = 0.0
    unrealized_return_pct: float = 0.0
    vol_20d_ann_pct: float | None = None
    mom_20d_pct: float | None = None
    strategy_votes: int = 0
    supporting_strategies: list[str] = Field(default_factory=list)
    consensus_target_weight_pct: float = 0.0
    weight_gap_pct: float = 0.0
    action_advice: Literal["KEEP", "ADD", "TRIM", "EXIT", "BUY_NEW"] = "KEEP"
    advice_reason: str = ""


class BrokerPortfolioEvalResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_label: str
    broker: str
    as_of_date: date
    imported_at: str
    snapshot_id: str
    cash_cny: float
    holdings_market_value: float
    total_equity_cny: float
    total_daily_pnl: float
    total_daily_return_pct: float
    total_unrealized_pnl: float
    total_unrealized_return_pct: float
    realized_pnl_from_trades: float = 0.0
    positions_count: int
    trades_count: int
    concentration_hhi: float
    top3_weight_pct: float
    portfolio_vol_20d_ann_pct: float | None = None
    strategy_overlap_pct: float = 0.0
    risk_flags: list[str] = Field(default_factory=list)
    holdings: list[BrokerHoldingDiagnosis] = Field(default_factory=list)
    rebalance_suggestions: list[BrokerHoldingDiagnosis] = Field(default_factory=list)
    bridge_status: str = "imported_snapshot"
