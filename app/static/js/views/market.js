/* ==========================================================================
   QuantPulse — 行情页
   全球指数看板（多源桥接）+ 本地数据集概览 + 个股 K 线（可切复权）
   ========================================================================== */
import { API, el, fmt, $, toastErr, toastOk, modal } from '../core.js';
import { LineChart, BarChart, COLORS } from '../charts.js';
import { refreshDatasets } from '../app.js';

const LS_SRC = 'qp_quote_src';        // 首选数据源
const LS_CUSTOM = 'qp_quote_custom';  // 自定义源配置
const LS_ADJ = 'qp_quote_adj';        // K 线复权方式
const LS_ORIGIN = 'qp_quote_origin';  // 本地数据集 / 外部源

export async function renderMarket(view, { state }) {
  // 页面内部会自我重绘，必须先清空，否则内容层层叠加
  view.innerHTML = '';
  $('#topbar-actions').innerHTML = '';

  await refreshDatasets();
  const ds = state.datasets.find(d => d.id === state.datasetId);

  let preferred = localStorage.getItem(LS_SRC) || 'tencent';
  let customCfg = {};
  try { customCfg = JSON.parse(localStorage.getItem(LS_CUSTOM) || '{}'); } catch { customCfg = {}; }
  let groupFilter = sessionStorage.getItem('qp_quote_group') || '';

  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm', text: '刷新行情',
    onclick: () => loadSnapshot(),
  }));

  /* ==================== 全球指数看板 ==================== */
  const boardCard = el('div', { class: 'card rise' });
  const srcSel = el('select', {
    onchange: () => {
      preferred = srcSel.value;
      localStorage.setItem(LS_SRC, preferred);
      if (preferred === 'custom' && !customCfg.url) {
        openCustomDialog();
        return;
      }
      loadSnapshot();
    },
  });
  // 先塞默认项，catalog 回来再替换，避免下拉框空着
  srcSel.append(el('option', { value: 'tencent', text: '腾讯行情' }));

  boardCard.append(el('div', { class: 'card-head' },
    el('div', {},
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '全球指数' })),
      el('div', { class: 'card-desc',
        text: 'A股 / 港股 / 美股 / 亚太 / 欧洲。多源桥接：首选源拿不到的条目会自动降级，'
            + '并在卡片上注明实际来源。' })),
    el('div', { class: 'flex gap6' }, srcSel,
      el('button', {
        class: 'btn sm ghost', text: '自定义源',
        onclick: () => openCustomDialog(),
      }))));

  const tabs = el('div', { class: 'tabbar', style: { marginBottom: '10px' } });
  const boardHost = el('div');
  const statLine = el('div', { class: 'faint xs mt8' });
  boardCard.append(tabs, boardHost, statLine);
  view.append(boardCard);

  async function loadSnapshot() {
    boardHost.innerHTML = '';
    boardHost.append(el('div', { class: 'faint small', text: '拉取中…' }));
    statLine.textContent = '';
    try {
      const r = await API.post('/quote/snapshot', {
        preferred,
        groups: groupFilter ? [groupFilter] : null,
        custom: preferred === 'custom' ? customCfg : null,
      });
      paintBoard(r);
    } catch (e) {
      boardHost.innerHTML = '';
      boardHost.append(el('div', { class: 'alert err' },
        el('span', { class: 'ico', text: '×' }),
        el('div', {}, el('b', { text: '取行情失败：' }), String(e.message || e))));
    }
  }

  function paintBoard(r) {
    boardHost.innerHTML = '';
    const groups = r.groups || [];

    tabs.innerHTML = '';
    if (!groupFilter) {
      tabs.append(el('div', { class: 'tab active', text: '全部' }));
      for (const g of groups) {
        tabs.append(el('div', {
          class: 'tab', text: g.name,
          onclick: () => {
            groupFilter = g.id;
            sessionStorage.setItem('qp_quote_group', g.id);
            loadSnapshot();
          },
        }));
      }
    } else {
      tabs.append(el('div', { class: 'tab', text: '全部',
        onclick: () => {
          groupFilter = '';
          sessionStorage.removeItem('qp_quote_group');
          loadSnapshot();
        } }));
      tabs.append(el('div', { class: 'tab active', text: groups[0]?.name || '' }));
    }

    for (const g of groups) {
      const row = el('div', { class: 'mb12' });
      row.append(el('div', { class: 'lbl mb8', text: g.name }));
      const grid = el('div', { class: 'grid g4' });
      for (const it of g.items) grid.append(indexTile(it));
      row.append(grid);
      boardHost.append(row);
    }

    const s = r.summary || {};
    const pv = s.providers || {};
    const parts = Object.entries(pv).map(([k, v]) =>
      `${kindLabel(k)} ${v.ok}✓${v.fail ? '/' + v.fail + '✗' : ''}`);
    statLine.textContent = `共 ${s.ok || 0} 个指数`
      + (s.fail ? `，${s.fail} 个未取到` : '')
      + ` · ${r.ts}` + (parts.length ? ' · ' + parts.join(' · ') : '');
  }

  function indexTile(it) {
    const up = (it.chg_pct || 0) >= 0;
    const cls = it.ok ? (up ? 'pos' : 'neg') : '';
    const tile = el('div', {
      style: {
        border: '1px solid rgba(255,255,255,.07)',
        borderRadius: '8px', padding: '10px 12px',
        background: 'rgba(255,255,255,.015)',
      },
    },
      el('div', { class: 'flex gap6', style: { alignItems: 'baseline' } },
        el('b', { class: 'small', text: it.name }),
        it.source
          ? el('span', { class: 'faint', style: { fontSize: '9.5px' },
            text: kindLabel(it.source) })
          : null),
      el('div', { class: 'mono ' + cls,
        style: { fontSize: '19px', marginTop: '4px' },
        text: it.ok ? fmt.num(it.price, 2) : '—' }),
      el('div', { class: 'small ' + cls,
        text: it.ok ? fmt.pctSigned((it.chg_pct || 0) / 100, 2) : '未取到' }));

    if (!it.ok) {
      tile.style.opacity = '0.5';
      tile.title = '该指数在当前首选源与备选源都取不到（可在自定义源里补）';
    }
    return tile;
  }

  function kindLabel(k) {
    return { tencent: '腾讯', sina: '新浪', eastmoney: '东财', custom: '自定义' }[k] || k;
  }

  /** 指数与个股的“代码 → 名称”对照，用于输入框自动补全提示 */
  const KNOWN_INDEX = ['sh000001', 'sh000300', 'sh000905', 'sh000852',
    'sz399001', 'sz399006', 'sh000688',
    'hkHSI', 'hkHSCEI', 'hkHSTECH',
    'usDJI', 'usIXIC', 'usINX', 'usVIX',
    'int_nikkei', 'int_ftse'];

  /* 数据源下拉：等 catalog 回来再填，避免把源列表写死在前端 */
  API.get('/quote/catalog').then(c => {
    srcSel.innerHTML = '';
    for (const p of (c.providers || [])) {
      srcSel.append(el('option', { value: p.id, text: p.label }));
    }
    srcSel.value = preferred;
  }).catch(() => { /* 保留默认腾讯 */ });

  function openCustomDialog() {
    const urlI = el('input', { type: 'text', value: customCfg.url || '',
      placeholder: 'https://my-api/quotes（会自动追加 ?codes=sh000001,usDJI）' });
    const listI = el('input', { type: 'text', value: customCfg.list_path || 'data',
      placeholder: '列表在 JSON 里的路径，如 data 或 result.items' });
    const mapI = el('textarea', { rows: '5', style: { width: '100%' },
      placeholder: '{"code":"symbol","name":"name","price":"last","chg_pct":"pct"}' });
    mapI.value = JSON.stringify(customCfg.map || {
      code: 'code', name: 'name', price: 'price', chg_pct: 'chg_pct', chg: 'chg',
    }, null, 2);

    const box = el('div', {},
      el('div', { class: 'alert info mb12' },
        el('span', { class: 'ico', text: 'i' }),
        el('div', { class: 'small', text:
          '接口需返回 JSON，且条目能取到「代码」与「价格」两个字段。'
          + '配置只存在本机浏览器，不上传服务器。' })),
      el('div', { class: 'field mb8' },
        el('label', { class: 'lbl', text: '接口地址' }), urlI),
      el('div', { class: 'field mb8' },
        el('label', { class: 'lbl', text: '列表路径' }), listI),
      el('div', { class: 'field' },
        el('label', { class: 'lbl', text: '字段映射' }), mapI));

    modal('自定义行情源', box, [
      { label: '取消', kind: 'ghost' },
      {
        label: '保存并测试', kind: 'mg', onClick: async () => {
          let map;
          try { map = JSON.parse(mapI.value || '{}'); }
          catch { toastErr('字段映射不是合法 JSON'); return false; }
          if (!urlI.value.trim()) { toastErr('请填接口地址'); return false; }
          customCfg = { url: urlI.value.trim(), list_path: listI.value.trim(), map };
          localStorage.setItem(LS_CUSTOM, JSON.stringify(customCfg));
          preferred = 'custom';
          localStorage.setItem(LS_SRC, preferred);
          srcSel.value = 'custom';
          toastOk('已保存，正在测试…');
          await loadSnapshot();
          return true;
        },
      },
    ]);
  }

  await loadSnapshot();

  /* ==================== 本地数据集概览 ==================== */
  let ov = null;
  if (ds) {
    try {
      ov = await API.get(`/market/overview?dataset_id=${encodeURIComponent(ds.id)}`);
    } catch (e) {
      toastErr('概览加载失败：' + e.message);
    }
  }

  if (ov && !ov.empty) {
    const kp = el('div', { class: 'grid g4 rise mb12' });
    kp.append(
      metric('本地最新交易日', ov.as_of, 'cy', `${ov.codes} 只 · ${ov.days} 个交易日`),
      metric('涨跌家数', `${ov.breadth.up} / ${ov.breadth.down}`, 'mg',
        `上涨占比 ${fmt.pct(ov.breadth.ratio, 1)}`),
      metric('当日成交额', fmt.money(ov.amount.total), 'yl',
        `中位数 ${fmt.money(ov.amount.median)}`),
      metric('近 20 日中位涨幅', fmt.pctSigned(ov.ret20.median), '',
        `最强 ${ov.ret20.best?.code || '—'} ${fmt.pctSigned(ov.ret20.best?.ret)}`),
    );
    view.append(kp);

    const card = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title', text: '本地数据集等权指数（近 120 日）' }),
        el('div', { class: 'chip', text: ds ? ds.name : '' })));
    const host = el('div', { class: 'chart-box' });
    card.append(host);
    view.append(card);
    requestAnimationFrame(() => {
      new LineChart(host, {
        height: 200,
        series: [{
          name: '等权指数', color: COLORS.cy, width: 2, fill: true,
          points: (ov.index || []).map(p => [new Date(p.date).getTime(), p.close]),
        }],
        xFmt: v => new Date(v).toISOString().slice(0, 7),
      });
    });
  }

  /* ==================== K 线查询 ==================== */
  const originSel = el('select', {
    onchange: () => {
      localStorage.setItem(LS_ORIGIN, originSel.value);
      syncAdjustState();
    },
  },
    el('option', { value: 'local', text: '本地数据集' }),
    el('option', { value: 'online', text: '外部源（可切复权）' }));
  originSel.value = localStorage.getItem(LS_ORIGIN) || 'local';

  const adjSel = el('select', {
    onchange: () => {
      userAdj = adjSel.value;
      localStorage.setItem(LS_ADJ, userAdj);
    },
  },
    el('option', { value: 'none', text: '不复权' }),
    el('option', { value: 'qfq', text: '前复权' }),
    el('option', { value: 'hfq', text: '后复权' }));
  let userAdj = localStorage.getItem(LS_ADJ) || 'none';
  adjSel.value = userAdj;

  const adjHint = el('div', { class: 'faint xs mt8' });
  function syncAdjustState() {
    const local = originSel.value === 'local';
    adjSel.disabled = local;
    // ★ 本地模式必须**显示真实口径**（前复权）。
    //   若沿用用户上次选的"不复权"，虽然下拉是禁用的，
    //   但看到"不复权"三个字就会以为在看原始价 —— 显示与实际必须一致。
    adjSel.value = local ? 'qfq' : userAdj;
    adjHint.textContent = local
      ? '本地数据集固定为前复权价（导入时已处理），无法在此切换；'
        + '需要不复权/后复权请把「数据来源」切到外部源。'
      : '外部源支持三种复权口径。指数没有复权概念，选择会被忽略并标注。';
  }
  syncAdjustState();

  const codeInput = el('input', {
    type: 'text',
    placeholder: '代码：600519 / sh000001 / hkHSI / usDJI / int_nikkei',
    list: 'qp-code-list',
    style: { flex: '1', minWidth: '220px' },
  });
  const datalist = el('datalist', { id: 'qp-code-list' },
    ...KNOWN_INDEX.map(c => el('option', { value: c })));

  const daysSel = el('select', {},
    ...[60, 120, 250, 500, 1000].map(n =>
      el('option', { value: String(n), text: `${n} 日` })));
  daysSel.value = '250';

  const resultBox = el('div', { class: 'mt16' });

  function adjLabel(a) {
    return { none: '不复权', qfq: '前复权', hfq: '后复权', dataset: '数据集口径' }[a] || a || '—';
  }

  async function loadKline(code) {
    resultBox.innerHTML = '';
    resultBox.append(el('div', { class: 'faint small', text: '加载中…' }));
    try {
      const params = new URLSearchParams({
        code, days: daysSel.value,
        adjust: adjSel.value,
        provider: (preferred === 'custom' || preferred === 'sina') ? 'tencent' : preferred,
      });
      let r;
      if (originSel.value === 'local') {
        params.set('dataset_id', ds ? ds.id : '');
        r = await API.get('/market/kline?' + params.toString());
      } else {
        r = await API.get('/quote/kline?' + params.toString());
      }
      resultBox.innerHTML = '';
      const bars = r.bars || [];
      if (!bars.length) {
        resultBox.append(el('div', { class: 'empty' }, el('b', { text: '没有 K 线数据' })));
        return;
      }

      const srcTag = r.source === 'local' ? '本地数据集'
        : (kindLabel(r.source) + '（延迟行情）');
      resultBox.append(el('div', { class: 'flex gap8 mb12' },
        el('b', { text: r.code }),
        el('span', { class: 'chip', text: srcTag }),
        el('span', { class: 'chip', text: `复权：${adjLabel(r.adjust)}` }),
        el('span', { class: 'faint small', text: `${bars.length} 根` })));
      if (r.adjust_note) {
        resultBox.append(el('div', { class: 'faint xs mb8', text: r.adjust_note }));
      }

      const last = bars[bars.length - 1];
      const prev = bars.length > 1 ? bars[bars.length - 2] : last;
      const chg = prev.close ? (last.close / prev.close - 1) : 0;
      const kp = el('div', { class: 'grid g4 mb12' });
      kp.append(
        metric('最新收盘', fmt.num(last.close, 3), '', last.date),
        metric('涨跌幅', fmt.pctSigned(chg), chg >= 0 ? 'pos' : 'neg', '相对前一日'),
        metric('成交量', fmt.int(last.volume), 'cy', '手'),
        metric('成交额', last.amount != null ? fmt.money(last.amount) : '—', 'yl',
          last.amount != null ? '元（原始不复权值）' : '外部源不提供'),
      );
      resultBox.append(kp);

      const chost = el('div', { class: 'chart-box' });
      resultBox.append(el('div', { class: 'card' },
        el('div', { class: 'card-head' },
          el('div', { class: 'card-title', text: `收盘价（${adjLabel(r.adjust)}）` })),
        chost));
      requestAnimationFrame(() => {
        new LineChart(chost, {
          height: 240,
          series: [{
            name: 'close', color: COLORS.cy, width: 2, fill: true,
            points: bars.map(b => [new Date(b.date).getTime(), b.close]),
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

  const card = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title', text: '标的行情 / K 线' }),
      el('div', { class: 'chip', text: '本地优先，缺失走外部源' })),
    el('div', { class: 'flex gap8 mb8' },
      el('div', { class: 'field', style: { margin: 0, minWidth: '140px' } },
        el('label', { class: 'lbl', text: '数据来源' }), originSel),
      el('div', { class: 'field', style: { margin: 0, minWidth: '110px' } },
        el('label', { class: 'lbl', text: '复权' }), adjSel)),
    adjHint,
    el('div', { class: 'flex gap8 mt12' }, codeInput, datalist, daysSel,
      el('button', {
        class: 'btn', text: '查询',
        onclick: () => {
          const q = codeInput.value.trim();
          if (q) loadKline(q);
        },
      })),
    resultBox);
  view.append(card);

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
