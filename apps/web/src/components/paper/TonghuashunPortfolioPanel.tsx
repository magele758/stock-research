'use client';

import { useRef, useState, type ChangeEvent } from 'react';
import { Icon } from '@/components/icons';
import { ApiNotice, DataSlot, Kpi, Panel, Tag, type Tone } from '@/components/ui';
import { isNum, pct, spct } from '@/lib/format';
import { quantApi } from '@/lib/quant-api';
import type { BrokerHoldingDiagnosis, BrokerPortfolioEvalResponse } from '@/lib/types';
import { useApi } from '@/lib/use-api';
import { useWorkbench } from '@/lib/workbench';

const DEFAULT_LABEL = 'tonghuashun_main';
const BRIDGE_CMD = 'python scripts/miniqmt_readonly_bridge.py --endpoint http://<SERVER_IP>:8100/api/v1/paper/holdings/import --interval-sec 60';

const SAMPLE_HOLDINGS = [
  '证券代码\t证券名称\t股票余额\t可用余额\t成本价\t市价\t市值\t盈亏',
  '510300\t沪深300ETF\t20000\t20000\t3.850\t3.920\t78400\t1400',
  '510500\t中证500ETF\t10000\t10000\t5.620\t5.540\t55400\t-800',
  '159915\t创业板ETF\t15000\t15000\t2.050\t2.110\t31650\t900',
  '600519\t贵州茅台\t100\t100\t1580.00\t1523.00\t152300\t-5700',
  '000858\t五粮液\t300\t300\t128.50\t133.20\t39960\t1410'
].join('\n');

const SAMPLE_TRADES = [
  '成交日期\t证券代码\t证券名称\t操作\t成交数量\t成交均价\t成交金额\t手续费',
  '20260512\t510300\t沪深300ETF\t买入\t20000\t3.850\t77000\t5.00',
  '20260518\t600519\t贵州茅台\t买入\t100\t1580.00\t158000\t38.50',
  '20260526\t510500\t中证500ETF\t买入\t10000\t5.620\t56200\t5.00',
  '20260602\t000858\t五粮液\t卖出\t200\t135.00\t27000\t13.40'
].join('\n');

const ACTION_TONE: Record<string, Tone> = { KEEP: 'info', ADD: 'pass', TRIM: 'warn', EXIT: 'fail', BUY_NEW: 'mem' };
const ACTION_LABEL: Record<string, string> = { KEEP: '持有', ADD: '加仓', TRIM: '减仓', EXIT: '清仓', BUY_NEW: '新建仓' };
const ACTION_ORDER: Record<string, number> = { EXIT: 0, TRIM: 1, ADD: 2, BUY_NEW: 3, KEEP: 4 };

function pnlCls(v: number | null | undefined): string {
  if (!isNum(v) || v === 0) return '';
  return v > 0 ? 'c-up' : 'c-dn';
}

function fmtCny(v: number | null | undefined, signed = false): string {
  if (!isNum(v)) return '—';
  const abs = Math.abs(v);
  const body = abs >= 1e8 ? `${(abs / 1e8).toFixed(2)}亿` : abs >= 1e4 ? `${(abs / 1e4).toFixed(2)}万` : abs.toFixed(2);
  const sign = v < 0 ? '-' : signed && v > 0 ? '+' : '';
  return sign + body;
}

function fmtShares(v: number | null | undefined): string {
  return isNum(v) ? Math.round(v).toLocaleString('en-US') : '—';
}

function fmtPrice(v: number | null | undefined): string {
  return isNum(v) ? v.toFixed(v < 10 ? 3 : 2) : '—';
}

function Pnl({ v, asPct = false }: { v: number | null | undefined; asPct?: boolean }) {
  return <span className={pnlCls(v)}>{asPct ? spct(v, 2) : fmtCny(v, true)}</span>;
}

function ActionTag({ a }: { a: string }) {
  return <Tag tone={ACTION_TONE[a] ?? 'mute'}>{a === 'BUY_NEW' ? 'BUY_NEW' : a}</Tag>;
}

function flagTone(flag: string): Tone {
  return /严重|超过|超限|过高|集中|回撤|亏损|critical|high/i.test(flag) ? 'fail' : 'warn';
}

