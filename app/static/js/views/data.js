/* ==========================================================================
   QuantPulse — 数据仓库：在线数据源 / iQuant DAT / CSV / 数据集管理
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr, pushTaskChip, confirmDialog, debounce, session } from '../core.js';
import { refreshDatasets } from '../app.js';

const TABS = [
  { id: 'online', label: '在线数据源', glyph: '☁' },
  { id: 'iquant', label: '本地 DAT', glyph: '▤' },
  { id: 'csv', label: '上传 CSV', glyph: '⇪' },
  { id: 'sdk', label: 'SDK 数据源', glyph: '⚡' },
];

export async function renderData(view, { state }) {
  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm ghost', text: '刷新',
    onclick: () => renderData($('#view'), { state }),
  }));

  let tab = view.dataset.tab || 'online';
  const panels = {
    online: cardOnline,
    iquant: cardIquant,
    csv: cardCsv,
    sdk: cardSdk,
  };

  const body = el('div', {});
  const tabBar = el('div', { class: 'tabbar' });
  for (const t of TABS) {
    tabBar.append(el('button', {
      class: 'tab' + (t.id === tab ? ' active' : ''),
      html: `<span class="g">${t.glyph}</span>${t.label}`,
      onclick: () => { tab = t.id; view.dataset.tab = t.id; paint(); },
    }));
  }

  function paint() {
    [...tabBar.children].forEach((b, i) => b.classList.toggle('active', TABS[i].id === tab));
    body.innerHTML = '';
    body.append(panels[tab](state));
  }

  view.append(tabBar, body);
  paint();
  view.append(await cardDatasets(state));
}

/* ==================================================================
   1. 在线数据源（免费公开接口，无需 key）
   ================================================================== */
