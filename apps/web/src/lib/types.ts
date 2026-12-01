/**
 * TypeScript mirror of packages/quant-core/src/quant_core/schemas.py (Pydantic v2).
 * Field names are wire-exact; `date`/`datetime` arrive as ISO strings.
 */

export type Market = 'CN_A' | 'US_EQ';
export type GateVerdict = 'pass' | 'reject' | 'inconclusive';
export type TriState = 'pass' | 'warn' | 'fail';
export type BacktestEngineMode = 'screening' | 'event';
export type OptObjective = 'mean_variance' | 'min_var' | 'max_sharpe' | 'risk_parity';
export type UniverseId = 'CSI500' | 'CSI300' | 'CSI1000' | 'CN_ALL' | 'SP500_SAMPLE';

export interface ApiHealth {
  status: string;
  snapshot_id?: string | null;
  markets?: string[];
  mcp_port?: number;
  [k: string]: unknown;
}

// ---------------------------------------------------------------- Q1
export interface QualityCheckItem {
  check_id: string;
  name: string;
  status: TriState;
  detail: string;
  affected_count: number;
  sample_symbols: string[];
}

export interface DatasetSnapshot {
  snapshot_id: string;
  as_of: string;
  markets: Market[];
  created_at: string;
  manifest_sha256: string;
  table_counts: Record<string, number>;
  qa_status: TriState;
  delisted_count: number;
  source_provenance: string[];
}

export interface DatasetTableStatus {
  dataset: string;
  freq: string;
  primary_source: string;
  backup_source: string;
  coverage_pct: number;
  latest_date: string;
  pit_status: TriState;
  row_count: number;
  disk_mb: number;
}

export interface DataHealthReport {
  snapshot_id: string;
  as_of: string;
  overall_status: TriState;
  freshness_sec: number;
  coverage_pct: number;
  stale_datasets: string[];
  failed_checks: string[];
  checks: QualityCheckItem[];
  datasets: DatasetTableStatus[];
  fact_fingerprint: string;
}

export type SyncProvider = 'tushare' | 'baostock' | 'edgar';
/** quant-api `SyncRequest` is `extra="forbid"`: only these two fields are accepted. */
export interface DataSyncRequest {
  provider: SyncProvider;
  mode: 'check' | 'incremental';
}

// ---------------------------------------------------------------- Q2
export interface PreprocessConfig {
  winsorize_mad: boolean;
  mad_k: number;
  neutralize_industry: boolean;
  neutralize_size: boolean;
  orthogonalize_barra: boolean;
  filter_limit_st: boolean;
  min_coverage: number;
  standardize: 'zscore' | 'rank';
}

export interface FactorEvalRequest {
  factor_id: string;
  expression?: string | null;
  universe_id: string;
  snapshot_id?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  horizons?: number[];
  preprocess: PreprocessConfig;
}

export type GateCheckDict = Record<string, unknown>;

export interface FactorEvalResult {
  factor_id: string;
  expression: string;
  universe_id: string;
  snapshot_id: string;
  ast_safe: boolean;
  ast_warnings: string[];
  rank_ic_mean: number;
  ic_std: number;
  icir_ann: number;
  nw_t_stat: number;
  ic_win_rate: number;
  long_short_ann: number;
  top_excess_ann: number;
  daily_turnover_oneway: number;
  half_life_days: number;
  monotonicity_spearman: number;
  max_corr_in_library: number;
  max_corr_peer: string;
  coverage_pct: number;
  admission_passed: boolean;
  gate_checks: GateCheckDict[];
  residual_exposures: Record<string, number>;
  dates: string[];
  decile_navs: Record<string, number[]>;
  decile_ann_returns: number[];
  rolling_60d_ic: number[];
  cum_ic: number[];
  ic_decay: Record<string, number>;
  industry_ic: Record<string, number>;
  corr_matrix_labels: string[];
  corr_matrix_values: number[][];
  artifact_uri?: string | null;
  // V3 · optional statistical & formal fields
  rank_ic_ci95?: number[] | null;
  icir_ci95?: number[] | null;
  long_short_ci95?: number[] | null;
  bootstrap_b?: number;
  prefix_invariance_passed?: boolean | null;
  max_prefix_drift?: number | null;
  dimension_slices?: DimensionSliceItem[];
}

/** `/factors/catalog` is not pinned by schemas.py; normalized in quant-api.ts. */
export interface FactorCatalogItem {
  factor_id: string;
  name: string;
  expression?: string;
  lang?: string;
  category?: string;
  source?: string;
  description?: string;
  builtin?: boolean;
}

