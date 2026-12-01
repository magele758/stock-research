'use client';

import { useState } from 'react';
import { LineChart } from '@/components/charts/LineChart';
import { Legend, Seg } from '@/components/ui';
import { esc, isNum, spct } from '@/lib/format';
import type { PaperEquityPoint } from '@/lib/types';

/** Stable palette shared with the leaderboard swatches. Avoids using --dn so loss-green stays a P&L signal. */
export const PAPER_STRATEGY_COLORS = ['var(--sig)', 'var(--mem)', 'var(--warn)', 'var(--pass)', 'var(--up)'] as const;

export interface PaperEquitySeries {
  id: string;
  name: string;
  color: string;
  initialCapital?: number;
  points: PaperEquityPoint[];
}

function pointDate(p: Partial<PaperEquityPoint>): string {
  const raw = p.date || p.trade_date || '';
  return raw.length >= 10 ? raw.slice(0, 10) : raw;
}

/** Prefer the wire field. Fall back to NAV or cum_pnl against real initial capital — never a synthetic series. */
function cumReturn(p: Partial<PaperEquityPoint>, initial: number | undefined): number {
  if (isNum(p.cum_return_pct)) return p.cum_return_pct;
  if (isNum(p.nav) && isNum(initial) && initial !== 0) return (p.nav / initial - 1) * 100;
  if (isNum(p.cum_pnl) && isNum(initial) && initial !== 0) return (p.cum_pnl / initial) * 100;
  return NaN;
}

export function PaperEquityChart({ series, height = 260 }: { series: PaperEquitySeries[]; height?: number }) {
  const [metric, setMetric] = useState<'cum' | 'dd'>('cum');
  const maps = series.map((s) => {
    const map = new Map<string, PaperEquityPoint>();
    for (const p of s.points ?? []) {
      const d = pointDate(p);
      if (d) map.set(d, p);
    }
    return { ...s, map };
  });
  const xs = [...new Set(maps.flatMap((s) => [...s.map.keys()]))].sort();

  if (!xs.length) {
    return (
      <div className="empty" style={{ height }}>
        <b>NO EQUITY CURVE</b>
        <span>账本尚未返回自起始日以来的净值序列</span>
      </div>
    );
  }

  const valueAt = (s: (typeof maps)[number], date: string) => {
    const p = s.map.get(date);
    if (!p) return NaN;
    if (metric === 'dd') return isNum(p.drawdown_pct) ? p.drawdown_pct : NaN;
    return cumReturn(p, s.initialCapital);
  };

  const tip = (i: number) => {
    const date = xs[i] ?? '';
    const rows = maps
      .map((s) => {
        const p = s.map.get(date);
        const cum = p ? cumReturn(p, s.initialCapital) : NaN;
        const dd = p && isNum(p.drawdown_pct) ? p.drawdown_pct : NaN;
        const nav = p && isNum(p.nav) ? p.nav.toFixed(0) : '—';
        return `<div class="tr"><span><i style="background:${s.color}"></i> ${esc(s.name)}</span><b>${spct(cum, 2)} · DD ${spct(dd, 2)} · ${esc(nav)}</b></div>`;
      })
      .join('');
    return `<div class="th">${esc(date)} · ${metric === 'dd' ? '回撤' : '累计收益'}</div><div class="${maps.length > 4 ? 'tg2' : ''}">${rows}</div>`;
  };

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6, flexWrap: 'wrap' }}>
        <Seg
          value={metric}
          onChange={setMetric}
          options={[
            { key: 'cum', label: '累计收益' },
            { key: 'dd', label: '回撤' }
          ]}
        />
        <Legend items={maps.map((s) => ({ label: s.name, color: s.color }))} />
      </div>
      <LineChart
        height={height}
        xs={xs}
        yLo={0}
        yFmt={(v) => `${v.toFixed(1)}%`}
        hlines={[{ v: 0, color: 'var(--tx3)' }]}
        tipFn={tip}
        series={maps.map((s) => ({
          name: s.name,
          color: s.color,
          w: 1.6,
          data: xs.map((d) => valueAt(s, d)),
          fmt: (v) => spct(v, 2)
        }))}
      />
    </div>
  );
}
