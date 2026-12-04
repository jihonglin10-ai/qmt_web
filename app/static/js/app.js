/* ==========================================================================
   QuantPulse — 应用外壳：登录闸门、路由、导航、全局状态
   ========================================================================== */
import { API, $, $$, el, session, toastOk, toastErr } from './core.js';
import { renderDashboard } from './views/dashboard.js';
import { renderData } from './views/data.js';
import { renderLab } from './views/lab.js';
import { renderBacktest } from './views/backtest.js';
import { renderAI } from './views/ai.js';
import { renderDocs } from './views/docs.js';
import { renderMarket } from './views/market.js';
import { renderIntraday, stopIntradayPoll } from './views/intraday.js';
import { renderStrategy } from './views/strategy.js';
import { renderPyStrategy } from './views/pystrategy.js';
import { renderPositions } from './views/positions.js';
import { renderQuality } from './views/quality.js';
import { loadAuthConfig, showLogin } from './views/login.js';

const ROUTES = [
  { id: 'dashboard', label: '总览',      glyph: '◈', title: 'DASHBOARD',  sub: '本地量化研究概览',        render: renderDashboard },
  { id: 'data',      label: '数据仓库',  glyph: '▤', title: 'DATA VAULT', sub: 'iQuant DAT / CSV / 在线源', render: renderData },
  { id: 'quality',   label: '数据体检',  glyph: '✚', title: 'DATA AUDIT', sub: '六项检查 / PIT 财报口径',  render: renderQuality },
  { id: 'lab',       label: '因子实验室', glyph: '⚗', title: 'FACTOR LAB', sub: '因子构建 / IC 检验 / 分层', render: renderLab },
  { id: 'backtest',  label: '回测工作台', glyph: '▶', title: 'BACKTEST',   sub: '组合回测与绩效分析',      render: renderBacktest },
  { id: 'market',    label: '行情',      glyph: '◨', title: 'MARKET',     sub: '概览 / K 线 / 报价',      render: renderMarket },
  { id: 'intraday',  label: '日内雷达',  glyph: '◉', title: 'INTRADAY',   sub: '3 秒快照 / 逐笔 / 分钟线', render: renderIntraday },
  { id: 'strategy',  label: '策略运行',  glyph: '⚙', title: 'STRATEGY',   sub: '下单通道 / 调仓 / 风控',  render: renderStrategy },
  { id: 'pystrategy', label: 'Python 策略', glyph: '⌨', title: 'PYTHON',   sub: 'iQuant 写法 / 隔离子进程回测', render: renderPyStrategy },
  { id: 'positions', label: '持仓委托',  glyph: '≡', title: 'PORTFOLIO',  sub: '持仓 / 委托 / 流水',      render: renderPositions },
  { id: 'ai',        label: 'AI 助手',   glyph: '✧', title: 'AI COPILOT', sub: '自配模型生成策略',        render: renderAI },
  { id: 'docs',      label: '表达式手册', glyph: '⌘', title: 'REFERENCE',  sub: '字段与算子速查',          render: renderDocs },
];

export const state = {
  route: 'dashboard',
  datasets: [],
  datasetId: localStorage.getItem('qp_ds') || '',
  factors: [],
  ref: null,
  health: null,
  user: null,
  authCfg: { allow_register: true },
};

function setActive(id) {
  state.route = id;
  /* 保留 hash 上的 query（如 #/backtest?id=bt_xxx），
     否则深链接在第一次渲染时就被自己抹掉了 */
  const keepQ = (location.hash.split('?')[1] || '');
  location.hash = '#/' + id + (keepQ ? '?' + keepQ : '');
  $$('.nav-item').forEach(n => n.classList.toggle('active', n.dataset.id === id));
  const r = ROUTES.find(x => x.id === id) || ROUTES[0];
  $('#ptitle').textContent = r.title;
  $('#psub').textContent = r.sub;
  $('#topbar-actions').innerHTML = '';
}

export async function navigate(id) {
  if (!ROUTES.find(r => r.id === id)) id = 'dashboard';
  // 日内页在跑 3 秒轮询，切页必须停掉，否则旧定时器会一直打接口
  stopIntradayPoll();
  setActive(id);
  const r = ROUTES.find(x => x.id === id);
  const view = $('#view');
  view.innerHTML = '';
  try {
    await r.render(view, { state, api: API });
  } catch (e) {
    console.error(e);
    view.append(el('div', { class: 'alert err' },
      el('span', { class: 'ico', text: '×' }),
      el('div', {}, el('b', { text: '页面渲染失败：' }), String(e.message || e))));
  }
  window.scrollTo({ top: 0, behavior: 'instant' });
}

