'use client';

import { useEffect, useState, type CSSProperties } from 'react';
import { Icon } from '@/components/icons';
import { PAPER_STRATEGY_COLORS, PaperEquityChart, type PaperEquitySeries } from '@/components/paper/PaperEquityChart';
import { ApiNotice, DataSlot, Kpi, Panel, Seg, SolveMeta, Tag, ViewHeader, type Tone } from '@/components/ui';
import { downloadBlob, fmtMb, fx, isNum, pct, shortHash, spct, thou } from '@/lib/format';
import { QuantApiError, quantApi } from '@/lib/quant-api';
import type {
  PaperDailySignalItem,
  PaperDashboardResponse,
  PaperEquityPoint,
  PaperOrderRecord,
  PaperPnlRankingItem,
  PaperPositionRecord,
  PaperStepSummary,
  PaperStrategyOverview,
  StrategyQualificationReport
} from '@/lib/types';
import { useApi } from '@/lib/use-api';
import { useWorkbench } from '@/lib/workbench';

type SortKey = 'daily_pnl' | 'cum_pnl' | 'sharpe' | 'max_dd_pct' | 'buy_fill_rate_pct';
type Board = 'daily' | 'cum';
type ActionFilter = 'ALL' | 'BUY' | 'SELL' | 'HOLD';

const SORT_BTN: CSSProperties = {
  background: 'transparent',
  border: 0,
  padding: 0,
  color: 'inherit',
  font: 'inherit',
  letterSpacing: 'inherit',
  cursor: 'pointer'
};

const ORDER_LABEL: Record<string, string> = {
  FILLED: '成交',
  REJECTED_LIMIT_UP: '涨停拒单',
  DEFERRED_LIMIT_DOWN: '跌停递延',
  REJECTED_SUSPENDED: '停牌拒单',
  REJECTED_LIQUIDITY: '流动性不足',
  REJECTED_LIMIT_GUARD: '限价保护拒单',
  SKIPPED_T1: 'T+1 跳过'
};

function pnlCls(v: number | null | undefined): string {
  if (!isNum(v) || v === 0) return '';
  return v > 0 ? 'c-up' : 'c-dn';
}

function fmtCny(v: number | null | undefined, signed = false): string {
  if (!isNum(v)) return '—';
  const neg = v < 0;
  const abs = Math.abs(v);
  const body = abs >= 1e8 ? `${(abs / 1e8).toFixed(2)}亿` : abs >= 1e4 ? `${(abs / 1e4).toFixed(2)}万` : abs.toFixed(2);
  const sign = signed ? (neg ? '-' : v > 0 ? '+' : '') : neg ? '-' : '';
  return sign + body;
}

function Pnl({ v, asPct = false, d = 2 }: { v: number | null | undefined; asPct?: boolean; d?: number }) {
  return <span className={pnlCls(v)}>{asPct ? spct(v, d) : fmtCny(v, true)}</span>;
}

function cmpNum(a: number, b: number, dir: 'asc' | 'desc'): number {
  const af = isNum(a);
  const bf = isNum(b);
  if (!af && !bf) return 0;
  if (!af) return 1;
  if (!bf) return -1;
  return dir === 'asc' ? a - b : b - a;
}

