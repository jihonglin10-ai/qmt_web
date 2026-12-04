/* ==========================================================================
   QuantPulse — 数据质量体检
   六项检查 + 逐票明细 + PIT 财报库
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr } from '../core.js';
import { refreshDatasets } from '../app.js';

const SEV = {
  error: { label: '严重', cls: 'neg' },
  warn: { label: '注意', cls: 'yl' },
  info: { label: '通过', cls: 'pos' },
};

export async function renderQuality(view, { state }) {
  /* 页面内部会重新调用本函数（刷新/删除后重建），必须自己先清空容器，
     否则内容会一层层叠加、顶栏按钮也会越积越多。 */
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';

  await refreshDatasets();
  const ds = state.datasets.find(d => d.id === state.datasetId);

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm', text: '重新体检',
    onclick: () => renderQuality($('#view'), { state }),
  }));

  /* ---------------- PIT 财报库状态 ---------------- */
  const pitCard = el('div', { class: 'card rise mb12' });
  try {
    const st = await API.get('/pit/stats');
    const has = (st.rows || 0) > 0;
    pitCard.append(
      el('div', { class: 'card-head' },
        el('div', {},
          el('div', { class: 'card-title', text: 'PIT 财务库（按公告日对齐）' }),
          el('div', { class: 'card-desc',
            text: '只用「当天已公告」的财报算因子，避免未来函数。' })),
        el('div', { class: 'flex gap8' },
          el('button', {
            class: 'btn sm' + (has ? ' ghost' : ' mg'),
            text: has ? '增量同步' : '开始同步',
            onclick: async ev => {
              const btn = ev.target;
              btn.disabled = true;
              btn.textContent = '同步中…（全市场约 1-3 分钟）';
              try {
                const r = await API.post('/pit/sync', {});
                toastOk(`已同步 ${r.periods} 个报告期，共 ${fmt.int(r.rows)} 条`);
                renderQuality($('#view'), { state });
              } catch (e) {
                toastErr(e.message);
                btn.disabled = false;
                btn.textContent = '重试同步';
              }
            },
          }))));
    pitCard.append(el('div', { class: 'flex gap8 small' },
      has
        ? [
          el('span', { class: 'chip', text: `${fmt.int(st.rows)} 条` }),
          el('span', { class: 'chip', text: `${fmt.int(st.codes)} 只标的` }),
          el('span', { class: 'chip', text: `${st.periods} 个报告期` }),
          el('span', { class: 'faint', text: `可用区间 ${st.start} ~ ${st.end}` }),
        ]
        : [el('span', { class: 'faint',
          text: '尚未同步。同步后才能用 ROE / 净利润增速等财务因子。' })]));
  } catch (e) {
    pitCard.append(el('div', { class: 'small neg', text: '读取 PIT 状态失败：' + e.message }));
  }
  view.append(pitCard);

  /* ---------------- 与 iQuant 的隔离状态 ----------------
     ★ 这一块的价值在"看得见"：网站和国信客户端共用同一个 datadir，
       用户需要能确认"网站到底有没有在碰我的数据目录"，以及一键收手。 */
  const isoCard = el('div', { class: 'card rise mb12' });
  const isoBody = el('div', { class: 'small faint', text: '检测中…' });
  isoCard.append(
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title', text: '与 iQuant 的隔离' }),
        el('div', { class: 'card-desc',
          text: '网站和国信客户端共用同一个数据目录。这里控制网站能不能直接读它——'
              + '关掉之后已导入的数据集照常回测，只是不再碰磁盘。' })),
      el('span', { class: 'tag dim', text: 'datadir' })),
    isoBody);
  view.append(isoCard);

  async function paintIso() {
    isoBody.innerHTML = '';
    let st = null;
    try {
      st = await API.get('/datadir/access');
    } catch (e) {
      isoBody.append(el('div', { class: 'small neg', text: '读取失败：' + e.message }));
      return;
    }
    const on = st.access !== 'off';
    isoBody.append(
      el('div', { class: 'grid g4' },
        metric('直读策略', on ? '允许（只读）' : '已禁止', on ? 'cy' : 'yl',
          on ? '并发上限 2' : '回测只读已导入副本'),
        metric('成功读取', fmt.int(st.reads), '', `累计 ${fmt.money(st.bytes)}`),
        metric('撞占用重试', fmt.int(st.retries), st.retries > 0 ? 'yl' : '',
          st.retries > 0 ? '多为客户端正在写文件' : '无冲突'),
        metric('被拦截', fmt.int(st.blocked), st.blocked > 0 ? 'yl' : '',
          st.failures > 0 ? `失败 ${st.failures} 次` : '无失败')),
      el('div', { class: 'flex gap8 mt12' },
        el('button', {
          class: 'btn sm ' + (on ? 'ghost' : 'mg'),
          text: on ? '彻底禁止直读（推荐长期这样）' : '恢复允许直读',
          onclick: async ev => {
            const btn = ev.target;
            btn.disabled = true;
            try {
              await API.post('/datadir/access', { access: on ? 'off' : 'on' });
              toastOk(on ? '已禁止直读 datadir' : '已恢复读取');
              paintIso();
            } catch (e) {
              toastErr(e.message);
            } finally { btn.disabled = false; }
          },
        }),
        el('button', {
          class: 'btn sm ghost', text: '让 IO 让路（8ms 间隔）',
          onclick: async () => {
            try {
              await API.post('/datadir/access', { access: 'on', min_interval_ms: 8 });
              toastOk('已限制为每 8ms 最多读一次');
              paintIso();
            } catch (e) { toastErr(e.message); }
          },
        })),
      el('div', { class: 'faint xs mt8',
        text: '若 iQuant 报"数据被占用"或明显变卡，先点"让 IO 让路"；'
            + '想彻底脱钩就禁止直读，代价是分钟线等尚未导入的数据将不可用。' }));
  }
  await paintIso();

  if (!ds) {
    view.append(el('div', { class: 'card' },
      el('div', { class: 'empty' },
        el('b', { text: '还没有数据' }),
        el('div', { text: '先去「数据仓库」导入数据集，再回来体检。' }))));
    return;
  }

  let rep = null;
  try {
    rep = await API.get(`/quality/audit?dataset_id=${encodeURIComponent(ds.id)}`);
  } catch (e) {
    view.append(el('div', { class: 'alert err' },
      el('span', { class: 'ico', text: '×' }),
      el('div', { text: '体检失败：' + e.message })));
    return;
  }

  const sum = rep.summary || {};
  const dsm = rep.dataset || {};

  const verdictText = { ok: '可以用', warn: '基本可用（有需要留意的项）', bad: '不建议直接用' };
  const verdictCls = { ok: 'pos', warn: 'yl', bad: 'neg' };

  const kp = el('div', { class: 'grid g4 rise mb12' });
  kp.append(
    metric('总体结论', verdictText[sum.verdict] || '—',
      verdictCls[sum.verdict] || '', `${sum.errors || 0} 严重 / ${sum.warns || 0} 注意`),
    metric('标的数', dsm.codes || 0, 'cy', `${dsm.days || 0} 个交易日`),
    metric('数据覆盖', fmt.pct(sum.density, 1), 'mg', '有效格点 / 理论格点'),
    metric('区间', `${(dsm.start || '').slice(2)} → ${(dsm.end || '').slice(2)}`,
      '', ds.name),
  );
  view.append(kp);

  /* ---------------- 六项检查 ---------------- */
  const list = el('div', { class: 'card rise mb12' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: '检查项' }),
      el('div', { class: 'chip', text: '命中越多越需要注意' })));

  for (const f of rep.findings || []) {
    const s = SEV[f.severity] || SEV.info;
    const row = el('div', { class: 'mb12', style: { paddingBottom: '10px',
      borderBottom: '1px solid rgba(255,255,255,.05)' } },
      el('div', { class: 'flex gap8', style: { alignItems: 'center' } },
        el('span', { class: 'chip ' + s.cls, text: s.label }),
        el('b', { text: f.title }),
        f.count > 0
          ? el('span', { class: 'faint small',
            text: `命中 ${fmt.int(f.count)} 处（${fmt.pct(f.ratio, 2)}）` })
          : el('span', { class: 'faint small', text: '无异常' })),
      el('div', { class: 'small faint mt8', text: f.detail }));
    if (f.samples && f.samples.length) {
      row.append(el('div', { class: 'small mono faint mt8' },
        ...f.samples.slice(0, 4).map(x => el('div', { text: '· ' + x }))));
    }
    list.append(row);
  }
  view.append(list);

  /* ---------------- 逐票明细 ---------------- */
  const codes = rep.codes || [];
  if (codes.length) {
    const tb = el('table', { class: 'table' },
      el('thead', {}, el('tr', {},
        el('th', { text: '代码' }), el('th', { class: 'right', text: '有效天数' }),
        el('th', { class: 'right', text: '覆盖率' }),
        el('th', { class: 'right', text: '跳变' }),
        el('th', { class: 'right', text: '零成交' }),
        el('th', { text: '起' }), el('th', { text: '止' }))),
      el('tbody', {}, ...codes.map(c => el('tr', {},
        el('td', { class: 'mono', text: c.code }),
        el('td', { class: 'right', text: fmt.int(c.days) }),
        el('td', { class: 'right ' + (c.coverage >= 0.95 ? 'pos' : 'yl'),
          text: fmt.pct(c.coverage, 1) }),
        el('td', { class: 'right ' + (c.jumps ? 'yl' : 'faint'),
          text: fmt.int(c.jumps) }),
        el('td', { class: 'right faint', text: fmt.int(c.zero_vol) }),
        el('td', { class: 'small faint', text: c.first }),
        el('td', { class: 'small faint', text: c.last })))));
    view.append(el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title', text: '逐票明细' }),
        el('div', { class: 'chip', text: '按问题数排序' })),
      el('div', { class: 'table-wrap scroll-y', style: { maxHeight: '50vh' } }, tb)));
  }

  /* ---------------- 财务快照 ---------------- */
  const snapCard = el('div', { class: 'card rise mt12' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: '财务快照（PIT 口径）' }),
      el('div', { class: 'chip', text: '只含已公告数据' })));
  const snapBody = el('div', { class: 'small faint', text: '加载中…' });
  snapCard.append(snapBody);
  view.append(snapCard);
  try {
    const sn = await API.get('/pit/snapshot');
    const items = sn.items || [];
    snapBody.innerHTML = '';
    if (!items.length) {
      snapBody.textContent = 'PIT 库为空或该日无可用财报。先点上面的「开始同步」。';
    } else {
      const tb = el('table', { class: 'table' },
        el('thead', {}, el('tr', {},
          el('th', { text: '代码' }), el('th', { text: '报告期' }),
          el('th', { class: 'right', text: 'EPS' }),
          el('th', { class: 'right', text: 'BPS' }),
          el('th', { class: 'right', text: 'ROE' }),
          el('th', { class: 'right', text: '营收增速' }),
          el('th', { class: 'right', text: '净利增速' }))),
        el('tbody', {}, ...items.slice(0, 40).map(x => el('tr', {},
          el('td', { class: 'mono', text: x.code }),
          el('td', { class: 'small faint', text: x.report_date }),
          el('td', { class: 'right', text: fmt.num(x.eps, 2) }),
          el('td', { class: 'right', text: fmt.num(x.bps, 2) }),
          el('td', { class: 'right', text: fmt.num(x.roe, 2) }),
          el('td', { class: 'right ' + (x.rev_yoy > 0 ? 'pos' : 'neg'),
            text: x.rev_yoy === null ? '—' : fmt.pctSigned(x.rev_yoy / 100) }),
          el('td', { class: 'right ' + (x.np_yoy > 0 ? 'pos' : 'neg'),
            text: x.np_yoy === null ? '—' : fmt.pctSigned(x.np_yoy / 100) })))));
      snapBody.append(el('div', { class: 'table-wrap scroll-y',
        style: { maxHeight: '40vh' } }, tb));
    }
  } catch (e) {
    snapBody.textContent = '读取失败：' + e.message;
  }
}

function metric(label, value, kind = '', note = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + kind, text: String(value) }),
    note ? el('div', { class: 'metric-note', text: note }) : null);
}
