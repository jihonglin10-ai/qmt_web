/* ==========================================================================
   QuantPulse — 回测结果的「基准 / 归因 / 分段」展示
   --------------------------------------------------------------------------
   单独成文件的原因：backtest.js 已经 400+ 行，把「结果解读」再塞进去会
   变成一团。这里只负责把后端算好的数字**呈现**出来，不做任何计算 ——
   所有指标都由 app/core/benchmark.py 算，前端不许自己再算一遍，
   否则两处口径一旦不同，用户看到的数字会互相打架。
   ========================================================================== */
import { el, fmt, download, toCSV } from '../core.js';
import { LineChart, Heatmap, COLORS } from '../charts.js';

const LEVEL_CLS = { good: 'pos', warn: 'yl', bad: 'neg', flat: '' };
const LEVEL_ICON = { good: '✓', warn: '!', bad: '×', flat: '·' };

function k(label, value, cls = '', note = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + cls, text: String(value) }),
    note ? el('div', { class: 'metric-note', text: note }) : null);
}

function card(title, right) {
  return el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: title })),
      right || null));
}

/* ---------------------------------------------------------------- 评价结论 */
export function renderVerdict(host, res) {
  const b = res.benchmark || {};
  const dg = b.diagnosis || null;
  if (!dg || !dg.verdict) return;

  const v = dg.verdict;
  const box = card('回测评价', el('span', {
    class: 'tag ' + (LEVEL_CLS[v.level] === 'pos' ? 'gr'
      : LEVEL_CLS[v.level] === 'neg' ? 'rd' : 'dim'),
    text: v.level === 'good' ? '可用（仍需样本外）'
      : v.level === 'warn' ? '谨慎' : v.level === 'bad' ? '不建议' : '信息不足',
  }));

  box.append(el('div', {
    class: 'alert ' + (v.level === 'good' ? 'ok' : v.level === 'bad' ? 'err' : 'info'),
    style: { marginBottom: '12px' },
  },
    el('span', { class: 'ico', text: LEVEL_ICON[v.level] || '·' }),
    el('div', {}, el('b', { text: v.text }))));

  for (const it of dg.items || []) {
    box.append(el('div', {
      style: {
        padding: '9px 0',
        borderBottom: '1px solid rgba(255,255,255,.05)',
      },
    },
      el('div', { class: 'flex gap8', style: { alignItems: 'center' } },
        el('span', {
          class: 'tag ' + (LEVEL_CLS[it.level] === 'pos' ? 'gr'
            : LEVEL_CLS[it.level] === 'neg' ? 'rd' : 'dim'),
          text: LEVEL_ICON[it.level] || '·',
        }),
        el('b', { class: 'small', text: it.title })),
      el('div', { class: 'small faint mt8', style: { lineHeight: '1.75' },
        text: it.text })));
  }
  host.append(box);
}

/* ---------------------------------------------------------------- 归因 */
export function renderAttribution(host, res) {
  const b = res.benchmark || {};
  if (!b.enabled) {
    if (b.reason) {
      host.append(el('div', { class: 'alert info rise' },
        el('span', { class: 'ico', text: 'i' }),
        el('div', {}, el('b', { text: '未做基准对比：' }), b.reason)));
    }
    return;
  }
  const a = b.attr || {};
  const name = (b.meta && b.meta.name) || '基准';

  const box = card(`基准归因 · ${name}`, el('span', { class: 'tag cy',
    text: `${a.start} ~ ${a.end} · ${a.n_days} 个交易日` }));

  const row = el('div', { class: 'grid g4 mb12' });
  row.append(
    k('年化 alpha', fmt.pctSigned(a.alpha_annual, 2),
      a.alpha_annual > 0 ? 'pos' : 'neg',
      `t = ${fmt.sig(a.alpha_t, 2)}（|t|≥2 才算显著）`),
    k('beta', fmt.sig(a.beta, 2), 'cy',
      `市场涨 1% → 策略涨 ${fmt.sig(a.beta, 2)}%`),
    k('年化超额', fmt.pctSigned(a.excess_annual, 2),
      a.excess_annual > 0 ? 'pos' : 'neg',
      `策略 ${fmt.pctSigned(a.ann_return, 1)} vs 基准 ${fmt.pctSigned(a.bench_ann_return, 1)}`),
    k('信息比率', fmt.sig(a.info_ratio, 2),
      a.info_ratio > 0.5 ? 'cy' : '',
      `跟踪误差 ${fmt.pct(a.tracking_error, 1)}`),
  );
  box.append(row);

  const row2 = el('div', { class: 'grid g4 mb12' });
  row2.append(
    k('上行捕获', fmt.sig(a.up_capture, 2),
      a.up_capture > 1 ? 'pos' : '',
      '市场上涨时吃到的比例'),
    k('下行捕获', fmt.sig(a.down_capture, 2),
      a.down_capture < 1 ? 'pos' : 'neg',
      '理想 <1：跌得比市场少'),
    k('相关性', fmt.sig(a.corr, 2), '',
      '过高说明基本是基准的复制'),
    k('累计超额', fmt.pctSigned(a.excess_total, 2),
      a.excess_total > 0 ? 'pos' : 'neg',
      `${fmt.pctSigned(a.total_return, 1)} vs ${fmt.pctSigned(a.bench_total_return, 1)}`),
  );
  box.append(row2);

  const chartHost = el('div');
  box.append(chartHost);
  host.append(box);

  // 净值对比：两条都归一化成「累计收益」，直接看得出谁跑赢
  requestAnimationFrame(() => {
    const curve = a.curve || [];
    if (!curve.length) return;
    new LineChart(chartHost, {
      height: 280,
      yFmt: v => (v * 100).toFixed(0) + '%',
      includeZero: true,
      series: [
        { name: '策略', color: COLORS.cy, width: 2, fill: true,
          points: curve.map(p => [new Date(p.date).getTime(), p.nav]) },
        { name, color: COLORS.yl, width: 1.6, dash: [5, 4],
          points: curve.map(p => [new Date(p.date).getTime(), p.bench]) },
      ],
      xFmt: v => new Date(v).toISOString().slice(0, 7),
    });
  });
}