/* ---------------------------------------------------------------- 侧栏用户区 */
function renderUserBox() {
  const box = $('#user-box');
  if (!box) return;
  box.innerHTML = '';
  const u = state.user;
  if (!u) return;
  const guest = u.role === 'guest';
  box.append(el('div', { class: 'user-line' },
    el('span', { class: 'user-avatar', text: guest ? 'G'
      : (u.username || '?').slice(0, 1).toUpperCase() }),
    el('div', { class: 'user-meta' },
      el('b', { text: guest ? '游客' : u.username }),
      el('span', {
        text: guest ? '一次性体验账号' : (u.role === 'admin' ? '管理员' : '普通账号'),
      })),
    el('button', {
      class: 'user-out', title: guest ? '结束体验' : '退出登录', text: '⏻',
      onclick: () => session.logout(),
    }),
  ));
  /* 游客在侧栏底部常驻一条「注册可留存」提示 —— 侧栏是最常看的位置，
     提示放在这里比藏在弹窗里有效得多。 */
  if (guest) {
    const ttl = (state.authCfg && state.authCfg.guest_ttl_hours) || 12;
    box.append(el('button', {
      class: 'btn sm guest-upgrade',
      text: '★ 注册账号以保存成果',
      title: `游客数据 ${ttl} 小时后会被自动清除`,
      onclick: () => openUpgradeDialog(ttl),
    }));
  }
}

/* 游客"升级为正式账号"：不迁移数据，只把话说清楚并给出注册表单。
   迁移数据技术上可行但要给游客发密码/改归属，涉及的东西比重做多，
   不如直接说清楚"注册后重新拉一次只要几十秒"。 */
function openUpgradeDialog(ttl) {
  const name = el('input', { type: 'text', placeholder: '用户名（3-32 字符）', maxlength: '32' });
  const pwd = el('input', { type: 'password', placeholder: '密码（≥8 位，含字母数字）', maxlength: '128' });
  const pwd2 = el('input', { type: 'password', placeholder: '再输入一次密码', maxlength: '128' });
  const box = el('div', {},
    el('div', { class: 'mb12 faint', style: { fontSize: '11.5px', lineHeight: '1.7' },
      html: `当前游客数据将在 <b>${ttl} 小时</b>后自动清除，且无法转移到新账号。` +
            `<br>注册后请重新导入数据（在线拉取通常几十秒即可）。` }),
    el('div', { class: 'field mb12' }, el('label', { class: 'lbl', text: '用户名' }), name),
    el('div', { class: 'field mb12' }, el('label', { class: 'lbl', text: '密码' }), pwd),
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '确认密码' }), pwd2));
  import('./core.js').then(({ modal: m }) => {
    m('注册正式账号', box, [
      { label: '取消', kind: 'ghost' },
      {
        label: '创建并登录', kind: 'mg', onClick: async () => {
          if (!name.value.trim()) { toastErr('请填写用户名'); return false; }
          if (pwd.value !== pwd2.value) { toastErr('两次密码不一致'); return false; }
          try {
            await session.register(name.value.trim(), pwd.value);
            location.reload();        /* 重新加载：清掉游客会话、按新账号重建视图 */
            return true;
          } catch (e) {
            toastErr(e.message);
            return false;
          }
        },
      },
    ]);
  });
}

/* 顶栏右侧：当前账号 + 改密 / 退出 */
function renderTopbarUser() {
  const bar = $('#topbar-user');
  if (!bar) return;
  bar.innerHTML = '';
  const u = state.user;
  if (!u) return;
  const guest = u.role === 'guest';
  const items = [];
  if (guest) {
    items.push(el('a', {
      href: '#', text: '注册正式账号',
      onclick: ev => {
        ev.preventDefault();
        openUpgradeDialog((state.authCfg && state.authCfg.guest_ttl_hours) || 12);
      },
    }));
  } else {
    items.push(el('a', {
      href: '#', text: '修改密码',
      onclick: ev => { ev.preventDefault(); openPasswordDialog(); },
    }));
  }
  items.push(el('a', {
    href: '#', text: guest ? '结束体验' : '退出登录',
    onclick: ev => { ev.preventDefault(); session.logout(); },
  }));

  bar.append(el('div', { class: 'tb-user' },
    el('span', { class: 'dot-on' }),
    el('span', { text: guest ? '游客模式' : u.username }),
    guest ? el('span', { class: 'guest-badge', text: 'GUEST' }) : null,
    el('div', { class: 'tb-menu' }, ...items),
  ));
}