// ---------------------------------------------------------------- Q3
export interface ExperimentRecord {
  experiment_id: string;
  family_id: string;
  name: string;
  model_type: string;
  feature_summary: string;
  universe_id: string;
  snapshot_id: string;
  trial_count_m: number;
  is_sharpe: number;
  oos_sharpe: number;
  oos_is_ratio: number;
  cpcv_pbo: number;
  dsr: number;
  oos_excess_ann: number;
  verdict: GateVerdict;
  status_badge: string;
  created_at: string;
  notes: string;
}

export interface CpcvRequest {
  experiment_id: string;
  n_splits?: number;
  k_test?: number;
  purge_days?: number;
  embargo_days?: number;
  trial_count_m?: number;
  snapshot_id?: string | null;
}

export interface CpcvResult {
  experiment_id: string;
  n_splits: number;
  k_test: number;
  n_combinations: number;
  n_oos_paths: number;
  purge_days: number;
  embargo_days: number;
  purge_conflicts: number;
  is_sharpe: number;
  oos_median_sharpe: number;
  oos_is_ratio: number;
  pbo: number;
  dsr: number;
  negative_path_count: number;
  path_sharpes: number[];
  baseline_path_sharpes: number[];
  walk_forward_folds: Record<string, unknown>[];
  verdict: GateVerdict;
  gate_details: GateCheckDict[];
  // V3 · multiple testing & parameter cliff (dict shapes normalized in lib/v3.ts)
  fdr_q_value?: number | null;
  spa_p_value?: number | null;
  fdr_items?: Record<string, unknown>[];
  param_sensitivity?: Record<string, unknown>[];
}

// ---------------------------------------------------------------- Q4
export interface BarraStyleExposure {
  factor: string;
  pre_opt: number;
  post_opt: number;
  limit: number;
  breached: boolean;
}

export interface IndustryDeviation {
  industry: string;
  active_weight_pct: number;
  limit_pct: number;
}

export interface BarraExposureRequest {
  experiment_id: string;
  universe_id: string;
  snapshot_id?: string | null;
}

export interface BarraExposureResult {
  experiment_id: string;
  universe_id: string;
  snapshot_id: string;
  as_of: string;
  styles: BarraStyleExposure[];
  industries: IndustryDeviation[];
  predicted_te_pct: number;
  style_risk_share: number;
  industry_risk_share: number;
  specific_risk_share: number;
  psd_min_eigenvalue: number;
}

export interface OptConstraints {
  objective: OptObjective;
  max_stock_weight: number;
  max_industry_dev: number;
  turnover_lambda: number;
  max_turnover_oneway: number;
  target_te: number;
  max_size_z: number;
  max_style_z: number;
  min_benchmark_weight_sum: number;
}

export interface PortfolioOptRequest {
  experiment_id: string;
  universe_id: string;
  snapshot_id?: string | null;
  constraints: OptConstraints;
}

export interface TargetWeightItem {
  symbol: string;
  name: string;
  industry: string;
  target_weight_pct: number;
  bench_weight_pct: number;
  active_weight_pct: number;
  est_impact_bps: number;
  tradable_status: 'OK' | 'T+1_LOCK' | 'LIMIT_CAP' | 'SUSPENDED';
}

export interface PortfolioOptResult {
  opt_run_id: string;
  experiment_id: string;
  universe_id: string;
  snapshot_id: string;
  solver: string;
  solve_status: 'optimal' | 'optimal_inaccurate' | 'relaxed_optimal' | 'infeasible';
  solve_ms: number;
  relaxation_notes: string[];
  expected_gross_excess_pct: number;
  expected_cost_pct: number;
  expected_net_excess_pct: number;
  predicted_te_pct: number;
  expected_ir: number;
  oneway_turnover_pct: number;
  annualized_turnover: number;
  effective_n_stocks: number;
  max_constraint_violation: number;
  style_exposures: BarraStyleExposure[];
  industry_deviations: IndustryDeviation[];
  top_holdings: TargetWeightItem[];
  cvxpy_snippet: string;
  invariants?: Record<string, unknown>[];
  capacity_frontier?: Record<string, unknown> | null;
}

// ---------------------------------------------------------------- Q5
export interface MicrostructureConfig {
  enforce_t_plus_1: boolean;
  enforce_price_limits: boolean;
  enforce_suspension: boolean;
  max_pov: number;
  commission_bps: number;
  stamp_duty_sell_bps: number;
  transfer_fee_bps: number;
  impact_coeff_y: number;
  rebalance_freq: 'daily' | 'weekly' | 'monthly';
}

export interface BacktestRequest {
  experiment_id: string;
  universe_id: string;
  engine: BacktestEngineMode;
  snapshot_id?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  initial_cash?: number;
  microstructure?: Partial<MicrostructureConfig>;
}

