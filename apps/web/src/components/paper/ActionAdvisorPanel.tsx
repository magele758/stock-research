'use client';

import { useEffect, useMemo, useState, type CSSProperties, type FormEvent } from 'react';
import { Icon } from '@/components/icons';
import { ApiNotice, DataSlot, EmptyState, Kpi, Panel, Seg, SolveMeta, Tag, type Tone } from '@/components/ui';
import { downloadBlob, fx, isNum, pct, shortHash, spct, thou } from '@/lib/format';
import { QuantApiError, quantApi } from '@/lib/quant-api';
import type { ActionAdvisorResponse, ConsensusAllocationItem, MarketRegimeWeather, PaperDailySignalItem } from '@/lib/types';
import { useApi } from '@/lib/use-api';
import { useWorkbench } from '@/lib/workbench';

type PresetBudgetKey = '50000' | '100000' | '300000' | '500000' | '1000000';
type SegBudgetValue = PresetBudgetKey | 'custom';

const BUDGET_PRESETS: { key: PresetBudgetKey; amount: number; label: string }[] = [
  { key: '50000', amount: 50_000, label: '5万' },
  { key: '100000', amount: 100_000, label: '10万' },
  { key: '300000', amount: 300_000, label: '30万' },
  { key: '500000', amount: 500_000, label: '50万' },
  { key: '1000000', amount: 1_000_000, label: '100万' }
];

const PRESET_SET = new Set<number>(BUDGET_PRESETS.map((p) => p.amount));
const MIN_BUDGET_CNY = 1_000;
const MAX_BUDGET_CNY = 1_000_000_000;

interface RegimeStyle {
  tone: Tone;
  badge: string;
  cnLabel: string;
  accent: string;
  bg: string;
  border: string;
  valCls: string;
  icon: string;
}

function regimeMeta(label: MarketRegimeWeather['regime_label'] | undefined): RegimeStyle {
  switch (label) {
    case 'RISK_ON':
      return {
        tone: 'pass',
        badge: 'RISK_ON · 进攻模式',
        cnLabel: '进攻模式',
        accent: 'var(--pass)',
        bg: 'var(--pass-bg)',
        border: 'color-mix(in srgb, var(--pass) 35%, transparent)',
        valCls: 'c-pass',
        icon: 'bolt'
      };
    case 'NEUTRAL':
      return {
        tone: 'info',
        badge: 'NEUTRAL · 震荡均衡',
        cnLabel: '震荡均衡',
        accent: 'var(--sig)',
        bg: 'var(--sig-bg)',
        border: 'var(--sig-line)',
        valCls: 'c-sig',
        icon: 'shadow'
      };
    case 'DEFENSIVE':
      return {
        tone: 'warn',
        badge: 'DEFENSIVE · 防御模式',
        cnLabel: '防御模式',
        accent: 'var(--warn)',
        bg: 'var(--warn-bg)',
        border: 'color-mix(in srgb, var(--warn) 38%, transparent)',
        valCls: 'c-warn',
        icon: 'shield'
      };
    case 'STRESS':
      return {
        tone: 'fail',
        badge: 'STRESS · 高压避险',
        cnLabel: '高压避险',
        accent: 'var(--up)',
        bg: 'var(--up-bg)',
        border: 'color-mix(in srgb, var(--up) 40%, transparent)',
        valCls: 'c-up',
        icon: 'warn'
      };
    default:
      return {
        tone: 'mute',
        badge: label ? `${label}` : 'REGIME —',
        cnLabel: label || '未知',
        accent: 'var(--line2)',
        bg: 'var(--bg2)',
        border: 'var(--line2)',
        valCls: '',
        icon: 'info'
      };
  }
}

function bucketMeta(bucket: ConsensusAllocationItem['action_bucket']): { label: string; tone: Tone } {
  switch (bucket) {
    case 'CORE_BUY':
      return { label: '核心买入', tone: 'pass' };
    case 'DEFENSIVE_CORE':
      return { label: '防御压舱', tone: 'warn' };
    case 'TACTICAL_BUY':
      return { label: '战术配置', tone: 'mem' };
    case 'WATCH':
      return { label: '观察', tone: 'mute' };
    default:
      return { label: bucket || '配置', tone: 'mute' };
  }
}

function assetTone(assetType: string): Tone {
  if (assetType === 'ETF') return 'info';
  return 'mute';
}

function pnlCls(v: number | null | undefined): string {
  if (!isNum(v) || v === 0) return '';
  return v > 0 ? 'c-up' : 'c-dn';
}

function buyabilityCls(v: number | null | undefined): string {
  if (!isNum(v)) return 'c-3';
  if (v >= 95) return 'c-pass';
  if (v >= 80) return 'c-warn';
  return 'c-up';
}

function fmtPrice(v: number | null | undefined, assetType?: string): string {
  if (!isNum(v) || v <= 0) return '—';
  if (assetType === 'ETF' && v < 10) return fx(v, 3);
  return fx(v, 2);
}

