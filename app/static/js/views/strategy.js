/* ==========================================================================
   QuantPulse — 策略页
   下单通道管理 + 策略编辑 + 信号预览 + 执行调仓
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr, modal } from '../core.js';
import { LineChart, COLORS } from '../charts.js';
import { refreshDatasets } from '../app.js';

const TABS = [
  { id: 'list', label: '策略列表' },
  { id: 'brokers', label: '下单通道' },
];

export async function renderStrategy(view, { state }) {
  /* 页面内部会重新调用本函数（刷新/删除后重建），必须自己先清空容器，
     否则内容会一层层叠加、顶栏按钮也会越积越多。 */
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';

  await refreshDatasets();
  let tab = sessionStorage.getItem('qp_strat_tab') || 'list';

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm', text: '刷新',
    onclick: () => renderStrategy($('#view'), { state }),
  }));

  const bar = el('div', { class: 'tabbar rise' });
  const body = el('div', { class: 'mt16' });
  view.append(bar, body);

  function paintTabs() {
    bar.innerHTML = '';
    for (const t of TABS) {
      bar.append(el('div', {
        class: 'tab' + (t.id === tab ? ' active' : ''), text: t.label,
        onclick: () => {
          tab = t.id;
          sessionStorage.setItem('qp_strat_tab', tab);
          paintTabs();
          paint();
        },
      }));
    }
  }

  async function paint() {
    body.innerHTML = '';
    body.append(el('div', { class: 'faint small', text: '加载中…' }));
    try {
      if (tab === 'brokers') await paintBrokers(body, state);
      else await paintList(body, state);
    } catch (e) {
      body.innerHTML = '';
      body.append(el('div', { class: 'alert err' },
        el('span', { class: 'ico', text: '×' }),
        el('div', {}, el('b', { text: '加载失败：' }), String(e.message || e))));
    }
  }

  paintTabs();
  await paint();
}

/* ================================================================ 策略列表 */
async function paintList(body, state) {
  body.innerHTML = '';          // 清掉 paint() 留下的「加载中…」
  const r = await API.get('/strategies');
  const items = r.items || [];
  const brokers = (await API.get('/brokers')).items || [];

  body.append(el('div', { class: 'flex gap8 mb12' },
    el('button', {
      class: 'btn mg', text: '＋ 新建策略',
      onclick: () => openEditor(null, state, brokers, () => paintList(body, state)),
    }),
    el('span', { class: 'faint small', text: `共 ${items.length} 个策略` })));

  if (!items.length) {
    body.append(el('div', { class: 'card' },
      el('div', { class: 'empty' },
        el('b', { text: '还没有策略' }),
        el('div', { text: '新建一个策略：选数据集 → 配因子与风控 → 选下单通道。' }))));
    return;
  }

  for (const s of items) {
    body.append(strategyCard(s, state, brokers, body));
  }
}