function cardOnline(state) {
  const codesInput = el('textarea', {
    rows: 3,
    placeholder: '股票代码，逗号/空格/换行分隔，例如：\n600000, 000001, 600519.SH, sz300750\n支持 600000 / 600000.SH / sh600000 三种写法，沪深京 A 股均可',
  });
  const nameInput = el('input', { type: 'text', value: '', placeholder: '留空自动命名' });
  const startInput = el('input', { type: 'text', value: '20180101', placeholder: 'YYYYMMDD' });
  const endInput = el('input', { type: 'text', value: '', placeholder: '留空 = 至今' });

  const adjSel = el('select', {},
    el('option', { value: 'qfq', text: '前复权（推荐）' }),
    el('option', { value: 'none', text: '不复权' }),
    el('option', { value: 'hfq', text: '后复权' }));

  const provSel = el('select', {},
    el('option', { value: 'auto', text: '自动（东财优先，失败切搜狐）' }),
    el('option', { value: 'eastmoney', text: '东方财富（含复权价）' }),
    el('option', { value: 'sohu', text: '搜狐（仅不复权）' }));

  const probeOut = el('div', { class: 'mt12' });
  const previewCode = el('input', { type: 'text', placeholder: '600000', style: { maxWidth: '120px' } });

  /* ---- 单只试拉 ---- */
  const probeBtn = el('button', {
    class: 'btn ghost sm', text: '试拉一只',
    onclick: async () => {
      probeOut.innerHTML = '';
      const code = previewCode.value.trim();
      if (!code) { toastErr('先填一个代码'); return; }
      probeBtn.disabled = true;
      probeOut.append(el('div', { class: 'dim small', text: '请求数据源…' }));
      try {
        const r = await API.post('/sources/preview', {
          code, start: startInput.value || '20240101',
          adjust: adjSel.value, provider: provSel.value, limit: 6,
        });
        probeOut.innerHTML = '';
        const tb = el('table', { style: { fontSize: '11.5px' } });
        tb.innerHTML = `<thead><tr><th>日期</th><th class="num">开</th><th class="num">高</th>
          <th class="num">低</th><th class="num">收</th><th class="num">量(手)</th>
          <th class="num">额(元)</th><th class="num">涨跌%</th></tr></thead>`;
        const tbody = el('tbody');
        for (const row of r.rows) {
          tbody.append(el('tr', {},
            el('td', { text: row.date }),
            el('td', { class: 'num', text: fmt.num(row.open, 2) }),
            el('td', { class: 'num', text: fmt.num(row.high, 2) }),
            el('td', { class: 'num', text: fmt.num(row.low, 2) }),
            el('td', { class: 'num', text: fmt.num(row.close, 2) }),
            el('td', { class: 'num dim', text: fmt.int(row.volume) }),
            el('td', { class: 'num dim', text: fmt.money(row.amount) }),
            el('td', { class: 'num ' + ((row.pct_chg || 0) > 0 ? 'pos' : (row.pct_chg || 0) < 0 ? 'neg' : ''), text: fmt.pctSigned((row.pct_chg || 0) / 100) }),
          ));
        }
        tb.append(tbody);
        probeOut.append(
          el('div', { class: 'alert ok' },
            el('span', { class: 'ico', text: '✓' }),
            el('div', { html:
              `<b>${r.code}</b> · 源 <code class="inline">${r.provider}</code> · ` +
              `复权口径 <code class="inline">${r.adjust}</code> · ` +
              `共 <b>${fmt.int(r.n_rows)}</b> 根（${r.start} → ${r.end}）` })),
          el('div', { class: 'table-wrap mt8' }, tb));
      } catch (e) {
        probeOut.innerHTML = '';
        probeOut.append(el('div', { class: 'alert err' },
          el('span', { class: 'ico', text: '×' }),
          el('div', { text: e.message })));
      } finally { probeBtn.disabled = false; }
    },
  });

  /* ---- 全市场代码速查 ---- */
  const listOut = el('div', { class: 'mt12' });
  const listBtn = el('button', {
    class: 'btn ghost sm', text: '拉全市场代码表',
    onclick: async () => {
      listBtn.disabled = true;
      listOut.innerHTML = '';
      listOut.append(el('div', { class: 'dim small', text: '拉取中…' }));
      try {
        const r = await API.post('/sources/list', { limit: 6000 });
        listOut.innerHTML = '';
        const items = r.items || [];
        const sample = items.slice(0, 30);
        listOut.append(el('div', { class: 'alert ok' },
          el('span', { class: 'ico', text: '✓' }),
          el('div', { html: `共 <b>${fmt.int(r.n)}</b> 只 A 股。下面列出前 30 只，点击可填入上方输入框：` }),
        ));
        const chips = el('div', { class: 'chip-wrap mt8' });
        for (const it of sample) {
          chips.append(el('span', {
            class: 'chip', title: it.name,
            text: `${it.code} ${it.name || ''}`.trim(),
            onclick: () => {
              const cur = codesInput.value.trim();
              codesInput.value = cur ? cur + ',' + it.code : it.code;
            },
          }));
        }
        listOut.append(chips);
      } catch (e) {
        listOut.innerHTML = '';
        listOut.append(el('div', { class: 'alert err' },
          el('span', { class: 'ico', text: '×' }), el('div', { text: e.message })));
      } finally { listBtn.disabled = false; }
    },
  });

  /* ---- 批量导入 ---- */
  // 游客单次拉取上限由后端 /auth/me 下发（默认 120），正式账号是 3000。
  // 这里提前取出来，一是让标签如实显示，二是本地先拦一次，
  // 省得用户粘 500 个代码等服务器回 403 才知道。
  const codeLimit = session.isGuest
    ? (session.guestQuota && session.guestQuota.max_symbols) || 120
    : 3000;
  const goBtn = el('button', {
    class: 'btn mg', text: '开始拉取并建数据集',
    onclick: async () => {
      const codes = codesInput.value.trim();
      if (!codes) { toastErr('请先填写股票代码'); return; }
      const n = codes.split(/[\s,，]+/).filter(Boolean).length;
      if (n > codeLimit) {
        toastErr(`游客单次最多拉 ${codeLimit} 只（当前 ${n} 只）。注册后可拉到 3000 只。`);
        return;
      }
      goBtn.disabled = true;
      try {
        const r = await API.post('/sources/import-online', {
          codes, name: nameInput.value.trim() || undefined,
          start: startInput.value || '20180101',
          end: endInput.value || undefined,
          adjust: adjSel.value, provider: provSel.value,
        });
        pushTaskChip({
          label: `在线拉取 ${r.n_codes} 只`, taskId: r.task_id,
          onDone: async () => { await refreshDatasets(); renderData($('#view'), { state }); },
        });
        toastOk(`已提交 ${r.n_codes} 只，进度见左下角`);
      } catch (e) {
        toastErr(e.message);
      } finally { goBtn.disabled = false; }
    },
  });

  return el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '在线数据源拉取' })),
      el('span', { class: 'tag cy', text: '免费 · 免 Key' })),
    el('div', { class: 'card-desc', html:
      '通过公开免费接口直接拉日线，<b>没有 iQuant 也能用</b>。东方财富能直接给前复权价；' +
      '搜狐只给不复权价，落到它时系统会用东财分红事件<b>自算前复权因子</b>。' +
      '接口随时可能变更或被限流，数据集的复权口径会如实记在 meta 里。' }),

    el('div', { class: 'row' },
      el('div', { class: 'field grow' },
        el('label', { class: 'lbl', text: `股票代码（逗号或换行分隔，最多 ${codeLimit} 只）` }),
        codesInput),
    ),
    el('div', { class: 'row' },
      el('div', { class: 'field' },
        el('label', { class: 'lbl', text: '数据集名称' }), nameInput),
      el('div', { class: 'field' },
        el('label', { class: 'lbl', text: '起始日期' }), startInput),
      el('div', { class: 'field' },
        el('label', { class: 'lbl', text: '结束日期' }), endInput),
      el('div', { class: 'field' },
        el('label', { class: 'lbl', text: '复权口径' }), adjSel),
      el('div', { class: 'field' },
        el('label', { class: 'lbl', text: '数据源' }), provSel)),

    el('div', { class: 'flex center gap12 wrap mt12' },
      el('span', { class: 'dim small', text: '试拉：' }),
      previewCode, probeBtn,
      el('div', { class: 'grow' }),
      listBtn, goBtn),
    probeOut, listOut,

    el('div', { class: 'alert warn mt16' },
      el('span', { class: 'ico', text: '!' }),
      el('div', { html:
        '<b>长周期回测必读</b>：在线源只能拉到「当前仍在交易」的票，' +
        '<b>天然存在生存者偏差</b>，于是任何 5 年以上全市场回测的结论都会偏乐观。' +
        '要做严谨的十年回测，请用 iQuant datadir 那种含退市票的完整历史数据。' })),
  );
}

