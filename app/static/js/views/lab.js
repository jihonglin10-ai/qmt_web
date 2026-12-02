/* ==========================================================================
   QuantPulse — 因子实验室：构建 / 校验 / IC 检验 / 分层 / 保存
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr, watchTask, debounce, toCSV, download } from '../core.js';
import { BarChart, LineChart } from '../charts.js';

const STATUS_TAG = {
  ACTIVE: ['gr', '生效'], WATCH: ['yl', '观察'], WEAK: ['vi', '偏弱'],
  DECAYED: ['rd', '失效'], INSUFFICIENT: ['dim', '样本不足'],
  ERROR: ['rd', '报错'], UNKNOWN: ['dim', '—'],
};

export async function renderLab(view, { state }) {
  await API.get('/factors').then(r => { state.factors = r.items || []; }).catch(() => {});

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm ghost', text: '载入内置因子库',
    onclick: async () => {
      try {
        const r = await API.post('/factors/seed', {});
        toastOk(`已写入 ${r.added} 个内置因子`);
        renderLab($('#view'), { state });
      } catch (e) { toastErr(e.message); }
    },
  }));

  const layout = el('div', { class: 'grid g-side' });
  const left = el('div');
  const right = el('div');
  layout.append(left, right);
  view.append(layout);

  /* ======================= 左：构建区 ======================= */
  const exprArea = el('textarea', {
    spellcheck: 'false',
    placeholder: '例如：-DELTA(close, 20) / DELAY(close, 20)',
    style: { minHeight: '74px', fontFamily: 'var(--mono)', fontSize: '12.5px' },
  });
  const nameField = el('input', { type: 'text', placeholder: '因子名称（如 20日反转）' });
  const dirSelect = el('select', {},
    el('option', { value: '1', text: '正向（值越大越好）' }),
    el('option', { value: '-1', text: '反向（值越小越好）' }));
  const catSelect = el('select', {},
    ['custom', 'reversal', 'momentum', 'volatility', 'liquidity', 'value', 'quality']
      .map(c => el('option', { value: c, text: c })));

  const checkOut = el('div', { class: 'mt12' });

  const validateBtn = el('button', {
    class: 'btn ghost', text: '校验 + 试算',
    onclick: async () => {
      checkOut.innerHTML = '';
      const expr = exprArea.value.trim();
      if (!expr) { toastErr('请先输入表达式'); return; }
      validateBtn.disabled = true;
      try {
        const r = await API.post('/factors/validate', {
          expression: expr, dataset_id: state.datasetId,
        });
        if (!r.ok) {
          checkOut.append(el('div', { class: 'alert err' },
            el('span', { class: 'ico', text: '×' }),
            el('div', {}, el('b', { text: '表达式不合法：' }), r.error || '未知错误')));
          return;
        }
        if (!r.n_dates) {
          checkOut.append(el('div', { class: 'alert ok' },
            el('span', { class: 'ico', text: '✓' }),
            el('div', { text: '语法通过。选择数据集后可直接送到评估队列。' })));
          return;
        }
        checkOut.append(el('div', { class: 'alert ok' },
          el('span', { class: 'ico', text: '✓' }),
          el('div', { html:
            `语法通过，已在 <b>${fmt.int(r.n_dates)}</b> 个交易日 × <b>${fmt.int(r.n_codes)}</b> 只标的上求解。<br>` +
            `可交易宇宙覆盖率 <b class="cy">${(r.coverage * 100).toFixed(1)}%</b>，NaN 比例 ${(r.stats.nan_ratio * 100).toFixed(1)}%。` })));

        if (r.last_values?.length) {
          const t = el('table');
          t.innerHTML = '<thead><tr><th>代码</th><th class="num">最新因子值</th></tr></thead>';
          const tb = el('tbody');
          r.last_values.forEach(([k, v]) => tb.append(el('tr', {},
            el('td', { class: 'mono', text: k }),
            el('td', { class: 'num mono', text: fmt.sig(v, 5) }))));
          t.append(tb);
          checkOut.append(el('div', { class: 'table-wrap mt12', style: { maxHeight: '220px' } }, t));
        }
      } catch (e) {
        toastErr(e.message);
      } finally { validateBtn.disabled = false; }
    },
  });

  const saveBtn = el('button', {
    class: 'btn ghost', text: '存入因子库',
    onclick: async () => {
      const expr = exprArea.value.trim();
      if (!expr) { toastErr('请先输入表达式'); return; }
      try {
        await API.post('/factors', {
          name: nameField.value.trim() || expr.slice(0, 24),
          expression: expr,
          direction: parseInt(dirSelect.value, 10),
          category: catSelect.value,
        });
        toastOk('已保存');
        renderLab($('#view'), { state });
      } catch (e) { toastErr(e.message); }
    },
  });

  const evalBtn = el('button', {
    class: 'btn mg', text: '▶ 送入评估队列',
    onclick: async () => {
      const expr = exprArea.value.trim();
      if (!expr) { toastErr('请先输入表达式'); return; }
      if (!state.datasetId) { toastErr('请先在「数据仓库」导入数据集'); return; }
      try {
        const r = await API.post('/factors/evaluate', {
          dataset_id: state.datasetId,
          start: state.labStart || undefined,
          factors: [{ name: nameField.value.trim() || expr.slice(0, 24), expression: expr }],
          n_groups: 5, horizon: 5, rebalance_every: 5,
        });
        toastOk('评估任务已提交');
        watchTask(r.task_id, {
          onProgress: (t) => { runMsg.textContent = t.message || '运行中…'; },
          onDone: (t) => {
            runMsg.textContent = '';
            renderResults(t.result.results || [], resultsHost);
          },
          onFail: (e) => { toastErr(e.message); runMsg.textContent = ''; },
        });
      } catch (e) { toastErr(e.message); }
    },
  });

  const runMsg = el('div', { class: 'small dim mt8', style: { fontFamily: 'var(--mono)' } });

  left.append(el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '因子表达式构建器' })),
      el('span', { class: 'tag cy', text: 'AST 白名单' })),
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '表达式' }), exprArea),
    el('div', { class: 'row' },
      el('div', { class: 'field wide' }, el('label', { class: 'lbl', text: '名称' }), nameField),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '方向' }), dirSelect),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '类别' }), catSelect)),
    el('div', { class: 'flex gap8 wrap mt12' }, validateBtn, saveBtn, el('div', { class: 'grow' }), evalBtn),
    runMsg, checkOut,
  ));

  /* ======================= 左：批量评估 ======================= */
  const resultsHost = el('div', {},
    el('div', { class: 'empty' },
      el('b', { text: '尚无评估结果' }),
      el('div', { text: '点上面的「评估全部内置因子」，或把自定义表达式推进队列。' })));

  const batchHost = el('div');
  const horizonSel = el('select', { style: { width: '128px' } },
    [1, 3, 5, 10, 20].map(v => el('option', { value: v, text: `前向 ${v} 日`, selected: v === 5 })));
  const groupsSel = el('select', { style: { width: '110px' } },
    [3, 5, 10].map(v => el('option', { value: v, text: `${v} 分层`, selected: v === 5 })));

  const batchCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '批量评估' })),
      el('span', { class: 'tag mg', text: '去通胀多重检验' })),
    el('div', { class: 'card-desc', html:
      '一次评估多个因子时，会自动把「试了多少个」计入 Bonferroni 式的去通胀惩罚：' +
      '<code class="inline">去通胀 t = NW-t − E[max t | N 次零假设]</code>。' +
      '只有去通胀 t > 1 的才评为 ACTIVE —— 这样挑出来的因子不全是运气。' }),
    batchHost);

  batchHost.append(el('div', { class: 'flex gap8 wrap mt8' },
    el('button', {
      class: 'btn sm mg', text: '评估全部内置因子',
      onclick: async () => {
        const builtins = state.factors.filter(f => f.source === 'builtin');
        if (!builtins.length) { toastErr('因子库为空，请先点载入内置因子库'); return; }
        await runBatch(builtins.map(f => ({ name: f.name, expression: f.expression })));
      },
    }),
    el('button', {
      class: 'btn sm ghost', text: '评估因子库全部',
      onclick: async () => {
        if (!state.factors.length) { toastErr('因子库为空'); return; }
        await runBatch(state.factors.map(f => ({ name: f.name, expression: f.expression })));
      },
    }),
    el('div', { class: 'grow' }),
    horizonSel, groupsSel,
  ));

  async function runBatch(items) {
    if (!state.datasetId) { toastErr('请先导入数据集'); return; }
    if (items.length > 40) { toastErr('单批最多 40 个因子'); return; }
    try {
      const r = await API.post('/factors/evaluate', {
        dataset_id: state.datasetId,
        start: state.labStart || undefined,
        factors: items,
        n_groups: parseInt(groupsSel.value, 10),
        horizon: parseInt(horizonSel.value, 10),
        rebalance_every: 5,
      });
      resultsHost.innerHTML = '';
      resultsHost.append(el('div', { class: 'alert info' },
        el('span', { class: 'ico', text: '⋯' }),
        el('div', { text: `已提交 ${items.length} 个因子，评估中…` })));
      toastOk('批量评估已启动');
      watchTask(r.task_id, {
        onProgress: (t) => {
          const p = $('.progress > i', resultsHost);
          if (p) p.style.width = Math.max(3, (t.progress || 0) * 100) + '%';
          const m = $('.msg', resultsHost);
          if (m) m.textContent = t.message || '';
        },
        onDone: (t) => renderResults(t.result.results || [], resultsHost),
        onFail: (e) => { toastErr(e.message); },
      });
    } catch (e) { toastErr(e.message); }
  }

  left.append(batchCard);
  left.append(el('div', { class: 'card rise' }, resultsHost));

  /* ======================= 右：因子库 ======================= */
  const libCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '因子库' })),
      el('span', { class: 'tag dim', text: `${state.factors.length}` })));
  const libList = el('div', { style: { maxHeight: '560px', overflowY: 'auto' } });
  for (const f of state.factors) {
    libList.append(el('div', {
      style: {
        padding: '9px 10px', marginBottom: '6px',
        background: 'rgba(9,14,26,.7)', border: '1px solid var(--line-soft)',
        borderLeft: '2px solid ' + (f.direction > 0 ? 'var(--neon-red)' : 'var(--neon-green)'),
      },
    },
      el('div', { class: 'flex between center gap6' },
        el('b', { style: { fontSize: '12px', color: 'var(--tx-hi)' }, text: f.name }),
        el('span', { class: 'tag dim', text: f.category })),
      el('div', { class: 'mono xs dim mt8', style: { wordBreak: 'break-all', lineHeight: '1.55' }, text: f.expression }),
      el('div', { class: 'flex gap6 mt8' },
        el('button', {
          class: 'btn sm ghost', text: '编辑',
          onclick: () => {
            exprArea.value = f.expression;
            nameField.value = f.name;
            dirSelect.value = String(f.direction);
            catSelect.value = f.category || 'custom';
            exprArea.focus();
            window.scrollTo({ top: 0, behavior: 'smooth' });
          },
        }),
        el('button', {
          class: 'btn sm ghost', text: '评估',
          onclick: () => runBatch([{ name: f.name, expression: f.expression }]),
        }),
        el('div', { class: 'grow' }),
        el('button', {
          class: 'btn sm ghost', text: '×', style: { color: 'var(--neon-red)' },
          onclick: async () => {
            try { await API.del(`/factors/${f.id}`); toastOk('已删除'); renderLab($('#view'), { state }); }
            catch (e) { toastErr(e.message); }
          },
        }))));
  }
  if (!state.factors.length) {
    libList.append(el('div', { class: 'empty' }, el('b', { text: '库是空的' }),
      el('div', { text: '点右上角「载入内置因子库」开始。' })));
  }
  libCard.append(libList);
  right.append(libCard);

  /* ======================= 右：小贴士 ======================= */
  right.append(el('div', { class: 'card', style: { marginTop: '16px' } },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '判读要点' }))),
    el('div', { style: { fontSize: '11.5px', lineHeight: '1.85', color: 'var(--tx-dim)' } },
      el('p', { class: 'mt0', html: '<b class="cy">IC 均值</b>：日频因子 0.03 已算可用，0.05 以上很强。' }),
      el('p', { html: '<b class="cy">NW-t</b>：前向收益窗口重叠，t 值必须用 Newey-West 修正，否则虚高。' }),
      el('p', { html: '<b class="cy">单调性</b>：分层收益方向不一致 = 因子只在尾部有效，不适合打分加权。' }),
      el('p', { html: '<b class="mg">IC 好 ≠ 赚钱</b>：换手高、成本重的因子统计显著也可能亏钱，务必进回测。' }),
      el('p', { class: 'mb0', html: '<b class="mg">多试必假</b>：试 100 个因子，最好那个的 t≈3 纯属运气，看「去通胀 t」。' }))));
}