function csvCell(v: unknown): string {
  const s = v === null || v === undefined ? '' : String(v);
  return /[",\n#]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function orderTone(status: string): Tone {
  if (status === 'FILLED') return 'pass';
  if (status.startsWith('REJECTED')) return 'fail';
  if (status.startsWith('DEFERRED')) return 'warn';
  return 'mute';
}

function assetTone(t: string): Tone {
  if (t === 'ETF') return 'info';
  if (t === 'STRATEGY') return 'mem';
  return 'mute';
}

function curveFor(curves: Record<string, PaperEquityPoint[]> | undefined, id: string, name: string): PaperEquityPoint[] {
  if (!curves) return [];
  return curves[id] ?? curves[name] ?? [];
}

function QualBadge({ q }: { q: StrategyQualificationReport | null | undefined }) {
  if (!q) return <Tag tone="mute">未审计</Tag>;
  if (q.prefix_invariance_passed) return <Tag tone="pass">0未来函数</Tag>;
  return <Tag tone="fail">前缀漂移</Tag>;
}

function describeStep(s: PaperStepSummary): string {
  const entries = Object.entries(s.strategies ?? {});
  const asOf = s.as_of_date ? String(s.as_of_date).slice(0, 10) : '—';
  const processed = entries.reduce((n, [, v]) => n + (isNum(v?.processed) ? v.processed : 0), 0);
  const msg = s.message ? ` · ${s.message}` : '';
  return `步进完成 · as_of ${asOf} · ${entries.length} 策略 · 新处理 ${processed} 个交易日${msg}`;
}

function SortTh({ label, k, sort, dir, onSort }: { label: string; k: SortKey; sort: SortKey; dir: 'asc' | 'desc'; onSort: (k: SortKey) => void }) {
  const on = sort === k;
  return (
    <th className="n">
      <button type="button" style={SORT_BTN} onClick={() => onSort(k)}>
        {label}
        {on ? (dir === 'asc' ? ' ↑' : ' ↓') : ''}
      </button>
    </th>
  );
}

function RankTable({ rows, mode }: { rows: PaperPnlRankingItem[]; mode: 'daily' | 'cum' }) {
  if (!rows.length) {
    return (
      <div className="empty" style={{ height: 148 }}>
        <b>NO POSITIONS</b>
        <span>该榜暂无持仓记录</span>
      </div>
    );
  }
  const isDaily = mode === 'daily';
  return (
    <div style={{ overflowX: 'auto' }}>
      <table className="tbl dense compact">
        <thead>
          <tr>
            <th className="n">#</th>
            <th>标的 / 策略</th>
            <th className="n">{isDaily ? '当日盈亏' : '累计盈亏'}</th>
            <th className="n">{isDaily ? '累计 / 权重' : '当日 / 权重'}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={`${row.strategy_id}:${row.symbol ?? row.name}:${row.rank}`}>
              <td className="n mono">{row.rank}</td>
              <td style={{ maxWidth: 195 }}>
                <div style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                  <span className="mono">{row.symbol || '—'}</span>
                  <span className="sub"> {row.name}</span>{' '}
                  <Tag tone={assetTone(row.asset_type)}>{row.asset_type}</Tag>
                </div>
                <div
                  className="sub"
                  style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}
                  title={`${row.strategy_name} (${row.strategy_id})`}
                >
                  {row.strategy_name}
                </div>
              </td>
              <td
                className="n"
                title={`实现 ${fmtCny(row.realized_pnl, true)} · 浮盈 ${fmtCny(row.unrealized_pnl, true)}`}
              >
                <Pnl v={isDaily ? row.daily_pnl : row.cum_pnl} />
                <div className="sub">
                  <Pnl v={isDaily ? row.daily_return_pct : row.cum_return_pct} asPct />
                </div>
              </td>
              <td
                className="n"
                title={`实现 ${fmtCny(row.realized_pnl, true)} · 浮盈 ${fmtCny(row.unrealized_pnl, true)}`}
              >
                <Pnl v={isDaily ? row.cum_pnl : row.daily_pnl} />
                <div className="sub">权重 {pct(row.weight_pct, 1)}</div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function SignalTable({ rows }: { rows: PaperDailySignalItem[] }) {
  if (!rows.length) {
    return (
      <div className="empty" style={{ height: 120 }}>
        <b>NO SIGNALS</b>
        <span>当前筛选下没有可执行信号</span>
      </div>
    );
  }
  return (
    <div style={{ overflowX: 'auto' }}>
      <table className="tbl dense">
        <thead>
          <tr>
            <th>标的</th>
            <th>策略</th>
            <th>动作</th>
            <th className="n">目标仓位</th>
            <th className="n">参考收盘</th>
            <th className="n">买入限价</th>
            <th className="n">止损 / 止盈</th>
            <th className="n">预估买入成功率</th>
            <th className="n">20日均额</th>
            <th>指标</th>
            <th>触发依据</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((s) => {
            const readings = Object.entries(s.indicator_readings ?? {});
            return (
              <tr key={`${s.strategy_id}:${s.symbol}:${s.action}:${s.signal_date}`}>
                <td>
                  <span className="mono">{s.symbol}</span>
                  <span className="sub"> {s.name}</span> <Tag tone={assetTone(s.asset_type)}>{s.asset_type}</Tag>
                  <div className="sub">
                    {s.signal_date} → {s.expected_exec_date}
                  </div>
                </td>
                <td className="sub">{s.strategy_name}</td>
                <td className={s.action === 'BUY' ? 'c-up' : s.action === 'SELL' ? 'c-dn' : ''}>
                  {s.action}
                  <div className="sub">score {fx(s.score, 2)}</div>
                </td>
                <td className="n">
                  {pct(s.target_weight_pct, 2)}
                  <div className="sub">现 {pct(s.current_weight_pct, 2)}</div>
                </td>
                <td className="n">{fx(s.ref_close, 2)}</td>
                <td className="n">{fx(s.limit_guard_price, 2)}</td>
                <td className="n">
                  {fx(s.stop_loss_price, 2)}
                  <div className="sub">{fx(s.take_profit_price, 2)}</div>
                </td>
                <td className="n">{pct(s.expected_buyability_pct, 1)}</td>
                <td className="n" title="adv_20d_mn">
                  {fx(s.adv_20d_mn, 2)}
                </td>
                <td style={{ whiteSpace: 'normal', minWidth: 160 }}>
                  {readings.length
                    ? readings.map(([k, v]) => (
                        <Tag key={k} tone="mute">
                          {k} {fx(v, 3)}
                        </Tag>
                      ))
                    : '—'}
                </td>
                <td className="c-2" title={s.rationale} style={{ whiteSpace: 'normal', maxWidth: 280, minWidth: 160 }}>
                  {s.rationale || '—'}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function exportSignals(rows: PaperDailySignalItem[], asOf: string) {
  const header = [
    'strategy_id',
    'strategy_name',
    'signal_date',
    'expected_exec_date',
    'symbol',
    'name',
    'asset_type',
    'action',
    'target_weight_pct',
    'current_weight_pct',
    'ref_close',
    'limit_guard_price',
    'stop_loss_price',
    'take_profit_price',
    'expected_buyability_pct',
    'adv_20d_mn',
    'score',
    'indicator_readings',
    'rationale'
  ];
  const lines = [
    header.join(','),
    ...rows.map((s) =>
      [
        s.strategy_id,
        s.strategy_name,
        s.signal_date,
        s.expected_exec_date,
        s.symbol,
        s.name,
        s.asset_type,
        s.action,
        s.target_weight_pct,
        s.current_weight_pct,
        s.ref_close,
        s.limit_guard_price,
        s.stop_loss_price,
        s.take_profit_price,
        s.expected_buyability_pct,
        s.adv_20d_mn,
        s.score,
        JSON.stringify(s.indicator_readings ?? {}),
        s.rationale
      ]
        .map(csvCell)
        .join(',')
    )
  ];
  downloadBlob(`paper-signals-${asOf || 'latest'}.csv`, `\uFEFF${lines.join('\n')}\n`, 'text/csv;charset=utf-8');
}

function StrategyDetail({
  overview,
  positions,
  orders,
  ordersLabel,
  loading,
  error
}: {
  overview: PaperStrategyOverview;
  positions: PaperPositionRecord[];
  orders: PaperOrderRecord[];
  ordersLabel: string;
  loading: boolean;
  error?: Error;
}) {
  const spec = overview.spec;
  const q = spec.qualification;
  const pos = [...positions].sort((a, b) => (b.market_value || 0) - (a.market_value || 0));
  const ords = [...orders].sort((a, b) => (a.exec_date < b.exec_date ? 1 : a.exec_date > b.exec_date ? -1 : a.order_id < b.order_id ? 1 : -1));
  const shown = ords.slice(0, 40);
  return (
    <Panel title={`${spec.name} · 持仓 / 委托 / 验证`} prd="V4" sub={spec.strategy_id} flush>
      <div id="paper-strategy-detail" style={{ padding: 10 }} className="g2">
        <div>
          <div className="gs" style={{ marginBottom: 8, flexWrap: 'wrap' }}>
            <Tag tone="info">{spec.family}</Tag>
            <Tag tone="mute">{spec.rebalance_cadence}</Tag>
            <Tag tone="mute">{spec.asset_class}</Tag>
            <QualBadge q={q} />
            {q?.qualified ? <Tag tone="pass">QUALIFIED</Tag> : q ? <Tag tone="warn">UNQUALIFIED</Tag> : null}
          </div>
          <p style={{ margin: '0 0 8px', color: 'var(--tx2)', fontSize: 12 }}>{spec.description || '—'}</p>
          <div className="solv" style={{ flexWrap: 'wrap' }}>
            指标 {spec.indicator_summary || '—'}
          </div>
          <div className="solv" style={{ marginTop: 4, flexWrap: 'wrap' }}>
            执行 {spec.execution_rules || '—'}
          </div>
          {q ? (
            <div className="sigf" style={{ marginTop: 8 }}>
              <div>
                <span>前缀不变性</span>
                <b className={q.prefix_invariance_passed ? 'c-pass' : 'c-up'}>{q.prefix_invariance_passed ? 'PASS · 0未来函数' : 'FAIL'}</b>
              </div>
              <div>
                <span>prefix_max_abs_diff</span>
                <b>{fx(q.prefix_max_abs_diff, 6)} · {thou(q.prefix_dates_tested)} 日</b>
              </div>
              <div>
                <span>审计夏普 / PBO / DSR</span>
                <b>
                  {fx(q.is_sharpe, 2)} / {fx(q.cpcv_pbo, 3)} / {fx(q.dsr, 3)}
                </b>
              </div>
              <div>
                <span>审计买入成功率</span>
                <b>
                  {pct(q.buy_fill_rate_pct, 1)} · 涨停不可买 {thou(q.unbuyable_limit_up_count)} · 跌停不可卖 {thou(q.unsellable_limit_down_count)}
                </b>
              </div>
              <div>
                <span>VWAP 压力夏普</span>
                <b>{fx(q.vwap_stress_sharpe, 2)} · 参数扰动 {fx(q.param_perturbation_min_ratio, 2)}</b>
              </div>
            </div>
          ) : (
            <div className="solv" style={{ marginTop: 8 }}>
              资格报告尚未附在策略规格上
            </div>
          )}
          {q?.rejection_reasons?.length ? (
            <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginTop: 6 }}>
              {q.rejection_reasons.map((r) => (
                <Tag key={r} tone="fail">
                  {r}
                </Tag>
              ))}
            </div>
          ) : null}
          {q?.indicator_rules?.length ? (
            <div style={{ marginTop: 6 }}>
              {q.indicator_rules.map((rule) => (
                <div key={rule} className="solv" style={{ flexWrap: 'wrap', whiteSpace: 'normal' }}>
                  {rule}
                </div>
              ))}
            </div>
          ) : null}
        </div>
        <div>
          <div className="solv">数学推导</div>
          <pre className="code" style={{ whiteSpace: 'pre-wrap' }}>
            {[q?.math_formula, spec.math_derivation].filter(Boolean).join('\n\n') || '—'}
          </pre>
        </div>
      </div>
      {error ? <div className="solv" style={{ padding: '0 10px 8px' }}>策略明细失败 · {error.message}。持仓留空，不使用估算。</div> : null}
      {loading && !positions.length ? <div className="solv" style={{ padding: '0 10px 8px' }}>加载持仓与委托…</div> : null}
      <div style={{ overflowX: 'auto' }}>
        <table className="tbl dense">
          <thead>
            <tr>
              <th>持仓</th>
              <th className="n">数量</th>
              <th className="n">成本 / 现价</th>
              <th className="n">权重</th>
              <th className="n">当日盈亏</th>
              <th className="n">浮盈</th>
              <th className="n">止损 / 止盈</th>
              <th className="n">天数</th>
            </tr>
          </thead>
          <tbody>
            {pos.length ? (
              pos.map((p) => (
                <tr key={p.symbol}>
                  <td>
                    <span className="mono">{p.symbol}</span>
                    <span className="sub"> {p.name}</span> <Tag tone={assetTone(p.asset_type)}>{p.asset_type}</Tag>
                  </td>
                  <td className="n">{thou(p.shares)}</td>
                  <td className="n">
                    {fx(p.avg_cost, 2)}
                    <div className="sub">{fx(p.close_price, 2)}</div>
                  </td>
                  <td className="n">{pct(p.weight_pct, 2)}</td>
                  <td className="n">
                    <Pnl v={p.daily_pnl} />
                    <div className="sub">
                      <Pnl v={p.daily_return_pct} asPct />
                    </div>
                  </td>
                  <td className="n">
                    <Pnl v={p.unrealized_pnl} />
                    <div className="sub">
                      <Pnl v={p.unrealized_return_pct} asPct />
                    </div>
                  </td>
                  <td className="n">
                    {fx(p.stop_loss_price, 2)}
                    <div className="sub">{fx(p.take_profit_price, 2)}</div>
                  </td>
                  <td className="n">
                    {thou(p.holding_days)}
                    <div className="sub">{p.entry_date}</div>
                  </td>
                </tr>
              ))
            ) : (
              <tr>
                <td colSpan={8} className="sub">
                  {loading ? '持仓加载中' : '当前无持仓'}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="solv" style={{ padding: '8px 10px 0' }}>
        {ordersLabel} · {ords.length} 笔{ords.length > shown.length ? ` · 显示最近 ${shown.length}` : ''}
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table className="tbl dense">
          <thead>
            <tr>
              <th>日期</th>
              <th>标的</th>
              <th>方向</th>
              <th>状态</th>
              <th className="n">目标 / 成交</th>
              <th className="n">限价保护</th>
              <th className="n">成交价</th>
              <th className="n">实现盈亏</th>
              <th>原因</th>
            </tr>
          </thead>
          <tbody>
            {shown.length ? (
              shown.map((o) => (
                <tr key={o.order_id}>
                  <td className="mono sub">
                    {o.exec_date}
                    <div>{o.signal_date}</div>
                  </td>
                  <td>
                    <span className="mono">{o.symbol}</span>
                    <span className="sub"> {o.name}</span>
                  </td>
                  <td className={o.side === 'BUY' ? 'c-up' : 'c-dn'}>{o.side === 'BUY' ? '买' : '卖'}</td>
                  <td>
                    <Tag tone={orderTone(o.status)}>{ORDER_LABEL[o.status] ?? o.status}</Tag>
                  </td>
                  <td className="n">
                    {thou(o.filled_shares)} / {thou(o.target_shares)}
                  </td>
                  <td className="n">{fx(o.limit_guard_price, 2)}</td>
                  <td className="n">{fx(o.exec_price, 2)}</td>
                  <td className="n">
                    <Pnl v={o.realized_pnl} />
                  </td>
                  <td className="c-2" title={o.reason} style={{ whiteSpace: 'normal', maxWidth: 280 }}>
                    {o.reason || '—'}
                  </td>
                </tr>
              ))
            ) : (
              <tr>
                <td colSpan={9} className="sub">
                  无委托记录
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

export function PaperLeaderboardView() {
  const { apiOnline } = useWorkbench();
  const dash = useApi<PaperDashboardResponse>(apiOnline ? 'paper-dashboard:top15' : null, (s) => quantApi.paperDashboard({ top_n: 15 }, s));
  const d = dash.data;
  const ready = !!d;
  const busy = dash.loading && ready;

  const [selected, setSelected] = useState<string | null>(null);
  const detail = useApi(
    apiOnline && selected ? `paper-strategy:${selected}` : null,
    (s) => quantApi.paperStrategy(selected as string, s)
  );
  const [sort, setSort] = useState<SortKey>('cum_pnl');
  const [dir, setDir] = useState<'asc' | 'desc'>('desc');
  const [board, setBoard] = useState<Board>('daily');
  const [action, setAction] = useState<ActionFilter>('ALL');
  const [sigStrategy, setSigStrategy] = useState('ALL');
  const [stepping, setStepping] = useState(false);
  const [stepState, setStepState] = useState<{ ms: number; body?: PaperStepSummary; error?: Error } | null>(null);

  useEffect(() => {
    if (selected && d && !d.strategies.some((s) => s.spec.strategy_id === selected)) setSelected(null);
  }, [d, selected]);

  useEffect(() => {
    if (!selected) return;
    document.getElementById('paper-strategy-detail')?.scrollIntoView({ block: 'nearest' });
  }, [selected]);

  const onSort = (key: SortKey) => {
    if (key === sort) setDir((prev) => (prev === 'asc' ? 'desc' : 'asc'));
    else {
      setSort(key);
      setDir(key === 'max_dd_pct' ? 'asc' : 'desc');
    }
  };

  const strategies = [...(d?.strategies ?? [])].sort((a, b) => cmpNum(a[sort], b[sort], dir));
  const colorOf = new Map((d?.strategies ?? []).map((s, i) => [s.spec.strategy_id, PAPER_STRATEGY_COLORS[i % PAPER_STRATEGY_COLORS.length]]));
  const chartSeries: PaperEquitySeries[] = (d?.strategies ?? []).map((s, i) => ({
    id: s.spec.strategy_id,
    name: s.spec.name,
    color: PAPER_STRATEGY_COLORS[i % PAPER_STRATEGY_COLORS.length],
    initialCapital: s.initial_capital,
    points: curveFor(d?.equity_curves, s.spec.strategy_id, s.spec.name)
  }));

  const gainers = board === 'daily' ? (d?.position_daily_gainers ?? []) : (d?.position_cum_gainers ?? []);
  const losers = board === 'daily' ? (d?.position_daily_losers ?? []) : (d?.position_cum_losers ?? []);
  const allSignals = d?.actionable_signals ?? [];
  const signals = allSignals.filter((s) => (action === 'ALL' || s.action === action) && (sigStrategy === 'ALL' || s.strategy_id === sigStrategy));

  const selectedOverview = d?.strategies.find((s) => s.spec.strategy_id === selected);
  const detailLive = selected && detail.dataKey === `paper-strategy:${selected}` ? detail.data : undefined;
  const previewOrders = (d?.recent_orders ?? []).filter((o) => o.strategy_id === selected);
  const orders = detailLive ? detailLive.orders : previewOrders;

  const qe = dash.error instanceof QuantApiError ? dash.error : undefined;
  const uninitialized = !!qe && (qe.status === 404 || qe.status === 409 || qe.needsSeed);

  const step = async () => {
    setStepping(true);
    const t0 = performance.now();
    try {
      const body = await quantApi.paperStep();
      setStepState({ ms: performance.now() - t0, body });
      dash.reload();
      detail.reload();
    } catch (err) {
      setStepState({ ms: performance.now() - t0, error: err instanceof Error ? err : new Error(String(err)) });
    } finally {
      setStepping(false);
    }
  };

  const rawNav = d && isNum(d.total_nav) ? d.total_nav.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) : undefined;

  return (
    <div className="stack">
      <ViewHeader
        path="/shadow"
        prds={['V4']}
        title="模拟交易 · 5策略盈亏榜"
        sub={`自 ${d?.sim_start_date ?? '2026-02'} 起纸面撮合 · 涨停限价保护 · 当日 / 累计盈亏双榜 · 无券商通道`}
        actions={
          <>
            <Tag tone="pass">PAPER · 无券商通道</Tag>
            <Tag tone={d?.snapshot_id ? 'info' : 'mute'} title={d?.snapshot_id}>
              {d?.snapshot_id ? shortHash(d.snapshot_id, 6) : 'SNAPSHOT —'}
            </Tag>
          </>
        }
      />

      <ApiNotice error={dash.error} what="模拟盘 /paper/dashboard" />
      {uninitialized ? (
        <div className="notice warn">
          <Icon name="warn" size={14} style={{ color: 'var(--warn)', flex: 'none', marginTop: 1 }} />
          <div>
            <b>模拟盘账本尚未初始化</b>
            <div>确认 quant-api 已挂载 /paper/dashboard 后，使用「步进模拟盘」在最新快照上生成记录。本页不展示估算数字。</div>
          </div>
        </div>
      ) : null}
      {stepState?.error ? (
        <div className="notice">
          <Icon name="warn" size={14} style={{ color: 'var(--up)', flex: 'none', marginTop: 1 }} />
          <div style={{ flex: 1 }}>
            <b>步进模拟盘失败</b> · {stepState.error.message}
          </div>
          <button type="button" className="btn sm" onClick={() => setStepState(null)}>
            关闭
          </button>
        </div>
      ) : null}
      {stepState?.body ? (
        <div className="notice info">
          <Icon name="check" size={14} style={{ color: 'var(--sig)', flex: 'none', marginTop: 1 }} />
          <div style={{ flex: 1 }}>
            <b>{describeStep(stepState.body)}</b>
          </div>
          <button type="button" className="btn sm" onClick={() => setStepState(null)}>
            关闭
          </button>
        </div>
      ) : null}

      <div style={{ display: 'flex', gap: 10, alignItems: 'stretch' }}>
        <div className="kpis k5" style={{ flex: 1 }}>
          <Kpi label="组合总净值" title={rawNav} value={d ? fmtCny(d.total_nav) : '—'} sub={d ? <span>{d.strategies.length} 策略 · 本金 {fmtCny(d.total_initial_capital)}</span> : undefined} />
          <Kpi
            label="今日盈亏"
            value={d ? <Pnl v={d.total_daily_pnl} /> : '—'}
            sub={d ? <Pnl v={d.total_daily_return_pct} asPct /> : undefined}
          />
          <Kpi
            label={`累计盈亏 · 自 ${d?.sim_start_date ?? '2026-02'}`}
            value={d ? <Pnl v={d.total_cum_pnl} /> : '—'}
            sub={d ? <Pnl v={d.total_cum_return_pct} asPct /> : undefined}
          />
          <Kpi label="买入成交成功率" value={d ? pct(d.overall_buy_fill_rate_pct, 1) : '—'} sub={d ? <span>BUY filled / target</span> : undefined} />
          <Kpi
            label="最新数据"
            value={d?.as_of_date ?? '—'}
            sub={d ? <span title={d.snapshot_id}>{shortHash(d.snapshot_id, 6)}</span> : undefined}
          />
        </div>
        <button type="button" className="btn pri" style={{ height: 'auto', padding: '0 14px' }} disabled={!apiOnline || stepping} onClick={step}>
          {stepping ? <i className="spin" /> : <Icon name="sync" size={12} />}
          步进模拟盘
        </button>
      </div>

      {d?.disk_budget ? (
        <div className="solv">
          lake {fmtMb(d.disk_budget.lake_size_mb)} · free {fx(d.disk_budget.disk_free_gb, 1)} / {fx(d.disk_budget.disk_total_gb, 1)} GB ·{' '}
          {d.disk_budget.within_budget ? 'WITHIN BUDGET' : 'OVER BUDGET'}
          {d.disk_budget.recommendation ? ` · ${d.disk_budget.recommendation}` : ''}
        </div>
      ) : null}

      <Panel
        title="5 策略榜"
        prd="V4"
        flush
        busy={busy}
        sub={d ? `${strategies.length} strategies` : undefined}
        tools={<SolveMeta loading={dash.loading} elapsedMs={dash.elapsedMs} />}
      >
        <DataSlot height={180} ready={ready} loading={dash.loading} error={dash.error}>
          {() =>
            strategies.length ? (
              <div style={{ overflowX: 'auto' }}>
                <table className="tbl dense compact">
                  <thead>
                    <tr>
                      <th className="n">#</th>
                      <th>策略</th>
                      <th>资格</th>
                      <th className="n">净值</th>
                      <SortTh label="今日盈亏" k="daily_pnl" sort={sort} dir={dir} onSort={onSort} />
                      <SortTh label="累计盈亏" k="cum_pnl" sort={sort} dir={dir} onSort={onSort} />
                      <SortTh label="夏普" k="sharpe" sort={sort} dir={dir} onSort={onSort} />
                      <SortTh label="最大回撤" k="max_dd_pct" sort={sort} dir={dir} onSort={onSort} />
                      <SortTh label="买入率" k="buy_fill_rate_pct" sort={sort} dir={dir} onSort={onSort} />
                      <th className="n">仓位</th>
                    </tr>
                  </thead>
                  <tbody>
                    {strategies.map((s, i) => {
                      const id = s.spec.strategy_id;
                      const on = id === selected;
                      return (
                        <tr key={id} className={on ? 'sel click' : 'click'} onClick={() => setSelected(on ? null : id)}>
                          <td className="n mono" title={`日榜 #${s.rank_by_daily_pnl} · 累榜 #${s.rank_by_cum_pnl}`}>
                            {i + 1}
                          </td>
                          <td title={`${id} · ${s.spec.family} · ${s.spec.rebalance_cadence}`}>
                            <div style={{ whiteSpace: 'nowrap' }}>
                              <i style={{ width: 8, height: 8, display: 'inline-block', background: colorOf.get(id), marginRight: 6 }} />
                              <b>{s.spec.name}</b>
                            </div>
                            <div className="sub">
                              <Tag tone="info">{s.spec.family}</Tag> {s.spec.rebalance_cadence}
                            </div>
                          </td>
                          <td>
                            <QualBadge q={s.spec.qualification} />
                          </td>
                          <td className="n" title={String(s.nav)}>
                            {fmtCny(s.nav)}
                            <div className="sub">
                              年化 <Pnl v={s.ann_return_pct} asPct d={1} />
                            </div>
                          </td>
                          <td className="n">
                            <Pnl v={s.daily_pnl} />
                            <div className="sub">
                              <Pnl v={s.daily_return_pct} asPct />
                            </div>
                          </td>
                          <td className="n" title={`5D ${s.recent_5d_return_pct}% · 20D ${s.recent_20d_return_pct}%`}>
                            <Pnl v={s.cum_pnl} />
                            <div className="sub">
                              <Pnl v={s.cum_return_pct} asPct /> · 20D <Pnl v={s.recent_20d_return_pct} asPct d={1} />
                            </div>
                          </td>
                          <td className={`n ${pnlCls(s.sharpe)}`}>{fx(s.sharpe, 2)}</td>
                          <td className="n">{pct(s.max_dd_pct, 2)}</td>
                          <td className="n">
                            {pct(s.buy_fill_rate_pct, 1)}
                            <div className="sub">
                              胜 {pct(s.win_rate_pct, 0)} · 拒 {thou(s.rejected_orders)}
                            </div>
                          </td>
                          <td className="n">
                            {thou(s.positions_count)}
                            <div className="sub">现金 {pct(s.cash_pct, 0)}</div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="empty" style={{ height: 160 }}>
                <b>NO STRATEGIES</b>
                <span>模拟盘还没有策略净值。步进后才会出现真实记录。</span>
              </div>
            )
          }
        </DataSlot>
      </Panel>

      <Panel
        title="累计收益与回撤"
        prd="V4"
        busy={busy}
        sub={d ? `${d.sim_start_date} → ${d.as_of_date}` : undefined}
        tools={<SolveMeta loading={dash.loading} elapsedMs={dash.elapsedMs} />}
      >
        <DataSlot height={300} ready={ready} loading={dash.loading} error={dash.error}>
          {() => <PaperEquityChart series={chartSeries} height={260} />}
        </DataSlot>
      </Panel>

      <Panel title="盈收与亏损双榜" prd="V4" busy={busy}>
        <DataSlot height={180} ready={ready} loading={dash.loading} error={dash.error}>
          {() => (
            <>
              <div style={{ marginBottom: 8 }}>
                <Seg
                  value={board}
                  onChange={setBoard}
                  options={[
                    { key: 'daily', label: '当日盈亏榜 (Today)' },
                    { key: 'cum', label: '2月以来累计盈亏榜 (Cumulative)' }
                  ]}
                />
              </div>
              <div className="g2">
                <Panel title="盈利 Top" sub={`${gainers.length}`} flush>
                  <RankTable rows={gainers} mode={board} />
                </Panel>
                <Panel title="亏损 Top" sub={`${losers.length}`} flush>
                  <RankTable rows={losers} mode={board} />
                </Panel>
              </div>
            </>
          )}
        </DataSlot>
      </Panel>

      <Panel
        title="明日可执行买卖清单"
        prd="V4"
        flush
        busy={busy}
        tools={
          <button type="button" className="btn sm" disabled={!signals.length} onClick={() => exportSignals(signals, d?.as_of_date ?? '')}>
            <Icon name="file" size={11} />
            导出 CSV
          </button>
        }
      >
        <DataSlot height={160} ready={ready} loading={dash.loading} error={dash.error}>
          {() => (
            <>
              <div style={{ display: 'flex', gap: 8, padding: '8px 10px', alignItems: 'center', flexWrap: 'wrap' }}>
                <label className="fld">
                  <span className="fl">策略</span>
                  <select value={sigStrategy} onChange={(e) => setSigStrategy(e.target.value)}>
                    <option value="ALL">ALL</option>
                    {(d?.strategies ?? []).map((s) => (
                      <option key={s.spec.strategy_id} value={s.spec.strategy_id}>
                        {s.spec.name}
                      </option>
                    ))}
                  </select>
                  <Icon name="down" size={12} sw={2} className="chv" />
                </label>
                <Seg
                  value={action}
                  onChange={setAction}
                  options={[
                    { key: 'ALL', label: 'ALL' },
                    { key: 'BUY', label: 'BUY' },
                    { key: 'SELL', label: 'SELL' },
                    { key: 'HOLD', label: 'HOLD' }
                  ]}
                />
                <span className="solv">
                  {signals.length} / {allSignals.length}
                </span>
              </div>
              {allSignals.length ? <SignalTable rows={signals} /> : (
                <div className="empty" style={{ height: 120 }}>
                  <b>NO ACTIONABLE SIGNALS</b>
                  <span>账本尚未生成下一交易日 BUY / SELL / HOLD 清单</span>
                </div>
              )}
            </>
          )}
        </DataSlot>
      </Panel>

      {selectedOverview ? (
        <StrategyDetail
          overview={selectedOverview}
          positions={detailLive?.positions ?? []}
          orders={orders}
          ordersLabel={detailLive ? '策略委托' : '最近委托'}
          loading={detail.loading && !detailLive}
          error={detail.error}
        />
      ) : ready ? (
        <div className="solv">点击策略行查看持仓、拒单原因与数学推导。</div>
      ) : null}
    </div>
  );
}