function strategyCard(s, state, brokers, body) {
  const cfg = s.config || {};
  const factors = cfg.factors || [];
  const sel = cfg.select || {};
  const risk = cfg.risk || {};
  const rb = cfg.rebalance || {};
  const broker = brokers.find(b => b.id === s.broker_id);
  const running = s.status === 'running';

  const card = el('div', { class: 'card mb12' },
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' },
          el('span', { text: s.name }),
          el('span', {
            class: 'chip ' + (running ? 'mg' : ''),
            style: { marginLeft: '8px' },
            text: running ? '运行中' : (s.status === 'paused' ? '已暂停' : '草稿'),
          })),
        el('div', { class: 'card-desc' },
          `${factors.length} 个因子 · 持仓 ${sel.top_n || 10} 只 · `
          + `每 ${rb.every_days || 5} 日调仓 · 单票上限 ${fmt.pct(risk.max_position_pct, 0)}`)),
      el('div', { class: 'flex gap8' },
        el('button', {
          class: 'btn sm', text: '预览',
          onclick: () => doPreview(s, card),
        }),
        el('button', {
          class: 'btn sm ghost', text: '编辑',
          onclick: () => openEditor(s, state, brokers, () => body.replaceWith(body)),
        }),
        el('button', {
          class: 'btn sm ' + (running ? 'ghost' : 'mg'),
          text: running ? '暂停' : '启用',
          onclick: async () => {
            if (!running && !s.broker_id) {
              toastErr('请先绑定下单通道再启用');
              return;
            }
            try {
              await API.put('/strategies/' + s.id,
                { status: running ? 'paused' : 'running' });
              toastOk(running ? '已暂停' : '已启用（调度线程会自动调仓）');
              renderStrategy($('#view'), { state });
            } catch (e) { toastErr(e.message); }
          },
        }),
        el('button', {
          class: 'btn sm', text: '立即运行',
          onclick: () => doRun(s, card),
        }),
        el('button', {
          class: 'btn sm ghost', text: '删除',
          onclick: async () => {
            if (!confirm(`删除策略「${s.name}」？委托与流水记录会保留。`)) return;
            try {
              await API.del('/strategies/' + s.id);
              toastOk('已删除');
              renderStrategy($('#view'), { state });
            } catch (e) { toastErr(e.message); }
          },
        }))));

  const meta = el('div', { class: 'flex gap8 small faint mt8' });
  meta.append(
    el('span', { text: `数据集：${s.dataset_id || '未绑定'}` }),
    el('span', { text: '·' }),
    el('span', { text: `通道：${broker ? broker.name : '未绑定'}` }),
    el('span', { text: '·' }),
    el('span', { text: `上次调仓：${s.last_run_bar || '从未'}` }),
    el('span', { text: '·' }),
    el('span', { text: `已跑 ${s.run_count || 0} 轮` }),
  );
  card.append(meta);

  const out = el('div', { class: 'mt12' });
  card.append(out);
  card._out = out;
  return card;
}

/* ---------------------------------------------------------------- 预览 */
async function doPreview(s, card) {
  const out = card._out;
  out.innerHTML = '';
  out.append(el('div', { class: 'faint small', text: '计算中…' }));
  try {
    const r = await API.post(`/strategies/${s.id}/preview`, {});
    out.innerHTML = '';
    const sig = r.signal || {};
    const orders = r.orders || [];
    const g = r.guard || {};

    out.append(el('div', { class: 'flex gap8 mb12' },
      el('b', { class: 'cy', text: `信号日 ${sig.as_of || '—'}` }),
      el('span', { class: 'chip', text: `候选 ${sig.candidates || 0} 只` }),
      el('span', { class: 'chip', text: `目标 ${(sig.targets || []).length} 只` }),
      el('span', { class: 'chip', text: `换手 ${fmt.pct(r.turnover, 1)}` }),
      el('span', { class: 'chip', text: `账户 ${r.account?.source || ''}` })));

    if (!orders.length) {
      out.append(el('div', { class: 'alert' },
        el('span', { class: 'ico', text: 'i' }),
        el('div', { text: '已与目标一致，本轮无需调仓。' })));
    } else {
      out.append(orderTable(orders, g));
    }

    const notes = (r.notes || []).filter(Boolean);
    if (notes.length) {
      out.append(el('div', { class: 'mt12 small faint' },
        ...notes.slice(0, 8).map(n => el('div', { text: '· ' + n }))));
    }
  } catch (e) {
    out.innerHTML = '';
    out.append(el('div', { class: 'alert err' },
      el('span', { class: 'ico', text: '×' }),
      el('div', { text: String(e.message || e) })));
  }
}

