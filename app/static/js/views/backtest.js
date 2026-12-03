/* ==========================================================================
   QuantPulse — 回测工作台
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr, watchTask, download, toCSV, confirmDialog } from '../core.js';
import { LineChart, BarChart, Heatmap, COLORS } from '../charts.js';
import { renderVerdict, renderAttribution, renderYearly, renderMonthly, renderDaily }
  from './backtest_bench.js';

// 中性玩具默认值 —— 与后端 BacktestConfig 保持一致。
// 只为了让新用户点一下就有结果，不代表任何人的实盘参数。
const DEFAULT_CFG = {
  capital: 100000, top_n: 10, rebalance_every: 5, max_hold_days: 0,
  weight_mode: 'equal', fee_bps: 2.5, stamp_bps: 5, slip_bps: 5,
  stop_loss: 0, take_profit: 0, trailing_stop: 0, max_position_pct: 1.0,
  min_amount: 1e7, min_price: 1, min_list_days: 60,
  index_filter: false, index_code: '', index_ma: 60, index_scale: 0.5,
  // 业绩基准：用来把 beta 收益和真 alpha 分开。留空 = 不做归因。
  benchmark: '000300.SH',
};

export async function renderBacktest(view, { state }) {
  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm ghost', text: '历史记录',
    onclick: () => openHistory(state),
  }));

  const saved = JSON.parse(localStorage.getItem('qp_bt_cfg') || 'null');
  const cfg = Object.assign({}, DEFAULT_CFG, saved || {});

  await API.get('/factors').then(r => { state.factors = r.items || []; }).catch(() => {});
  const savedSel = JSON.parse(localStorage.getItem('qp_bt_sel') || '[]');

  /* ======================= 布局 ======================= */
  const layout = el('div', { class: 'grid g-side' });
  const left = el('div');
  const right = el('div');
  layout.append(left, right);
  view.append(layout);

  /* 深链接：#/backtest?id=bt_xxx 直接打开那次回测结果，
     便于把某次回测的链接发给别人 / 从通知里点回来。 */
  const deepId = new URLSearchParams((location.hash.split('?')[1]) || '').get('id');
  if (deepId) {
    API.get(`/backtests/${deepId}`).then(d => {
      if (d?.result) renderResult(d.result, d.id);
    }).catch(() => { /* 静默：链接失效就当没传 */ });
  }

  /* ---------- 参数面板 ---------- */
  const cfgCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '回测参数' })),
      el('span', { class: 'tag cy', text: 'T+1 开盘成交' })));

  const numField = (label, key, step = 1, min = 0, note = '') => {
    const inp = el('input', {
      type: 'number', value: cfg[key], step, min,
      oninput: () => { cfg[key] = parseFloat(inp.value) || 0; persist(); },
    });
    return el('div', { class: 'field' },
      el('label', { class: 'lbl', text: label }),
      inp, note ? el('div', { class: 'faint xs mt8', text: note }) : null);
  };

  const persist = () => localStorage.setItem('qp_bt_cfg', JSON.stringify(cfg));

  const weightSel = el('select', {
    onchange: () => { cfg.weight_mode = weightSel.value; persist(); },
  }, [
    ['equal', '等权'], ['score', '按分数加权'], ['vol', '逆波动加权'],
  ].map(([v, t]) => el('option', { value: v, text: t, selected: cfg.weight_mode === v })));

  cfgCard.append(
    el('div', { class: 'row' },
      numField('初始资金 (元)', 'capital', 10000),
      numField('持仓数量', 'top_n', 1, 1),
      numField('调仓间隔 (交易日)', 'rebalance_every', 1, 1)),
    el('div', { class: 'row mt12' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '权重方式' }), weightSel),
      numField('单票上限 (占比)', 'max_position_pct', 0.05, 0.05),
      numField('持仓天数上限', 'max_hold_days', 1, 0, '0 = 不限；与调仓间隔相同会让换手翻倍')),
    el('div', { class: 'lbl mt16', text: '交易成本' }),
    el('div', { class: 'row' },
      numField('佣金 (bps)', 'fee_bps', 0.5),
      numField('印花税 (bps, 卖出)', 'stamp_bps', 0.5),
      numField('滑点 (bps)', 'slip_bps', 0.5)),
    el('div', { class: 'lbl mt16', text: '风控（T 收盘判定 → T+1 开盘执行）' }),
    el('div', { class: 'row' },
      numField('止损', 'stop_loss', 0.01, 0, '0 = 关闭，0.08 = 亏 8% 离场'),
      numField('止盈', 'take_profit', 0.01, 0),
      numField('移动止盈回撤', 'trailing_stop', 0.01, 0)),
    el('div', { class: 'lbl mt16', text: '可交易过滤' }),
    el('div', { class: 'row' },
      numField('最低股价', 'min_price', 0.1, 0),
      numField('最低 20 日均额 (元)', 'min_amount', 1e6, 0),
      numField('最少上市交易日', 'min_list_days', 20, 0)),
  );

  /* 指数过滤 */
  const idxCodeInput = el('input', {
    type: 'text', value: cfg.index_code, placeholder: '000300.SH',
    oninput: () => { cfg.index_code = idxCodeInput.value.trim(); persist(); },
  });
  const idxScaleInput = el('input', {
    type: 'number', value: cfg.index_scale, step: 0.1, min: 0, max: 1,
    oninput: () => { cfg.index_scale = parseFloat(idxScaleInput.value) || 0; persist(); },
  });
  const idxCheck = el('input', {
    type: 'checkbox', checked: cfg.index_filter,
    onchange: () => { cfg.index_filter = idxCheck.checked; idxWrap.classList.toggle('hide', !idxCheck.checked); persist(); },
  });
  const idxWrap = el('div', {
    class: 'row mt12' + (cfg.index_filter ? '' : ' hide'),
  },
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '基准代码' }), idxCodeInput),
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '均线周期' }), numField('', 'index_ma', 5)),
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '破位仓位系数' }), idxScaleInput),
  );
  cfgCard.append(
    el('div', { class: 'flex center gap8 mt16' },
      idxCheck,
      el('label', { class: 'lbl', style: { margin: 0 }, text: '弱市降仓（收盘价 < 均线 时按系数减仓）' })),
    idxWrap,
  );

  /* 日期区间 + 业绩基准
     ★ 基准必须在发起回测时就定下来：它决定「alpha 怎么算」，
       事后换基准等于换了一套评价口径，历史记录会对不上。 */
  const startInput = el('input', { type: 'date', value: cfg.start || '' });
  const endInput = el('input', { type: 'date', value: cfg.end || '' });

  const benchSel = el('select', {
    onchange: () => { cfg.benchmark = benchSel.value; persist(); },
  });
  // 先放默认项，拿到 /benchmarks 后替换（避免下拉框空着）
  benchSel.append(el('option', { value: '000300.SH', text: '沪深300' }));
  API.get('/benchmarks').then(r => {
    benchSel.innerHTML = '';
    benchSel.append(el('option', { value: '', text: '不对比基准' }));
    for (const it of (r.items || [])) {
      benchSel.append(el('option', {
        value: it.code,
        text: it.name + (it.available ? '' : '（本机无数据）'),
        disabled: !it.available,
      }));
    }
    benchSel.value = cfg.benchmark ?? (r.default || '000300.SH');
    cfg.benchmark = benchSel.value;
  }).catch(() => { /* 取不到就保留默认沪深300 */ });

  cfgCard.append(el('div', { class: 'row mt16' },
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '回测起点' }), startInput),
    el('div', { class: 'field' }, el('label', { class: 'lbl', text: '回测终点（截止到该日）' }), endInput),
    el('div', { class: 'field' },
      el('label', { class: 'lbl', text: '业绩基准' }), benchSel,
      el('div', { class: 'faint xs mt8',
        text: '用来判断赚的是 alpha 还是 beta；留空只看绝对收益' }))));

  left.append(cfgCard);

  /* ---------- 因子选择 ---------- */
  const selCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '因子选择与权重' })),
      el('div', { class: 'flex gap6' },
        el('button', {
          class: 'btn sm ghost', text: '全选生效因子',
          onclick: () => {
            const act = state.factors.filter(f => f.source === 'builtin');
            sel = act.slice(0, 3).map(f => ({ name: f.name, expression: f.expression, direction: f.direction, weight: 1 }));
            renderSel();
          },
        }),
        el('button', { class: 'btn sm ghost', text: '清空', onclick: () => { sel = []; renderSel(); } }))));

  let sel = savedSel.length ? savedSel
    : (state.factors.length ? [{ name: state.factors[0].name, expression: state.factors[0].expression, direction: state.factors[0].direction, weight: 1 }] : []);

  const selBody = el('div');
  selCard.append(selBody);

  function renderSel() {
    selBody.innerHTML = '';
    if (!sel.length) {
      selBody.append(el('div', { class: 'empty', text: '尚未选择因子 —— 从下方因子库点击「+ 加入」' }));
    }
    sel.forEach((s, i) => {
      const w = el('input', {
        type: 'number', value: s.weight, step: 0.1, min: 0, style: { width: '74px' },
        oninput: () => { s.weight = parseFloat(w.value) || 0; persistSel(); },
      });
      const dirBtn = el('button', {
        class: 'btn sm ' + (s.direction > 0 ? 'ghost' : 'mg'),
        text: s.direction > 0 ? '正向 ↑' : '反向 ↓',
        onclick: () => { s.direction = -s.direction; renderSel(); persistSel(); },
      });
      selBody.append(el('div', {
        class: 'flex center gap8',
        style: { padding: '7px 9px', marginBottom: '6px', background: 'rgba(9,14,26,.7)', border: '1px solid var(--line-soft)' },
      },
        el('span', { class: 'mono xs dim', style: { width: '18px' }, text: String(i + 1) }),
        el('div', { class: 'grow', style: { minWidth: 0 } },
          el('div', { style: { fontSize: '11.5px', color: 'var(--tx-hi)' }, text: s.name }),
          el('div', { class: 'mono faint', style: { fontSize: '9.5px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, text: s.expression })),
        dirBtn, w,
        el('button', {
          class: 'btn sm ghost', text: '×', style: { color: 'var(--neon-red)' },
          onclick: () => { sel.splice(i, 1); renderSel(); persistSel(); },
        })));
    });
    persistSel();
  }
  const persistSel = () => localStorage.setItem('qp_bt_sel', JSON.stringify(sel));
  renderSel();

  left.append(selCard);

  /* ---------- 运行 ---------- */
  const runMsg = el('div', { class: 'small dim', style: { fontFamily: 'var(--mono)', marginTop: '8px' } });
  const runBtn = el('button', {
    class: 'btn mg block', text: '▶ 执行回测',
    onclick: async () => {
      if (!state.datasetId) { toastErr('请先在数据仓库导入数据集'); return; }
      if (!sel.length) { toastErr('至少选择一个因子'); return; }
      runBtn.disabled = true;
      runMsg.textContent = '提交中…';
      try {
        const r = await API.post('/backtest/run', {
          dataset_id: state.datasetId,
          name: `回测 ${new Date().toISOString().slice(5, 16).replace('T', ' ')}`,
          ...cfg,
          factors: sel,
          // ★ 放在 ...cfg 之后：旧配置里若残留 start/end，
          //   会把用户刚填的「截止日期」覆盖掉，导致"选了某日却不是那个结果"
          start: startInput.value || null,
          end: endInput.value || null,
        });
        toastOk('回测已启动');
        watchTask(r.task_id, {
          onProgress: t => { runMsg.textContent = t.message || '运行中…'; },
          onDone: t => {
            runMsg.textContent = '';
            const res = t.result?.result;
            if (res) renderResult(res, t.result.backtest_id);
          },
          onFail: e => { toastErr(e.message); runMsg.textContent = ''; },
        });
      } catch (e) {
        toastErr(e.message);
        runMsg.textContent = '';
      } finally { runBtn.disabled = false; }
    },
  });
  left.append(el('div', { class: 'card rise' }, runBtn, runMsg));

  /* ---------- 分钟级执行回测 ----------
     同一套选股、不同的执行粒度：买在盘中某时点、跌破阈值立刻走。
     它回答的是"执行细节值多少钱"，不是"这个策略好不好" —— 因为本机
     个股分钟数据通常只有几天，样本根本不够下结论。 */
  const mIn = {
    entry_time: el('input', { type: 'time', value: '09:35', step: '60' }),
    stop_loss: el('input', { type: 'number', value: 0.02, step: 0.005, min: 0 }),
    take_profit: el('input', { type: 'number', value: 0.03, step: 0.005, min: 0 }),
    trailing_stop: el('input', { type: 'number', value: 0.015, step: 0.005, min: 0 }),
  };
  const mMsg = el('div', { class: 'small dim', style: { fontFamily: 'var(--mono)', marginTop: '8px' } });
  const mHost = el('div', { class: 'mt12' });

  const mBtn = el('button', {
    class: 'btn cy block', text: '⚡ 分钟级回测（本机 1 分钟线）',
    onclick: async () => {
      if (!state.datasetId) { toastErr('请先在数据仓库导入数据集'); return; }
      if (!sel.length) { toastErr('至少选择一个因子'); return; }
      mBtn.disabled = true;
      mMsg.textContent = '提交中…';
      mHost.innerHTML = '';
      try {
        const r = await API.post('/intraday/backtest', {
          dataset_id: state.datasetId,
          name: `分钟级 ${new Date().toISOString().slice(5, 16).replace('T', ' ')}`,
          capital: cfg.capital,
          top_n: cfg.top_n,
          rebalance_every: cfg.rebalance_every,
          entry_time: mIn.entry_time.value || '09:35',
          stop_loss: parseFloat(mIn.stop_loss.value) || 0,
          take_profit: parseFloat(mIn.take_profit.value) || 0,
          trailing_stop: parseFloat(mIn.trailing_stop.value) || 0,
          factors: sel.map(s => ({ name: s.name, expression: s.expression,
            direction: s.direction, weight: s.weight })),
        });
        toastOk('分钟级回测已启动');
        watchTask(r.task_id, {
          onProgress: t => { mMsg.textContent = t.message || '运行中…'; },
          onDone: t => {
            mMsg.textContent = '';
            const res = t.result?.result;
            if (res) renderMinuteResult(res);
          },
          onFail: e => { toastErr(e.message); mMsg.textContent = ''; },
        });
      } catch (e) {
        toastErr(e.message);
        mMsg.textContent = '';
      } finally { mBtn.disabled = false; }
    },
  });

  const mCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'),
          el('span', { text: '分钟级执行回测' })),
        el('div', { class: 'card-desc',
          text: '选股信号仍用日线（与上面同一批），但买入时点、止损止盈都下沉到分钟。'
              + '遵循 A 股 T+1：当日买入不可卖。' })),
      el('span', { class: 'tag yl', text: 'T+1 · 逐分钟风控' })),
    el('div', { class: 'row' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '买入时点' }), mIn.entry_time),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '止损' }), mIn.stop_loss),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '止盈' }), mIn.take_profit),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '移动止盈' }), mIn.trailing_stop)),
    el('div', { class: 'faint xs mt8',
      text: '止损/止盈填 0 = 关闭。样本天数取决于本机分钟数据深度（个股常只有几天）。' }),
    mBtn, mMsg, mHost);
  left.append(mCard);

  /* 分钟级结果：先讲清样本窗口，再放指标 —— 顺序反了等于骗人 */
  function renderMinuteResult(res) {
    mHost.innerHTML = '';
    const m = res.metrics || {};
    const w = res.window || {};

    const warn = el('div', { class: 'alert warn' },
      el('span', { class: 'ico', text: '!' }),
      el('div', {},
        el('b', { text: `样本窗口 ${w.start || '—'} ~ ${w.end || '—'}`
          + `（${w.days || 0} 个交易日 / ${fmt.int(w.bars)} 个分钟点）` }),
        el('div', { class: 'mt8 small',
          text: '这不是策略有效性结论，只看执行细节与风控触发是否合理。' }),
        ...(res.notes || []).map(n => el('div', { class: 'small faint mt8', text: '· ' + n }))));
    mHost.append(warn);

    const kpi = el('div', { class: 'grid g4 mt12' });
    const cls = v => (v === null || v === undefined ? '' : (v > 0 ? 'pos' : 'neg'));
    kpi.append(
      k('区间收益', fmt.pctSigned(m.total_return, 2), cls(m.total_return),
        `终值 ${fmt.int(res.final_nav)}`),
      k('年化', m.annual_return === null ? '—' : fmt.pctSigned(m.annual_return, 2), '',
        m.annual_return === null ? '样本 <60 天不给年化' : ''),
      k('夏普', m.sharpe === null ? '—' : fmt.sig(m.sharpe, 2), '',
        m.sharpe === null ? '样本太短，刻意不给' : ''),
      k('最大回撤', fmt.pct(m.max_drawdown, 2), 'neg', `胜率 ${fmt.pct(m.win_rate, 1)}`),
    );
    mHost.append(kpi);

    mHost.append(el('div', { class: 'flex gap8 mt12 small' },
      el('span', { class: 'chip', text: `成交 ${fmt.int(res.n_trades)} 笔` }),
      el('span', { class: 'chip', text: `卖出 ${fmt.int(m.n_sells)} 笔` }),
      el('span', { class: 'chip', text: `平均持仓 ${fmt.num(m.avg_hold_days, 2)} 个交易日` }),
      el('span', { class: 'chip', text: `买入时点 ${w.entry_time || '—'}` })));

    // 成交明细：reason 里能看到"止损 -2.31%"这类证据
    const trades = res.trades || [];
    if (trades.length) {
      const tb = el('table', { class: 'table' },
        el('thead', {}, el('tr', {},
          el('th', { text: '时间' }), el('th', { text: '代码' }),
          el('th', { text: '方向' }),
          el('th', { class: 'right', text: '股数' }),
          el('th', { class: 'right', text: '价格' }),
          el('th', { class: 'right', text: '盈亏' }),
          el('th', { text: '原因' }))),
        el('tbody', {}, ...trades.slice(-120).reverse().map(t => el('tr', {},
          el('td', { class: 'small mono faint', text: t.dt }),
          el('td', { class: 'mono', text: t.code }),
          el('td', {}, el('span', {
            class: 'tag ' + (t.side === 'buy' ? 'rd' : 'gr'),
            text: t.side === 'buy' ? '买' : '卖',
          })),
          el('td', { class: 'right mono', text: fmt.int(t.shares) }),
          el('td', { class: 'right mono', text: fmt.num(t.price, 2) }),
          el('td', { class: 'right mono ' + (t.pnl_pct > 0 ? 'pos' : t.pnl_pct < 0 ? 'neg' : ''),
            text: t.pnl_pct === null || t.pnl_pct === undefined
              ? '—' : fmt.pctSigned(t.pnl_pct, 2) }),
          el('td', { class: 'small faint', text: t.reason || '' })))));
      mHost.append(el('div', { class: 'table-wrap scroll-y mt12',
        style: { maxHeight: '38vh' } }, tb));
    }
  }

  /* ---------- 右侧：因子库快速加入 ---------- */
  const picker = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '因子库' })),
      el('span', { class: 'tag dim', text: String(state.factors.length) })));
  const pickList = el('div', { style: { maxHeight: '620px', overflowY: 'auto' } });
  for (const f of state.factors) {
    pickList.append(el('div', {
      class: 'flex center gap8',
      style: { padding: '7px 9px', marginBottom: '5px', border: '1px solid var(--line-soft)', background: 'rgba(9,14,26,.6)' },
    },
      el('div', { class: 'grow', style: { minWidth: 0 } },
        el('div', { style: { fontSize: '11.5px', color: 'var(--tx-hi)' }, text: f.name }),
        el('div', { class: 'mono faint', style: { fontSize: '9px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, text: f.expression })),
      el('button', {
        class: 'btn sm ghost', text: '+',
        onclick: () => {
          if (sel.find(s => s.expression === f.expression)) { toastErr('已在列表'); return; }
          sel.push({ name: f.name, expression: f.expression, direction: f.direction, weight: 1 });
          renderSel();
        },
      })));
  }
  if (!state.factors.length) {
    pickList.append(el('div', { class: 'empty', text: '先到「因子实验室」载入内置因子库' }));
  }
  picker.append(pickList);
  right.append(picker);

  /* ======================= 结果区 ======================= */
  const resultHost = el('div');
  view.append(resultHost);

  function renderResult(res, backtestId) {
    resultHost.innerHTML = '';
    const m = res.metrics || {};

    // KPI
    const kpi = el('div', { class: 'grid g4 rise mb12' });
    kpi.append(
      k('总收益', fmt.pctSigned(m.total_return, 2), m.total_return > 0 ? 'pos' : 'neg', `${m.years} 年`),
      k('年化收益', fmt.pctSigned(m.annual_return, 2), m.annual_return > 0 ? 'pos' : 'neg', `剔除最好3年 ${fmt.pctSigned(m.ex_best3_geo, 2)}`),
      k('最大回撤', fmt.pct(m.max_drawdown, 2), 'neg', `回撤时长占比 ${fmt.pct(m.mdd_duration_pct, 0)}`),
      k('夏普比率', fmt.sig(m.sharpe, 2), m.sharpe > 1 ? 'cy' : '', `Sortino ${fmt.sig(m.sortino, 2)} · Calmar ${fmt.sig(m.calmar, 2)}`),
    );
    resultHost.append(kpi);

    const kpi2 = el('div', { class: 'grid g4 mb12' });
    kpi2.append(
      k('年化波动', fmt.pct(m.volatility, 2), '', ''),
      k('日胜率', fmt.pct(m.win_rate, 1), '', ''),
      k('年化换手', fmt.sig(m.turnover_x, 1) + 'x', '', `共 ${fmt.int(m.n_trades)} 笔`),
      k('期末净值', fmt.money(m.final_nav), 'cy', ''),
    );
    resultHost.append(kpi2);

    // 评价结论 + 基准归因（都在后端算好，这里只负责呈现）
    renderVerdict(resultHost, res);
    renderAttribution(resultHost, res);

    // 净值曲线
    const navCard = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '净值曲线' })),
        el('div', { class: 'flex gap6' },
          el('button', {
            class: 'btn sm ghost', text: 'AI 解读',
            onclick: async () => {
              try {
                const r = await API.post('/ai/explain', { backtest_id: backtestId });
                import('../core.js').then(({ modal }) => {
                  modal('AI 结果解读', el('div', { class: 'alert info', style: { whiteSpace: 'pre-wrap' }, text: r.text }),
                    [{ label: '关闭', kind: 'ghost' }]);
                });
              } catch (e) { toastErr(e.message); }
            },
          }),
          el('button', {
            class: 'btn sm ghost', text: '导出净值 CSV',
            onclick: () => {
              download('nav.csv', toCSV(res.nav.map(([d, v]) => ({ date: d, nav: v }))), 'text/csv');
            },
          }))));
    const navHost = el('div');
    navCard.append(navHost);
    resultHost.append(navCard);

    // 回撤
    const ddCard = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '回撤曲线' }))));
    const ddHost = el('div');
    ddCard.append(ddHost);
    resultHost.append(ddCard);

    // 年度 + 月度
    const row = el('div', { class: 'grid g2 rise' });
    const yearCard = el('div', { class: 'card' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '逐年收益' }))));
    const yearHost = el('div');
    yearCard.append(yearHost);

    const monthCard = el('div', { class: 'card' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '月度收益热力图' }))));
    const monthHost = el('div');
    monthCard.append(monthHost);
    row.append(yearCard, monthCard);
    resultHost.append(row);

    // 逐年 / 逐月 / 逐日对照（含基准与超额）
    // ★ 必须排在「交易明细」之前：明细有 400 行，把它放在汇总表前面，
    //   用户要滚过一整屏流水才能看到年度超额，信息层级是反的。
    renderYearly(resultHost, res);
    renderMonthly(resultHost, res);
    renderDaily(resultHost, res);

    // 交易明细
    const tradeCard = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '交易明细（最近 400 笔）' })),
        el('span', { class: 'tag dim', text: `共 ${fmt.int(res.n_trades)} 笔` })));
    const tWrap = el('div', { class: 'table-wrap' });
    const t = el('table');
    t.innerHTML = `<thead><tr><th>日期</th><th>代码</th><th>方向</th>
      <th class="num">股数</th><th class="num">价格</th><th class="num">金额</th><th>原因</th></tr></thead>`;
    const tb = el('tbody');
    for (const tr of (res.trades || []).slice().reverse()) {
      tb.append(el('tr', {},
        el('td', { class: 'mono dim', text: tr.date }),
        el('td', { class: 'mono', text: tr.code }),
        el('td', {}, el('span', {
          class: 'tag ' + (tr.side === 'BUY' ? 'rd' : 'gr'),
          text: tr.side === 'BUY' ? '买入' : '卖出',
        })),
        el('td', { class: 'num mono', text: fmt.int(tr.shares) }),
        el('td', { class: 'num mono', text: fmt.num(tr.price, 3) }),
        el('td', { class: 'num mono dim', text: fmt.money(tr.amount) }),
        el('td', { class: 'dim small', text: tr.reason || '—' }),
      ));
    }
    t.append(tb);
    tWrap.append(t);
    tradeCard.append(tWrap);
    resultHost.append(tradeCard);

    // 分段年化（防止 beta 当 alpha）
    if (m.segment_annual) {
      resultHost.append(el('div', { class: 'alert info rise' },
        el('span', { class: 'ico', text: 'i' }),
        el('div', { html:
          `分段年化：前半段 <b>${fmt.pctSigned(m.segment_annual.first_half, 2)}</b> / ` +
          `后半段 <b>${fmt.pctSigned(m.segment_annual.second_half, 2)}</b>。` +
          `剔除最好的 3 个年份后几何年化 <b class="yl">${fmt.pctSigned(m.ex_best3_geo, 2)}</b>。` +
          `若两者差距巨大，说明收益集中在少数年份 —— 那通常是 beta 而非 alpha。` })));
    }

    // 绘图
    requestAnimationFrame(() => {
      new LineChart(navHost, {
        height: 300, yFmt: v => fmt.money(v),
        series: [{ name: '净值', color: '#00f0ff', fill: true, width: 1.8, points: res.nav.map(([d, v]) => [new Date(d).getTime(), v]) }],
        xFmt: v => new Date(v).toISOString().slice(0, 7),
      });
      new LineChart(ddHost, {
        height: 150, yFmt: v => (v * 100).toFixed(0) + '%', includeZero: true, yMax: 0,
        series: [{ name: '回撤', color: '#ff3b5c', fill: true, width: 1.4, points: res.drawdown.map(([d, v]) => [new Date(d).getTime(), v]) }],
        xFmt: v => new Date(v).toISOString().slice(0, 7),
      });
      const years = Object.entries(res.yearly || {});
      new BarChart(yearHost, {
        height: 220, yFmt: v => (v * 100).toFixed(0) + '%',
        items: years.map(([y, v]) => ({ label: y, v })),
      });
      const monthly = res.monthly || [];
      const byYear = {};
      for (const it of monthly) {
        const [y, mo] = it.month.split('-');
        byYear[y] = byYear[y] || {};
        byYear[y][parseInt(mo, 10) - 1] = it.ret;
      }
      const rows = Object.keys(byYear).sort().map(y => ({
        label: y,
        cells: Array.from({ length: 12 }, (_, i) => ({
          v: byYear[y][i] ?? null, label: `${y}-${String(i + 1).padStart(2, '0')}`,
        })),
      }));
      new Heatmap(monthHost, { rows, cols: ['1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12'] });
    });
  }

  function k(label, value, cls = '', note = '') {
    return el('div', { class: 'metric' },
      el('div', { class: 'metric-label', text: label }),
      el('div', { class: 'metric-value ' + cls, text: value }),
      note ? el('div', { class: 'metric-note', text: note }) : null);
  }
}