export interface RejectedOrderRecord {
  trade_date: string;
  symbol: string;
  name: string;
  side: 'BUY' | 'SELL';
  reason: string;
  loss_bps: number;
}

export interface FrictionBreakdown {
  gross_excess_pct: number;
  commission_pct: number;
  stamp_duty_pct: number;
  transfer_fee_pct: number;
  impact_slippage_pct: number;
  limit_suspend_pct: number;
  net_excess_pct: number;
  total_friction_bps: number;
}

export interface AttributionResult {
  run_id: string;
  brinson_allocation_pct: number;
  brinson_selection_pct: number;
  brinson_interaction_pct: number;
  brinson_closure_error_bp: number;
  barra_style_pct: number;
  barra_industry_pct: number;
  barra_specific_alpha_pct: number;
  barra_cost_pct: number;
  barra_closure_error_bp: number;
  barra_style_detail: Record<string, number>;
}

export interface BacktestResult {
  run_id: string;
  experiment_id: string;
  universe_id: string;
  engine: BacktestEngineMode;
  snapshot_id: string;
  ann_return_pct: number;
  bench_ann_return_pct: number;
  net_excess_ann_pct: number;
  info_ratio: number;
  max_drawdown_pct: number;
  excess_max_drawdown_pct: number;
  calmar: number;
  daily_win_rate_pct: number;
  profit_loss_ratio: number;
  ann_turnover_pct: number;
  total_fills: number;
  total_rejections: number;
  dates: string[];
  strategy_nav: number[];
  bench_nav: number[];
  excess_nav: number[];
  strategy_dd: number[];
  excess_dd: number[];
  friction: FrictionBreakdown;
  recent_rejections: RejectedOrderRecord[];
  attribution: AttributionResult;
  artifact_uri?: string | null;
  invariants?: Record<string, unknown>[];
  capacity_frontier?: Record<string, unknown> | null;
}

// ---------------------------------------------------------------- Q6
export interface FactorDecayItem {
  factor_id: string;
  name: string;
  rank_ic_60d: number;
  hist_percentile: number;
  crowding_index: number;
  status: 'ACTIVE' | 'DEGRADING' | 'KILL-SWITCH';
  note: string;
}

export interface RebalanceSignalItem {
  symbol: string;
  name: string;
  side: 'BUY' | 'SELL' | 'HOLD';
  delta_weight_pct: number;
  est_shares: number;
  risk_check: 'PASS' | 'BLOCKED';
}

export interface AuthorityGateManifest {
  manifest_id: string;
  generated_at: string;
  snapshot_id: string;
  execution_mode: 'READ_ONLY_SIGNAL_EXPORT_ONLY';
  broker_connected: false;
  risk_passed: boolean;
  sha256: string;
  signals: RebalanceSignalItem[];
}

export interface ShadowDriftResult {
  shadow_portfolio_id: string;
  universe_id: string;
  snapshot_id: string;
  risk_state: 'ok' | 'alert' | 'kill' | 'unknown';
  median_is_delta_bps: number;
  total_is_bps: number;
  fill_rate_pct: number;
  dates: string[];
  theoretical_excess_bps: number[];
  shadow_excess_bps: number[];
  gap_bps: number[];
  liquidity_bps: number[];
  limit_queue_bps: number[];
  factor_decay: FactorDecayItem[];
  authority_manifest: AuthorityGateManifest;
  fact_fingerprint: string;
}

// ---------------------------------------------------------------- Q7
/** `/mcp/catalog` is not pinned by schemas.py; normalized in quant-api.ts. */
export interface McpToolStatus {
  name: string;
  layer?: string;
  side_effect?: string;
  approval_mode?: string;
  status?: string;
  calls_24h?: number;
  p50_ms?: number;
  p95_ms?: number;
  description?: string;
}

export interface McpCatalog {
  server?: string;
  version?: string;
  transport?: string;
  tools: McpToolStatus[];
  raw: unknown;
}

// ---------------------------------------------------------------- V3 · Q8 glossary / formal / regime / capacity / research
export interface ApiGlossaryTerm {
  term_id: string;
  term: string;
  en_name: string;
  domain: 'Q1' | 'Q2' | 'Q3' | 'Q4' | 'Q5' | 'Q6' | 'MATH';
  category: string;
  aliases: string[];
  short_tip: string;
  formula_latex: string;
  formula_lines: string[];
  institutional_threshold: string;
  common_pitfalls: string[];
  related_terms: string[];
  bot_prompt_template: string;
}