/* ==================================================================
   2. 本地 iQuant DAT 导入
   ================================================================== */
function cardIquant(state) {
  const datadirInput = el('input', {
    type: 'text', value: state.health?.datadir || '',
    placeholder: 'D:/国信iQuant策略交易平台/datadir',
  });
  const nameInput = el('input', { type: 'text', value: 'iQuant 全市场', placeholder: '数据集名称' });
  const limitInput = el('input', { type: 'number', value: '', placeholder: '留空 = 全部', min: 0 });
  const adjCheck = el('input', { type: 'checkbox', checked: true });
  const scanOut = el('div', { class: 'mt12' });

  const scanBtn = el('button', {
    class: 'btn ghost', text: '① 预检目录',
    onclick: async () => {
      scanOut.innerHTML = '';
      scanBtn.disabled = true;
      try {
        const r = await API.post('/datasets/scan', { datadir: datadirInput.value });
        if (!r.ok) {
          scanOut.append(el('div', { class: 'alert err' },
            el('span', { class: 'ico', text: '×' }), el('div', { text: r.error })));
          return;
        }
        scanOut.append(el('div', { class: 'alert ok' },
          el('span', { class: 'ico', text: '✓' }),
          el('div', { html:
            `发现 <b>${fmt.int(r.count)}</b> 只 A 股日线（${Object.entries(r.by_market).map(([k, v]) => k + ' ' + v).join(' / ')}），` +
            `文件合计 <b>${r.size_gb} GB</b>。<br>样例：<code class="inline">${r.sample.slice(0, 8).join('</code> <code class="inline">')}</code>` })));
      } catch (e) {
        toastErr(e.message);
      } finally { scanBtn.disabled = false; }
    },
  });

  const importBtn = el('button', {
    class: 'btn mg', text: '② 开始导入',
    onclick: async () => {
      importBtn.disabled = true;
      try {
        const r = await API.post('/datasets/import-iquant', {
          datadir: datadirInput.value,
          name: nameInput.value || 'iQuant 数据集',
          max_symbols: parseInt(limitInput.value || '0', 10),
          use_adjust: adjCheck.checked,
        });
        pushTaskChip({
          label: '导入数据', taskId: r.task_id,
          onDone: async () => { await refreshDatasets(); renderData($('#view'), { state }); },
        });
        toastOk('导入任务已启动，可在左下角查看进度');
      } catch (e) {
        toastErr(e.message);
      } finally { importBtn.disabled = false; }
    },
  });

  return el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '导入 iQuant 本地数据' })),
      el('span', { class: 'tag cy', text: 'DAT 直读' })),
    el('div', { class: 'card-desc', html:
      '直接读取国信 iQuant / 迅投 QMT 平台的 <code class="inline">datadir</code> 目录下的日线 <code class="inline">.DAT</code> 文件。' +
      '自动识别沪深京 A 股主体（排除指数、B 股、基金、期货），用东财分红事件<b>自算前复权因子</b>。' }),
    el('div', { class: 'row' },
      el('div', { class: 'field wide' }, el('label', { class: 'lbl', text: 'DATADIR 路径' }), datadirInput),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '数据集名称' }), nameInput),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '标的数量上限' }), limitInput)),
    el('div', { class: 'flex center gap12 wrap mt12' },
      el('label', { class: 'flex center gap6', style: { fontSize: '11.5px', cursor: 'pointer' } },
        adjCheck, el('span', { text: '拉取分红事件做前复权（推荐）' })),
      el('div', { class: 'grow' }),
      scanBtn, importBtn),
    scanOut);
}