/* ---------------------------------------------------------------- 历史 */
async function openHistory(state) {
  let items = [];
  try {
    const r = await API.get('/backtests');
    items = r.items || [];
  } catch (e) { toastErr(e.message); return; }

  const body = el('div');
  if (!items.length) {
    body.append(el('div', { class: 'empty', text: '还没有回测记录' }));
  } else {
    const wrap = el('div', { class: 'table-wrap', style: { maxHeight: '440px' } });
    const t = el('table');
    t.innerHTML = '<thead><tr><th>名称</th><th class="num">年化</th><th class="num">回撤</th><th class="num">夏普</th><th>时间</th><th></th></tr></thead>';
    const tb = el('tbody');
    for (const it of items) {
      tb.append(el('tr', {},
        el('td', { text: it.name }),
        el('td', { class: 'num mono ' + ((it.metrics?.annual_return ?? 0) > 0 ? 'pos' : 'neg'), text: fmt.pctSigned(it.metrics?.annual_return ?? null, 1) }),
        el('td', { class: 'num mono neg', text: fmt.pct(it.metrics?.max_drawdown ?? null, 1) }),
        el('td', { class: 'num mono', text: fmt.sig(it.metrics?.sharpe ?? null, 2) }),
        el('td', { class: 'dim small', text: it.created_at }),
        el('td', { class: 'right' },
          el('button', {
            class: 'btn sm ghost', text: '查看',
            onclick: async () => {
              try {
                const d = await API.get(`/backtests/${it.id}`);
                const { modal } = await import('../core.js');
                document.querySelectorAll('.modal-mask').forEach(m => m.remove());
                const host = el('div');
                modal(it.name, host, [{ label: '关闭', kind: 'ghost' }]);
                const res = d.result || {};
                const m = res.metrics || {};
                host.append(el('div', { class: 'grid g4 mb12' },
                  kk('年化', fmt.pctSigned(m.annual_return, 2)),
                  kk('回撤', fmt.pct(m.max_drawdown, 1)),
                  kk('夏普', fmt.sig(m.sharpe, 2)),
                  kk('换手', fmt.sig(m.turnover_x, 1) + 'x')));
                const chartHost = el('div');
                host.append(chartHost);
                if (res.nav) {
                  setTimeout(() => new LineChart(chartHost, {
                    height: 240, yFmt: v => fmt.money(v),
                    series: [{ name: '净值', color: '#00f0ff', fill: true, points: res.nav.map(([d2, v]) => [new Date(d2).getTime(), v]) }],
                    xFmt: v => new Date(v).toISOString().slice(0, 7),
                  }), 80);
                }
                host.append(el('div', { class: 'mt12' },
                  el('button', {
                    class: 'btn sm ghost', text: '载入到当前工作台',
                    onclick: () => {
                      const fs = d.config?.factors || [];
                      localStorage.setItem('qp_bt_sel', JSON.stringify(fs));
                      document.querySelectorAll('.modal-mask').forEach(m2 => m2.remove());
                      renderBacktest($('#view'), { state });
                      toastOk('已载入因子组合');
                    },
                  })));
              } catch (e) { toastErr(e.message); }
            },
          }),
          el('button', {
            class: 'btn sm ghost', text: '×', style: { marginLeft: '6px', color: 'var(--neon-red)' },
            onclick: () => confirmDialog(`删除回测记录「${it.name}」？`, async () => {
              try { await API.del(`/backtests/${it.id}`); toastOk('已删除'); openHistory(state); }
              catch (e) { toastErr(e.message); }
            }, '删除'),
          }))));
    }
    t.append(tb); wrap.append(t); body.append(wrap);
  }
  const { modal } = await import('../core.js');
  modal('回测历史', body, [{ label: '关闭', kind: 'ghost' }]);
}

function kk(label, value) {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value', style: { fontSize: '17px' }, text: value }));
}