export interface GlossaryListResponse {
  count: number;
  categories: string[];
  terms: ApiGlossaryTerm[];
}

export interface InvariantCheckItem {
  key: string;
  label: string;
  value: string;
  tolerance: string;
  passed: boolean;
  detail: string;
}

export type ProofStatus = 'pass' | 'warn' | 'fail' | 'insufficient' | 'not_applicable';

export interface ProofCheckItem {
  check_id: string;
  suite: 'T1' | 'T2' | 'T3' | 'T4';
  label: string;
  term_id: string;
  status: ProofStatus;
  statistic: string;
  threshold: string;
  error_metric: string;
  reason_code: string;
  n_observed: number;
  detail: Record<string, unknown>;
  witness_keys: string[];
  evidence_uri?: string | null;
}

export interface MathDerivationSpec {
  economic_hypothesis: string;
  mechanism: string;
  formula_latex: string;
  derivation_steps: string[];
  assumptions: Record<string, unknown>[];
  boundary_conditions: string[];
  expected_sign: 'positive' | 'negative' | 'two_sided';
  expected_failure_regimes: string[];
}

export interface FormalProofResult {
  verification_id: string;
  target_id: string;
  universe_id: string;
  snapshot_id: string;
  as_of: string;
  passed: boolean;
  verdict: GateVerdict;
  proofs_passed: number;
  proofs_total: number;
  max_prefix_drift?: number | null;
  bootstrap_rank_ic_ci95?: number[] | null;
  bootstrap_p_value?: number | null;
  bh_fdr_q_value?: number | null;
  spa_p_value?: number | null;
  max_param_cliff_drop_pct?: number | null;
  blocking_failures: string[];
  checks: ProofCheckItem[];
  param_sensitivity: Record<string, unknown>[];
  proof_sha256: string;
  artifact_uri?: string | null;
}

export type DimensionKey = 'market_regime' | 'volatility_regime' | 'market_cap_tier' | 'sw_industry' | 'barra_style';

export interface DimensionSliceItem {
  dim: DimensionKey;
  bucket: string;
  strategy_excess_pct: number;
  baseline_return_pct: number;
  alpha_vs_baseline_pct: number;
  rank_ic?: number | null;
  icir?: number | null;
  win_rate_pct: number;
  n_days: number;
  contribution_pct: number;
  ci95?: number[] | null;
  dominant_flag: boolean;
}

export interface DimensionBaselineRecord {
  baseline_id: string;
  snapshot_id: string;
  universe_id: string;
  dimension_type: DimensionKey;
  date_range_start: string;
  date_range_end: string;
  current_state: string;
  bucket_definitions: Record<string, unknown>;
  bucket_stats: Record<string, unknown>[];
  baseline_sha256: string;
  created_at: string;
}

export interface RegimeAnalysisResult {
  factor_id: string;
  universe_id: string;
  snapshot_id: string;
  regime_consistency_score?: number | null;
  single_dim_dominance_flag: boolean;
  dominant_bucket?: string | null;
  dominant_share_pct?: number | null;
  warning_summary?: string | null;
  slices: DimensionSliceItem[];
  baselines: DimensionBaselineRecord[];
  artifact_uri?: string | null;
}

export interface CapacityPoint {
  aum_cny: number;
  gross_excess_pct: number;
  net_excess_pct: number;
  ir_ann: number;
  impact_bps: number;
  explicit_cost_bps: number;
  pov_pct: number;
  fill_rate_pct: number;
}

export interface CapacityFrontierResult {
  experiment_id: string;
  universe_id: string;
  snapshot_id: string;
  calibration_status: 'uncalibrated_scenario' | 'calibrated';
  current_aum_cny: number;
  half_alpha_aum_cny?: number | null;
  breakeven_aum_cny?: number | null;
  binding_bottleneck: string;
  points: CapacityPoint[];
  illiquid_names: Record<string, unknown>[];
  artifact_uri?: string | null;
}

export interface DiagnosisItem {
  id: string;
  rule_id: string;
  root_cause: string;
  severity: 'critical' | 'major' | 'minor';
  claim: string;
  evidence: Record<string, unknown>[];
  guidance: string[];
  constraints_patch?: Partial<OptConstraints> | Record<string, unknown> | null;
  child_study_patch?: Record<string, unknown> | null;
}

export interface ClusterNodeStatus {
  cluster_id: string;
  display_name: string;
  adapter: string;
  agent_cli: string;
  status: 'online' | 'degraded' | 'offline';
  slots_busy: number;
  slots_total: number;
  queue_depth: number;
  capabilities: string[];
  last_heartbeat: string;
  detail: string;
}