function orderTable(orders, g) {
  const blocked = new Set((g.blocked || []).map(b => b.code + '|' + b.side));
  const tb = el('table', { class: 'table' },
    el('thead', {}, el('tr', {},
      el('th', { text: '代码' }), el('th', { text: '方向' }),
      el('th', { class: 'right', text: '数量' }),
      el('th', { class: 'right', text: '参考价' }),
      el('th', { class: 'right', text: '金额' }),
      el('th', { text: '说明' }), el('th', { text: '风控' }))),
    el('tbody', {}, ...orders.map(o => {
      const isBlocked = blocked.has(o.code + '|' + o.side);
      const amt = (o.qty || 0) * (o.price || 0);
      return el('tr', {},
        el('td', { class: 'mono', text: o.code }),
        el('td', { class: o.side === 'buy' ? 'pos' : 'neg',
          text: o.side === 'buy' ? '买入' : '卖出' }),
        el('td', { class: 'right', text: fmt.int(o.qty) }),
        el('td', { class: 'right', text: fmt.num(o.price, 3) }),
        el('td', { class: 'right', text: fmt.money(amt) }),
        el('td', { class: 'small faint', text: o.reason || '' }),
        el('td', { class: 'small ' + (isBlocked ? 'neg' : 'pos'),
          text: isBlocked ? '拦截' : '放行' }));
    })));
  return el('div', { class: 'table-wrap' }, tb);
}

/* ---------------------------------------------------------------- 运行 */
function doRun(s, card) {
  const live = el('input', { type: 'checkbox' });
  const box = el('div', {},
    el('div', { class: 'alert mb12' },
      el('span', { class: 'ico', text: '!' }),
      el('div', {},
        el('b', { text: '这会在通道上发出真实委托（若通道不是空跑模式）。' }),
        el('div', { class: 'small faint mt8',
          text: '不确定就先不勾下面的框 —— 不勾一律按空跑处理，只算不下单。' }))),
    el('label', { class: 'flex gap8', style: { alignItems: 'center' } },
      live,
      el('span', { text: '我确认要在「' + (s.name) + '」上执行真实委托' })));

  modal('立即运行策略', box, [
    { label: '取消', kind: 'ghost' },
    {
      label: '执行', kind: 'mg', onClick: async () => {
        const out = card._out;
        out.innerHTML = '';
        out.append(el('div', { class: 'faint small', text: '执行中…' }));
        try {
          const r = await API.post(`/strategies/${s.id}/run`,
            { confirm: !!live.checked, force: true });
          out.innerHTML = '';
          if (!r.ok) {
            out.append(el('div', { class: 'alert err' },
              el('span', { class: 'ico', text: '×' }),
              el('div', { text: r.error || r.message || '执行失败' })));
            return true;
          }
          out.append(el('div', { class: 'alert ' + (r.forced_dry_run ? '' : 'ok') },
            el('span', { class: 'ico', text: r.forced_dry_run ? 'i' : '✓' }),
            el('div', { text: r.message || '完成' })));
          const subs = r.submitted || [];
          if (subs.length) {
            const tb = el('table', { class: 'table mt12' },
              el('thead', {}, el('tr', {},
                el('th', { text: '代码' }), el('th', { text: '方向' }),
                el('th', { class: 'right', text: '数量' }),
                el('th', { text: '状态' }), el('th', { text: '回报' }))),
              el('tbody', {}, ...subs.map(x => el('tr', {},
                el('td', { class: 'mono', text: x.code }),
                el('td', { text: x.side === 'buy' ? '买入' : '卖出' }),
                el('td', { class: 'right', text: fmt.int(x.qty) }),
                el('td', { class: x.ok ? 'pos' : 'neg', text: x.status }),
                el('td', { class: 'small faint', text: x.message || '' })))));
            out.append(el('div', { class: 'table-wrap' }, tb));
          }
          toastOk('已执行');
        } catch (e) {
          out.innerHTML = '';
          out.append(el('div', { class: 'alert err' },
            el('span', { class: 'ico', text: '×' }),
            el('div', { text: String(e.message || e) })));
          return false;
        }
        return true;
      },
    },
  ]);
}

