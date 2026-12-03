/* ==========================================================================
   QuantPulse — 持仓 / 委托 / 流水
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr } from '../core.js';
import { LineChart, COLORS } from '../charts.js';

const TABS = [
  { id: 'pos', label: '持仓' },
  { id: 'orders', label: '委托' },
  { id: 'journal', label: '流水' },
];

export async function renderPositions(view, { state }) {
  /* 页面内部会重新调用本函数（刷新/删除后重建），必须自己先清空容器，
     否则内容会一层层叠加、顶栏按钮也会越积越多。 */
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';

  let tab = sessionStorage.getItem('qp_pos_tab') || 'pos';
  const brokers = (await API.get('/brokers')).items || [];
  let bid = sessionStorage.getItem('qp_pos_broker') || (brokers[0] && brokers[0].id) || '';

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm', text: '刷新',
    onclick: () => renderPositions($('#view'), { state }),
  }));

  if (!brokers.length) {
    view.append(el('div', { class: 'card rise' },
      el('div', { class: 'empty' },
        el('b', { text: '还没有下单通道' }),
        el('div', { text: '先去「策略 → 下单通道」建一个纸面账户。' }))));
    return;
  }

  const brSel = el('select', {},
    ...brokers.map(b => el('option', { value: b.id, text: b.name })));
  brSel.value = bid;
  brSel.addEventListener('change', () => {
    bid = brSel.value;
    sessionStorage.setItem('qp_pos_broker', bid);
    paint();
  });

  const bar = el('div', { class: 'tabbar rise' });
  const body = el('div', { class: 'mt12' });
  view.append(el('div', { class: 'flex gap8 rise mb12' },
    el('span', { class: 'lbl', text: '通道' }), brSel), bar, body);

  function paintTabs() {
    bar.innerHTML = '';
    for (const t of TABS) {
      bar.append(el('div', {
        class: 'tab' + (t.id === tab ? ' active' : ''), text: t.label,
        onclick: () => {
          tab = t.id;
          sessionStorage.setItem('qp_pos_tab', tab);
          paintTabs(); paint();
        },
      }));
    }
  }

  async function paint() {
    body.innerHTML = '';
    try {
      if (tab === 'pos') await paintPos(body, bid, brokers);
      else if (tab === 'orders') await paintOrders(body, bid);
      else await paintJournal(body);
    } catch (e) {
      body.innerHTML = '';
      body.append(el('div', { class: 'alert err' },
        el('span', { class: 'ico', text: '×' }),
        el('div', { text: String(e.message || e) })));
    }
  }

  paintTabs();
  await paint();
}

async function paintPos(body, bid, brokers) {
  const r = await API.get(`/positions?broker_id=${encodeURIComponent(bid)}`);
  const items = r.items || [];
  const acct = r.account || {};
  const b = brokers.find(x => x.id === bid);

  if (acct && acct.error) {
    body.append(el('div', { class: 'alert err' },
      el('span', { class: 'ico', text: '×' }),
      el('div', { text: '账户读取失败：' + acct.error })));
  }

  const kp = el('div', { class: 'grid g4 mb12' });
  kp.append(
    metric('可用资金', fmt.money(acct.cash), 'cy', '可用于买入'),
    metric('总权益', fmt.money(acct.nav), '', '现金 + 持仓市值'),
    metric('持仓市值', fmt.money(r.total_market_value), 'mg',
      `${items.length} 只`),
    metric('仓位占比',
      acct.nav > 0 ? fmt.pct(1 - (acct.cash || 0) / acct.nav, 1) : '—', 'yl',
      b ? b.name : ''),
  );
  body.append(kp);

  if (!items.length) {
    body.append(el('div', { class: 'card' },
      el('div', { class: 'empty' },
        el('b', { text: '当前空仓' }),
        el('div', { text: '策略调仓后持仓会出现在这里。' }))));
    return;
  }

  const tb = el('table', { class: 'table' },
    el('thead', {}, el('tr', {},
      el('th', { text: '代码' }),
      el('th', { class: 'right', text: '持仓' }),
      el('th', { class: 'right', text: '可用' }),
      el('th', { class: 'right', text: '成本' }),
      el('th', { class: 'right', text: '现价' }),
      el('th', { class: 'right', text: '市值' }),
      el('th', { class: 'right', text: '浮盈亏' }))),
    el('tbody', {}, ...items.map(p => {
      const cost = +p.cost || 0;
      const last = +p.last_price || 0;
      const pnl = cost > 0 && last > 0 ? (last / cost - 1) : null;
      return el('tr', {},
        el('td', { class: 'mono', text: p.code }),
        el('td', { class: 'right', text: fmt.int(p.qty) }),
        el('td', { class: 'right faint', text: fmt.int(p.avail_qty) }),
        el('td', { class: 'right', text: fmt.num(cost, 3) }),
        el('td', { class: 'right', text: fmt.num(last, 3) }),
        el('td', { class: 'right', text: fmt.money(p.market_value) }),
        el('td', { class: 'right ' + (pnl > 0 ? 'pos' : pnl < 0 ? 'neg' : ''),
          text: pnl === null ? '—' : fmt.pctSigned(pnl) }));
    })));
  body.append(el('div', { class: 'card' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: '持仓明细' }),
      el('div', { class: 'chip', text: '成本含费用' })),
    el('div', { class: 'table-wrap' }, tb)));
}