export type StudyStatus = 'DRAFT' | 'QUEUED' | 'DISPATCHED' | 'DEVELOPING' | 'VERIFYING' | 'DIAGNOSING' | 'COMPLETED' | 'FALSIFIED' | 'FAILED';
export type StudyVerdict = 'PENDING' | 'VERIFIED' | 'FALSIFIED' | 'INCONCLUSIVE' | 'ERROR';
export type StudyKind = 'factor' | 'model' | 'portfolio_method' | 'execution_method';
export type DispatchMode = 'engine_sandbox' | 'cluster_dev_worker' | 'external_publish';

export interface ResearchDispatchRequest {
  title: string;
  hypothesis: string;
  kind?: StudyKind;
  parent_study_id?: string | null;
  family_id?: string | null;
  topic_tags?: string[];
  dispatch_mode?: DispatchMode;
  target_cluster?: string;
  universe_id?: string;
  snapshot_id?: string | null;
  factor_id?: string | null;
  expression?: string | null;
  math_derivation?: MathDerivationSpec | null;
  preprocess?: PreprocessConfig;
  constraints?: OptConstraints | null;
  dimensions?: string[];
  trial_count_m?: number;
  bootstrap_b?: number;
  allow_duplicate?: boolean;
  override_rationale?: string | null;
  idempotency_key?: string | null;
  created_by?: string;
}

export interface StudyEventRecord {
  event_id: string;
  study_id: string;
  seq: number;
  stage: string;
  event_type: string;
  progress_pct: number;
  message: string;
  payload: Record<string, unknown>;
  actor: string;
  created_at: string;
}

export interface FalsifiedTombstoneRecord {
  tombstone_id: string;
  study_id?: string | null;
  factor_id: string;
  expression: string;
  expr_hash: string;
  ast_fingerprint: string;
  universe_id: string;
  snapshot_id: string;
  failure_code: string;
  failure_metrics: Record<string, unknown>;
  lesson_summary: string;
  memory_line: string;
  created_by: string;
  created_at: string;
}

export interface ResearchStudySummary {
  study_id: string;
  parent_study_id?: string | null;
  family_id: string;
  title: string;
  kind: StudyKind;
  topic_tags: string[];
  status: StudyStatus;
  verdict: StudyVerdict;
  stage: string;
  dispatch_mode: DispatchMode;
  target_cluster: string;
  universe_id: string;
  snapshot_id: string;
  job_id?: string | null;
  oos_sharpe?: number | null;
  rank_ic_mean?: number | null;
  dsr?: number | null;
  pbo?: number | null;
  net_excess_ann_pct?: number | null;
  proofs_passed: number;
  proofs_total: number;
  created_by: string;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
}

export interface ResearchStudyDetail extends ResearchStudySummary {
  hypothesis: string;
  factor_id?: string | null;
  expression?: string | null;
  math_derivation?: MathDerivationSpec | null;
  formal_proof?: FormalProofResult | null;
  metrics_summary: Record<string, unknown>;
  dimension_analysis?: RegimeAnalysisResult | null;
  capacity_frontier?: CapacityFrontierResult | null;
  diagnosis: DiagnosisItem[];
  improvement_plan: Record<string, unknown>[];
  stages: Record<string, unknown>[];
  events: StudyEventRecord[];
  lineage: ResearchStudySummary[];
  notes: Record<string, unknown>[];
  tombstone_warnings: Record<string, unknown>[];
  fact_fingerprint: string;
  artifact_uri?: string | null;
}

export interface AsyncJobRecord {
  job_id: string;
  job_type: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled';
  created_at: string;
  updated_at: string;
  snapshot_id: string;
  progress_pct: number;
  summary?: Record<string, unknown> | null;
  artifact_uri?: string | null;
  error?: string | null;
}

export interface ResearchDispatchResponse {
  study: ResearchStudySummary;
  job?: AsyncJobRecord | null;
  detail?: ResearchStudyDetail | null;
  tombstone_warnings: Record<string, unknown>[];
  duplicate_blocked: boolean;
}

// ---------------------------------------------------------------- V4 · free-market sync + paper ledger
export interface DiskBudgetReport {
  lake_root: string;
  lake_size_mb: number;
  raw_cache_mb: number;
  canonical_mb: number;
  state_db_mb: number;
  snapshot_count: number;
  disk_free_gb: number;
  disk_total_gb: number;
  projected_annual_mb: number;
  retention_policy: string;
  storage_tier: 'ubuntu1_local' | 'win4090_offload' | string;
  within_budget: boolean;
  recommendation: string;
}