/* ==================================================================
   3. CSV 上传
   ================================================================== */
function cardCsv(state) {
  const fileInput = el('input', { type: 'file', accept: '.csv', multiple: true, style: { display: 'none' } });
  const csvName = el('input', { type: 'text', value: 'CSV 导入', placeholder: '数据集名称' });
  const drop = el('div', {
    class: 'empty',
    style: { cursor: 'pointer', padding: '28px 20px' },
    html: '<b>点击选择 CSV 文件，或拖拽到此</b>' +
          '<div class="small">长表：date,code,open,high,low,close,volume,amount<br>' +
          '宽表：首列日期，其余每列一个标的的收盘价（仅支持收益类因子）</div>',
    onclick: () => fileInput.click(),
    ondrop: async ev => { ev.preventDefault(); await uploadCsv([...ev.dataTransfer.files]); },
    ondragover: ev => { ev.preventDefault(); drop.style.borderColor = 'var(--neon-cyan)'; },
    ondragleave: () => { drop.style.borderColor = ''; },
  });

  async function uploadCsv(files) {
    const cs = files.filter(f => f.name.toLowerCase().endsWith('.csv'));
    if (!cs.length) { toastErr('请选择 .csv 文件'); return; }
    const fd = new FormData();
    cs.forEach(f => fd.append('files', f));
    fd.append('name', csvName.value || 'CSV 导入');
    try {
      const r = await API.upload('/datasets/import-csv', fd);
      pushTaskChip({
        label: 'CSV 导入', taskId: r.task_id,
        onDone: async () => { await refreshDatasets(); renderData($('#view'), { state }); },
      });
      toastOk(`已提交 ${cs.length} 个文件`);
    } catch (e) { toastErr(e.message); }
  }

  fileInput.addEventListener('change', () => uploadCsv([...fileInput.files]));

  return el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '上传 CSV（自定义数据）' })),
      el('span', { class: 'tag vi', text: '通用格式' })),
    el('div', { class: 'row mb12' },
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '数据集名称' }), csvName)),
    drop, fileInput);
}

