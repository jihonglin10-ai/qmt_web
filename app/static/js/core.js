/* ==========================================================================
   QuantPulse — 基础设施：会话、API 客户端、DOM 助手、Toast、任务轮询
   ========================================================================== */

/* ---------------------------------------------------------------- 会话 */
const TOKEN_KEY = 'qp_token';
const USER_KEY = 'qp_user';

export const session = {
  get token() { return localStorage.getItem(TOKEN_KEY) || ''; },

  get user() {
    try { return JSON.parse(localStorage.getItem(USER_KEY) || 'null'); } catch { return null; }
  },

  set(token, user) {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    if (user) localStorage.setItem(USER_KEY, JSON.stringify(user));
  },

  clear() {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
    localStorage.removeItem('qp_guest_quota');
  },

  get logged() { return !!this.token; },

  /* 后端 /auth/login 与 /auth/register 的落库 + 会话写入封装 */
  async login(username, password) {
    const r = await API.post('/auth/login', { username, password });
    this.set(r.token, r.user);
    return r.user;
  },

  async register(username, password, email = '') {
    const r = await API.post('/auth/register', { username, password, email });
    this.set(r.token, r.user);
    return r.user;
  },

  /* 游客模式：后端发一个一次性临时账号 + token，能力与正式账号一致。
     游客身份记在 user.role='guest'，界面上据此显示「游客」标签与到时提示。 */
  async guestLogin() {
    const r = await API.post('/auth/guest', {});
    this.set(r.token, r.user);
    // 配额（TTL / 数据集数 / 标的数）要立刻拿到：
    // 登录页是「先登录后进主界面」，不会走启动时那次 refresh，
    // 这里不拉的话，数据页的「最多 N 只」会短暂显示正式账号的 3000。
    try { await this.refresh(); } catch { /* 拿不到就用本地兜底值 */ }
    return r.user;
  },

  get isGuest() { return (this.user || {}).role === 'guest'; },

  /* 游客配额（由 /auth/me 的 guest 块下发）。
     单独落一个 key，避免塞进 user 里污染「用户档案」的语义，
     也能让 401 清空会话时一并清掉。未登录 / 正式账号返回 null。 */
  get guestQuota() {
    try { return JSON.parse(localStorage.getItem('qp_guest_quota') || 'null'); }
    catch { return null; }
  },

  setGuestQuota(q) {
    if (q) localStorage.setItem('qp_guest_quota', JSON.stringify(q));
    else localStorage.removeItem('qp_guest_quota');
  },

  async refresh() {
    const r = await API.get('/auth/me');
    this.set(null, r.user);
    // 游客配额随 me 一起回来；非游客为 undefined，顺手清掉旧的
    this.setGuestQuota(r.guest || null);
    return r;
  },

  logout() {
    /* JWT 无状态，服务端不维护黑名单；通知一声只是为了将来能加审计 */
    API.post('/auth/logout', {}).catch(() => {});
    this.clear();
    location.reload();
  },
};

/* 401 时统一由 app.js 接管（换登录页），这里只负责广播 */
function onUnauthorized() {
  session.clear();
  window.dispatchEvent(new CustomEvent('qp:unauthorized'));
}

export const API = {
  async req(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    const tok = session.token;
    if (tok) headers.Authorization = 'Bearer ' + tok;

    const res = await fetch('/api' + path, { ...opts, headers });
    let body = null;
    const txt = await res.text();
    try { body = txt ? JSON.parse(txt) : null; } catch { body = { detail: txt }; }
    if (!res.ok) {
      /* 登录/注册接口自己的 401 是业务错误（密码错），不该触发登出 */
      const isAuthCall = path.startsWith('/auth/');
      if (res.status === 401 && !isAuthCall) onUnauthorized();
      const msg = body?.detail || body?.error || `HTTP ${res.status}`;
      throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
    }
    return body;
  },
  get(p)         { return this.req(p); },
  post(p, d)     { return this.req(p, { method: 'POST', body: JSON.stringify(d || {}) }); },
  put(p, d)      { return this.req(p, { method: 'PUT', body: JSON.stringify(d || {}) }); },
  del(p)         { return this.req(p, { method: 'DELETE' }); },
  async upload(p, formData) {
    const headers = {};
    const tok = session.token;
    if (tok) headers.Authorization = 'Bearer ' + tok;
    const res = await fetch('/api' + p, { method: 'POST', body: formData, headers });
    const txt = await res.text();
    let body; try { body = txt ? JSON.parse(txt) : null; } catch { body = null; }
    if (res.status === 401) onUnauthorized();
    if (!res.ok) throw new Error(body?.detail || `HTTP ${res.status}`);
    return body;
  },
};

/* ---------------------------------------------------------------- DOM */
export const $  = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

export function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k === 'html') n.innerHTML = v;
    else if (k === 'text') n.textContent = v;
    else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
    else if (k === 'style' && typeof v === 'object') Object.assign(n.style, v);
    else n.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return n;
}

export function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/* ---------------------------------------------------------------- 格式化 */
export const fmt = {
  pct(v, d = 2) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    return (v * 100).toFixed(d) + '%';
  },
  pctSigned(v, d = 2) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    const x = v * 100;
    return (x >= 0 ? '+' : '') + x.toFixed(d) + '%';
  },
  num(v, d = 2) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    return Number(v).toFixed(d);
  },
  int(v) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    return Math.round(v).toLocaleString('en-US');
  },
  money(v) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    const a = Math.abs(v);
    if (a >= 1e8) return (v / 1e8).toFixed(2) + '亿';
    if (a >= 1e4) return (v / 1e4).toFixed(1) + '万';
    return Number(v).toFixed(0);
  },
  sig(v, d = 3) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    return Number(v).toFixed(d);
  },
  date(s) { return s ? String(s).slice(0, 10) : '—'; },
  size(mb) {
    if (mb === null || mb === undefined || !isFinite(mb)) return '—';
    if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
    return Number(mb).toFixed(1) + ' MB';
  },
};