/** Schema `MarketSyncRequest`. Dates arrive as ISO strings. */
export interface MarketSyncRequest {
  mode?: 'incremental' | 'full' | 'check';
  start_date?: string;
  end_date?: string | null;
  include_cn_stocks?: boolean;
  include_cn_etfs?: boolean;
  include_us_core?: boolean;
  include_intraday_60m?: boolean;
  max_cn_etfs?: number;
  retain_daily?: number;
  retain_monthly?: number;
}

/**
 * `POST /data/sync` body used by the free-market panel.
 * Provider enum is the wire contract; `full` is accepted in addition to the Q1 sync modes.
 */
export interface FreeMarketSyncRequest {
  provider: 'free_market' | 'tushare' | 'baostock' | 'edgar';
  mode: 'check' | 'incremental' | 'full';
}

export interface MarketSyncResult {
  status?: 'ok' | 'partial' | 'failed' | string;
  mode?: 'incremental' | 'full' | 'check' | string;
  snapshot_id?: string | null;
  as_of_date?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  providers_used?: string[];
  cn_stock_count?: number;
  cn_etf_count?: number;
  us_symbol_count?: number;
  bars_added?: number;
  bars_total?: number;
  intraday_60m_rows?: number;
  pit_financial_rows?: number;
  qa_status?: 'pass' | 'warn' | 'fail' | 'skipped' | string;
  disk_mb?: number;
  gc_removed_snapshots?: string[];
  duration_sec?: number;
  warnings?: string[];
  reason?: string;
  ok?: boolean;
  message?: string;
  provider?: string;
}

export interface StrategyQualificationReport {
  strategy_id: string;
  name: string;
  family: string;
  universe_id: string;
  granularity: string;
  rebalance_cadence: string;
  is_start: string;
  is_end: string;
  prefix_invariance_passed: boolean;
  prefix_max_abs_diff: number;
  prefix_dates_tested: number;
  buy_fill_rate_pct: number;
  unbuyable_limit_up_count: number;
  unsellable_limit_down_count: number;
  is_ann_return_pct: number;
  is_benchmark_ann_pct: number;
  is_excess_ann_pct: number;
  is_sharpe: number;
  is_sortino: number;
  is_max_dd_pct: number;
  is_calmar: number;
  is_win_rate_pct: number;
  is_turnover_ann: number;
  cpcv_pbo: number;
  dsr: number;
  vwap_stress_sharpe: number;
  param_perturbation_min_ratio: number;
  qualified: boolean;
  rejection_reasons: string[];
  math_formula: string;
  indicator_rules: string[];
}

export type PaperAssetClass = 'CN_ETF' | 'CN_STOCK' | 'CN_MULTI' | 'US_EQ';
export type PaperAssetType = 'ETF' | 'STOCK' | 'STRATEGY';
export type PaperOrderStatus =
  | 'FILLED'
  | 'REJECTED_LIMIT_UP'
  | 'DEFERRED_LIMIT_DOWN'
  | 'REJECTED_SUSPENDED'
  | 'REJECTED_LIQUIDITY'
  | 'REJECTED_LIMIT_GUARD'
  | 'SKIPPED_T1';

export interface PaperStrategySpec {
  strategy_id: string;
  name: string;
  family: string;
  description: string;
  universe_id: string;
  asset_class: PaperAssetClass | string;
  granularity: string;
  rebalance_cadence: string;
  initial_capital: number;
  start_date: string;
  params?: Record<string, unknown>;
  indicator_summary: string;
  execution_rules: string;
  math_derivation: string;
  qualification?: StrategyQualificationReport | null;
  active?: boolean;
}

export interface PaperStrategyOverview {
  spec: PaperStrategySpec;
  as_of_date: string;
  nav: number;
  initial_capital: number;
  daily_pnl: number;
  daily_return_pct: number;
  cum_pnl: number;
  cum_return_pct: number;
  ann_return_pct: number;
  sharpe: number;
  max_dd_pct: number;
  win_rate_pct: number;
  realized_pnl: number;
  unrealized_pnl: number;
  positions_count: number;
  cash_pct: number;
  buy_fill_rate_pct: number;
  total_orders: number;
  filled_orders: number;
  rejected_orders: number;
  recent_5d_return_pct: number;
  recent_20d_return_pct: number;
  rank_by_cum_pnl: number;
  rank_by_daily_pnl: number;
}

export interface PaperPositionRecord {
  strategy_id: string;
  as_of_date: string;
  symbol: string;
  name: string;
  asset_type: 'ETF' | 'STOCK' | string;
  shares: number;
  avg_cost: number;
  close_price: number;
  prev_close: number;
  market_value: number;
  weight_pct: number;
  daily_pnl: number;
  daily_return_pct: number;
  unrealized_pnl: number;
  unrealized_return_pct: number;
  entry_date: string;
  holding_days: number;
  stop_loss_price?: number | null;
  take_profit_price?: number | null;
  signal_score: number;
}