/* ==================================================================
   4. 数据集管理
   ================================================================== */
async function cardDatasets(state) {
  await refreshDatasets();
  const listCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '数据集管理' })),
      el('span', { class: 'tag dim', text: `${state.datasets.length} 个` })));

  if (!state.datasets.length) {
    listCard.append(el('div', { class: 'empty' }, el('b', { text: '暂无数据集' }),
      el('div', { text: '先用上方的「在线数据源」拉一批，或导入本地 DAT。' })));
    return listCard;
  }

  const SRC_TAG = { csv: ['CSV', 'vi'], online: ['在线', 'gr'], dat: ['DAT', 'cy'] };
  function srcOf(d) {
    const s = String(d.source || '');
    if (s.startsWith('online')) return SRC_TAG.online;
    if (s === 'csv') return SRC_TAG.csv;
    return SRC_TAG.dat;
  }

  const wrap = el('div', { class: 'table-wrap' });
  const tb = el('table');
  tb.innerHTML = `<thead><tr><th>名称</th><th>来源</th><th class="num">标的</th>
    <th class="num">行数</th><th>区间</th><th>复权</th><th class="num">体积</th><th></th></tr></thead>`;
  const body = el('tbody');

  for (const d of state.datasets) {
    const [srcLabel, srcCls] = srcOf(d);
    const adjNote = d.meta?.adj_note || '';
    body.append(el('tr', {},
      el('td', {},
        el('b', { text: d.name }),
        d.id === state.datasetId
          ? el('span', { class: 'tag cy', style: { marginLeft: '6px' }, text: '当前' })
          : null),
      el('td', {}, el('span', { class: 'tag ' + srcCls, text: srcLabel, title: d.source })),
      el('td', { class: 'num', text: fmt.int(d.n_codes) }),
      el('td', { class: 'num', text: fmt.int(d.n_rows) }),
      el('td', { class: 'dim small', text: `${fmt.date(d.start_date)} → ${fmt.date(d.end_date)}` }),
      el('td', {},
        el('span', {
          class: 'tag ' + (d.meta?.adjusted ? 'gr' : 'dim'),
          text: d.meta?.adjusted ? '前复权' : '原始',
          title: adjNote,
        })),
      el('td', { class: 'num dim', text: fmt.size(d.size_mb ?? d.meta?.size_mb) }),
      el('td', { class: 'right' },
        el('button', {
          class: 'btn sm ghost', text: '设为当前',
          onclick: () => {
            state.datasetId = d.id;
            localStorage.setItem('qp_ds', d.id);
            toastOk('已切换当前数据集：' + d.name);
            renderData($('#view'), { state });
          },
        }),
        el('button', {
          class: 'btn sm ghost', text: '删除',
          style: { marginLeft: '6px', color: 'var(--neon-red)' },
          onclick: () => confirmDialog(
            `将永久删除数据集「${d.name}」及其全部行情文件，不可恢复。`,
            async () => {
              try {
                await API.del(`/datasets/${d.id}`);
                if (state.datasetId === d.id) {
                  state.datasetId = '';
                  localStorage.removeItem('qp_ds');
                }
                toastOk('已删除');
                renderData($('#view'), { state });
              } catch (e) { toastErr(e.message); }
            }, '删除'),
        })),
    ));
  }
  tb.append(body);
  wrap.append(tb);
  listCard.append(wrap);
  listCard.append(el('div', { class: 'faint small mt8', html:
    '复权列悬停可看具体口径。在线源标记为「原始」表示没取到分红事件，' +
    '除权日的收益率会出现跳空 —— 这类数据集不适合做含分红的长周期回测。' }));
  return listCard;
}
/* ==================================================================
   4. SDK 数据源（Wind / iFinD / Tushare / AKShare / Baostock / 聚宽）
   ------------------------------------------------------------------
   ★ 这里的重点是"不可用也要说清为什么"。
     商业 SDK 的失败方式太多（包没装、终端没开、位数不对、token 没配），
     只显示一个红色"不可用"等于什么都没说。
   ================================================================== */