/* 涨红跌绿（A 股口径） */
export function pnlClass(v) {
  if (v === null || v === undefined || !isFinite(v)) return '';
  return v > 0 ? 'pos' : v < 0 ? 'neg' : '';
}

/* ---------------------------------------------------------------- Toast */
let toastHost = null;
export function toast(msg, kind = '', ms = 3200) {
  if (!toastHost) {
    toastHost = el('div', { class: 'toast-host' });
    document.body.append(toastHost);
  }
  const t = el('div', { class: 'toast ' + kind, text: msg });
  toastHost.append(t);
  setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 220); }, ms);
}
export const toastOk = m => toast(m, 'ok');
export const toastErr = m => toast(String(m), 'err', 5200);

/* ---------------------------------------------------------------- Modal */
export function modal(title, bodyNode, actions = []) {
  const mask = el('div', { class: 'modal-mask' });
  const box = el('div', { class: 'modal' },
    el('h3', { text: title }),
    bodyNode,
    el('div', { class: 'flex right gap8 mt16' },
      ...actions.map(a => el('button', {
        class: 'btn ' + (a.kind || ''), text: a.label,
        onclick: () => { const keep = a.onClick?.(); if (keep !== false) mask.remove(); },
      }))));
  mask.append(box);
  mask.addEventListener('click', e => { if (e.target === mask) mask.remove(); });
  document.body.append(mask);
  return mask;
}

export function confirmDialog(text, onOk, okLabel = '确认') {
  return modal('确认操作',
    el('div', { class: 'alert warn' }, el('span', { class: 'ico', text: '!' }),
      el('div', { text })),
    [{ label: '取消', kind: 'ghost' },
     { label: okLabel, kind: 'mg', onClick: onOk }]);
}

/* ---------------------------------------------------------------- 任务轮询 */
const ACTIVE = new Map();

export function watchTask(taskId, { onProgress, onDone, onFail, label } = {}) {
  if (ACTIVE.has(taskId)) return;
  const started = Date.now();
  let delay = 400;

  const tick = async () => {
    if (Date.now() - started > 1000 * 60 * 40) {
      ACTIVE.delete(taskId);
      onFail?.(new Error('任务超时'));
      return;
    }
    try {
      const t = await API.get(`/tasks/${taskId}`);
      onProgress?.(t);
      if (t.status === 'done') { ACTIVE.delete(taskId); onDone?.(t); return; }
      if (t.status === 'failed') { ACTIVE.delete(taskId); onFail?.(new Error(t.message || '任务失败'), t); return; }
    } catch (e) {
      ACTIVE.delete(taskId);
      onFail?.(e);
      return;
    }
    delay = Math.min(delay * 1.25, 1600);
    setTimeout(tick, delay);
  };
  ACTIVE.set(taskId, true);
  tick();
}

/* ---------------------------------------------------------------- 状态栏任务 */
let taskBar = null;
export function pushTaskChip({ label, taskId, onDone, onFail }) {
  if (!taskBar) {
    taskBar = el('div', {
      style: {
        position: 'fixed', left: '18px', bottom: '18px', zIndex: 9500,
        width: '300px', maxWidth: '40vw',
      },
    });
    document.body.append(taskBar);
  }
  const bar = el('i', { style: { width: '2%' } });
  const nm = el('span', { class: 'nm', text: label });
  const chip = el('div', { class: 'task-chip' }, nm, el('div', { class: 'bar' }, bar));
  taskBar.append(chip);

  watchTask(taskId, {
    onProgress(t) {
      bar.style.width = (Math.max(0.02, t.progress || 0) * 100) + '%';
      if (t.message) nm.textContent = `${label} · ${t.message}`;
    },
    onDone(t) {
      bar.style.width = '100%';
      bar.style.background = 'var(--neon-green)';
      nm.textContent = `${label} · 完成`;
      setTimeout(() => chip.remove(), 2600);
      toastOk(`${label} 完成`);
      onDone?.(t);
    },
    onFail(e) {
      bar.style.width = '100%';
      bar.style.background = 'var(--neon-red)';
      nm.textContent = `${label} · 失败`;
      setTimeout(() => chip.remove(), 5000);
      toastErr(`${label} 失败：${e.message}`);
      onFail?.(e);
    },
  });
}

/* ---------------------------------------------------------------- 其他 */
export function debounce(fn, ms = 300) {
  let h; return (...a) => { clearTimeout(h); h = setTimeout(() => fn(...a), ms); };
}

export function download(filename, content, mime = 'text/plain') {
  const blob = content instanceof Blob ? content : new Blob([content], { type: mime + ';charset=utf-8' });
  const a = el('a', { href: URL.createObjectURL(blob), download: filename });
  document.body.append(a); a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
}

export function toCSV(rows, headers) {
  const head = headers || Object.keys(rows[0] || {});
  const q = v => {
    const s = String(v ?? '');
    return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  return '\ufeff' + [head.join(','), ...rows.map(r => head.map(h => q(r[h])).join(','))].join('\n');
}