/* ================================================================ 策略编辑 */
function openEditor(s, state, brokers, onSaved) {
  const isNew = !s;
  const cfg = JSON.parse(JSON.stringify((s && s.config) || {}));
  const u = cfg.universe || {};
  const sel = cfg.select || {};
  const rb = cfg.rebalance || {};
  const risk = cfg.risk || {};

  const nameI = el('input', { type: 'text', value: (s && s.name) || '',
    placeholder: '例如：主板反转 10 只' });

  const dsSel = el('select', {},
    el('option', { value: '', text: '— 选择数据集 —' }),
    ...state.datasets.map(d => el('option', {
      value: d.id, text: `${d.name}（${d.n_codes || 0} 只 / ${d.n_rows || 0} 行）`,
    })));
  dsSel.value = (s && s.dataset_id) || state.datasetId || '';

  const brSel = el('select', {},
    el('option', { value: '', text: '— 选择下单通道 —' }),
    ...brokers.map(b => el('option', {
      value: b.id, text: `${b.name}（${kindLabel(b.kind)}）`,
    })));
  brSel.value = (s && s.broker_id) || '';

  const boards = el('div', { class: 'chip-wrap' });
  const boardVal = new Set(u.boards || ['main']);
  for (const [k, label] of Object.entries({
    main: '主板', gem: '创业板', star: '科创板', bj: '北交所',
  })) {
    const chip = el('span', {
      class: 'chip' + (boardVal.has(k) ? ' on' : ''),
      text: label,
      onclick: () => {
        if (boardVal.has(k)) boardVal.delete(k); else boardVal.add(k);
        chip.classList.toggle('on');
      },
    });
    boards.append(chip);
  }

  const num = (label, val, min, step, tip) => {
    const i = el('input', { type: 'number', value: String(val),
      min: String(min ?? 0), step: String(step || 1) });
    i._key = label;
    return { node: el('div', { class: 'field' },
      el('label', { class: 'lbl', text: label }),
      i, tip ? el('div', { class: 'small faint', text: tip }) : null), input: i };
  };
  const topN = num('持仓数量', sel.top_n || 10, 1, 1);
  const capP = num('单票权重上限 (%)', Math.round((risk.max_position_pct ?? 0.1) * 100), 1, 1);
  const everyD = num('调仓周期 (交易日)', rb.every_days || 5, 1, 1);
  const cashBuf = num('现金缓冲 (%)', Math.round((risk.cash_buffer ?? 0.02) * 100), 0, 1);
  const lossL = num('回撤熔断 (%)', Math.round((risk.daily_loss_limit ?? 0.03) * 100), 0, 1,
    '相对净值峰值的回撤达到该值即停止买入并进入冷却');
  const capital = num('资金上限 (元)', cfg.capital_limit || 100000, 0, 1000,
    '留 0 表示按通道实际净值');

  const wSel = el('select', {},
    ...Object.entries({ equal: '等权', score: '按分数', inv_vol: '逆波动' })
      .map(([k, v]) => el('option', { value: k, text: v })));
  wSel.value = sel.weight_mode || 'equal';

  /* 因子编辑：一行一个表达式 */
  const facBox = el('div', {});
  const facRows = [];
  function addFactor(f = {}) {
    const nm = el('input', { type: 'text', value: f.name || '', placeholder: '名称' });
    const ex = el('input', { type: 'text', value: f.expression || '',
      placeholder: '表达式，如 -DELTA(close,20)/DELAY(close,20)', style: { flex: '1' } });
    const wt = el('input', { type: 'number', value: String(f.weight ?? 0.5),
      step: '0.1', min: '0', style: { width: '70px' } });
    const dir = el('select', { style: { width: '80px' } },
      el('option', { value: 'high', text: '越大越好' }),
      el('option', { value: 'low', text: '越小越好' }));
    dir.value = f.direction || 'high';
    const row = el('div', { class: 'flex gap8 mb8' }, nm, ex, wt, dir);
    const rec = { nm, ex, wt, dir, row };
    facRows.push(rec);
    facBox.append(row);
  }
  (cfg.factors || []).forEach(addFactor);
  if (!facRows.length) addFactor({ name: '20日反转', expression: '-DELTA(close,20)/DELAY(close,20)', weight: 0.6 });

  const body = el('div', { style: { maxHeight: '62vh', overflowY: 'auto' } },
    el('div', { class: 'grid g2' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '策略名称' }), nameI),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '数据集' }), dsSel)),
    el('div', { class: 'grid g2' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '下单通道' }), brSel),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '权重方式' }), wSel)),
    el('div', { class: 'field' },
      el('label', { class: 'lbl', text: '可交易板块' }), boards,
      el('div', { class: 'small faint', text: '没开通的板块不要勾 —— 回测赚的钱实盘拿不到' })),
    el('div', { class: 'mt12' },
      el('div', { class: 'lbl mb8', text: '因子（加权合成打分）' }),
      facBox,
      el('button', { class: 'btn sm ghost', text: '＋ 加一个因子',
        onclick: () => addFactor({}) })),
    el('div', { class: 'grid g3 mt12' },
      topN.node, everyD.node, wSel ? el('div') : null),
    el('div', { class: 'grid g3' },
      capP.node, cashBuf.node, lossL.node),
    el('div', { class: 'grid g2' }, capital.node, el('div')),
  );

  modal(isNew ? '新建策略' : '编辑策略', body, [
    { label: '取消', kind: 'ghost' },
    {
      label: '保存', kind: 'mg', onClick: async () => {
        const factors = facRows
          .map(r => ({
            name: r.nm.value.trim(),
            expression: r.ex.value.trim(),
            weight: Number(r.wt.value) || 0,
            direction: r.dir.value,
          }))
          .filter(f => f.expression);
        if (!nameI.value.trim()) { toastErr('请填策略名称'); return false; }
        if (!dsSel.value) { toastErr('请选择数据集'); return false; }
        if (!factors.length) { toastErr('至少需要一个因子'); return false; }

        const newCfg = {
          universe: {
            boards: [...boardVal],
            min_price: u.min_price ?? 1,
            min_amount: u.min_amount ?? 1e7,
            min_list_days: u.min_list_days ?? 60,
            exclude_st: u.exclude_st !== false,
            max_codes: u.max_codes || 0,
          },
          factors,
          select: { top_n: Number(topN.input.value) || 10, weight_mode: wSel.value },
          rebalance: { every_days: Number(everyD.input.value) || 5, at: rb.at || '09:35' },
          risk: {
            max_position_pct: (Number(capP.input.value) || 10) / 100,
            daily_loss_limit: (Number(lossL.input.value) || 0) / 100,
            cash_buffer: (Number(cashBuf.input.value) || 0) / 100,
            stop_loss: risk.stop_loss || 0,
            take_profit: risk.take_profit || 0,
          },
          capital_limit: Number(capital.input.value) || 0,
        };

        const payload = {
          name: nameI.value.trim(),
          dataset_id: dsSel.value,
          broker_id: brSel.value,
          config: newCfg,
        };
        try {
          if (isNew) await API.post('/strategies', payload);
          else await API.put('/strategies/' + s.id, payload);
          toastOk('已保存');
          onSaved && onSaved();
          return true;
        } catch (e) {
          toastErr(e.message);
          return false;
        }
      },
    },
  ]);
}