/* ---------------------------------------------------------------- 逐年 */
export function renderYearly(host, res) {
  const b = res.benchmark || {};
  const rows = (b.enabled && b.yearly && b.yearly.length)
    ? b.yearly
    : Object.entries(res.yearly || {}).map(([y, v]) => ({
      year: y, strategy: v, bench: null, excess: null, win: null,
    }));
  if (!rows.length) return;

  const hasBench = rows.some(r => r.bench !== null && r.bench !== undefined);
  const box = card('逐年表现', hasBench
    ? el('span', { class: 'tag cy', text: '含基准与超额' })
    : el('span', { class: 'tag dim', text: '未选基准' }));

  const th = ['年份', '策略收益'];
  if (hasBench) th.push('基准收益', '超额', '结果');
  const t = el('table', { class: 'table' },
    el('thead', {}, el('tr', {}, ...th.map((h, i) =>
      el('th', { class: i === 0 ? '' : 'right', text: h })))),
    el('tbody', {}, ...rows.map(r => {
      const tds = [
        el('td', { class: 'mono', text: r.year }),
        el('td', { class: 'right ' + (r.strategy > 0 ? 'pos' : 'neg'),
          text: fmt.pctSigned(r.strategy, 2) }),
      ];
      if (hasBench) {
        tds.push(
          el('td', { class: 'right faint',
            text: r.bench === null || r.bench === undefined ? '—' : fmt.pctSigned(r.bench, 2) }),
          el('td', { class: 'right ' + ((r.excess || 0) > 0 ? 'pos' : 'neg'),
            text: r.excess === null || r.excess === undefined ? '—' : fmt.pctSigned(r.excess, 2) }),
          el('td', { class: 'right',
            text: r.win === null || r.win === undefined ? '—' : (r.win ? '✓ 跑赢' : '× 落后') }),
        );
      }
      return el('tr', {}, ...tds);
    })));
  box.append(el('div', { class: 'table-wrap' }, t));

  // 逐年柱图（策略 vs 基准并排更直观，但组件只支持单序列，这里画策略）
  const chartHost = el('div', { class: 'mt12' });
  box.append(chartHost);
  host.append(box);

  requestAnimationFrame(async () => {
    const { BarChart } = await import('../charts.js');
    new BarChart(chartHost, {
      height: 180,
      yFmt: v => (v * 100).toFixed(0) + '%',
      items: rows.map(r => ({ label: r.year, v: r.strategy })),
    });
  });
}