export interface PaperOrderRecord {
  order_id: string;
  strategy_id: string;
  signal_date: string;
  exec_date: string;
  symbol: string;
  name: string;
  asset_type: 'ETF' | 'STOCK' | string;
  side: 'BUY' | 'SELL';
  target_shares: number;
  filled_shares: number;
  ref_close: number;
  limit_guard_price?: number | null;
  exec_price?: number | null;
  notional: number;
  commission: number;
  stamp_duty: number;
  slippage_cost: number;
  total_cost: number;
  realized_pnl: number;
  status: PaperOrderStatus | string;
  reason: string;
  indicators?: Record<string, unknown>;
}

export interface PaperDailyNavRecord {
  strategy_id: string;
  trade_date: string;
  nav: number;
  cash: number;
  market_value: number;
  daily_pnl: number;
  daily_return_pct: number;
  cum_pnl: number;
  cum_return_pct: number;
  benchmark_return_pct?: number;
  excess_return_pct?: number;
  drawdown_pct: number;
  positions_count: number;
  turnover_pct?: number;
  trades_filled?: number;
  trades_rejected?: number;
  buy_fill_rate_pct?: number;
  realized_pnl_cum?: number;
  unrealized_pnl?: number;
}

export interface PaperPnlRankingItem {
  rank: number;
  scope: 'strategy' | 'position_daily' | 'position_cum' | 'symbol_daily' | 'symbol_cum' | string;
  direction: 'gain' | 'loss' | 'all' | string;
  strategy_id: string;
  strategy_name: string;
  symbol?: string | null;
  name: string;
  asset_type: PaperAssetType | string;
  trade_date: string;
  daily_pnl: number;
  daily_return_pct: number;
  cum_pnl: number;
  cum_return_pct: number;
  realized_pnl: number;
  unrealized_pnl: number;
  market_value: number;
  weight_pct: number;
  sharpe?: number | null;
  max_dd_pct?: number | null;
  win_rate_pct?: number | null;
  buy_fill_rate_pct?: number | null;
  status_tag: string;
}

export interface PaperDailySignalItem {
  strategy_id: string;
  strategy_name: string;
  signal_date: string;
  expected_exec_date: string;
  symbol: string;
  name: string;
  asset_type: 'ETF' | 'STOCK' | string;
  action: 'BUY' | 'SELL' | 'HOLD';
  target_weight_pct: number;
  current_weight_pct: number;
  ref_close: number;
  limit_guard_price?: number | null;
  stop_loss_price?: number | null;
  take_profit_price?: number | null;
  expected_buyability_pct: number;
  adv_20d_mn: number;
  score: number;
  indicator_readings: Record<string, number>;
  rationale: string;
}

/** Curve point. `trade_date` / `cum_pnl` cover a ledger pass-through before the API renames fields. */
export interface PaperEquityPoint {
  date: string;
  nav: number;
  cum_return_pct: number;
  drawdown_pct: number;
  daily_return_pct: number;
  trade_date?: string;
  cum_pnl?: number;
  daily_pnl?: number;
}

export interface PaperStrategyDetailResponse {
  overview: PaperStrategyOverview;
  nav_series: PaperDailyNavRecord[];
  positions: PaperPositionRecord[];
  orders: PaperOrderRecord[];
  next_signals: PaperDailySignalItem[];
  position_gainers: PaperPnlRankingItem[];
  position_losers: PaperPnlRankingItem[];
}

export interface PaperDashboardResponse {
  as_of_date: string;
  snapshot_id: string;
  sim_start_date: string;
  total_initial_capital: number;
  total_nav: number;
  total_daily_pnl: number;
  total_daily_return_pct: number;
  total_cum_pnl: number;
  total_cum_return_pct: number;
  overall_buy_fill_rate_pct: number;
  strategies: PaperStrategyOverview[];
  strategy_ranking_daily: PaperPnlRankingItem[];
  strategy_ranking_cum: PaperPnlRankingItem[];
  position_daily_gainers: PaperPnlRankingItem[];
  position_daily_losers: PaperPnlRankingItem[];
  position_cum_gainers: PaperPnlRankingItem[];
  position_cum_losers: PaperPnlRankingItem[];
  actionable_signals: PaperDailySignalItem[];
  equity_curves: Record<string, PaperEquityPoint[]>;
  recent_orders: PaperOrderRecord[];
  disk_budget?: DiskBudgetReport | null;
}