function openPasswordDialog() {
  const oldP = el('input', { type: 'password', placeholder: '当前密码' });
  const newP = el('input', { type: 'password', placeholder: '新密码（至少 8 位，含字母数字）' });
  const box = el('div', {},
    el('div', { class: 'field mb12' }, el('label', { class: 'lbl', text: '当前密码' }), oldP),
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '新密码' }), newP));
  import('./core.js').then(({ modal: m }) => {
    m('修改密码', box, [
      { label: '取消', kind: 'ghost' },
      {
        label: '确认修改', kind: 'mg', onClick: async () => {
          try {
            await API.post('/auth/password', {
              old_password: oldP.value, new_password: newP.value,
            });
            toastOk('密码已修改');
            return true;
          } catch (e) {
            toastErr(e.message);
            return false;      // 保持弹窗打开，方便重试
          }
        },
      },
    ]);
  });
}

/* ---------------------------------------------------------------- 启动 */
async function bootstrap() {
  state.authCfg = await loadAuthConfig();

  // 导航
  const nav = $('#nav');
  nav.innerHTML = '';
  for (const r of ROUTES) {
    nav.append(el('div', {
      class: 'nav-item' + (r.id === state.route ? ' active' : ''),
      'data-id': r.id,
      onclick: () => navigate(r.id),
    }, el('span', { class: 'nav-glyph', text: r.glyph }),
       el('span', { class: 'lbl', text: r.label })));
  }

  try {
    const h = await API.get('/health');
    state.health = h;
    $('#svc-dot').classList.remove('off');
    $('#svc-text').textContent = `服务在线 · ${h.db?.backend || ''}`;
  } catch (e) {
    $('#svc-dot').classList.add('off');
    $('#svc-text').textContent = '服务离线';
    toastErr('无法连接后端：' + e.message);
  }

  /* ---------- 登录闸门 ---------- */
  if (session.logged) {
    try {
      const r = await session.refresh();
      state.user = r.user;
    } catch {
      session.clear();                 // token 过期或被吊销
    }
  }
  if (!session.logged) {
    hideBoot();
    state.user = await showLogin();
  }

  renderUserBox();
  renderTopbarUser();

  try {
    const ref = await API.get('/reference');
    state.ref = ref;
  } catch { /* 忽略：手册页会再拉 */ }

  try {
    await refreshDatasets();
    const fs = await API.get('/factors');
    state.factors = fs.items || [];
  } catch { /* 新账号必然为空 */ }

  const hash = parseHash();
  const start = ROUTES.find(r => r.id === hash) ? hash : 'dashboard';
  setActive(start);
  await navigate(start);
  hideBoot();
}

function hideBoot() {
  const boot = $('#boot');
  if (boot) {
    boot.style.transition = 'opacity .35s';
    boot.style.opacity = '0';
    setTimeout(() => boot.remove(), 400);
  }
}

export async function refreshDatasets() {
  const r = await API.get('/datasets');
  state.datasets = r.items || [];
  /* 跨数据集去重后的真实标的数。前端 sum(n_codes) 会把同一只票
     在多个数据集里重复计数，指标会虚高。后端给什么就用什么。 */
  state.distinctCodes = (r.totals && r.totals.distinct_codes) || 0;
  if (state.datasets.length) {
    if (!state.datasetId || !state.datasets.find(d => d.id === state.datasetId)) {
      state.datasetId = state.datasets[0].id;
      localStorage.setItem('qp_ds', state.datasetId);
    }
  } else {
    state.datasetId = '';
    localStorage.removeItem('qp_ds');
  }
  const dc = $('#ds-count');
  if (dc) dc.textContent = `${state.datasets.length} 个数据集`;
  return state.datasets;
}

/* 兼容 #/data 与 #data 两种写法 */
function parseHash() {
  return (location.hash || '').replace(/^#\/?/, '').split('?')[0].trim();
}

window.addEventListener('hashchange', () => {
  const id = parseHash();
  if (id && id !== state.route) navigate(id);
});

/* token 失效（过期 / 服务端删号）→ 回登录页，不丢已填的表单 */
let gateOpen = false;
window.addEventListener('qp:unauthorized', async () => {
  if (gateOpen) return;
  gateOpen = true;
  state.user = await showLogin();
  gateOpen = false;
  renderUserBox();
  renderTopbarUser();
  await refreshDatasets();
  await navigate(state.route);
});

bootstrap();