function fmtYuan(v: number | null | undefined): string {
  if (!isNum(v)) return '—';
  const neg = v < 0;
  const abs = Math.abs(v);
  let body: string;
  if (abs >= 1e8) body = `${(abs / 1e8).toFixed(2)}亿`;
  else if (abs >= 1e4) body = `${(abs / 1e4).toFixed(2)}万`;
  else body = thou(abs);
  return `${neg ? '-' : ''}¥${body}`;
}

function fmtBudgetShort(v: number): string {
  if (!isNum(v)) return '—';
  if (v >= 1e8) return `${+(v / 1e8).toFixed(2)}亿`;
  if (v >= 1e4) return `${+(v / 1e4).toFixed(2)}万`;
  return `¥${thou(v)}`;
}

/** Parses plain RMB integers (e.g. "250000", "250,000") or shorthand with 万/w (e.g. "25万"). */
function parseBudgetInput(raw: string): number | null {
  const cleaned = raw.trim().replace(/[¥￥,\s_]/g, '');
  if (!cleaned) return null;
  const wanMatch = cleaned.match(/^(\d+(?:\.\d+)?)[万wW]$/);
  if (wanMatch) {
    const val = Math.round(Number(wanMatch[1]) * 10_000);
    return Number.isFinite(val) ? val : null;
  }
  if (!/^\d+(?:\.\d+)?$/.test(cleaned)) return null;
  const val = Math.round(Number(cleaned));
  return Number.isFinite(val) ? val : null;
}

function csvCell(v: unknown): string {
  const s = v === null || v === undefined ? '' : String(v);
  return /[",\n#]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function exportConsensusCsv(d: ActionAdvisorResponse) {
  const header = [
    'rank',
    'symbol',
    'name',
    'asset_type',
    'action_bucket',
    'consensus_weight_pct',
    'suggested_amount_cny',
    'suggested_shares',
    'strategy_votes',
    'supporting_strategies',
    'ref_close',
    'limit_guard_price',
    'stop_loss_price',
    'take_profit_price',
    'expected_buyability_pct',
    'adv_20d_mn',
    'plain_rationale'
  ];
  const lines = [
    `# as_of_date=${d.as_of_date},next_exec_date=${d.next_exec_date},budget_cny=${d.budget_cny},regime=${d.weather.regime_label},cash_reserve_pct=${d.cash_reserve_pct}`,
    header.join(','),
    ...(d.fresh_allocations ?? []).map((item) =>
      [
        item.rank,
        item.symbol,
        item.name,
        item.asset_type,
        item.action_bucket,
        item.consensus_weight_pct,
        item.suggested_amount_cny,
        item.suggested_shares,
        item.strategy_votes,
        (item.supporting_strategies ?? []).join('|'),
        item.ref_close,
        item.limit_guard_price ?? '',
        item.stop_loss_price ?? '',
        item.take_profit_price ?? '',
        item.expected_buyability_pct,
        item.adv_20d_mn,
        item.plain_rationale
      ]
        .map(csvCell)
        .join(',')
    )
  ];
  downloadBlob(`action-advisor-${d.as_of_date || 'latest'}-${Math.round(d.budget_cny)}.csv`, `\uFEFF${lines.join('\n')}\n`, 'text/csv;charset=utf-8');
}

function buildQuantLeadPrompt(d: ActionAdvisorResponse): string {
  const w = d.weather;
  const rm = regimeMeta(w.regime_label);
  const top3 = (d.fresh_allocations ?? []).slice(0, 3);
  const deltaCount = (d.tomorrow_orders ?? []).filter((o) => o.action === 'BUY' || o.action === 'SELL').length;

  const topSummary = top3.length
    ? top3
        .map((item) => {
          const b = bucketMeta(item.action_bucket).label;
          const lim = isNum(item.limit_guard_price) ? `限价≤${fmtPrice(item.limit_guard_price, item.asset_type)}` : '无限价';
          const sl = isNum(item.stop_loss_price) ? `止损${fmtPrice(item.stop_loss_price, item.asset_type)}` : '无止损(债/短融)';
          const lots = item.suggested_shares > 0 ? `${thou(item.suggested_shares)}股` : '不足1手';
          return `#${item.rank} ${item.symbol} ${item.name}[${b}] ${pct(item.consensus_weight_pct, 1)} / ${fmtYuan(item.suggested_amount_cny)}(${lots}) · ${item.strategy_votes}策略 · ${lim} · ${sl}`;
        })
        .join('；')
    : '当前无多策略建仓标的（建议现金观望）';

  return [
    `请结合「今日买什么」建仓决策卡（截至 ${d.as_of_date}，次日执行 ${d.next_exec_date}，预算 ${fmtBudgetShort(d.budget_cny)} / ¥${thou(d.budget_cny)}）给出分批建仓与执行建议。`,
    `市场天气：${rm.badge}；建议权益风险预算 ${pct(w.risk_budget_pct, 1)}；沪深300 60D趋势 ${spct(w.csi300_trend_60d_pct, 2)}；A股站上MA60宽度 ${pct(w.breadth_above_ma60_pct, 1)}；策略防御/现金占比 ${pct(w.defensive_allocation_pct, 1)}。结论：${w.headline}。`,
    `Top 3 建仓共识：${topSummary}。建议保留现金 ${pct(d.cash_reserve_pct, 1)}（${fmtYuan(d.cash_reserve_cny)}），明日调仓买卖单 ${deltaCount} 笔。`,
    `请重点说明：① 空仓/增量资金如何分批建仓（先买哪些、留多少现金）；② 为何当前配置比例呈现这样的进攻/防御结构；③ 次日开盘限价保护、T+1 与止损纪律怎么落地。`
  ].join('\n');
}

const CLAMP_2_STYLE: CSSProperties = {
  display: '-webkit-box',
  WebkitLineClamp: 2,
  WebkitBoxOrient: 'vertical',
  overflow: 'hidden',
  whiteSpace: 'normal',
  lineHeight: 1.45,
  fontSize: 11,
  color: 'var(--tx2)'
};

const ACTION_PILL_STYLE: Record<'BUY' | 'SELL' | 'HOLD', CSSProperties> = {
  BUY: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 3,
    padding: '2px 5px',
    borderRadius: 2,
    font: '600 9.5px/1 var(--f-mono)',
    color: 'var(--up)',
    background: 'var(--up-bg)',
    border: '1px solid color-mix(in srgb, var(--up) 35%, transparent)'
  },
  SELL: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 3,
    padding: '2px 5px',
    borderRadius: 2,
    font: '600 9.5px/1 var(--f-mono)',
    color: 'var(--dn)',
    background: 'var(--dn-bg)',
    border: '1px solid color-mix(in srgb, var(--dn) 35%, transparent)'
  },
  HOLD: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 3,
    padding: '2px 5px',
    borderRadius: 2,
    font: '600 9.5px/1 var(--f-mono)',
    color: 'var(--tx2)',
    background: 'var(--bg2)',
    border: '1px solid var(--line2)'
  }
};

