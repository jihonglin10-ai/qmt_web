/* ==========================================================================
   QuantPulse — Python 策略
   用 iQuant 的写法写完整策略（init / handlebar / order_shares），
   在隔离子进程里回测。同一份代码可以直接粘回国信平台。
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr, watchTask, download } from '../core.js';
import { LineChart, COLORS } from '../charts.js';
import { refreshDatasets } from '../app.js';

const LS_CODE = 'qp_pys_code';

export async function renderPyStrategy(view, { state }) {
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';

  await refreshDatasets();
  const ds = state.datasets.find(d => d.id === state.datasetId);

  /* ---------------- 顶部动作 ---------------- */
  const actions = $('#topbar-actions');
  actions.append(
    el('button', {
      class: 'btn sm ghost', text: '插入模板',
      onclick: async () => {
        try {
          const r = await API.get('/pystrategy/template');
          if (editor.value.trim() && !confirm('会覆盖当前代码，确定？')) return;
          editor.value = r.code;
          localStorage.setItem(LS_CODE, editor.value);
          toastOk('已插入模板');
        } catch (e) { toastErr(e.message); }
      },
    }),
    el('button', {
      class: 'btn sm ghost', text: '下载 .py',
      onclick: () => download('strategy.py', editor.value, 'text/x-python'),
    }));

  /* ---------------- 编辑器 ---------------- */
  const saved = localStorage.getItem(LS_CODE) || '';
  const editor = el('textarea', {
    spellcheck: 'false',
    style: {
      width: '100%', minHeight: '460px', resize: 'vertical',
      fontFamily: 'var(--mono), Consolas, monospace', fontSize: '12.5px',
      lineHeight: '1.55', background: 'rgba(6,10,20,.85)', color: 'var(--tx-hi)',
      border: '1px solid var(--line)', padding: '12px',
      tabSize: '4',
    },
  });
  editor.value = saved;
  // Tab 插入 4 空格，而不是跳焦点
  editor.addEventListener('keydown', e => {
    if (e.key === 'Tab') {
      e.preventDefault();
      const s = editor.selectionStart, t = editor.selectionEnd;
      editor.value = editor.value.slice(0, s) + '    ' + editor.value.slice(t);
      editor.selectionStart = editor.selectionEnd = s + 4;
    }
  });
  editor.addEventListener('input', () => localStorage.setItem(LS_CODE, editor.value));

  const codeCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '策略代码' })),
        el('div', { class: 'card-desc',
          text: 'iQuant 写法：init(ContextInfo) 初始化，handlebar(ContextInfo) 逐 bar 执行。'
              + 'order_shares / passorder / get_trade_detail_data 签名与平台一致。' })),
      el('span', { class: 'tag cy', text: 'iQuant 兼容' })),
    editor);

  /* ---------------- 参数 ---------------- */
  const num = (label, val, step = 1, note = '') => {
    const i = el('input', { type: 'number', value: val, step, min: 0 });
    return { inp: i, node: el('div', { class: 'field' },
      el('label', { class: 'lbl', text: label }), i,
      note ? el('div', { class: 'faint xs mt8', text: note }) : null) };
  };
  const capital = num('初始资金 (元)', 100000, 10000);
  const feeBps = num('佣金 (bps)', 2.5, 0.5);
  const stampBps = num('印花税 (bps)', 5, 0.5);
  const slipBps = num('滑点 (bps)', 5, 0.5);
  const timeoutF = num('超时 (秒)', 300, 30, '超时强制终止，防死循环');
  const startInp = el('input', { type: 'date', value: '' });
  const endInp = el('input', { type: 'date', value: '' });

  const runMsg = el('div', { class: 'small dim',
    style: { fontFamily: 'var(--mono)', marginTop: '8px' } });
  const runBtn = el('button', {
    class: 'btn mg block', text: '▶ 运行策略回测',
    onclick: async () => {
      if (!state.datasetId) { toastErr('请先在数据仓库导入数据集'); return; }
      if (!editor.value.trim()) { toastErr('请先写策略代码或插入模板'); return; }
      if (editor.value.indexOf('def handlebar') < 0) {
        toastErr('缺少 handlebar(ContextInfo) 函数'); return;
      }
      runBtn.disabled = true;
      runMsg.textContent = '提交中…';
      try {
        const r = await API.post('/pystrategy/backtest', {
          dataset_id: state.datasetId,
          code: editor.value,
          name: `Python 策略 ${new Date().toISOString().slice(5, 16).replace('T', ' ')}`,
          capital: parseFloat(capital.inp.value) || 100000,
          fee_bps: parseFloat(feeBps.inp.value) || 0,
          stamp_bps: parseFloat(stampBps.inp.value) || 0,
          slip_bps: parseFloat(slipBps.inp.value) || 0,
          timeout: parseInt(timeoutF.inp.value, 10) || 300,
          start: startInp.value || null,
          end: endInp.value || null,
        });
        toastOk('策略已提交');
        watchTask(r.task_id, {
          onProgress: t => { runMsg.textContent = t.message || '运行中…'; },
          onDone: t => {
            runMsg.textContent = '';
            const res = t.result?.result;
            if (res) renderResult(res);
          },
          onFail: e => { toastErr(e.message); runMsg.textContent = ''; },
        });
      } catch (e) {
        toastErr(e.message);
        runMsg.textContent = '';
      } finally { runBtn.disabled = false; }
    },
  });

  const paramCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '回测参数' })),
        el('div', { class: 'card-desc', text: '成交统一按次日开盘价撮合，不可用当日收盘价。' })),
      el('span', { class: 'tag yl', text: 'T+1' })),
    el('div', { class: 'row' }, capital.node, feeBps.node, stampBps.node, slipBps.node),
    el('div', { class: 'row mt12' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '起点' }), startInp),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '终点' }), endInp),
      timeoutF.node),
    runBtn, runMsg);

  /* ---------------- 结果 ---------------- */
  const resultHost = el('div');

  function renderResult(res) {
    resultHost.innerHTML = '';
    const m = res.metrics || {};
    const w = res.window || {};

    const kpi = el('div', { class: 'grid g4 rise mb12' });
    const k = (label, value, cls = '', note = '') => el('div', { class: 'metric' },
      el('div', { class: 'metric-label', text: label }),
      el('div', { class: 'metric-value ' + cls, text: String(value) }),
      note ? el('div', { class: 'metric-note', text: note }) : null);
    kpi.append(
      k('总收益', fmt.pctSigned(m.total_return, 2),
        m.total_return > 0 ? 'pos' : 'neg', `终值 ${fmt.int(m.final_nav)}`),
      k('年化', m.annual_return === null ? '—' : fmt.pctSigned(m.annual_return, 2),
        m.annual_return > 0 ? 'pos' : 'neg',
        m.annual_return === null ? '样本 <60 天不给' : `${w.days} 个交易日`),
      k('最大回撤', fmt.pct(m.max_drawdown, 2), 'neg',
        `波动 ${fmt.pct(m.volatility, 1)}`),
      k('夏普', m.sharpe === null ? '—' : fmt.sig(m.sharpe, 2),
        (m.sharpe || 0) > 1 ? 'cy' : '',
        m.sharpe === null ? '样本太短' : `胜率 ${fmt.pct(m.win_rate, 1)}`),
    );
    resultHost.append(kpi);

    // 净值曲线
    const navRows = res.nav || [];
    if (navRows.length > 1) {
      const pts = navRows.map((r, i) => [i, r.nav]);
      const card = el('div', { class: 'card rise mb12' },
        el('div', { class: 'card-head' },
          el('div', { class: 'card-title' }, el('i'), el('span', { text: '净值曲线' })),
          el('span', { class: 'chip',
            text: `${navRows[0].date} → ${navRows[navRows.length - 1].date}` })));
      const host = el('div', { style: { height: '240px' } });
      card.append(host);
      resultHost.append(card);
      new LineChart(host, {
        series: [{ name: '净值', points: pts, color: COLORS.cyan, width: 1.8, fill: true }],
        height: 240,
        xLabels: [0, Math.floor(pts.length / 2), pts.length - 1]
          .map(i => navRows[i] ? navRows[i].date.slice(2) : ''),
        yFmt: v => (v / 10000).toFixed(1) + '万',
      });
    }

    // 拒单原因 —— 这类信息比收益更能说明"策略为什么没按预期跑"
    const rejects = res.rejects || [];
    if (rejects.length) {
      const uniq = {};
      rejects.forEach(r => { uniq[r] = (uniq[r] || 0) + 1; });
      resultHost.append(el('div', { class: 'alert warn mb12' },
        el('span', { class: 'ico', text: '!' }),
        el('div', {},
          el('b', { text: `有 ${rejects.length} 次下单被拒` }),
          ...[...Object.entries(uniq)].slice(0, 5).map(([t, n]) =>
            el('div', { class: 'small faint mt8', text: `· ${t}（${n} 次）` })))));
    }

    const deals = res.deals || [];
    if (deals.length) {
      const tb = el('table', { class: 'table' },
        el('thead', {}, el('tr', {},
          el('th', { text: '日期' }), el('th', { text: '代码' }),
          el('th', { text: '方向' }),
          el('th', { class: 'right', text: '股数' }),
          el('th', { class: 'right', text: '价格' }),
          el('th', { class: 'right', text: '盈亏' }),
          el('th', { text: '备注' }))),
        el('tbody', {}, ...deals.slice(-150).reverse().map(d => el('tr', {},
          el('td', { class: 'small mono faint', text: d.date }),
          el('td', { class: 'mono', text: d.code }),
          el('td', {}, el('span', {
            class: 'tag ' + (d.side === 'buy' ? 'rd' : 'gr'),
            text: d.side === 'buy' ? '买' : '卖' })),
          el('td', { class: 'right mono', text: fmt.int(d.shares) }),
          el('td', { class: 'right mono', text: fmt.num(d.price, 2) }),
          el('td', { class: 'right mono ' + ((d.pnl || 0) > 0 ? 'pos' : (d.pnl || 0) < 0 ? 'neg' : ''),
            text: d.pnl === undefined || d.pnl === null ? '—' : fmt.int(d.pnl) }),
          el('td', { class: 'small faint', text: d.note || '' })))));
      resultHost.append(el('div', { class: 'card rise' },
        el('div', { class: 'card-head' },
          el('div', { class: 'card-title' }, el('i'),
            el('span', { text: `成交明细（最近 ${Math.min(150, deals.length)} / ${deals.length} 笔）` })),
          el('span', { class: 'chip', text: `${res.elapsed_ms} ms` })),
        el('div', { class: 'table-wrap scroll-y', style: { maxHeight: '46vh' } }, tb)));
    }

    // 策略 print 的内容（调试用）
    if (res.stdout) {
      resultHost.append(el('div', { class: 'card rise mt12' },
        el('div', { class: 'card-head' },
          el('div', { class: 'card-title', text: '策略输出（print）' })),
        el('pre', { class: 'small mono faint',
          style: { maxHeight: '200px', overflow: 'auto', whiteSpace: 'pre-wrap' },
          text: res.stdout })));
    }
  }

  /* ---------------- 装配 ---------------- */
  view.append(codeCard, paramCard, resultHost);

  if (!ds) {
    view.prepend(el('div', { class: 'alert warn mb12' },
      el('span', { class: 'ico', text: '!' }),
      el('div', { text: '还没有选中的数据集。先到「数据仓库」导入，或点右上角切换当前数据集。' })));
  }
  if (!editor.value.trim()) {
    try {
      const r = await API.get('/pystrategy/template');
      editor.value = r.code;
    } catch { /* 拿不到就留空 */ }
  }
}