/* ---------------------------------------------------------------- 结果渲染 */
function renderResults(results, host) {
  host.innerHTML = '';
  if (!results.length) { host.append(el('div', { class: 'empty', text: '没有结果' })); return; }

  // 汇总条
  const nActive = results.filter(r => r.status === 'ACTIVE').length;
  host.append(el('div', { class: 'flex between center wrap gap8 mb12' },
    el('div', { class: 'card-title' }, el('i'), el('span', { text: `评估结果 · ${results.length} 个因子` })),
    el('div', { class: 'flex gap6' },
      el('span', { class: 'tag gr', text: `ACTIVE ${nActive}` }),
      el('span', { class: 'tag dim', text: `样本 ${results[0]?.n_obs ?? 0} 期` }),
      el('button', {
        class: 'btn sm ghost', text: '导出 CSV',
        onclick: () => {
          const rows = results.map(r => ({
            名称: r.name, 表达式: r.expression, IC均值: r.ic_mean, IC标准差: r.ic_std,
            ICIR: r.ic_ir, NW_t: r.ic_t, 去通胀t: r.deflated_t, IC正比例: r.ic_pos_ratio,
            多空年化: r.long_short_ann, 单调性: r.monotonicity, 换手: r.turnover,
            覆盖率: r.coverage, 状态: r.status,
          }));
          download('factor_eval.csv', toCSV(rows), 'text/csv');
        },
      }))));

  // 表格
  const wrap = el('div', { class: 'table-wrap' });
  const tb = el('table');
  tb.innerHTML = `<thead><tr>
    <th>因子</th><th class="num">IC</th><th class="num">ICIR</th><th class="num">NW-t</th>
    <th class="num">去通胀 t</th><th class="num">IC&gt;0</th><th class="num">多空年化</th>
    <th class="num">单调性</th><th class="num">换手</th><th class="num">覆盖</th><th>状态</th></tr></thead>`;
  const body = el('tbody');
  results.forEach(r => {
    const [cls, label] = STATUS_TAG[r.status] || ['dim', r.status];
    const tr = el('tr', { style: { cursor: 'pointer' } });
    tr.append(
      el('td', {}, el('b', { style: { color: 'var(--tx-hi)' }, text: r.name || '—' })),
      el('td', { class: 'num mono', text: fmt.sig(r.ic_mean, 4) }),
      el('td', { class: 'num mono', text: fmt.sig(r.ic_ir, 2) }),
      el('td', { class: 'num mono ' + (r.ic_t > 2 ? 'cy' : ''), text: fmt.sig(r.ic_t, 2) }),
      el('td', { class: 'num mono ' + (r.deflated_t > 1 ? 'yl' : 'faint'), text: fmt.sig(r.deflated_t, 2) }),
      el('td', { class: 'num mono', text: fmt.pct(r.ic_pos_ratio, 0) }),
      el('td', { class: 'num mono ' + ((r.long_short_ann ?? 0) > 0 ? 'pos' : 'neg'), text: fmt.pctSigned(r.long_short_ann, 1) }),
      el('td', { class: 'num mono', text: fmt.pct(r.monotonicity, 0) }),
      el('td', { class: 'num mono dim', text: fmt.pct(r.turnover, 0) }),
      el('td', { class: 'num mono dim', text: fmt.pct(r.coverage, 0) }),
      el('td', {}, el('span', { class: 'tag ' + cls, text: label })),
    );
    tr.addEventListener('click', () => openDetail(r));
    body.append(tr);
  });
  tb.append(body);
  wrap.append(tb);
  host.append(wrap);

  host.append(el('div', { class: 'faint xs mt8' },
    el('span', { text: '点击任意行查看分层图与 IC 衰减。IC 已按最优方向自动取正；方向以金融逻辑先验为准。' })));
}