export interface PaperStepStrategyResult {
  last_trade_date?: string | null;
  nav?: number;
  processed?: number;
}

export interface PaperStepSummary {
  as_of_date?: string | null;
  strategies?: Record<string, PaperStepStrategyResult>;
  snapshot_id?: string | null;
  message?: string;
}

// --- V5.0 Action Advisor ("今日买什么") & Broker / Tonghuashun Portfolio Evaluator ---

export interface MarketRegimeWeather {
  as_of_date: string;
  regime_label: 'RISK_ON' | 'NEUTRAL' | 'DEFENSIVE' | 'STRESS' | string;
  risk_budget_pct: number;
  csi300_trend_60d_pct: number;
  breadth_above_ma60_pct: number;
  defensive_allocation_pct: number;
  headline: string;
  rationale: string;
}

export interface ConsensusAllocationItem {
  rank: number;
  symbol: string;
  name: string;
  asset_type: 'ETF' | 'STOCK' | string;
  action_bucket: 'CORE_BUY' | 'DEFENSIVE_CORE' | 'TACTICAL_BUY' | 'WATCH' | string;
  consensus_weight_pct: number;
  suggested_amount_cny: number;
  suggested_shares: number;
  supporting_strategies: string[];
  strategy_votes: number;
  ref_close: number;
  limit_guard_price?: number | null;
  stop_loss_price?: number | null;
  take_profit_price?: number | null;
  expected_buyability_pct: number;
  adv_20d_mn: number;
  score: number;
  plain_rationale: string;
}

export interface ActionAdvisorResponse {
  as_of_date: string;
  next_exec_date: string;
  snapshot_id: string;
  budget_cny: number;
  weather: MarketRegimeWeather;
  fresh_allocations: ConsensusAllocationItem[];
  tomorrow_orders: PaperDailySignalItem[];
  cash_reserve_pct: number;
  cash_reserve_cny: number;
  summary_headline: string;
  risk_warnings: string[];
}

export interface BrokerHoldingInput {
  symbol: string;
  name?: string;
  shares: number;
  available_shares?: number | null;
  avg_cost: number;
  market_price?: number | null;
  market_value?: number | null;
  unrealized_pnl?: number | null;
  source?: string;
}

export interface BrokerTradeInput {
  trade_date: string;
  symbol: string;
  name?: string;
  side: 'BUY' | 'SELL';
  shares: number;
  price: number;
  amount?: number | null;
  fee?: number;
  source?: string;
}

export interface BrokerImportRequest {
  account_label?: string;
  broker?: 'tonghuashun' | 'miniqmt' | 'manual';
  holdings_text?: string;
  trades_text?: string;
  holdings?: BrokerHoldingInput[];
  trades?: BrokerTradeInput[];
  cash_cny?: number;
  replace_existing?: boolean;
}

export interface BrokerHoldingDiagnosis {
  symbol: string;
  name: string;
  asset_type: 'ETF' | 'STOCK' | 'OTHER' | string;
  shares: number;
  available_shares: number;
  avg_cost: number;
  latest_price: number;
  latest_date?: string | null;
  market_value: number;
  weight_pct: number;
  daily_pnl: number;
  daily_return_pct: number;
  unrealized_pnl: number;
  unrealized_return_pct: number;
  vol_20d_ann_pct?: number | null;
  mom_20d_pct?: number | null;
  strategy_votes: number;
  supporting_strategies: string[];
  consensus_target_weight_pct: number;
  weight_gap_pct: number;
  action_advice: 'KEEP' | 'ADD' | 'TRIM' | 'EXIT' | 'BUY_NEW' | string;
  advice_reason: string;
}

export interface BrokerPortfolioEvalResponse {
  account_label: string;
  broker: string;
  as_of_date: string;
  imported_at: string;
  snapshot_id: string;
  cash_cny: number;
  holdings_market_value: number;
  total_equity_cny: number;
  total_daily_pnl: number;
  total_daily_return_pct: number;
  total_unrealized_pnl: number;
  total_unrealized_return_pct: number;
  realized_pnl_from_trades: number;
  positions_count: number;
  trades_count: number;
  concentration_hhi: number;
  top3_weight_pct: number;
  portfolio_vol_20d_ann_pct?: number | null;
  strategy_overlap_pct: number;
  risk_flags: string[];
  holdings: BrokerHoldingDiagnosis[];
  rebalance_suggestions: BrokerHoldingDiagnosis[];
  bridge_status: string;
}

export interface BrokerAccountSummary {
  account_label: string;
  broker: string;
  cash_cny: number;
  imported_at: string;
  bridge_status: string;
  holdings_count?: number;
  trades_count?: number;
}