/* ================================================================ 通道管理 */
async function paintBrokers(body, state) {
  body.innerHTML = '';
  const r = await API.get('/brokers');
  const items = r.items || [];
  const kinds = r.kinds || [];

  body.append(el('div', { class: 'alert mb12' },
    el('span', { class: 'ico', text: '!' }),
    el('div', {},
      el('b', { text: '所有通道默认「空跑」。' }),
      el('div', { class: 'small faint mt8',
        text: '要真正下单，必须把通道的 dry_run 关掉，并在运行策略时勾选确认。'
            + '纸面账户永远不碰真钱，可以放心用。' }))));

  body.append(el('button', {
    class: 'btn mg mb12', text: '＋ 新建通道',
    onclick: () => openBrokerEditor(null, kinds, () => renderStrategy($('#view'), { state })),
  }));

  if (!items.length) {
    body.append(el('div', { class: 'card' },
      el('div', { class: 'empty' },
        el('b', { text: '还没有下单通道' }),
        el('div', { text: '先建一个「纸面账户」，不用任何外部服务就能把策略跑通。' }))));
    return;
  }

  for (const b of items) {
    const card = el('div', { class: 'card mb12' },
      el('div', { class: 'card-head' },
        el('div', {},
          el('div', { class: 'card-title' },
            el('span', { text: b.name }),
            el('span', { class: 'chip', style: { marginLeft: '8px' },
              text: kindLabel(b.kind) }),
            b.is_default
              ? el('span', { class: 'chip mg', style: { marginLeft: '6px' }, text: '默认' })
              : null),
          el('div', { class: 'card-desc', text: descOf(b) })),
        el('div', { class: 'flex gap8' },
          el('button', { class: 'btn sm', text: '自检',
            onclick: async () => {
              out.innerHTML = '';
              out.append(el('div', { class: 'small faint', text: '检测中…' }));
              try {
                const t = await API.post(`/brokers/${b.id}/test`, {});
                out.innerHTML = '';
                out.append(el('div', { class: 'alert ' + (t.ok ? 'ok' : '') },
                  el('span', { class: 'ico', text: t.ok ? '✓' : '×' }),
                  el('div', {},
                    el('div', { text: t.message || '' }),
                    t.account
                      ? el('div', { class: 'small faint mt8',
                        text: `可用 ${fmt.money(t.account.cash)} · `
                            + `净值 ${fmt.money(t.account.nav)} · `
                            + `持仓 ${t.positions || 0} 只` })
                      : null)));
              } catch (e) { toastErr(e.message); }
            } }),
          el('button', { class: 'btn sm ghost', text: '配置',
            onclick: () => openBrokerEditor(b, kinds,
              () => renderStrategy($('#view'), { state })) }),
          el('button', { class: 'btn sm ghost', text: '删除',
            onclick: async () => {
              if (!confirm(`删除通道「${b.name}」？关联策略会被暂停。`)) return;
              try {
                await API.del('/brokers/' + b.id);
                toastOk('已删除');
                renderStrategy($('#view'), { state });
              } catch (e) { toastErr(e.message); }
            } }),
        )));
    const out = el('div', { class: 'mt12' });
    card.append(out);

    /* 纸面账户加一个"重置" —— 演练跑脏了要能重来 */
    if (b.kind === 'paper') {
      card.append(el('div', { class: 'mt8' },
        el('button', {
          class: 'btn sm ghost', text: '重置纸面账户',
          onclick: async () => {
            if (!confirm('清空持仓并把现金恢复到初始值？')) return;
            try {
              const rr = await API.post(`/brokers/${b.id}/reset-paper`, {});
              toastOk(`已重置，现金 ${fmt.money(rr.cash)}`);
            } catch (e) { toastErr(e.message); }
          },
        })));
    }
    body.append(card);
  }
}