function ConsensusTable({
  items,
  budgetCny,
  expandedSymbol,
  onToggleExpand
}: {
  items: ConsensusAllocationItem[];
  budgetCny: number;
  expandedSymbol: string | null;
  onToggleExpand: (symbol: string) => void;
}) {
  if (!items.length) {
    return (
      <EmptyState
        height={136}
        title="NO CONSENSUS ALLOCATIONS"
        detail="当前模拟盘暂无可合成的多策略共识建仓标的，建议保留现金观望"
      />
    );
  }

  return (
    <div style={{ overflowX: 'auto' }}>
      <table className="tbl dense compact" style={{ tableLayout: 'fixed', width: '100%', minWidth: 790 }}>
        <colgroup>
          <col style={{ width: 28 }} />
          <col style={{ width: 176 }} />
          <col style={{ width: 84 }} />
          <col style={{ width: 140 }} />
          <col style={{ width: 112 }} />
          <col style={{ width: 96 }} />
          <col style={{ width: 'auto' }} />
        </colgroup>
        <thead>
          <tr>
            <th className="n">#</th>
            <th>标的 / 分类</th>
            <th className="n">共识票数</th>
            <th className="n">建议仓位 / 金额</th>
            <th className="n">参考价 / 买入限价</th>
            <th className="n">止损 / 买入率</th>
            <th>白话理由</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => {
            const bm = bucketMeta(item.action_bucket);
            const supporters = item.supporting_strategies ?? [];
            const supportersTip = supporters.length
              ? `支持策略 (${item.strategy_votes}): ${supporters.join('、')}`
              : `${item.strategy_votes} 个策略共识`;
            const stopTipParts = [
              isNum(item.stop_loss_price) ? `止损价 ${fmtPrice(item.stop_loss_price, item.asset_type)}` : '债券/短融无固定止损',
              isNum(item.take_profit_price) ? `止盈参考 ${fmtPrice(item.take_profit_price, item.asset_type)}` : null,
              isNum(item.adv_20d_mn) && item.adv_20d_mn > 0 ? `20日均额 ${fx(item.adv_20d_mn, 1)}M` : null,
              `评分 ${fx(item.score, 2)}`
            ].filter(Boolean);
            const isExpanded = expandedSymbol === item.symbol;
            const weightBarW = Math.max(2, Math.min(34, item.consensus_weight_pct * 0.85));

            return (
              <tr
                key={item.symbol}
                className={isExpanded ? 'sel click' : 'click'}
                onClick={() => onToggleExpand(item.symbol)}
                style={{ verticalAlign: 'top' }}
              >
                <td className="n mono c-3" style={{ paddingTop: 6 }}>
                  {item.rank}
                </td>
                <td style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div
                    style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}
                    title={`${item.symbol} ${item.name}`}
                  >
                    <span className="mono" style={{ fontWeight: 600 }}>
                      {item.symbol}
                    </span>
                    <span style={{ color: 'var(--tx2)', marginLeft: 5 }}>{item.name}</span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 4, marginTop: 3 }}>
                    <Tag tone={bm.tone}>{bm.label}</Tag>
                    <Tag tone={assetTone(item.asset_type)}>{item.asset_type}</Tag>
                  </div>
                </td>
                <td className="n" title={supportersTip} style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div style={{ fontWeight: 600, color: item.strategy_votes >= 2 ? 'var(--sig)' : 'var(--tx)' }}>
                    {thou(item.strategy_votes)} 策略
                  </div>
                  <div
                    className="sub"
                    style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}
                  >
                    {supporters[0] ?? '单策略'}
                  </div>
                </td>
                <td
                  className="n"
                  style={{ paddingTop: 5, paddingBottom: 5 }}
                  title={`目标权重 ${pct(item.consensus_weight_pct, 2)} · 建议金额 ¥${thou(item.suggested_amount_cny)} · 建议股数 ${thou(item.suggested_shares)}股`}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'flex-end', gap: 4 }}>
                    <span className="bar-in" style={{ width: weightBarW, marginLeft: 0 }} />
                    <span style={{ fontWeight: 620 }}>{pct(item.consensus_weight_pct, 1)}</span>
                  </div>
                  <div className="sub" style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                    {fmtYuan(item.suggested_amount_cny)}
                    {' / '}
                    {item.suggested_shares > 0 ? (
                      <span>{thou(item.suggested_shares)}股</span>
                    ) : budgetCny > 0 ? (
                      <span className="c-warn" title="当前预算按100股整手规则不足1手">
                        &lt;1手
                      </span>
                    ) : (
                      '0股'
                    )}
                  </div>
                </td>
                <td className="n" style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div>{fmtPrice(item.ref_close, item.asset_type)}</div>
                  <div className="sub" title="次日开盘价高于该限价时不追高">
                    限价 ≤ {fmtPrice(item.limit_guard_price, item.asset_type)}
                  </div>
                </td>
                <td className="n" title={stopTipParts.join(' · ')} style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div className={isNum(item.stop_loss_price) ? '' : 'c-3'}>
                    {isNum(item.stop_loss_price) ? fmtPrice(item.stop_loss_price, item.asset_type) : '—'}
                  </div>
                  <div className={`sub ${buyabilityCls(item.expected_buyability_pct)}`}>
                    {pct(item.expected_buyability_pct, 0)}
                  </div>
                </td>
                <td
                  title={item.plain_rationale || undefined}
                  style={{ whiteSpace: 'normal', paddingTop: 5, paddingBottom: 5 }}
                >
                  <div style={isExpanded ? { whiteSpace: 'normal', lineHeight: 1.5, fontSize: 11, color: 'var(--tx)' } : CLAMP_2_STYLE}>
                    {item.plain_rationale || '—'}
                  </div>
                  {isExpanded ? (
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        gap: '3px 8px',
                        marginTop: 4,
                        paddingTop: 4,
                        borderTop: '1px dashed var(--line)',
                        font: '10px var(--f-mono)',
                        color: 'var(--tx3)'
                      }}
                    >
                      <span>支持策略: {supporters.length ? supporters.join('、') : '—'}</span>
                      <span>20日均额: {item.adv_20d_mn > 0 ? `${fx(item.adv_20d_mn, 1)}M` : '—'}</span>
                      {isNum(item.take_profit_price) ? (
                        <span>止盈参考: {fmtPrice(item.take_profit_price, item.asset_type)}</span>
                      ) : null}
                      <span>综合分: {fx(item.score, 2)}</span>
                    </div>
                  ) : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function TomorrowOrdersTable({ rows }: { rows: PaperDailySignalItem[] }) {
  return (
    <div style={{ overflowX: 'auto' }}>
      <table className="tbl dense compact" style={{ tableLayout: 'fixed', width: '100%', minWidth: 770 }}>
        <colgroup>
          <col style={{ width: 86 }} />
          <col style={{ width: 186 }} />
          <col style={{ width: 124 }} />
          <col style={{ width: 110 }} />
          <col style={{ width: 92 }} />
          <col style={{ width: 'auto' }} />
        </colgroup>
        <thead>
          <tr>
            <th>动作 / 执行日</th>
            <th>标的 / 策略</th>
            <th className="n">仓位变化</th>
            <th className="n">参考价 / 限价</th>
            <th className="n">止损 / 买入率</th>
            <th>触发依据</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((s) => {
            const deltaW = (isNum(s.target_weight_pct) ? s.target_weight_pct : 0) - (isNum(s.current_weight_pct) ? s.current_weight_pct : 0);
            const isActionable = s.action === 'BUY' || s.action === 'SELL';
            const rowAccent =
              s.action === 'BUY'
                ? 'inset 2px 0 0 var(--up)'
                : s.action === 'SELL'
                  ? 'inset 2px 0 0 var(--dn)'
                  : undefined;
            const actionCn = s.action === 'BUY' ? '买入 BUY' : s.action === 'SELL' ? '卖出 SELL' : '续持 HOLD';

            return (
              <tr
                key={`${s.strategy_id}:${s.symbol}:${s.action}:${s.signal_date}:${s.expected_exec_date}`}
                style={{
                  verticalAlign: 'top',
                  background: s.action === 'BUY' ? 'color-mix(in srgb, var(--up-bg) 42%, transparent)' : s.action === 'SELL' ? 'color-mix(in srgb, var(--dn-bg) 42%, transparent)' : undefined
                }}
              >
                <td style={{ paddingTop: 5, paddingBottom: 5, boxShadow: rowAccent }}>
                  <span style={ACTION_PILL_STYLE[s.action] ?? ACTION_PILL_STYLE.HOLD}>{actionCn}</span>
                  <div className="sub mono" style={{ marginTop: 3 }}>
                    {s.expected_exec_date || '—'}
                  </div>
                </td>
                <td style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div
                    style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}
                    title={`${s.symbol} ${s.name}`}
                  >
                    <span className="mono" style={{ fontWeight: isActionable ? 600 : 500 }}>
                      {s.symbol}
                    </span>
                    <span style={{ color: 'var(--tx2)', marginLeft: 5 }}>{s.name}</span>{' '}
                    <Tag tone={assetTone(s.asset_type)}>{s.asset_type}</Tag>
                  </div>
                  <div
                    className="sub"
                    style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis', marginTop: 2 }}
                    title={`${s.strategy_name} (${s.strategy_id})`}
                  >
                    {s.strategy_name}
                  </div>
                </td>
                <td className="n" style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div>
                    <span className="c-3">{pct(s.current_weight_pct, 1)}</span>
                    <span className="c-3"> → </span>
                    <span style={{ fontWeight: 600 }}>{pct(s.target_weight_pct, 1)}</span>
                  </div>
                  <div className={`sub ${pnlCls(deltaW)}`}>
                    {Math.abs(deltaW) < 0.05 ? '维持权重' : `Δ ${spct(deltaW, 1)}`}
                  </div>
                </td>
                <td className="n" style={{ paddingTop: 5, paddingBottom: 5 }}>
                  <div>{fmtPrice(s.ref_close, s.asset_type)}</div>
                  <div className="sub">限价 ≤ {fmtPrice(s.limit_guard_price, s.asset_type)}</div>
                </td>
                <td
                  className="n"
                  title={isNum(s.take_profit_price) ? `止盈参考 ${fmtPrice(s.take_profit_price, s.asset_type)} · 日均额 ${fx(s.adv_20d_mn, 1)}M` : `日均额 ${fx(s.adv_20d_mn, 1)}M`}
                  style={{ paddingTop: 5, paddingBottom: 5 }}
                >
                  <div className={isNum(s.stop_loss_price) ? '' : 'c-3'}>
                    {isNum(s.stop_loss_price) ? fmtPrice(s.stop_loss_price, s.asset_type) : '—'}
                  </div>
                  <div className={`sub ${buyabilityCls(s.expected_buyability_pct)}`}>
                    {pct(s.expected_buyability_pct, 0)}
                  </div>
                </td>
                <td title={s.rationale || undefined} style={{ whiteSpace: 'normal', paddingTop: 5, paddingBottom: 5 }}>
                  <div style={CLAMP_2_STYLE}>{s.rationale || '—'}</div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function ActionAdvisorPanel() {
  const { apiOnline, dock } = useWorkbench();
  const [budgetCny, setBudgetCny] = useState<number>(100_000);
  const [customInput, setCustomInput] = useState<string>('100000');
  const [inputErr, setInputErr] = useState<string | null>(null);
  const [expandedSymbol, setExpandedSymbol] = useState<string | null>(null);
  const [showHoldPreview, setShowHoldPreview] = useState<boolean>(true);

  const res = useApi<ActionAdvisorResponse>(
    apiOnline ? `paper-advisor:${budgetCny}` : null,
    (signal) => quantApi.paperAdvisor({ budget_cny: budgetCny, max_items: 12 }, signal)
  );

  const d = res.data;
  const ready = !!d;
  const busy = res.loading && ready;

  // Debounced auto-apply for valid custom RMB edits so shares/amounts update fluidly without spamming API.
  useEffect(() => {
    const parsed = parseBudgetInput(customInput);
    if (parsed === null || parsed < MIN_BUDGET_CNY || parsed > MAX_BUDGET_CNY || parsed === budgetCny) return;
    const timer = setTimeout(() => {
      setInputErr(null);
      setBudgetCny(parsed);
    }, 500);
    return () => clearTimeout(timer);
  }, [customInput, budgetCny]);

  const segValue: SegBudgetValue = PRESET_SET.has(budgetCny) ? (String(budgetCny) as PresetBudgetKey) : 'custom';

  const onSelectPreset = (key: SegBudgetValue) => {
    if (key === 'custom') return;
    const next = Number(key);
    setInputErr(null);
    setBudgetCny(next);
    setCustomInput(String(next));
  };

  const onApplyCustom = (e: FormEvent) => {
    e.preventDefault();
    const parsed = parseBudgetInput(customInput);
    if (parsed === null || parsed < MIN_BUDGET_CNY || parsed > MAX_BUDGET_CNY) {
      setInputErr('请输入 1,000 ~ 10亿 元（支持如 25万）');
      return;
    }
    setInputErr(null);
    if (parsed !== budgetCny) {
      setBudgetCny(parsed);
    } else {
      res.reload();
    }
  };

  const allocations = useMemo(() => d?.fresh_allocations ?? [], [d]);
  const allocatedWeightPct = useMemo(
    () => allocations.reduce((acc, item) => acc + (isNum(item.consensus_weight_pct) ? item.consensus_weight_pct : 0), 0),
    [allocations]
  );
  const allocatedAmountCny = useMemo(
    () => allocations.reduce((acc, item) => acc + (isNum(item.suggested_amount_cny) ? item.suggested_amount_cny : 0), 0),
    [allocations]
  );

  const { deltaOrders, holdOrders, orderedTomorrow } = useMemo(() => {
    const all = d?.tomorrow_orders ?? [];
    const buys = all.filter((o) => o.action === 'BUY');
    const sells = all.filter((o) => o.action === 'SELL');
    const holds = all.filter((o) => o.action === 'HOLD');
    return {
      deltaOrders: [...buys, ...sells],
      holdOrders: holds,
      orderedTomorrow: [...buys, ...sells, ...holds]
    };
  }, [d]);

  const buyCount = useMemo(() => deltaOrders.filter((o) => o.action === 'BUY').length, [deltaOrders]);
  const sellCount = useMemo(() => deltaOrders.filter((o) => o.action === 'SELL').length, [deltaOrders]);

  const weather = d?.weather;
  const rm = regimeMeta(weather?.regime_label);
  const qe = res.error instanceof QuantApiError ? res.error : undefined;
  const uninitialized = !!qe && (qe.status === 404 || qe.status === 409 || qe.needsSeed);
  const riskWarnings = d?.risk_warnings ?? [];

  const onAskQuantLead = () => {
    if (!d) return;
    dock.send(buildQuantLeadPrompt(d), { bot: 'quant-lead' });
  };

  return (
    <div className="stack">
      <ApiNotice error={res.error} what="今日买什么 /paper/advisor" />
      {uninitialized ? (
        <div className="notice warn">
          <Icon name="warn" size={14} style={{ color: 'var(--warn)', flex: 'none', marginTop: 1 }} />
          <div>
            <b>建仓决策卡尚未就绪</b>
            <div>请先确认模拟盘账本已步进且 quant-api 已挂载 /paper/advisor，本卡片不展示任何估算或占位数据。</div>
          </div>
        </div>
      ) : null}

      {/* 1. Top Budget & Action Bar + 2. Market Regime Weather Banner */}
      <Panel
        title="今日买什么 · 建仓与调仓决策卡"
        prd="V5"
        busy={busy}
        sub={
          d ? (
            <span title={`snapshot ${d.snapshot_id}`}>
              as_of {d.as_of_date} → 次日 {d.next_exec_date} · {shortHash(d.snapshot_id, 5)}
            </span>
          ) : (
            '多策略共识合成 · 100股整手测算'
          )
        }
        tools={
          <>
            <SolveMeta loading={res.loading} elapsedMs={res.elapsedMs} />
            <button type="button" className="btn sm" disabled={!apiOnline || res.loading} onClick={() => res.reload()} title="重新拉取建仓决策卡">
              <Icon name="sync" size={11} />
              刷新
            </button>
          </>
        }
      >
        {/* Top Budget & Action Bar */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            flexWrap: 'wrap',
            paddingBottom: 10,
            marginBottom: 10,
            borderBottom: '1px solid var(--line)'
          }}
        >
          <span
            style={{
              font: '600 9.5px var(--f-mono)',
              letterSpacing: '0.08em',
              color: 'var(--tx3)',
              whiteSpace: 'nowrap'
            }}
          >
            建仓预算
          </span>
          <Seg<SegBudgetValue>
            value={segValue}
            onChange={onSelectPreset}
            options={BUDGET_PRESETS.map((p) => ({ key: p.key, label: p.label }))}
          />
          <form onSubmit={onApplyCustom} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <label
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                height: 24,
                background: 'var(--bg)',
                border: `1px solid ${inputErr ? 'var(--up)' : 'var(--line2)'}`,
                borderRadius: 2,
                padding: '0 6px',
                gap: 4
              }}
              title="输入自定义人民币金额（支持如 200000 或 20万）"
            >
              <span className="mono c-3" style={{ fontSize: 10.5 }}>
                ¥
              </span>
              <input
                type="text"
                inputMode="decimal"
                value={customInput}
                onChange={(e) => {
                  setCustomInput(e.target.value);
                  if (inputErr) setInputErr(null);
                }}
                placeholder="自定义元"
                aria-label="自定义建仓预算（人民币元）"
                style={{
                  width: 78,
                  background: 'transparent',
                  border: 0,
                  outline: 'none',
                  color: 'var(--tx)',
                  font: '11px var(--f-mono)',
                  textAlign: 'right'
                }}
              />
            </label>
            <button type="submit" className="btn sm" disabled={!apiOnline}>
              应用
            </button>
          </form>
          {inputErr ? (
            <span className="c-up" style={{ fontSize: 10.5 }}>
              {inputErr}
            </span>
          ) : null}
          <button
            type="button"
            className="btn pri"
            style={{ marginLeft: 'auto', height: 24, padding: '0 10px', fontSize: 11 }}
            disabled={!d}
            onClick={onAskQuantLead}
            title="将当前市场天气与前三大共识标的发送给右侧 Quant-Lead"
          >
            <Icon name="send" size={11} />
            一键问 Quant-Lead 怎么建仓
          </button>
        </div>

        {/* Market Regime Weather Banner + 4 Compact KPIs */}
        <DataSlot height={148} ready={ready} loading={res.loading} error={res.error}>
          {() => (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div
                style={{
                  border: `1px solid ${rm.border}`,
                  borderLeft: `3px solid ${rm.accent}`,
                  background: rm.bg,
                  borderRadius: 2,
                  padding: '8px 10px'
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <Tag tone={rm.tone}>
                    <Icon name={rm.icon} size={10} />
                    {rm.badge}
                  </Tag>
                  <b style={{ fontSize: 12.5, fontWeight: 640, color: 'var(--tx)', lineHeight: 1.4 }}>
                    {weather!.headline}
                  </b>
                </div>
                <p style={{ marginTop: 5, fontSize: 11.5, lineHeight: 1.55, color: 'var(--tx2)' }}>
                  {weather!.rationale}
                </p>
                {d!.summary_headline ? (
                  <div
                    className="solv"
                    style={{
                      marginTop: 6,
                      paddingTop: 5,
                      borderTop: '1px dashed var(--line2)',
                      color: 'var(--tx2)',
                      whiteSpace: 'normal',
                      lineHeight: 1.45
                    }}
                  >
                    <Icon name="info" size={10} style={{ color: 'var(--sig)', flex: 'none' }} />
                    <span>{d!.summary_headline}</span>
                  </div>
                ) : null}
              </div>

              <div className="kpis k4">
                <Kpi
                  label="建议权益风险预算"
                  value={<span className={rm.valCls}>{pct(weather!.risk_budget_pct, 1)}</span>}
                  sub={
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, width: '100%' }}>
                      <span>权益敞口上限</span>
                      <span
                        style={{
                          flex: 1,
                          height: 4,
                          background: 'var(--bg3)',
                          position: 'relative',
                          maxWidth: 68
                        }}
                      >
                        <i
                          style={{
                            position: 'absolute',
                            left: 0,
                            top: 0,
                            bottom: 0,
                            width: `${Math.max(0, Math.min(100, weather!.risk_budget_pct))}%`,
                            background: rm.accent
                          }}
                        />
                      </span>
                    </span>
                  }
                />
                <Kpi
                  label="沪深300 60D趋势"
                  value={<span className={pnlCls(weather!.csi300_trend_60d_pct)}>{spct(weather!.csi300_trend_60d_pct, 2)}</span>}
                  sub={
                    <span>
                      {weather!.csi300_trend_60d_pct > 0
                        ? '宽基中期偏多'
                        : weather!.csi300_trend_60d_pct < 0
                          ? '宽基中期偏弱'
                          : '宽基走平'}
                    </span>
                  }
                />
                <Kpi
                  label="A股宽度 (>MA60)"
                  value={
                    <span
                      className={
                        weather!.breadth_above_ma60_pct >= 55
                          ? 'c-up'
                          : weather!.breadth_above_ma60_pct < 35
                            ? 'c-dn'
                            : ''
                      }
                    >
                      {pct(weather!.breadth_above_ma60_pct, 1)}
                    </span>
                  }
                  sub={
                    <span>
                      {weather!.breadth_above_ma60_pct >= 55
                        ? '多数个股多头排列'
                        : weather!.breadth_above_ma60_pct < 35
                          ? '广度偏低 · 宜防回撤'
                          : '广度中性分化'}
                    </span>
                  }
                />
                <Kpi
                  label="策略防御/现金占比"
                  value={
                    <span className={weather!.defensive_allocation_pct >= 50 ? 'c-warn' : ''}>
                      {pct(weather!.defensive_allocation_pct, 1)}
                    </span>
                  }
                  sub={<span>在运行策略现金+短融/债ETF</span>}
                />
              </div>
            </div>
          )}
        </DataSlot>
      </Panel>

      {/* 3. 建仓共识清单表 (fresh_allocations) */}
      <Panel
        title="建仓共识清单 · 空仓/增量资金现在买什么"
        prd="V5"
        flush
        busy={busy}
        sub={
          d
            ? `${allocations.length} 标的 · 预算 ${fmtBudgetShort(d.budget_cny)} · 点击行展开策略明细`
            : '按模拟盘在运行策略共识权重合成'
        }
        tools={
          <>
            <SolveMeta loading={res.loading} elapsedMs={res.elapsedMs} />
            <button
              type="button"
              className="btn sm"
              disabled={!d || !allocations.length}
              onClick={() => d && exportConsensusCsv(d)}
            >
              <Icon name="file" size={11} />
              导出 CSV
            </button>
          </>
        }
      >
        <DataSlot height={190} ready={ready} loading={res.loading} error={res.error}>
          {() => (
            <>
              <ConsensusTable
                items={allocations}
                budgetCny={d!.budget_cny}
                expandedSymbol={expandedSymbol}
                onToggleExpand={(sym) => setExpandedSymbol((prev) => (prev === sym ? null : sym))}
              />

              {/* Cash Reserve Footer Strip */}
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  flexWrap: 'wrap',
                  gap: '6px 14px',
                  padding: '7px 10px',
                  borderTop: '1px solid var(--line)',
                  background: 'var(--bg2)',
                  fontSize: 11
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  <span>
                    <span className="c-3">建议保留现金: </span>
                    <b className="mono" style={{ color: d!.cash_reserve_pct >= 30 ? 'var(--warn)' : 'var(--tx)' }}>
                      {pct(d!.cash_reserve_pct, 1)} ({fmtYuan(d!.cash_reserve_cny)})
                    </b>
                  </span>
                  <span className="mono c-3" style={{ fontSize: 10.5 }}>
                    已配 {pct(allocatedWeightPct, 1)} ({fmtYuan(allocatedAmountCny)}) · 预算 {fmtYuan(d!.budget_cny)}
                  </span>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <span className="mono c-3" style={{ fontSize: 10 }}>
                    仓位/现金
                  </span>
                  <div
                    style={{
                      width: 108,
                      height: 6,
                      background: 'var(--bg3)',
                      border: '1px solid var(--line)',
                      display: 'flex',
                      overflow: 'hidden'
                    }}
                    title={`已分配 ${pct(allocatedWeightPct, 1)} / 保留现金 ${pct(d!.cash_reserve_pct, 1)}`}
                  >
                    <div
                      style={{
                        width: `${Math.max(0, Math.min(100, allocatedWeightPct))}%`,
                        background: 'var(--sig)'
                      }}
                    />
                  </div>
                </div>
              </div>

              {/* Honest Non-Advice Risk Warnings */}
              {riskWarnings.length ? (
                <div
                  style={{
                    borderTop: '1px solid var(--line)',
                    background: 'var(--bg)',
                    padding: '8px 10px'
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 5,
                      font: '600 9.5px var(--f-mono)',
                      letterSpacing: '0.06em',
                      color: 'var(--warn)',
                      marginBottom: 4
                    }}
                  >
                    <Icon name="warn" size={11} />
                    <span>风险提示与执行纪律（研究模拟参考 · 非投资建议）</span>
                  </div>
                  <ul
                    style={{
                      listStyle: 'none',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 3,
                      fontSize: 11,
                      lineHeight: 1.5,
                      color: 'var(--tx2)'
                    }}
                  >
                    {riskWarnings.map((w, i) => (
                      <li key={i} style={{ display: 'flex', gap: 6, alignItems: 'flex-start' }}>
                        <span className="mono c-3" style={{ flex: 'none', fontSize: 10, marginTop: 1 }}>
                          {i + 1}.
                        </span>
                        <span>{w}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </>
          )}
        </DataSlot>
      </Panel>

      {/* 4. 明日调仓动作区 (tomorrow_orders) */}
      <Panel
        title="明日调仓动作 · 已有持仓增减指令"
        prd="V5"
        flush
        busy={busy}
        sub={d ? `目标执行日 ${d.next_exec_date}` : undefined}
        tools={
          d ? (
            <>
              {deltaOrders.length > 0 ? (
                <>
                  {buyCount > 0 ? <span style={ACTION_PILL_STYLE.BUY}>BUY {buyCount}</span> : null}
                  {sellCount > 0 ? <span style={ACTION_PILL_STYLE.SELL}>SELL {sellCount}</span> : null}
                </>
              ) : (
                <Tag tone="info">非调仓日 · HOLD</Tag>
              )}
              {deltaOrders.length === 0 && holdOrders.length > 0 ? (
                <button
                  type="button"
                  className="btn sm"
                  onClick={() => setShowHoldPreview((v) => !v)}
                >
                  <Icon name={showHoldPreview ? 'down' : 'chev'} size={10} />
                  {showHoldPreview ? '收起续持' : `展开续持 (${holdOrders.length})`}
                </button>
              ) : null}
            </>
          ) : null
        }
      >
        <DataSlot height={120} ready={ready} loading={res.loading} error={res.error}>
          {() =>
            deltaOrders.length > 0 ? (
              <TomorrowOrdersTable rows={orderedTomorrow} />
            ) : (
              <div>
                <div style={{ padding: 10 }}>
                  <div className="notice info">
                    <Icon name="info" size={14} style={{ color: 'var(--sig)', flex: 'none', marginTop: 1 }} />
                    <div>
                      <b>今日非调仓日，按上方建仓共识表建仓即可；已有持仓继续持有</b>
                      <div>
                        下一交易日 <span className="mono">{d!.next_exec_date}</span> 暂无新增策略调仓买卖单（BUY 0 / SELL 0
                        {holdOrders.length > 0 ? ` · 当前展示 ${holdOrders.length} 条主力续持跟踪` : ''}）。
                      </div>
                    </div>
                  </div>
                </div>
                {holdOrders.length > 0 && showHoldPreview ? <TomorrowOrdersTable rows={holdOrders} /> : null}
              </div>
            )
          }
        </DataSlot>
      </Panel>
    </div>
  );
}