/* ---------------------------------------------------------------- 逐月 */
export function renderMonthly(host, res) {
  const b = res.benchmark || {};
  const hasBench = b.enabled && (b.monthly || []).length > 0;
  const rows = hasBench
    ? b.monthly
    : (res.monthly || []).map(m => ({ month: m.month, strategy: m.ret, bench: null, excess: null }));
  if (!rows.length) return;

  const box = card(hasBench ? '逐月表现与超额' : '逐月收益',
    hasBench ? el('span', { class: 'tag cy', text: '超额 = 策略 − 基准' }) : null);

  // 超额热力图：一眼看出「哪几个月跑赢」
  if (hasBench) {
    const byYear = {};
    for (const r of rows) {
      const [y, mo] = r.month.split('-');
      byYear[y] = byYear[y] || {};
      byYear[y][parseInt(mo, 10) - 1] = r.excess;
    }
    const hRows = Object.keys(byYear).sort().map(y => ({
      label: y,
      cells: Array.from({ length: 12 }, (_, i) => ({
        v: byYear[y][i] ?? null,
        label: `${y}-${String(i + 1).padStart(2, '0')}`,
      })),
    }));
    const hHost = el('div', { class: 'mb12' });
    box.append(el('div', { class: 'lbl mb8', text: '月度超额热力图（绿=跑赢，红=落后）' }), hHost);
    requestAnimationFrame(() => {
      new Heatmap(hHost, {
        rows: hRows,
        cols: ['1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12'],
      });
    });
  }

  const th = ['月份', '策略'];
  if (hasBench) th.push('基准', '超额');
  const t = el('table', { class: 'table' },
    el('thead', {}, el('tr', {}, ...th.map((h, i) =>
      el('th', { class: i === 0 ? '' : 'right', text: h })))),
    el('tbody', {}, ...rows.slice().reverse().map(r => {
      const tds = [
        el('td', { class: 'mono', text: r.month }),
        el('td', { class: 'right ' + (r.strategy > 0 ? 'pos' : 'neg'),
          text: fmt.pctSigned(r.strategy, 2) }),
      ];
      if (hasBench) {
        tds.push(
          el('td', { class: 'right faint',
            text: r.bench === null ? '—' : fmt.pctSigned(r.bench, 2) }),
          el('td', { class: 'right ' + ((r.excess || 0) > 0 ? 'pos' : 'neg'),
            text: r.excess === null ? '—' : fmt.pctSigned(r.excess, 2) }),
        );
      }
      return el('tr', {}, ...tds);
    })));
  box.append(el('div', { class: 'table-wrap scroll-y', style: { maxHeight: '420px' } }, t));

  box.append(el('div', { class: 'flex gap6 mt12' },
    el('button', {
      class: 'btn sm ghost', text: '导出逐月 CSV',
      onclick: () => download('monthly.csv', toCSV(rows.map(r => ({
        month: r.month,
        策略: r.strategy,
        基准: r.bench ?? '',
        超额: r.excess ?? '',
      }))), 'text/csv'),
    })));
  host.append(box);
}

/* ---------------------------------------------------------------- 逐日 */
export function renderDaily(host, res) {
  const b = res.benchmark || {};
  const daily = (b.enabled && (b.daily || []).length) ? b.daily : null;

  // 没有基准时用 nav + 回撤自己拼一份逐日表，保证「逐日能看到」不依赖基准
  const rows = daily || (res.nav || []).map(([d, v], i) => {
    const prev = i > 0 ? res.nav[i - 1][1] : null;
    const ddMap = new Map((res.drawdown || []).map(([dd, dv]) => [dd, dv]));
    return {
      date: d, nav: v,
      ret: prev ? v / prev - 1 : null,
      bench_ret: null, excess: null,
      dd: ddMap.has(d) ? ddMap.get(d) : null,
    };
  });
  if (!rows.length) return;

  const box = card(`逐日明细（${fmt.int(rows.length)} 个交易日）`,
    el('div', { class: 'flex gap6' },
      el('button', {
        class: 'btn sm ghost', text: '导出逐日 CSV',
        onclick: () => download('daily.csv', toCSV(rows.map(r => ({
          date: r.date, nav: r.nav,
          当日收益: r.ret ?? '',
          基准收益: r.bench_ret ?? '',
          超额: r.excess ?? '',
          回撤: r.dd ?? '',
        }))), 'text/csv'),
      })));

  const hasBench = rows.some(r => r.bench_ret !== null && r.bench_ret !== undefined);
  const th = ['日期', '净值', '当日收益'];
  if (hasBench) th.push('基准收益', '超额');
  th.push('回撤');

  const tb = el('tbody');
  for (const r of rows.slice().reverse()) {
    const tds = [
      el('td', { class: 'mono small', text: r.date }),
      el('td', { class: 'right mono', text: fmt.money(r.nav) }),
      el('td', { class: 'right ' + ((r.ret || 0) > 0 ? 'pos' : (r.ret || 0) < 0 ? 'neg' : ''),
        text: r.ret === null ? '—' : fmt.pctSigned(r.ret, 2) }),
    ];
    if (hasBench) {
      tds.push(
        el('td', { class: 'right faint',
          text: r.bench_ret === null || r.bench_ret === undefined ? '—' : fmt.pctSigned(r.bench_ret, 2) }),
        el('td', { class: 'right ' + ((r.excess || 0) > 0 ? 'pos' : (r.excess || 0) < 0 ? 'neg' : ''),
          text: r.excess === null || r.excess === undefined ? '—' : fmt.pctSigned(r.excess, 2) }),
      );
    }
    tds.push(el('td', { class: 'right neg',
      text: r.dd === null || r.dd === undefined ? '—' : fmt.pct(r.dd, 2) }));
    tb.append(el('tr', {}, ...tds));
  }

  const t = el('table', { class: 'table' },
    el('thead', {}, el('tr', {}, ...th.map((h, i) =>
      el('th', { class: i === 0 ? '' : 'right', text: h })))),
    tb);
  box.append(el('div', { class: 'table-wrap scroll-y', style: { maxHeight: '520px' } }, t));
  box.append(el('div', { class: 'faint xs mt8',
    text: '表格按日期倒序（最新在上）。首行没有「当日收益」是因为第一天没有前收。' }));
  host.append(box);
}
