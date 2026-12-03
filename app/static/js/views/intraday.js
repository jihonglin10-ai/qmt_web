/* ==========================================================================
   QuantPulse — 日内雷达
   3 秒快照（报价 + 分笔 + 内外盘）/ 当日分时 / 本地 1 分钟线

   ★ 这一页的核心是"实时"，所以有三件事必须做对：
     1. 轮询必须可关 —— 切走页面、页面隐藏、用户手动关，三处都要停，
        否则一个后台标签页能一直对着对端接口打。
     2. 内外盘要标口径 —— 全天累计（报价接口）和"最近 N 笔"是两回事，
        混着显示会被当成同一个数。
     3. 分钟数据的真实深度要照实说 —— 本机个股只有 5 天，
        不写清楚用户会以为能拉几个月。
   ========================================================================== */
import { API, el, fmt, $, toastErr } from '../core.js';
import { LineChart, COLORS } from '../charts.js';

const LS_CODE = 'qp_intraday_code';
const LS_POLL = 'qp_intraday_poll';

let POLL_TIMER = null;       // 单例定时器：重复进入页面不会叠加
let POLL_ALIVE = false;      // 页面卸载后置 false，避免回调继续写已废弃的 DOM

export function stopIntradayPoll() {
  POLL_ALIVE = false;
  if (POLL_TIMER) { clearInterval(POLL_TIMER); POLL_TIMER = null; }
}

