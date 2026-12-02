/* ==========================================================================
   QuantPulse — 总览页
   ========================================================================== */
import { API, el, fmt, $, toastErr, pnlClass } from '../core.js';
import { LineChart, BarChart } from '../charts.js';
import { refreshDatasets } from '../app.js';

export async function renderDashboard(view, { state }) {
  await refreshDatasets();
  const datasets = state.datasets;
  const ds = datasets.find(d => d.id === state.datasetId);

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm', text: '刷新',
    onclick: () => renderDashboard($('#view'), { state }),
  }));

  /* ---------------- 顶部指标 ---------------- */
  const kpis = el('div', { class: 'grid g4 rise' });
  /* ★ 行数不做跨集相加：三个数据集的市场交易日大量重叠，
     21810+7272+2424=31506 会让人以为有 3 万行可用数据，其实
     大量是同一只票同一交易日的重复副本。这里只报"当前选中数据集"
     的真实行数，口径清楚且不会虚增。 */
  const curRows = ds ? (ds.n_rows || 0) : 0;
  /* ★ 标的数不能用 sum(n_codes)：同一只票出现在 3 个数据集里会被数 3 次，
     指标虚高（实测 18 只被显示成 26 只）。用后端 DISTINCT 去重值；
     后端没给时退回 sum 并在文案里标注「含重复」。 */
  const distinct = state.distinctCodes || 0;
  const summed = datasets.reduce((a, d) => a + (d.n_codes || 0), 0);
  const useDistinct = distinct > 0;
  const totalCodes = useDistinct ? distinct : summed;

  kpis.append(
    metric('数据集', datasets.length, 'cy', '本地已导入'),
    metric('标的覆盖', fmt.int(totalCodes), '',
           (ds ? `${ds.name} · ${fmt.int(curRows)} 行` : '尚未导入数据')
           + (useDistinct ? '（跨集去重）' : '')),
    metric('本地因子', (state.factors || []).length, 'mg', '因子库条目'),
    metric('最新交易日', ds ? fmt.date(ds.end_date) : '—', 'yl', ds ? ds.name : '尚未导入数据'),
  );
  view.append(kpis);

  if (!datasets.length) {
    view.append(el('div', { class: 'card rise' },
      el('div', { class: 'empty' },
        el('b', { text: '还没有数据' }),
        el('div', { text: '前往「数据仓库」导入 iQuant datadir，或上传 CSV 即可开始。' })),
      el('div', { class: 'flex center gap8 mt16', style: { justifyContent: 'center' } },
        el('button', {
          class: 'btn mg', text: '▶ 去导入数据',
          onclick: () => { location.hash = '#/data'; },
        }))));
    return;
  }

  /* ---------------- 数据健康度 ---------------- */
  let overview = null;
  try {
    overview = await API.get(`/datasets/${ds.id}/overview?limit=600`);
  } catch (e) {
    toastErr('读取概览失败：' + e.message);
  }

  const row = el('div', { class: 'grid g-side rise' });

  const chartCard = el('div', { class: 'card' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '全市场日成交额（亿元）' })),
      el('span', { class: 'tag dim', text: ds.name })));
  const chartHost = el('div');
  chartCard.append(chartHost);
  row.append(chartCard);

  const side = el('div');
  side.append(infoCard('数据口径', [
    ['来源', ds.source === 'iquant_datadir' ? 'iQuant 本地 DAT' : 'CSV 上传'],
    ['复权', ds.meta?.adjusted ? '前复权（自算因子）' : '未复权'],
    ['区间', `${fmt.date(ds.start_date)} → ${fmt.date(ds.end_date)}`],
    ['标的数', fmt.int(ds.n_codes)],
    ['总行数', fmt.int(ds.n_rows)],
    ['解析失败', ds.meta?.failed ?? 0],
  ]));
  side.append(el('div', { class: 'alert info mt0', style: { marginTop: '16px' } },
    el('span', { class: 'ico', text: 'i' }),
    el('div', { html:
      '回测口径：<b>T 收盘出信号 → T+1 开盘成交</b>，含佣金/印花税/滑点。' +
      '本地 DAT 保留了历史上存续的标的，但 <b>ST 与停牌状态未做点对点标注</b>。' })));
  row.append(side);
  view.append(row);

  if (overview) {
    // 延迟到挂载后绘制（需要 clientWidth）
    requestAnimationFrame(() => {
      new LineChart(chartHost, {
        height: 250,
        series: [{
          name: '成交额', color: '#00f0ff', fill: true, width: 1.4,
          points: overview.series.map(p => [new Date(p.date).getTime(), p.amount_yi]),
        }],
        xFmt: v => new Date(v).toISOString().slice(0, 7),
        yFmt: v => v >= 100 ? (v / 100).toFixed(0) + '百' : v.toFixed(0),
      });
    });
  }

  /* ---------------- 数据集列表 ---------------- */
  const listCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '已装载数据集' })),
      el('button', { class: 'btn sm ghost', text: '+ 新建', onclick: () => { location.hash = '#/data'; } })));

  const wrap = el('div', { class: 'table-wrap' });
  const tb = el('table');
  tb.innerHTML = `<thead><tr>
    <th>名称</th><th>来源</th><th class="num">标的</th><th class="num">行数</th>
    <th>起</th><th>止</th><th>复权</th><th></th></tr></thead>`;
  const body = el('tbody');
  for (const d of datasets) {
    const tr = el('tr');
    tr.append(
      el('td', { text: d.name }),
      el('td', {}, el('span', { class: 'tag ' + (d.source === 'csv' ? 'vi' : 'cy'), text: d.source === 'csv' ? 'CSV' : 'DAT' })),
      el('td', { class: 'num', text: fmt.int(d.n_codes) }),
      el('td', { class: 'num', text: fmt.int(d.n_rows) }),
      el('td', { class: 'dim', text: fmt.date(d.start_date) }),
      el('td', { class: 'dim', text: fmt.date(d.end_date) }),
      el('td', {}, el('span', { class: 'tag ' + (d.meta?.adjusted ? 'gr' : 'dim'), text: d.meta?.adjusted ? '前复权' : '原始' })),
      el('td', { class: 'right' },
        el('button', {
          class: 'btn sm ghost', text: '设为当前',
          onclick: async () => {
            state.datasetId = d.id;
            localStorage.setItem('qp_ds', d.id);
            renderDashboard($('#view'), { state });
          },
          disabled: d.id === state.datasetId,
        })),
    );
    body.append(tr);
  }
  tb.append(body);
  wrap.append(tb);
  listCard.append(wrap);
  view.append(listCard);

  /* ---------------- 因子库速览 ---------------- */
  if (state.factors && state.factors.length) {
    const fc = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '因子库' })),
        el('span', { class: 'tag dim', text: `${state.factors.length} 条` })));
    const fwrap = el('div', { class: 'table-wrap', style: { maxHeight: '300px' } });
    const ftb = el('table');
    ftb.innerHTML = '<thead><tr><th>名称</th><th>类别</th><th>方向</th><th>表达式</th><th>来源</th></tr></thead>';
    const fb = el('tbody');
    for (const f of state.factors.slice(0, 30)) {
      fb.append(el('tr', {},
        el('td', { text: f.name }),
        el('td', {}, el('span', { class: 'tag dim', text: f.category || 'custom' })),
        el('td', {}, el('span', { class: 'tag ' + (f.direction > 0 ? 'rd' : 'gr'), text: f.direction > 0 ? '正向' : '反向' })),
        el('td', { class: 'dim mono', style: { maxWidth: '420px', overflow: 'hidden', textOverflow: 'ellipsis' }, text: f.expression }),
        el('td', { class: 'dim', text: f.source === 'builtin' ? '内置' : '自建' })));
    }
    ftb.append(fb);
    fwrap.append(ftb);
    fc.append(fwrap);
    view.append(fc);
  }
}

function metric(label, value, cls = '', note = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + cls, text: String(value) }),
    note ? el('div', { class: 'metric-note', text: note }) : null);
}

function infoCard(title, rows) {
  const c = el('div', { class: 'card' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: title }))));
  const wrap = el('div');
  for (const [k, v] of rows) {
    wrap.append(el('div', {
      class: 'flex between',
      style: { padding: '7px 0', borderBottom: '1px solid rgba(169,194,217,.06)', fontSize: '12px' },
    }, el('span', { class: 'dim', text: k }),
       el('span', { class: 'mono', style: { color: 'var(--tx-hi)' }, text: String(v) })));
  }
  c.append(wrap);
  return c;
}