function kindLabel(k) {
  return { paper: '纸面账户', qmt_bridge: 'QMT 本地桥', http: 'HTTP 接口' }[k] || k;
}

function descOf(b) {
  const c = b.config || {};
  if (b.kind === 'paper') return `初始资金 ${fmt.money(c.capital || 0)} · 永不下真单`;
  if (b.kind === 'qmt_bridge') return `桥目录 ${c.bridge_dir || '—'} · ${c.dry_run ? '空跑' : '实盘'}`;
  if (b.kind === 'http') return `${c.url || '未填地址'} · ${c.dry_run ? '空跑' : '实盘'}`;
  return '';
}

function openBrokerEditor(b, kinds, onSaved) {
  const isNew = !b;
  const kindSel = el('select', {},
    ...kinds.map(k => el('option', { value: k.kind, text: k.label })));
  kindSel.value = (b && b.kind) || 'paper';

  const dynamic = el('div', { class: 'mt12' });
  const nameI = el('input', { type: 'text', value: (b && b.name) || '',
    placeholder: '例如：纸面演练 / QMT 实盘' });
  const inputs = {};

  function paintFields() {
    dynamic.innerHTML = '';
    const k = kinds.find(x => x.kind === kindSel.value);
    if (!k) return;
    dynamic.append(el('div', { class: 'card-desc mb12', text: k.desc }));

    for (const f of k.fields) {
      const cur = getDeep((b && b.config) || {}, f.key);
      let inp;
      if (f.type === 'bool') {
        inp = el('input', { type: 'checkbox' });
        inp.checked = cur === undefined ? !!f.default : !!cur;
      } else if (f.type === 'number') {
        inp = el('input', { type: 'number',
          value: String(cur === undefined ? f.default : cur) });
      } else if (f.type === 'password') {
        inp = el('input', { type: 'password',
          value: cur === '******' ? '' : (cur || ''),
          placeholder: cur === '******' ? '已保存（留空表示不修改）' : '' });
      } else {
        inp = el('input', { type: 'text',
          value: String(cur === undefined ? f.default : (cur || '')) });
      }
      inputs[f.key] = { inp, type: f.type, secret: f.type === 'password' };
      dynamic.append(el('div', { class: 'field mb8' },
        el('label', { class: 'lbl', text: f.label }), inp));
    }

    if (k.kind === 'http') {
      const tpl = el('textarea', { rows: '6', style: { width: '100%' },
        placeholder: '{"symbol":"$code","action":"$side","quantity":"$qty","price":"$price"}' });
      tpl.value = JSON.stringify(
        (b && b.config && b.config.payload) || {
          symbol: '$code', action: '$side', quantity: '$qty', price: '$price',
        }, null, 2);
      inputs.__payload = { inp: tpl, type: 'json' };
      dynamic.append(el('div', { class: 'field mb8' },
        el('label', { class: 'lbl', text: '报文映射（$code / $side / $qty / $price / $remark）' }),
        tpl));
    }
  }

  kindSel.addEventListener('change', paintFields);
  paintFields();

  const body = el('div', { style: { maxHeight: '62vh', overflowY: 'auto' } },
    el('div', { class: 'grid g2' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '名称' }), nameI),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '类型' }), kindSel)),
    dynamic);

  modal(isNew ? '新建下单通道' : '配置通道', body, [
    { label: '取消', kind: 'ghost' },
    {
      label: '保存', kind: 'mg', onClick: async () => {
        const cfg = {};
        for (const [k, v] of Object.entries(inputs)) {
          if (k === '__payload') {
            try { cfg.payload = JSON.parse(v.inp.value || '{}'); }
            catch { toastErr('报文映射不是合法 JSON'); return false; }
            continue;
          }
          if (v.type === 'bool') setDeep(cfg, k, !!v.inp.checked);
          else if (v.type === 'number') setDeep(cfg, k, Number(v.inp.value) || 0);
          else if (v.secret && !v.inp.value) continue;   // 留空 = 不修改
          else setDeep(cfg, k, v.inp.value);
        }
        if (!nameI.value.trim()) { toastErr('请填名称'); return false; }
        try {
          const payload = { name: nameI.value.trim(), kind: kindSel.value, config: cfg };
          if (isNew) await API.post('/brokers', payload);
          else await API.put('/brokers/' + b.id, payload);
          toastOk('已保存');
          onSaved && onSaved();
          return true;
        } catch (e) { toastErr(e.message); return false; }
      },
    },
  ]);
}

/* 支持 "auth.type" 这类点路径 */
function getDeep(obj, path) {
  return path.split('.').reduce((o, k) => (o == null ? undefined : o[k]), obj);
}
function setDeep(obj, path, val) {
  const parts = path.split('.');
  let cur = obj;
  for (let i = 0; i < parts.length - 1; i++) {
    if (typeof cur[parts[i]] !== 'object' || cur[parts[i]] === null) cur[parts[i]] = {};
    cur = cur[parts[i]];
  }
  cur[parts[parts.length - 1]] = val;
}
