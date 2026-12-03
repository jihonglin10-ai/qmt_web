/* ==========================================================================
   QuantPulse — 行情页
   市场概览 + 标的搜索 + 日 K 线
   ========================================================================== */
import { API, el, fmt, $, toastErr } from '../core.js';
import { LineChart, BarChart, COLORS } from '../charts.js';
import { refreshDatasets } from '../app.js';

export async function renderMarket(view, { state }) {
  /* 页面内部会重新调用本函数（刷新/删除后重建），必须自己先清空容器，
     否则内容会一层层叠加、顶栏按钮也会越积越多。 */
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';

  await refreshDatasets();
  const ds = state.datasets.find(d => d.id === state.datasetId);

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm', text: '刷新',
    onclick: () => renderMarket($('#view'), { state }),
  }));

  if (!ds) {
    view.append(el('div', { class: 'card rise' },
      el('div', { class: 'empty' },
        el('b', { text: '还没有数据' }),
        el('div', { text: '行情页基于本地数据集。先去「数据仓库」导入一份数据。' }))));
    return;
  }

  /* ---------------- 市场概览 ---------------- */
  let ov = null;
  try {
    ov = await API.get(`/market/overview?dataset_id=${encodeURIComponent(ds.id)}`);
  } catch (e) {
    toastErr('概览加载失败：' + e.message);
  }

  if (ov && !ov.empty) {
    const kp = el('div', { class: 'grid g4 rise' });
    kp.append(
      metric('最新交易日', ov.as_of, 'cy', `${ov.codes} 只标的 · ${ov.days} 个交易日`),
      metric('涨跌家数', `${ov.breadth.up} / ${ov.breadth.down}`, 'mg',
        `上涨占比 ${fmt.pct(ov.breadth.ratio, 1)}`),
      metric('当日成交额', fmt.money(ov.amount.total), 'yl',
        `中位数 ${fmt.money(ov.amount.median)}`),
      metric('近 20 日中位涨幅', fmt.pctSigned(ov.ret20.median), '',
        `最强 ${ov.ret20.best?.code || '—'} ${fmt.pctSigned(ov.ret20.best?.ret)}`),
    );
    view.append(kp);

    /* 等权指数曲线 */
    const card = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title', text: '等权指数（数据集内标的均价，近 120 日）' }),
        el('div', { class: 'chip', text: '单位：元' })));
    const host = el('div', { class: 'chart-box' });
    card.append(host);
    view.append(card);
    requestAnimationFrame(() => {
      const pts = (ov.index || []).map(p => [new Date(p.date).getTime(), p.close]);
      new LineChart(host, {
        height: 220,
        series: [{ name: '等权指数', points: pts, color: COLORS.cy, width: 2, fill: true }],
        xFmt: v => new Date(v).toISOString().slice(0, 7),
      });
    });

    /* 涨跌榜 */
    const movers = el('div', { class: 'grid g2 rise' });
    const upList = (ov.movers || []).filter(m => m.chg > 0).sort((a, b) => b.chg - a.chg);
    const dnList = (ov.movers || []).filter(m => m.chg < 0).sort((a, b) => a.chg - b.chg);
    movers.append(
      listCard('涨幅榜', upList, 'pos'),
      listCard('跌幅榜', dnList, 'neg'),
    );
    view.append(movers);
  }

  /* ---------------- 标的查询 + K 线 ---------------- */
  const codeInput = el('input', {
    type: 'text', placeholder: '输入代码或名称，如 600519 / 茅台',
    style: { flex: '1' },
  });
  const daysSel = el('select', {},
    ...[60, 120, 250, 500, 1000].map(n =>
      el('option', { value: String(n), text: `${n} 日` })));
  daysSel.value = '250';

  const resultBox = el('div', { class: 'mt16' });

  async function loadKline(code) {
    resultBox.innerHTML = '';
    resultBox.append(el('div', { class: 'faint small', text: '加载中…' }));
    try {
      const r = await API.get(
        `/market/kline?code=${encodeURIComponent(code)}&days=${daysSel.value}`
        + `&dataset_id=${encodeURIComponent(ds.id)}`);
      resultBox.innerHTML = '';
      const bars = r.bars || [];
      if (!bars.length) {
        resultBox.append(el('div', { class: 'empty' }, el('b', { text: '没有 K 线数据' })));
        return;
      }
      const srcTag = r.source === 'local' ? '本地数据集' : '在线源（延迟）';
      const head = el('div', { class: 'flex gap8 mb12' },
        el('b', { text: r.code }),
        el('span', { class: 'chip', text: srcTag }),
        el('span', { class: 'chip', text: `复权：${r.adjust}` }),
        el('span', { class: 'faint small', text: `${bars.length} 根` }));
      resultBox.append(head);

      const last = bars[bars.length - 1];
      const prev = bars.length > 1 ? bars[bars.length - 2] : last;
      const chg = prev.close ? (last.close / prev.close - 1) : 0;
      const kp = el('div', { class: 'grid g4 mb12' });
      kp.append(
        metric('最新收盘', fmt.num(last.close, 3), '', last.date),
        metric('涨跌幅', fmt.pctSigned(chg), chg >= 0 ? 'pos' : 'neg', '相对前一日'),
        metric('成交量', fmt.int(last.volume), 'cy', '手'),
        metric('成交额', fmt.money(last.amount), 'yl', '元'),
      );
      resultBox.append(kp);

      const chost = el('div', { class: 'chart-box' });
      resultBox.append(el('div', { class: 'card' },
        el('div', { class: 'card-head' },
          el('div', { class: 'card-title', text: '收盘价' })),
        chost));
      requestAnimationFrame(() => {
        new LineChart(chost, {
          height: 240,
          series: [{
            name: 'close',
            points: bars.map(b => [new Date(b.date).getTime(), b.close]),
            color: COLORS.cy, width: 2, fill: true,
          }],
          xFmt: v => new Date(v).toISOString().slice(0, 10),
        });
      });

      const vhost = el('div', { class: 'chart-box' });
      resultBox.append(el('div', { class: 'card mt12' },
        el('div', { class: 'card-head' },
          el('div', { class: 'card-title', text: '成交量（手）' })),
        vhost));
      requestAnimationFrame(() => {
        new BarChart(vhost, {
          height: 140,
          items: bars.map(b => ({ label: b.date, v: b.volume || 0 })),
          yFmt: v => fmt.int(v),
        });
      });
    } catch (e) {
      resultBox.innerHTML = '';
      resultBox.append(el('div', { class: 'alert err' },
        el('span', { class: 'ico', text: '×' }),
        el('div', {}, el('b', { text: '取数失败：' }), String(e.message || e))));
    }
  }

  const searchBtn = el('button', {
    class: 'btn', text: '查询',
    onclick: () => {
      const q = codeInput.value.trim();
      if (!q) return;
      loadKline(q);
    },
  });

  const card = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: '标的行情' }),
      el('div', { class: 'chip', text: '本地优先，缺失则走在线源' })),
    el('div', { class: 'flex gap8' }, codeInput, daysSel, searchBtn),
    resultBox);
  view.append(card);

  /* 默认展示数据集里第一只票，避免页面空着 */
  const firstCode = (ov?.movers || [])[0]?.code;
  if (firstCode) {
    codeInput.value = firstCode;
    loadKline(firstCode);
  }
}

/* ---------------------------------------------------------------- 小组件 */
function metric(label, value, kind = '', note = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + kind, text: String(value) }),
    note ? el('div', { class: 'metric-note', text: note }) : null);
}

function listCard(title, rows, cls) {
  const c = el('div', { class: 'card' },
    el('div', { class: 'card-head' }, el('div', { class: 'card-title', text: title })));
  if (!rows.length) {
    c.append(el('div', { class: 'empty', text: '无数据' }));
    return c;
  }
  const tb = el('table', { class: 'table' },
    el('thead', {}, el('tr', {},
      el('th', { text: '代码' }), el('th', { class: 'right', text: '涨跌幅' }))),
    el('tbody', {}, ...rows.map(r => el('tr', {},
      el('td', { class: 'mono', text: r.code }),
      el('td', { class: 'right ' + cls, text: fmt.pctSigned(r.chg) })))));
  c.append(el('div', { class: 'table-wrap' }, tb));
  return c;
}