/** UTF-8 first (fatal), fall back to GB18030 — 同花顺 PC exports are usually GBK. */
async function readTextFile(file: File): Promise<string> {
  const buf = await file.arrayBuffer();
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(buf);
  } catch {
    text = new TextDecoder('gb18030').decode(buf);
  }
  return text.replace(/^\uFEFF/, '');
}

function HoldingsTable({ rows }: { rows: BrokerHoldingDiagnosis[] }) {
  if (!rows.length) {
    return (
      <div className="empty" style={{ height: 120 }}>
        <b>NO HOLDINGS</b>
        <span>当前账户无持仓记录</span>
      </div>
    );
  }
  return (
    <table className="tbl dense compact" style={{ width: '100%', tableLayout: 'fixed' }}>
      <thead>
        <tr>
          <th style={{ width: '22%' }}>标的 / 仓位</th>
          <th className="n" style={{ width: '20%' }}>持仓 / 成本 / 现价</th>
          <th className="n" style={{ width: '17%' }}>今日 / 浮动盈亏</th>
          <th className="n" style={{ width: '16%' }}>策略投票 / 共识仓位</th>
          <th style={{ width: '25%' }}>操作建议</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((h) => (
          <tr key={h.symbol}>
            <td style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
              <div style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                <span className="mono">{h.symbol}</span> <span className="sub">{h.name}</span>
              </div>
              <div className="sub">
                {h.asset_type} · 仓位 {pct(h.weight_pct, 1)}
              </div>
            </td>
            <td className="n">
              <div>{fmtShares(h.shares)}</div>
              <div className="sub">
                {fmtPrice(h.avg_cost)} / {fmtPrice(h.latest_price)}
              </div>
            </td>
            <td className="n" title={`今日 ${spct(h.daily_return_pct, 2)} · 浮动 ${spct(h.unrealized_return_pct, 2)}`}>
              <div>
                <Pnl v={h.daily_pnl} />
              </div>
              <div className="sub">
                <Pnl v={h.unrealized_pnl} /> <Pnl v={h.unrealized_return_pct} asPct />
              </div>
            </td>
            <td className="n" title={h.supporting_strategies.join(' · ')}>
              <div>{h.strategy_votes} 票</div>
              <div className="sub">
                {pct(h.consensus_target_weight_pct, 1)}{' '}
                <span className={pnlCls(h.weight_gap_pct)}>({spct(h.weight_gap_pct, 1)})</span>
              </div>
            </td>
            <td style={{ overflow: 'hidden' }}>
              <ActionTag a={h.action_advice} />
              <div className="sub" title={h.advice_reason} style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                {h.advice_reason}
              </div>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function RebalanceTable({ rows }: { rows: BrokerHoldingDiagnosis[] }) {
  const sorted = [...rows].sort((a, b) => (ACTION_ORDER[a.action_advice] ?? 9) - (ACTION_ORDER[b.action_advice] ?? 9));
  return (
    <table className="tbl dense compact" style={{ width: '100%', tableLayout: 'fixed' }}>
      <thead>
        <tr>
          <th style={{ width: '14%' }}>动作</th>
          <th style={{ width: '24%' }}>标的</th>
          <th className="n" style={{ width: '18%' }}>现仓 → 共识仓位</th>
          <th style={{ width: '44%' }}>理由 / 支持策略</th>
        </tr>
      </thead>
      <tbody>
        {sorted.map((r) => {
          const isNew = r.action_advice === 'BUY_NEW';
          const cur = isNew ? 0 : r.weight_pct;
          return (
            <tr key={`${r.action_advice}:${r.symbol}`}>
              <td>
                <ActionTag a={r.action_advice} />
                <span className="sub"> {ACTION_LABEL[r.action_advice] ?? ''}</span>
              </td>
              <td style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                <span className="mono">{r.symbol}</span> <span className="sub">{r.name}</span>
                {isNew ? <div className="sub">未持有 · {r.strategy_votes} 策略共识</div> : null}
              </td>
              <td className="n">
                {pct(cur, 1)} → <b>{pct(r.consensus_target_weight_pct, 1)}</b>
                <div className="sub">
                  <span className={pnlCls(r.weight_gap_pct)}>{spct(r.weight_gap_pct, 1)}</span>
                </div>
              </td>
              <td style={{ overflow: 'hidden' }}>
                <div title={r.advice_reason} style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                  {r.advice_reason}
                </div>
                {r.supporting_strategies.length ? (
                  <div className="sub" title={r.supporting_strategies.join(' · ')} style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                    {r.supporting_strategies.slice(0, 3).join(' · ')}
                    {r.supporting_strategies.length > 3 ? ` +${r.supporting_strategies.length - 3}` : ''}
                  </div>
                ) : null}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function buildDockPrompt(d: BrokerPortfolioEvalResponse): string {
  const top = [...d.holdings]
    .sort((a, b) => b.weight_pct - a.weight_pct)
    .slice(0, 8)
    .map((h) => `${h.symbol}${h.name} 仓位${h.weight_pct.toFixed(1)}% 浮盈${h.unrealized_return_pct.toFixed(1)}% 建议${h.action_advice}（${h.advice_reason}）`)
    .join('；');
  const adds = d.rebalance_suggestions
    .filter((r) => r.action_advice === 'BUY_NEW')
    .slice(0, 5)
    .map((r) => `${r.symbol}${r.name}→${r.consensus_target_weight_pct.toFixed(1)}%`)
    .join('、');
  return (
    `请深度诊断我的同花顺实盘持仓（账户 ${d.account_label} · as_of ${d.as_of_date} · snapshot ${d.snapshot_id}）。` +
    `总资产 ${d.total_equity_cny.toFixed(0)} 元（现金 ${d.cash_cny.toFixed(0)}），今日盈亏 ${d.total_daily_pnl.toFixed(0)}，` +
    `浮动盈亏 ${d.total_unrealized_pnl.toFixed(0)}，策略共识重合度 ${d.strategy_overlap_pct.toFixed(1)}%，HHI ${d.concentration_hhi.toFixed(3)}，Top3 ${d.top3_weight_pct.toFixed(1)}%。` +
    `风险标记：${d.risk_flags.join('；') || '无'}。持仓：${top}。` +
    (adds ? `共识新建仓候选：${adds}。` : '') +
    '请指出最大的风险暴露、与 Top 策略共识的偏离、是否过度集中，并给出可执行且可证伪的调仓方案（仅作研究参考，不构成投资建议）。'
  );
}

export function TonghuashunPortfolioPanel() {
  const { apiOnline, dock } = useWorkbench();
  const [label, setLabel] = useState(DEFAULT_LABEL);
  const [activeLabel, setActiveLabel] = useState(DEFAULT_LABEL);
  const [cash, setCash] = useState('');
  const [holdingsText, setHoldingsText] = useState('');
  const [tradesText, setTradesText] = useState('');
  const [showTrades, setShowTrades] = useState(false);
  const [importOpen, setImportOpen] = useState<boolean | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [importErr, setImportErr] = useState<string | null>(null);
  const [imported, setImported] = useState<BrokerPortfolioEvalResponse | null>(null);
  const holdingsFile = useRef<HTMLInputElement>(null);
  const tradesFile = useRef<HTMLInputElement>(null);

  const evalApi = useApi<BrokerPortfolioEvalResponse>(apiOnline ? `broker-eval:${activeLabel}` : null, (s) =>
    quantApi.brokerEvaluate({ account_label: activeLabel }, s)
  );
  const d = imported ?? evalApi.data;
  const ready = !!d;
  const hasHoldings = !!d && d.positions_count > 0;
  const open = importOpen ?? !hasHoldings;

  const cashNum = cash.trim() === '' ? undefined : Number(cash.replace(/[,，\s]/g, ''));
  const cashInvalid = cashNum !== undefined && (!Number.isFinite(cashNum) || cashNum < 0);
  const canSubmit = apiOnline && !submitting && !cashInvalid && holdingsText.trim().length > 0;

  const loadFile = async (e: ChangeEvent<HTMLInputElement>, target: 'holdings' | 'trades') => {
    const f = e.target.files?.[0];
    e.target.value = '';
    if (!f) return;
    try {
      const text = await readTextFile(f);
      if (target === 'holdings') setHoldingsText(text);
      else {
        setTradesText(text);
        setShowTrades(true);
      }
      setImportErr(null);
    } catch (err) {
      setImportErr(`读取文件失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const fillSample = () => {
    setHoldingsText(SAMPLE_HOLDINGS);
    setTradesText(SAMPLE_TRADES);
    setShowTrades(true);
    setCash((c) => c || '50000');
    setImportErr(null);
  };

  const submit = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    setImportErr(null);
    const acct = label.trim() || DEFAULT_LABEL;
    try {
      const res = await quantApi.brokerImport({
        account_label: acct,
        broker: 'tonghuashun',
        holdings_text: holdingsText,
        trades_text: tradesText.trim() ? tradesText : undefined,
        cash_cny: cashNum,
        replace_existing: true
      });
      setImported(res);
      setActiveLabel(acct);
      setImportOpen(false);
    } catch (err) {
      setImportErr(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  const refresh = () => {
    setImported(null);
    evalApi.reload();
  };

  const flags = d?.risk_flags ?? [];
  const suggestions = d?.rebalance_suggestions ?? [];
  const actionable = suggestions.filter((r) => r.action_advice !== 'KEEP');
  const nExit = actionable.filter((r) => r.action_advice === 'EXIT').length;
  const nTrim = actionable.filter((r) => r.action_advice === 'TRIM').length;
  const nAdd = actionable.filter((r) => r.action_advice === 'ADD').length;
  const nNew = actionable.filter((r) => r.action_advice === 'BUY_NEW').length;
  const busy = (evalApi.loading && ready) || submitting;
  const noAccount = !ready && !!evalApi.error;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10, minWidth: 0 }}>
      <div className="notice info">
        <Icon name="shield" size={14} style={{ color: 'var(--sig)', flex: 'none', marginTop: 1 }} />
        <div style={{ flex: 1, minWidth: 0, lineHeight: 1.6 }}>
          <b>同花顺实盘接入 · 只读诊断，绝不下单</b>。同花顺个人客户端无官方开放账号 API，本系统不接入高危的模拟点击 / 外挂，提供两种安全方式：
          <div style={{ marginTop: 4 }}>
            <Tag tone="pass">方式 A · 立即可用</Tag> 从同花顺 PC/App 一键复制或上传 <b>资金股份（持仓）CSV/TSV</b> + <b>历史成交 / 交割单</b>，粘贴到下方即按 QuantLake 实时行情与 Top 策略共识诊断。
          </div>
          <div style={{ marginTop: 4 }}>
            <Tag tone="info">方式 B · Win4090 原生只读桥</Tag> 在 Win4090 侧运行券商 MiniQMT (<code>xtquant</code>) 只读桥（物理无下单权限），自动推送持仓到本面板：
            <div style={{ marginTop: 3, overflowX: 'auto' }}>
              <code style={{ whiteSpace: 'nowrap' }}>{BRIDGE_CMD}</code>{' '}
              <button type="button" className="btn sm" onClick={() => void navigator.clipboard?.writeText(BRIDGE_CMD)}>
                <Icon name="copy" size={11} />
                复制
              </button>
            </div>
          </div>
        </div>
      </div>

      <Panel
        title="导入同花顺持仓"
        prd="V5"
        sub={hasHoldings && d ? `${d.account_label} · ${d.positions_count} 持仓 · ${d.trades_count} 笔成交` : '粘贴 / 上传 → 实时评估'}
        tools={
          hasHoldings ? (
            <button type="button" className="btn sm" onClick={() => setImportOpen(!open)}>
              <Icon name={open ? 'down' : 'edit'} size={11} />
              {open ? '收起' : '重新导入'}
            </button>
          ) : undefined
        }
      >
        {open ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) minmax(0, 1fr)', gap: 8 }}>
              <div className="fld-g">
                <label htmlFor="ths-label">账户标签 account_label</label>
                <input id="ths-label" className="inp" value={label} onChange={(e) => setLabel(e.target.value)} placeholder={DEFAULT_LABEL} />
              </div>
              <div className="fld-g">
                <label htmlFor="ths-cash">可用现金 cash_cny（元）</label>
                <input
                  id="ths-cash"
                  className="inp mono"
                  inputMode="decimal"
                  value={cash}
                  onChange={(e) => setCash(e.target.value)}
                  placeholder="例如 50000"
                  style={cashInvalid ? { borderColor: 'var(--up)' } : undefined}
                />
              </div>
            </div>

            <div className="fld-g">
              <span className="lab">同花顺持仓表（资金股份）</span>
              <textarea
                className="inp code"
                rows={6}
                spellCheck={false}
                value={holdingsText}
                onChange={(e) => setHoldingsText(e.target.value)}
                placeholder={'证券代码\t证券名称\t股票余额\t可用余额\t成本价\t市价\n510300\t沪深300ETF\t20000\t20000\t3.850\t3.920'}
                style={{ whiteSpace: 'pre', overflow: 'auto' }}
              />
            </div>

            {showTrades ? (
              <div className="fld-g">
                <span className="lab">历史成交 / 交割单（可选，用于已实现盈亏）</span>
                <textarea
                  className="inp code"
                  rows={4}
                  spellCheck={false}
                  value={tradesText}
                  onChange={(e) => setTradesText(e.target.value)}
                  placeholder={'成交日期\t证券代码\t证券名称\t操作\t成交数量\t成交均价'}
                  style={{ whiteSpace: 'pre', overflow: 'auto' }}
                />
              </div>
            ) : null}

            {importErr ? (
              <div className="notice warn">
                <Icon name="warn" size={14} style={{ color: 'var(--up)', flex: 'none', marginTop: 1 }} />
                <div style={{ flex: 1, minWidth: 0 }}>
                  <b>导入失败</b> · {importErr}
                </div>
              </div>
            ) : null}

            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
              <input ref={holdingsFile} type="file" accept=".csv,.tsv,.txt,text/*" hidden onChange={(e) => void loadFile(e, 'holdings')} />
              <input ref={tradesFile} type="file" accept=".csv,.tsv,.txt,text/*" hidden onChange={(e) => void loadFile(e, 'trades')} />
              <button type="button" className="btn" onClick={() => holdingsFile.current?.click()}>
                <Icon name="file" size={12} />
                上传持仓文件
              </button>
              <button type="button" className="btn" onClick={() => tradesFile.current?.click()}>
                <Icon name="file" size={12} />
                上传成交单
              </button>
              {!showTrades ? (
                <button type="button" className="btn" onClick={() => setShowTrades(true)}>
                  + 历史成交 / 交割单
                </button>
              ) : null}
              <button type="button" className="btn" onClick={fillSample}>
                <Icon name="bolt" size={12} />
                填入同花顺示例体验
              </button>
              <span className="sub" style={{ color: 'var(--tx3)', fontSize: 10.5 }}>
                .csv/.tsv/.txt · UTF-8 / GBK 自动识别
              </span>
              <span style={{ flex: 1 }} />
              <button type="button" className="btn pri" disabled={!canSubmit} onClick={() => void submit()}>
                {submitting ? <i className="spin" /> : <Icon name="sync" size={12} />}
                导入并实时评估
              </button>
            </div>
          </div>
        ) : (
          <div className="sub" style={{ fontSize: 11 }}>
            已导入 <b>{d?.positions_count ?? 0}</b> 只持仓 · 现金 {fmtCny(d?.cash_cny)} · 导入于 {d?.imported_at?.slice(0, 19).replace('T', ' ') ?? '—'}。点击「重新导入」覆盖。
          </div>
        )}
      </Panel>

      <ApiNotice error={noAccount ? undefined : evalApi.error} what="实盘评估 /paper/holdings/evaluate" />
      {noAccount ? (
        <div className="notice warn">
          <Icon name="info" size={14} style={{ color: 'var(--warn)', flex: 'none', marginTop: 1 }} />
          <div style={{ flex: 1, minWidth: 0 }}>
            账户 <b className="mono">{activeLabel}</b> 暂无可评估数据（{evalApi.error?.message}）。请先在上方导入持仓，或启动方式 B 只读桥。
          </div>
        </div>
      ) : null}

      <div style={{ display: 'flex', gap: 10, alignItems: 'stretch' }}>
        <div className="kpis k5" style={{ flex: 1 }}>
          <Kpi
            label="账户总资产"
            value={d ? fmtCny(d.total_equity_cny) : '—'}
            sub={d ? <span>现金 {fmtCny(d.cash_cny)} · 持仓 {fmtCny(d.holdings_market_value)}</span> : undefined}
          />
          <Kpi
            label="今日实盘盈亏"
            value={d ? <Pnl v={d.total_daily_pnl} /> : '—'}
            sub={d ? <Pnl v={d.total_daily_return_pct} asPct /> : undefined}
          />
          <Kpi
            label="持仓浮动盈亏"
            value={d ? <Pnl v={d.total_unrealized_pnl} /> : '—'}
            sub={
              d ? (
                <span>
                  <Pnl v={d.total_unrealized_return_pct} asPct /> · 已实现 <Pnl v={d.realized_pnl_from_trades} />
                </span>
              ) : undefined
            }
          />
          <Kpi
            label="策略共识重合度"
            value={d ? pct(d.strategy_overlap_pct, 1) : '—'}
            sub={d ? <span>{d.positions_count} 持仓 · Top 策略投票</span> : undefined}
          />
          <Kpi
            label="集中度 HHI / Top3"
            value={d ? `${d.concentration_hhi.toFixed(3)} / ${pct(d.top3_weight_pct, 1)}` : '—'}
            sub={d && isNum(d.portfolio_vol_20d_ann_pct) ? <span>20d 年化波动 {pct(d.portfolio_vol_20d_ann_pct, 1)}</span> : undefined}
          />
        </div>
        <button type="button" className="btn" style={{ height: 'auto', padding: '0 12px' }} disabled={!apiOnline || evalApi.loading} onClick={refresh}>
          {evalApi.loading ? <i className="spin" /> : <Icon name="sync" size={12} />}
          刷新
        </button>
      </div>

      {d ? (
        <div className={`gs ${flags.length ? 'warn' : 'pass'}`} style={{ flexWrap: 'wrap', alignItems: 'flex-start' }}>
          <Tag tone={flags.length ? 'warn' : 'pass'}>{flags.length ? `${flags.length} 风险标记` : '无风险标记'}</Tag>
          <span style={{ display: 'flex', gap: 5, flexWrap: 'wrap', flex: 1, minWidth: 0 }}>
            {flags.map((f) => (
              <Tag key={f} tone={flagTone(f)} title={f}>
                {f}
              </Tag>
            ))}
            {!flags.length ? <span className="sub">未触发集中度 / 单票 / 回撤类告警</span> : null}
          </span>
          <Tag tone="mute" title={d.snapshot_id}>
            {d.bridge_status === 'miniqmt_readonly' ? 'MiniQMT 只读桥' : '导入快照'} · {d.as_of_date}
          </Tag>
          <button type="button" className="btn sm pri" onClick={() => dock.send(buildDockPrompt(d), { bot: 'quant-lead' })}>
            <Icon name="send" size={11} />
            发给 Quant-Lead 深度诊断我的持仓
          </button>
        </div>
      ) : null}

      <Panel title="当前持仓逐票诊断" prd="V5" flush busy={busy} sub={d ? `${d.holdings.length} 只 · 按仓位排序` : undefined}>
        <DataSlot height={150} ready={ready} loading={evalApi.loading} error={evalApi.error}>
          {() => <HoldingsTable rows={[...(d?.holdings ?? [])].sort((a, b) => b.weight_pct - a.weight_pct)} />}
        </DataSlot>
      </Panel>

      <Panel
        title="策略建议 · 新增 / 调仓对比"
        prd="V5"
        flush
        busy={busy}
        sub={
          d ? (
            <span>
              EXIT {nExit} · TRIM {nTrim} · ADD {nAdd} · BUY_NEW {nNew}
            </span>
          ) : undefined
        }
      >
        <DataSlot height={120} ready={ready} loading={evalApi.loading} error={evalApi.error}>
          {() =>
            actionable.length ? (
              <RebalanceTable rows={actionable} />
            ) : (
              <div className="empty" style={{ height: 100 }}>
                <b>ALIGNED</b>
                <span>当前持仓与 Top 策略共识基本一致，暂无调仓 / 新增建议</span>
              </div>
            )
          }
        </DataSlot>
      </Panel>

      <div className="solv">
        <Icon name="lock" size={11} />
        <span>只读诊断 · 不连接交易通道 · 建议仅供研究参考，不构成投资建议</span>
      </div>
    </div>
  );
}