function openDetail(r) {
  const body = el('div');
  const kpi = el('div', { class: 'grid g4 mb12' });
  kpi.append(
    mBox('IC 均值', fmt.sig(r.ic_mean, 4), 'cy'),
    mBox('NW-t', fmt.sig(r.ic_t, 2), r.ic_t > 2 ? 'cy' : ''),
    mBox('去通胀 t', fmt.sig(r.deflated_t, 2), r.deflated_t > 1 ? 'yl' : ''),
    mBox('多空年化', fmt.pctSigned(r.long_short_ann, 1), (r.long_short_ann ?? 0) > 0 ? 'pos' : 'neg'),
  );
  body.append(kpi);

  body.append(el('div', { class: 'lbl', text: '表达式' }));
  body.append(el('pre', { class: 'code mb12', text: r.expression || '—' }));

  if (r.quantile_returns?.length) {
    body.append(el('div', { class: 'lbl', text: `分层平均前向收益（%）· 第 1 组 = 因子值最低` }));
    const host = el('div');
    body.append(host);
    setTimeout(() => {
      new BarChart(host, {
        height: 190, yFmt: v => v.toFixed(2) + '%',
        items: r.quantile_returns.map((v, i) => ({
          label: `G${i + 1}`, v: v ?? 0,
          color: i === 0 ? '#39ff88' : i === r.quantile_returns.length - 1 ? '#ff3b5c' : '#00f0ff',
        })),
      });
    }, 60);
  }

  if (r.quantile_cum?.length) {
    body.append(el('div', { class: 'lbl mt12', text: '分层累计净值' }));
    const host = el('div');
    body.append(host);
    setTimeout(() => {
      new LineChart(host, {
        height: 200, yFmt: v => v.toFixed(2),
        series: r.quantile_cum.map((g, i) => ({
          name: 'G' + g.group, width: i === 0 || i === r.quantile_cum.length - 1 ? 1.9 : 1.1,
          points: g.points,
        })),
        xFmt: v => String(v),
      });
    }, 80);
  }

  if (r.ic_decay && Object.keys(r.ic_decay).length) {
    body.append(el('div', { class: 'lbl mt12', text: 'IC 衰减（不同持有期）' }));
    const t = el('table');
    t.innerHTML = '<thead><tr>' + Object.keys(r.ic_decay).map(k => `<th class="num">${k}日</th>`).join('') + '</tr></thead>';
    const tb = el('tbody');
    tb.append(el('tr', {}, ...Object.values(r.ic_decay).map(v =>
      el('td', { class: 'num mono', text: v === null ? '—' : fmt.sig(v, 4) }))));
    t.append(tb);
    body.append(el('div', { class: 'table-wrap' }, t));
  }

  const alerts = el('div', { class: 'mt12' });
  if (r.status === 'ACTIVE') {
    alerts.append(el('div', { class: 'alert ok' }, el('span', { class: 'ico', text: '✓' }),
      el('div', { html: '统计上通过全部检验。<b>但这不等于能赚钱</b> —— 下一步必须进回测看成本后收益。' })));
  } else if (r.status === 'WATCH') {
    alerts.append(el('div', { class: 'alert warn' }, el('span', { class: 'ico', text: '!' }),
      el('div', { text: '近期有一定有效性，但全样本不够显著。可用于组合中的次要权重。' })));
  } else if (r.status === 'DECAYED') {
    alerts.append(el('div', { class: 'alert err' }, el('span', { class: 'ico', text: '×' }),
      el('div', { text: '统计上不成立。不建议单独使用。' })));
  }
  body.append(alerts);

  import('../core.js').then(({ modal }) => {
    modal(r.name || '因子详情', body, [{ label: '关闭', kind: 'ghost' }]);
  });
}

function mBox(label, value, cls = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + cls, style: { fontSize: '17px' }, text: value }));
}