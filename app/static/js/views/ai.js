/* ==========================================================================
   QuantPulse — AI 助手：自配 API / 生成因子 / 一键回测
   ========================================================================== */
import { API, el, fmt, $, toastOk, toastErr, watchTask, modal } from '../core.js';

const PRESETS = [
  { name: 'OpenAI', url: 'https://api.openai.com', model: 'gpt-4o-mini' },
  { name: 'DeepSeek', url: 'https://api.deepseek.com', model: 'deepseek-chat' },
  { name: 'Moonshot', url: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k' },
  { name: '通义千问', url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus' },
  { name: '智谱 GLM', url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash' },
  { name: '本地 Ollama', url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:14b' },
];

export async function renderAI(view, { state }) {
  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm ghost', text: '刷新配置',
    onclick: () => renderAI($('#view'), { state }),
  }));

  let configs = [];
  try { configs = (await API.get('/ai/configs')).items || []; } catch { /* ignore */ }
  const active = configs.find(c => c.is_active) || configs[0];

  /* ======================= 配置卡 ======================= */
  const urlIn = el('input', { type: 'text', value: active?.base_url || '', placeholder: 'https://api.deepseek.com' });
  const modelIn = el('input', { type: 'text', value: active?.model || '', placeholder: 'deepseek-chat' });
  const keyIn = el('input', {
    type: 'password', placeholder: active?.has_key ? '已保存（留空 = 不修改，输入新值 = 覆盖）' : 'sk-...',
  });
  const nameIn = el('input', { type: 'text', value: active?.name || '我的模型' });
  const modelList = el('div', { class: 'flex gap6 wrap mt8' });

  const statusOut = el('div', { class: 'mt12' });

  const testBtn = el('button', {
    class: 'btn ghost', text: '测试连通性',
    onclick: async () => {
      statusOut.innerHTML = '';
      testBtn.disabled = true;
      statusOut.append(el('div', { class: 'small dim', text: '请求中…' }));
      try {
        const r = await API.post('/ai/test', {
          base_url: urlIn.value.trim(), model: modelIn.value.trim(), api_key: keyIn.value.trim(),
        });
        statusOut.innerHTML = '';
        if (r.ok) {
          statusOut.append(el('div', { class: 'alert ok' },
            el('span', { class: 'ico', text: '✓' }),
            el('div', { html: `连接成功。<code class="inline">${r.url}</code><br>模型回复：${r.reply}` })));
        } else {
          statusOut.append(el('div', { class: 'alert err' },
            el('span', { class: 'ico', text: '×' }),
            el('div', { html: `${r.error}<br><span class="faint">请求地址：${r.url}</span>` })));
        }
      } catch (e) { statusOut.innerHTML = ''; toastErr(e.message); }
      finally { testBtn.disabled = false; }
    },
  });

  const saveBtn = el('button', {
    class: 'btn mg', text: '保存配置',
    onclick: async () => {
      if (!urlIn.value.trim() || !modelIn.value.trim()) { toastErr('Base URL 与模型名必填'); return; }
      try {
        await API.post('/ai/configs', {
          name: nameIn.value || '默认',
          base_url: urlIn.value.trim(),
          model: modelIn.value.trim(),
          api_key: keyIn.value.trim(),
          is_active: true,
        });
        toastOk('已保存并设为当前配置');
        renderAI($('#view'), { state });
      } catch (e) { toastErr(e.message); }
    },
  });

  const modelsBtn = el('button', {
    class: 'btn ghost sm', text: '拉取模型列表',
    onclick: async () => {
      modelList.innerHTML = '<span class="small dim">拉取中…</span>';
      try {
        const r = await API.post('/ai/models', {
          base_url: urlIn.value.trim(), api_key: keyIn.value.trim() || undefined,
        });
        modelList.innerHTML = '';
        if (!r.models?.length) {
          modelList.append(el('span', { class: 'small faint', text: r.error || '服务端未返回模型列表' }));
          return;
        }
        r.models.slice(0, 40).forEach(m => modelList.append(el('span', {
          class: 'tag cy', style: { cursor: 'pointer' }, text: m,
          onclick: () => { modelIn.value = m; },
        })));
      } catch (e) { modelList.innerHTML = ''; toastErr(e.message); }
    },
  });

  const cfgCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '模型配置' })),
      el('span', { class: 'tag ' + (active ? 'gr' : 'dim'), text: active ? '已配置' : '未配置' })),
    el('div', { class: 'card-desc', html:
      '任何兼容 <b>OpenAI /chat/completions</b> 协议的服务都可接入：OpenAI、DeepSeek、Moonshot、' +
      '通义、智谱、本地 Ollama / vLLM / LM Studio。API Key 用 <b>Fernet 对称加密</b>存本地，' +
      '只在本机解密，</b>不会回传到前端</b>。' }));

  // 预设
  const presetRow = el('div', { class: 'flex gap6 wrap mb12' });
  PRESETS.forEach(p => presetRow.append(el('button', {
    class: 'btn sm ghost', text: p.name,
    onclick: () => { urlIn.value = p.url; modelIn.value = p.model; },
  })));
  cfgCard.append(el('div', { class: 'lbl', text: '快速预设' }), presetRow);

  cfgCard.append(
    el('div', { class: 'row' },
      el('div', { class: 'field wide' }, el('label', { class: 'lbl', text: 'BASE URL' }), urlIn),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '模型名' }), modelIn)),
    el('div', { class: 'row mt12' },
      el('div', { class: 'field wide' }, el('label', { class: 'lbl', text: 'API KEY' }), keyIn),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '配置名称' }), nameIn)),
    el('div', { class: 'flex gap8 wrap mt12' }, testBtn, modelsBtn, el('div', { class: 'grow' }), saveBtn),
    modelList, statusOut,
  );

  /* ======================= 生成区 ======================= */
  const goalIn = el('textarea', {
    placeholder: '描述你的选股直觉，例如：\n' +
      '「我想找 A 股里短期超跌但成交额没有萎缩的票，持有 5 天，希望换手不要太频繁」',
    style: { minHeight: '100px' },
  });
  const nSel = el('select', { style: { width: '100px' } },
    [3, 5, 8].map(v => el('option', { value: v, text: `${v} 个`, selected: v === 5 })));

  const genOut = el('div', { class: 'mt12' });

  const genBtn = el('button', {
    class: 'btn mg', text: '✧ 生成候选因子',
    onclick: async () => {
      const goal = goalIn.value.trim();
      if (!goal) { toastErr('请描述你的目标'); return; }
      if (!active) { toastErr('请先配置并保存模型'); return; }
      genOut.innerHTML = '';
      genOut.append(el('div', { class: 'alert info' },
        el('span', { class: 'ico', text: '⋯' }),
        el('div', {}, el('span', { text: '模型推理中…' }),
          el('div', { class: 'progress striped mt8' }, el('i', { style: { width: '15%' } })))));
      genBtn.disabled = true;
      try {
        const r = await API.post('/ai/generate-factors', {
          goal, n: parseInt(nSel.value, 10), dataset_id: state.datasetId,
        });
        watchTask(r.task_id, {
          onProgress: t => {
            const p = $('.progress > i', genOut);
            if (p) p.style.width = Math.max(5, (t.progress || 0) * 100) + '%';
            const m = $('.msg', genOut);
            if (m) m.textContent = t.message;
          },
          onDone: t => { genBtn.disabled = false; renderGenerated(t.result.factors || [], genOut, state); },
          onFail: e => { genBtn.disabled = false; genOut.innerHTML = ''; toastErr(e.message); },
        });
      } catch (e) { genBtn.disabled = false; toastErr(e.message); }
    },
  });

  const genCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '用自然语言生成因子' })),
      el('span', { class: 'tag mg', text: 'AI → 表达式 → 本地回测' })),
    el('div', { class: 'card-desc', html:
      'AI 只负责写<b>表达式</b>，所有数字由本地引擎计算。生成的表达式会自动过 AST 白名单校验 + ' +
      '真实数据试算，报错的会自动让模型修一次。这样即便模型幻觉，也只会「跑不通」，不会「跑出假收益」。' }),
    el('div', { class: 'row' },
      el('div', { class: 'field wide' }, el('label', { class: 'lbl', text: '你的想法' }), goalIn),
      el('div', { class: 'field' }, el('label', { class: 'lbl', text: '数量' }), nSel)),
    el('div', { class: 'flex mt12' }, el('div', { class: 'grow' }), genBtn),
    genOut,
  );

  /* ======================= 布局 ======================= */
  const layout = el('div', { class: 'grid g-side' });
  const left = el('div');
  const right = el('div');
  left.append(genCard);
  right.append(cfgCard);

  // 已保存的配置列表
  if (configs.length) {
    const listCard = el('div', { class: 'card', style: { marginTop: '16px' } },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: '已保存配置' }))));
    for (const c of configs) {
      listCard.append(el('div', {
        class: 'flex center gap8',
        style: { padding: '8px 9px', marginBottom: '6px', border: '1px solid var(--line-soft)', background: 'rgba(9,14,26,.6)' },
      },
        el('div', { class: 'grow', style: { minWidth: 0 } },
          el('div', { style: { fontSize: '11.5px', color: 'var(--tx-hi)' }, text: c.name }),
          el('div', { class: 'mono faint', style: { fontSize: '9.5px', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }, text: `${c.model} @ ${c.base_url}` })),
        c.is_active ? el('span', { class: 'tag gr', text: '当前' }) : null,
        el('button', {
          class: 'btn sm ghost', text: '×', style: { color: 'var(--neon-red)' },
          onclick: async () => {
            try { await API.del(`/ai/configs/${c.id}`); toastOk('已删除'); renderAI($('#view'), { state }); }
            catch (e) { toastErr(e.message); }
          },
        })));
    }
    right.append(listCard);
  }

  // 用法说明
  right.append(el('div', { class: 'card', style: { marginTop: '16px' } },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '工作流' }))),
    el('div', { style: { fontSize: '11.5px', lineHeight: '1.9', color: 'var(--tx-dim)' } },
      el('div', { html: '<b class="cy">1.</b> 配置模型 → 测试连通性' }),
      el('div', { html: '<b class="cy">2.</b> 用自然语言描述想法 → 生成候选因子' }),
      el('div', { html: '<b class="cy">3.</b> 每条候选自动校验 + 试算覆盖率' }),
      el('div', { html: '<b class="cy">4.</b> 选中的一键存入因子库' }),
      el('div', { html: '<b class="cy">5.</b> 送进因子实验室看 IC / 分层' }),
      el('div', { html: '<b class="cy">6.</b> 组合进回测工作台验证成本后收益' }),
      el('div', { class: 'mt12', html: '<span class="faint">⚠ 模型给出的经济逻辑是<b>假设</b>，不是结论。任何因子都必须用自己的数据重新验证。</span>' }))));

  layout.append(left, right);
  view.append(layout);
}