async function paintOrders(body, bid) {
  const r = await API.get('/orders?limit=200');
  const items = (r.items || []).filter(o => !bid || o.broker_id === bid);
  if (!items.length) {
    body.append(el('div', { class: 'card' },
      el('div', { class: 'empty' }, el('b', { text: '还没有委托记录' }))));
    return;
  }
  const statusCls = { filled: 'pos', rejected: 'neg', submitted: 'yl', new: '', cancelled: 'faint' };
  const tb = el('table', { class: 'table' },
    el('thead', {}, el('tr', {},
      el('th', { text: '时间' }), el('th', { text: '代码' }),
      el('th', { text: '方向' }), el('th', { class: 'right', text: '数量' }),
      el('th', { class: 'right', text: '成交价' }),
      el('th', { text: '状态' }), el('th', { text: '说明' }))),
    el('tbody', {}, ...items.map(o => el('tr', {},
      el('td', { class: 'small mono', text: (o.created_at || '').slice(5) }),
      el('td', { class: 'mono', text: o.code }),
      el('td', { class: o.side === 'buy' ? 'pos' : 'neg',
        text: o.side === 'buy' ? '买' : '卖' }),
      el('td', { class: 'right', text: fmt.int(o.filled || o.qty) }),
      el('td', { class: 'right', text: fmt.num(o.avg_price || o.price, 3) }),
      el('td', { class: 'small ' + (statusCls[o.status] || ''),
        text: o.status }),
      el('td', { class: 'small faint', text: (o.reason || '').slice(0, 60) })))));
  body.append(el('div', { class: 'card' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: `委托记录（${items.length}）` })),
    el('div', { class: 'table-wrap scroll-y', style: { maxHeight: '60vh' } }, tb)));
}

async function paintJournal(body) {
  const r = await API.get('/journal?limit=200');
  const items = r.items || [];
  if (!items.length) {
    body.append(el('div', { class: 'card' },
      el('div', { class: 'empty' }, el('b', { text: '还没有运行流水' }))));
    return;
  }
  const lvlCls = { error: 'neg', warn: 'yl', info: 'faint' };
  body.append(el('div', { class: 'card' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: `运行流水（${items.length}）` }),
      el('div', { class: 'chip', text: '只增不改' })),
    el('div', { class: 'scroll-y', style: { maxHeight: '65vh' } },
      ...items.map(j => el('div', {
        class: 'flex gap8 small mb8',
        style: { alignItems: 'flex-start' },
      },
        el('span', { class: 'mono faint', style: { minWidth: '108px' },
          text: (j.ts || '').slice(5) }),
        el('span', { class: 'mono ' + (lvlCls[j.level] || ''), style: { minWidth: '92px' },
          text: j.event }),
        el('span', { class: 'faint', text: brief(j.detail) }))))));
}

function brief(d) {
  if (!d || typeof d !== 'object') return '';
  const parts = [];
  if (d.code) parts.push(d.code);
  if (d.side) parts.push(d.side === 'buy' ? '买' : '卖');
  if (d.qty) parts.push(fmt.int(d.qty));
  if (d.msg) parts.push(String(d.msg).slice(0, 70));
  if (d.message) parts.push(String(d.message).slice(0, 70));
  if (d.reason) parts.push(String(d.reason).slice(0, 70));
  if (d.as_of) parts.push('信号日 ' + d.as_of);
  if (d.n_targets !== undefined) parts.push(`目标 ${d.n_targets} 只`);
  if (d.remaining !== undefined) parts.push(`剩余 ${d.remaining} 笔`);
  if (d.error) parts.push(String(d.error).slice(0, 70));
  if (!parts.length) return JSON.stringify(d).slice(0, 90);
  return parts.join(' · ');
}

function metric(label, value, kind = '', note = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + kind, text: String(value) }),
    note ? el('div', { class: 'metric-note', text: note }) : null);
}