export async function renderIntraday(view) {
  stopIntradayPoll();
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';
  POLL_ALIVE = true;

  let code = localStorage.getItem(LS_CODE) || '600519.SH';
  let polling = (localStorage.getItem(LS_POLL) ?? '1') === '1';

  /* ==================== 标的选择 ==================== */
  const codeInput = el('input', {
    type: 'text', value: code, placeholder: '600519.SH / 000001.SZ / 000300.SH',
    style: { width: '170px' },
    onkeydown: e => { if (e.key === 'Enter') applyCode(codeInput.value.trim()); },
  });

  // 常用标的清单：B 端用户最想看的就这几个（指数 + 高流动性个股）。
  // 不用地的数据集代码列表 —— 数据集里的票不一定有分钟数据，选了也是空图。
  const PRESETS = [
    ['000001.SH', '上证指数'], ['000300.SH', '沪深300'],
    ['399001.SZ', '深证成指'], ['399006.SZ', '创业板指'],
    ['600519.SH', '贵州茅台'], ['600000.SH', '浦发银行'],
    ['000001.SZ', '平安银行'], ['601318.SH', '中国平安'],
    ['300750.SZ', '宁德时代'],
  ];
  const quick = el('select', {
    onchange: () => { if (quick.value) applyCode(quick.value); },
  }, el('option', { value: '', text: '常用标的…' }),
    ...PRESETS.map(([c, n]) => el('option', { value: c, text: `${n} ${c}` })));

  /* ==================== 报价卡 ==================== */
  const quoteCard = el('div', { class: 'card rise mb12' });
  const lanesHost = el('div', { class: 'grid g4' });
  const flowHost = el('div', { class: 'mt12' });
  const headTag = el('span', { class: 'tag dim', text: '—' });

  quoteCard.append(
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'),
          el('span', { text: '实时快照' })),
        el('div', { class: 'card-desc',
          text: '3 秒轮询：报价 + 最近成交 + 内外盘。后端缓存 2 秒，'
              + '多标签页同时看也不会把对端接口打爆。' })),
      el('div', { class: 'flex gap6' },
        codeInput, quick,
        el('button', {
          class: 'btn sm', text: '查看',
          onclick: () => applyCode(codeInput.value.trim()),
        }),
        headTag)),
    lanesHost, flowHost);

  /* ==================== 分笔 + 分时 ==================== */
  const tapeCard = el('div', { class: 'card rise' });
  const tapeBody = el('div', { class: 'table-wrap scroll-y', style: { maxHeight: '52vh' } },
    el('div', { class: 'empty', text: '加载中…' }));

  tapeCard.append(
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '逐笔成交' })),
        el('div', { class: 'card-desc',
          text: 'B = 主动买（外盘）、S = 主动卖（内盘）、M = 中性。'
              + '取的是当日末页，收盘后看到的就是收盘集合竞价。' })),
      el('div', { class: 'flex gap6' },
        el('span', { class: 'chip', id: 'tape-count', text: '—' }))),
    tapeBody);

  const chartCard = el('div', { class: 'card rise' });
  const chartHost = el('div', { style: { height: '230px' } });
  const chartSel = el('select', {
    onchange: () => drawChart(),
  },
    el('option', { value: 'fenshi', text: '当日分时（在线）' }),
    el('option', { value: 'minute', text: '1 分钟收盘（本地）' }));

  chartCard.append(
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '走势' })),
        el('div', { class: 'card-desc', id: 'chart-desc',
          text: '分时来自腾讯在线接口，成交量是当日累计值。' })),
      chartSel),
    chartHost);

  /* ==================== 分钟数据窗口 ==================== */
  const metaCard = el('div', { class: 'card rise mt12' });
  const metaBody = el('div', { class: 'small faint', text: '检测中…' });
  metaCard.append(
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'),
          el('span', { text: '本地分钟数据窗口' })),
        el('div', { class: 'card-desc',
          text: 'iQuant 默认只保留最近几天的个股分钟线。'
              + '这份数据决定「分钟级回测」能用多长样本。' })),
      el('button', {
        class: 'btn sm ghost', text: '刷新',
        onclick: () => { loadMeta(); loadBars(); },
      })),
    metaBody);

  /* ==================== 顶栏动作 ==================== */
  const pollChip = el('button', { class: 'btn sm', text: '' });
  const paintPoll = () => {
    pollChip.textContent = polling ? '● 轮询中（3s）' : '○ 已暂停';
    pollChip.classList.toggle('mg', polling);
    pollChip.classList.toggle('ghost', !polling);
  };
  pollChip.addEventListener('click', () => {
    polling = !polling;
    localStorage.setItem(LS_POLL, polling ? '1' : '0');
    paintPoll();
    if (polling) { refresh(); startPoll(); } else { stopIntradayPoll(); }
  });
  paintPoll();

  $('#topbar-actions').append(
    pollChip,
    el('button', { class: 'btn sm ghost', text: '刷新', onclick: () => refresh() }));

  /* ==================== 装配 ==================== */
  view.append(quoteCard,
    el('div', { class: 'grid g2', style: { gap: '12px' } }, tapeCard, chartCard),
    metaCard);

  /* ==================== 数据加载 ==================== */
  let lastTape = null;
  let lastBars = null;

  function applyCode(c) {
    c = (c || '').toUpperCase().replace(/\s/g, '');
    if (!c) { toastErr('请输入标的代码'); return; }
    code = c;
    codeInput.value = c;
    localStorage.setItem(LS_CODE, c);
    quick.value = '';
    refresh();
  }

  function paintQuote(t) {
    lanesHost.innerHTML = '';
    const q = t.quote;
    if (!q) {
      lanesHost.append(el('div', { class: 'empty', text: t.error || '没有报价' }));
      return;
    }
    const chg = q.prev_close ? q.price / q.prev_close - 1 : null;
    const up = chg !== null && chg >= 0;
    // A 股习惯：涨红跌绿
    // ★ 本项目的配色类名与直觉相反：.pos = 红（涨）、.neg = 绿（跌）。
    //   按西方习惯写成 up?'neg' 会让上涨显示成绿色。
    const cls = chg === null ? '' : (up ? 'pos' : 'neg');
    headTag.textContent = q.source || '—';

    lanesHost.append(
      lane('最新价', fmt.num(q.price, 2), cls,
        chg === null ? '' : fmt.pctSigned(chg)),
      lane('今开 / 昨收', `${fmt.num(q.open, 2)} / ${fmt.num(q.prev_close, 2)}`, '',
        q.high ? `高 ${fmt.num(q.high, 2)} 低 ${fmt.num(q.low, 2)}` : ''),
      lane('成交额', fmt.money(q.amount), 'cy',
        `量 ${fmt.money(q.volume * 100)} 股`),
      lane('换手 / 市盈', `${fmt.num(q.turnover, 2)}% / ${fmt.num(q.pe, 1)}`, 'mg',
        `总市值 ${fmt.money(q.market_cap)}`),
    );

    /* 内外盘：必须写清口径，否则会被当成同一个数 */
    flowHost.innerHTML = '';
    const fl = t.flow;
    if (fl) {
      const total = (fl.buy_lots || 0) + (fl.sell_lots || 0);
      const bp = total > 0 ? (fl.buy_lots / total) : 0.5;
      flowHost.append(
        el('div', { class: 'flex center gap8 small' },
          el('span', { class: 'faint', text: '外盘（主动买）' }),
          el('b', { class: 'pos mono', text: fmt.int(fl.buy_lots) + ' 手' }),
          el('span', { class: 'faint', text: '内盘（主动卖）' }),
          el('b', { class: 'neg mono', text: fmt.int(fl.sell_lots) + ' 手' }),
          el('span', { class: 'chip ' + (fl.net_lots >= 0 ? 'pos' : 'neg'),
            text: `净 ${fl.net_lots >= 0 ? '+' : ''}${fmt.int(fl.net_lots)} 手` }),
          el('span', { class: 'faint xs', text: fl.scope || '' })),
        el('div', {
          style: { height: '8px', marginTop: '7px', background: 'rgba(255,255,255,.06)',
            display: 'flex', overflow: 'hidden' },
        },
          el('div', { style: { width: (bp * 100).toFixed(2) + '%',
            background: 'var(--neon-red, #ff3b6b)' } }),
          el('div', { style: { width: ((1 - bp) * 100).toFixed(2) + '%',
            background: 'var(--neon-green, #16d39a)' } })),
        el('div', { class: 'faint xs mt8',
          text: `买占比 ${fmt.pct(bp, 1)}　抓取时间 ${t.ts || '—'}` }));
    } else {
      flowHost.append(el('div', { class: 'faint small',
        text: '内外盘暂不可用（该标的可能无撮合或已休市）。' }));
    }
  }

  function paintTape(t) {
    const ticks = t.ticks || [];
    $('#tape-body')?.remove();
    tapeBody.innerHTML = '';
    $('#tape-count') && ($('#tape-count').textContent = ticks.length + ' 笔');

    if (!ticks.length) {
      tapeBody.append(el('div', { class: 'empty', text: '没有分笔数据' }));
      return;
    }
    const tb = el('table', { class: 'table', id: 'tape-body' },
      el('thead', {}, el('tr', {},
        el('th', { text: '时间' }),
        el('th', { class: 'right', text: '价格' }),
        el('th', { class: 'right', text: '涨跌' }),
        el('th', { class: 'right', text: '手数' }),
        el('th', { class: 'right', text: '金额' }),
        el('th', { text: '方向' }))),
      el('tbody', {}, ...ticks.slice().reverse().map(x => {
        const d = x.chg >= 0;
        return el('tr', {},
          el('td', { class: 'small mono faint', text: x.time }),
          el('td', { class: 'right mono ' + (d ? 'pos' : 'neg'),
            text: fmt.num(x.price, 2) }),
          el('td', { class: 'right mono xs ' + (d ? 'pos' : 'neg'),
            text: (d ? '+' : '') + fmt.num(x.chg, 2) }),
          el('td', { class: 'right mono', text: fmt.int(x.lots) }),
          el('td', { class: 'right mono faint', text: fmt.money(x.amount) }),
          el('td', {}, el('span', {
            class: 'tag ' + (x.side === 'B' ? 'rd' : x.side === 'S' ? 'gr' : 'dim'),
            text: x.side === 'B' ? '买' : x.side === 'S' ? '卖' : '中',
          })));
      })));
    tapeBody.append(tb);
  }

  function drawChart() {
    chartHost.innerHTML = '';
    const mode = chartSel.value;
    const desc = $('#chart-desc');
    if (mode === 'fenshi') {
      if (desc) desc.textContent = '分时来自腾讯在线接口，成交量是当日累计值。';
      const bars = (lastTape && lastTape.fenshi) || [];
      if (!bars.length) {
        chartHost.append(el('div', { class: 'empty', text: '没有分时数据' }));
        return;
      }
      const pts = bars.map((b, i) => [i, b.price]);
      new LineChart(chartHost, {
        series: [{ name: '价格', points: pts, color: COLORS.cyan, width: 1.6, fill: true }],
        height: 230,
        xLabels: [0, Math.floor(bars.length / 2), bars.length - 1]
          .map(i => bars[i] ? bars[i].dt.slice(11) : ''),
        yFmt: v => v.toFixed(2),
      });
    } else {
      if (desc) desc.textContent = '本地 1 分钟收盘价，来自 iQuant datadir/60。';
      const bars = (lastBars && lastBars.bars) || [];
      if (!bars.length) {
        chartHost.append(el('div', { class: 'empty',
          text: '本机没有该标的的 1 分钟数据（iQuant → 操作 → 数据管理 → 补充数据）' }));
        return;
      }
      const pts = bars.map((b, i) => [i, b.close]);
      new LineChart(chartHost, {
        series: [{ name: '分钟收盘', points: pts, color: COLORS.violet, width: 1.4, fill: true }],
        height: 230,
        xLabels: [0, Math.floor(bars.length / 2), bars.length - 1]
          .map(i => bars[i] ? bars[i].dt.slice(5) : ''),
        yFmt: v => v.toFixed(2),
      });
    }
  }

  async function loadMeta() {
    metaBody.innerHTML = '';
    try {
      const m = await API.get(`/intraday/meta?code=${encodeURIComponent(code)}`);
      const mm = m.minute || {};
      if (!mm.available) {
        metaBody.append(el('div', { class: 'alert warn' },
          el('span', { class: 'ico', text: '!' }),
          el('div', {},
            el('b', { text: '本机没有该标的的 1 分钟数据。' }),
            el('div', { class: 'mt8',
              text: 'iQuant 菜单：操作 → 数据管理 → 补充数据 → 勾选「1 分钟线」后下载。' }))));
        return;
      }
      metaBody.append(
        el('div', { class: 'grid g4' },
          lane('K 线根数', fmt.int(mm.bars), 'cy', ''),
          lane('覆盖交易日', mm.days + ' 天', mm.days < 20 ? 'yl' : '', ''),
          lane('起', (mm.start || '').slice(5), '', ''),
          lane('止', (mm.end || '').slice(5), '', '')),
        mm.hint ? el('div', { class: 'alert warn mt12' },
          el('span', { class: 'ico', text: '!' }),
          el('div', { text: mm.hint })) : null);
    } catch (e) {
      metaBody.append(el('div', { class: 'small neg', text: '读取失败：' + e.message }));
    }
  }

  async function loadBars() {
    try {
      const r = await API.get(`/intraday/bars?code=${encodeURIComponent(code)}&limit=720`);
      lastBars = r;
    } catch { lastBars = { bars: [] }; }
    if (chartSel.value === 'minute') drawChart();
  }

  async function loadFenshi() {
    try {
      const r = await API.get(`/intraday/fenshi?code=${encodeURIComponent(code)}&days=1`);
      if (lastTape) lastTape.fenshi = r.bars || [];
    } catch { if (lastTape) lastTape.fenshi = []; }
    if (chartSel.value === 'fenshi') drawChart();
  }

  async function refresh() {
    // 分笔（含报价 + 内外盘）
    try {
      const t = await API.get(`/intraday/ticks?code=${encodeURIComponent(code)}&n=60`);
      lastTape = t;
      if (!POLL_ALIVE) return;
      paintQuote(t);
      paintTape(t);
      if (t.error) toastErr(t.error);
    } catch (e) {
      if (POLL_ALIVE) toastErr('取快照失败：' + e.message);
    }
    // 分时（轮询时也刷，但只有 chart 显示时才重绘，避免白跑 canvas）
    await loadFenshi();
    if (chartSel.value === 'fenshi' && lastTape) drawChart();
  }

  function startPoll() {
    stopIntradayPoll();
    POLL_ALIVE = true;
    if (!polling) return;
    POLL_TIMER = setInterval(() => {
      if (!POLL_ALIVE) { stopIntradayPoll(); return; }
      if (document.hidden) return;        // 后台标签页不轮询
      refresh();
    }, 3000);
  }

  /* 离开页面时停掉轮询。路由切走时 app.js 会重建 #view，
     但定时器不会自己消失 —— 必须在这里挂一个显式钩子。 */
  const onVis = () => {
    if (document.hidden) stopIntradayPoll();
    else if (polling && POLL_ALIVE) startPoll();
  };
  document.addEventListener('visibilitychange', onVis);

  /* 首屏：先拿分时（依赖 lastTape 容器），再拉快照 */
  lastTape = { ticks: [], quote: null, fenshi: [] };
  await Promise.all([loadMeta(), loadBars(), loadFenshi()]);
  await refresh();
  startPoll();
}

/* ---------------------------------------------------------------- 小组件 */
function lane(label, value, cls = '', note = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + cls, text: String(value) }),
    note ? el('div', { class: 'metric-note', text: note }) : null);
}