function cardSdk(state) {
  const card = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', {},
        el('div', { class: 'card-title' }, el('i'), el('span', { text: 'SDK 数据源' })),
        el('div', { class: 'card-desc',
          text: '需要装终端或包的商业数据源。相比免费接口，数据更全、复权口径更规范。'
              + '装好之后点「测试取数」验证是否真能取到。' })),
      el('button', {
        class: 'btn sm ghost', text: '重新检测',
        onclick: () => { card.replaceWith(cardSdk(state)); },
      })));

  const body = el('div', { class: 'small faint', text: '检测中…' });
  card.append(body);

  API.get('/providers').then(r => {
    body.innerHTML = '';
    const items = r.items || [];

    body.append(el('div', { class: 'faint xs mb12',
      text: '★ 所有源返回的 volume 已统一换算成「手」，amount 为元 —— '
          + '各家原始单位不同（Wind/Baostock/聚宽是股，东财/tushare 是手），'
          + '不归一会让换手率类因子差 100 倍。' }));

    for (const it of items) {
      const ok = it.ok;
      body.append(el('div', {
        class: 'flex center gap8',
        style: { padding: '9px 10px', marginBottom: '6px',
          border: '1px solid var(--line-soft)', background: 'rgba(9,14,26,.6)' },
      },
        el('span', { class: 'tag ' + (ok ? 'gr' : 'dim'),
          text: ok ? '可用' : '不可用' }),
        el('div', { class: 'grow', style: { minWidth: 0 } },
          el('div', { style: { fontSize: '12px', color: 'var(--tx-hi)' },
            text: it.name + '　' + (it.requires || '') }),
          el('div', { class: 'faint', style: { fontSize: '10.5px' }, text: it.doc || '' }),
          ok ? null : el('div', { class: 'small yl mt8',
            text: `${it.reason}${it.hint ? '　→ ' + it.hint : ''}` })),
        ok ? el('button', {
          class: 'btn sm ghost', text: '测试',
          onclick: ev => testProvider(ev.target, it.key),
        }) : null));
    }

    // 测试结果
    body.append(el('div', { id: 'sdk-test', class: 'mt12' }));

    body.append(el('div', { class: 'faint xs mt12', html:
      '<b>Wind 的两个硬条件</b>：① 必须装 Wind 金融终端并保持登录（WindPy 只是它的客户端）；'
      + '② Python 位数要与 WindPy 一致，装错位数会报 DLL load failed —— '
      + '看起来像"没装包"，其实是位数不对。' }));
  }).catch(e => {
    body.textContent = '读取失败：' + e.message;
  });

  async function testProvider(btn, key) {
    const host = $('#sdk-test');
    btn.disabled = true;
    btn.textContent = '取数中…';
    host.innerHTML = '';
    try {
      const r = await API.post('/providers/kline', {
        provider: key, code: '600519.SH',
        start: '2024-01-01', end: '2024-01-31', adjust: 'qfq',
      });
      host.innerHTML = '';
      host.append(el('div', { class: 'alert ok' },
        el('span', { class: 'ico', text: '✓' }),
        el('div', {},
          el('b', { text: `${key} 取数成功：${r.rows} 根日线（600519.SH 2024-01 前复权）` }),
          el('div', { class: 'small mono faint mt8',
            text: (r.bars || []).slice(-3).map(b =>
              `${b.date}  O ${b.open}  H ${b.high}  L ${b.low}  C ${b.close}  V ${b.volume}手`).join('\n'),
            style: { whiteSpace: 'pre-wrap' } }))));
    } catch (e) {
      toastErr(e.message);
      host.append(el('div', { class: 'alert err' },
        el('span', { class: 'ico', text: '×' }),
        el('div', { text: e.message })));
    } finally {
      btn.disabled = false;
      btn.textContent = '测试';
    }
  }

  return card;
}