/* ---------------------------------------------------------------- 生成结果 */
function renderGenerated(factors, host, state) {
  host.innerHTML = '';
  if (!factors.length) { host.append(el('div', { class: 'empty', text: '没有生成结果' })); return; }

  factors.forEach((f, i) => {
    const ok = f.syntax_ok;
    const card = el('div', {
      style: {
        padding: '12px 13px', marginBottom: '10px',
        background: 'rgba(9,14,26,.75)',
        border: '1px solid ' + (ok ? 'var(--line)' : 'rgba(255,59,92,.4)'),
        borderLeft: '2px solid ' + (ok ? 'var(--neon-cyan)' : 'var(--neon-red)'),
      },
    });

    card.append(el('div', { class: 'flex between center gap8 mb8' },
      el('div', { class: 'flex center gap8' },
        el('b', { style: { color: 'var(--tx-hi)', fontSize: '12.5px' }, text: f.name }),
        el('span', { class: 'tag ' + (f.direction > 0 ? 'rd' : 'gr'), text: f.direction > 0 ? '正向' : '反向' }),
        el('span', { class: 'tag dim', text: f.category || 'custom' }),
        f.repaired ? el('span', { class: 'tag yl', text: '已自动修正' }) : null),
      ok ? el('span', { class: 'tag gr', text: `覆盖 ${(f.coverage * 100).toFixed(0)}%` })
         : el('span', { class: 'tag rd', text: '校验失败' })));

    card.append(el('pre', { class: 'code', style: { fontSize: '11px' }, text: f.expression }));

    if (f.logic) card.append(el('div', { class: 'small dim mt8', style: { lineHeight: '1.7' }, text: f.logic }));
    if (!ok) card.append(el('div', { class: 'small mt8', style: { color: 'var(--neon-red)' }, text: '错误：' + f.error }));

    const btns = el('div', { class: 'flex gap6 mt12' });
    btns.append(el('button', {
      class: 'btn sm ghost', text: '存入因子库',
      onclick: async () => {
        try {
          await API.post('/factors', {
            name: f.name, expression: f.expression, direction: f.direction,
            category: f.category || 'custom', description: f.logic || '', source: 'ai',
          });
          toastOk(`已存入「${f.name}」`);
        } catch (e) { toastErr(e.message); }
      },
    }));
    btns.append(el('button', {
      class: 'btn sm ghost', text: '评估 IC',
      onclick: async () => {
        if (!state.datasetId) { toastErr('请先导入数据集'); return; }
        try {
          const r = await API.post('/factors/evaluate', {
            dataset_id: state.datasetId,
            factors: [{ name: f.name, expression: f.expression }],
            n_groups: 5, horizon: 5, rebalance_every: 5,
          });
          toastOk('已提交评估，到「因子实验室」查看结果');
          watchTask(r.task_id, { onDone: () => { location.hash = '#/lab'; } });
        } catch (e) { toastErr(e.message); }
      },
    }));
    btns.append(el('button', {
      class: 'btn sm mg', text: '直接回测',
      onclick: async () => {
        if (!state.datasetId) { toastErr('请先导入数据集'); return; }
        try {
          const r = await API.post('/backtest/run', {
            dataset_id: state.datasetId,
            name: `AI·${f.name}`,
            factors: [{ name: f.name, expression: f.expression, direction: f.direction, weight: 1 }],
            top_n: 10, rebalance_every: 5, capital: 100000,
          });
          toastOk('回测任务已启动');
          watchTask(r.task_id, {
            onDone: t => {
              const res = t.result?.result;
              if (!res) return;
              const m = res.metrics || {};
              modal(`回测结果 · ${f.name}`, el('div', {},
                el('div', { class: 'grid g4' },
                  kk('年化', fmt.pctSigned(m.annual_return, 2), (m.annual_return ?? 0) > 0 ? 'pos' : 'neg'),
                  kk('回撤', fmt.pct(m.max_drawdown, 1), 'neg'),
                  kk('夏普', fmt.sig(m.sharpe, 2), ''),
                  kk('换手', fmt.sig(m.turnover_x, 1) + 'x', '')),
              ), [{ label: '关闭', kind: 'ghost' }]);
            },
          });
        } catch (e) { toastErr(e.message); }
      },
    }));
    card.append(btns);
    host.append(card);
  });

  host.append(el('div', { class: 'alert warn mt12' },
    el('span', { class: 'ico', text: '!' }),
    el('div', { html:
      `共 ${factors.length} 个候选，其中 ${factors.filter(f => f.syntax_ok).length} 个通过校验。` +
      '<b>仅仅通过校验离可用还很远</b> —— 必须走 IC 评估与回测，并注意「多试必假」：' +
      '生成 5 个里挑最好的那个，统计显著性会虚高。' })));
}

function kk(label, value, cls = '') {
  return el('div', { class: 'metric' },
    el('div', { class: 'metric-label', text: label }),
    el('div', { class: 'metric-value ' + cls, style: { fontSize: '17px' }, text: value }));
}