/* ==========================================================================
   QuantPulse — 表达式手册
   ========================================================================== */
import { API, el, $, toastErr } from '../core.js';

const FIELDS = [
  ['open', '开盘价（前复权）'], ['high', '最高价（前复权）'],
  ['low', '最低价（前复权）'], ['close', '收盘价（前复权）'],
  ['volume', '成交量（手，原始口径）'], ['amount', '成交额（元，原始口径）'],
  ['vwap', '真实均价 = amount/(volume×100)'],
  ['returns', '日收益率 close.pct_change()'], ['logret', '对数收益 log(close_t/close_t-1)'],
  ['turnover', '成交额 / 20 日均额（流动性代理）'],
];

const GROUPS = [
  {
    title: '时序算子（只向过去看，无未来函数）',
    fn: [
      ['TS_MEAN(x, w)', '过去 w 日均值'],
      ['TS_SUM(x, w)', '过去 w 日求和'],
      ['TS_STD(x, w)', '过去 w 日标准差'],
      ['TS_MAX(x, w) / TS_MIN(x, w)', '过去 w 日最高/最低'],
      ['TS_MEDIAN(x, w)', '过去 w 日中位数'],
      ['TS_RANK(x, w)', '当前值在过去 w 日中的分位（0~1）'],
      ['TS_SKEW(x, w) / TS_KURT(x, w)', '偏度 / 峰度'],
      ['TS_PRODUCT(x, w)', '过去 w 日复利收益乘积'],
      ['DELTA(x, w)', 'x_t − x_{t−w}'],
      ['DELAY(x, w) / REF(x, w)', 'x_{t−w}'],
      ['SLOPE(x, w)', '窗口内线性回归斜率'],
      ['CORR(x, y, w)', '过去 w 日滚动相关系数'],
      ['COV(x, y, w)', '过去 w 日滚动协方差'],
      ['BETA(x, y, w)', '滚动 beta = cov(x,y)/var(y)'],
      ['EMA(x, w)', '指数移动平均'],
      ['SMA(x, n, m)', '通达信口径 SMA（alpha = m/n）'],
      ['MACD_DIF(x, f, s)', '快慢 EMA 之差'],
      ['MACD_DEA(x, f, s, sig)', 'DIF 的 EMA'],
      ['RSI(x, w)', '相对强弱指标'],
      ['KDJ_K(h, l, c, w, m1)', 'KDJ 的 K 值'],
      ['ATR(h, l, c, w)', '真实波幅均值'],
      ['AMPLITUDE(h, l, c, w)', '平均振幅 / 收盘价'],
    ],
  },
  {
    title: '横截面算子（同一天跨股票）',
    fn: [
      ['RANK(x)', '横截面百分位排名 0~1，NaN 保持 NaN'],
      ['ZSCORE(x)', '横截面 MAD 稳健 z-score'],
      ['CS_MAX(x) / CS_MIN(x)', '除以当日横截面最大/最小值'],
      ['SCALE(x, a)', '缩放使 Σ|x| = a'],
      ['WINSOR(x, q)', '横截面分位裁剪（默认 1%/99%）'],
      ['GROUP_MEAN(x, g)', '组内均值（行业中性化）'],
      ['DEMEAN_BY(x, g)', '组内去均值'],
    ],
  },
  {
    title: '数学与逻辑',
    fn: [
      ['ABS / LOG / EXP / SQRT / SIGN', '基本数学'],
      ['POW(x, p)', '幂'],
      ['MAX(a, b) / MIN(a, b)', '逐元素最大/最小'],
      ['WHERE(c, a, b) / IF(c, a, b)', '条件选择'],
      ['FILLNA(x, v)', '填充缺失'],
      ['CLIP(x, lo, hi)', '截断'],
      ['COALESCE(x, y, ...)', '依次用后续值填充缺失'],
      ['RATIO(a, b) / DIV(a, b)', '安全除法（分母 0 → NaN）'],
    ],
  },
];

const EXAMPLES = [
  ['20 日反转', '-DELTA(close, 20) / DELAY(close, 20)', 'A 股最强的短期效应之一：涨多了回吐'],
  ['低波动', '-TS_STD(returns, 60)', '低波动异象'],
  ['量价背离', '-CORR(RANK(volume), RANK(returns), 20)', '量价同向 = 动能延续'],
  ['换手加速', 'TS_MEAN(volume, 5) / TS_MEAN(volume, 60)', '短期放量 = 情绪过热'],
  ['Amihud 非流动性', 'TS_MEAN(ABS(returns) / (amount / 1e8), 20)', '流动性溢价'],
  ['距 60 日高点', '-(close - TS_MAX(high, 60)) / TS_MAX(high, 60)', '套牢盘越多反弹空间越大'],
  ['VWAP 偏离', '-(close - vwap) / vwap', '收盘低于均价 = 尾盘抛压'],
  ['波动率变化', 'TS_STD(returns, 20) / TS_STD(returns, 60)', '短期波动放大 = 风险抬升'],
  ['振幅收缩', '-TS_MEAN((high - low) / close, 20)', '收缩后易走方向性行情'],
  ['RSI 超卖', '-RSI(close, 14)', '超卖反弹'],
  ['MACD 强度', 'MACD_DIF(close, 12, 26) / close', '趋势强度标准化'],
  ['成交额动量', 'TS_MEAN(amount, 20) / TS_MEAN(amount, 120)', '资金关注度骤升'],
];

export async function renderDocs(view, { state }) {
  const actions = $('#topbar-actions');
  actions.append(el('button', {
    class: 'btn sm ghost', text: '复制字段清单',
    onclick: async () => {
      const txt = FIELDS.map(f => f[0]).join(' ');
      try { await navigator.clipboard.writeText(txt); } catch { /* ignore */ }
    },
  }));

  view.append(el('div', { class: 'alert info rise' },
    el('span', { class: 'ico', text: 'i' }),
    el('div', { html:
      '表达式语言是一套<b>受限的 Python 表达式</b>：只允许数字、字段名、已注册的算子调用与四则运算。' +
      '求值走 AST 白名单遍历，<b>不允许属性访问、下标、lambda、import 或任何赋值</b>。' +
      '所有时序算子只向过去看，横截面算子按同一天计算 —— 因此表达式天然无未来函数。' })));

  /* ---------- 字段 ---------- */
  const fCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '可用字段' }))));
  const fw = el('div', { class: 'table-wrap', style: { maxHeight: '400px' } });
  const ft = el('table');
  ft.innerHTML = '<thead><tr><th>字段</th><th>含义</th></tr></thead>';
  const fb = el('tbody');
  FIELDS.forEach(([k, d]) => fb.append(el('tr', {},
    el('td', {}, el('code', { class: 'inline', text: k })),
    el('td', { class: 'dim', text: d }))));
  ft.append(fb); fw.append(ft); fCard.append(fw);
  view.append(fCard);

  /* ---------- 算子 ---------- */
  GROUPS.forEach(g => {
    const c = el('div', { class: 'card rise' },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-title' }, el('i'), el('span', { text: g.title }))));
    const w = el('div', { class: 'table-wrap', style: { maxHeight: '460px' } });
    const t = el('table');
    t.innerHTML = '<thead><tr><th style="width:38%">签名</th><th>说明</th></tr></thead>';
    const b = el('tbody');
    g.fn.forEach(([sig, d]) => b.append(el('tr', {},
      el('td', {}, el('code', { class: 'inline', text: sig })),
      el('td', { class: 'dim', text: d }))));
    t.append(b); w.append(t); c.append(w);
    view.append(c);
  });

  /* ---------- 示例 ---------- */
  const exCard = el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '示例因子（可直接复制到实验室）' }))));
  EXAMPLES.forEach(([name, expr, why]) => {
    const row = el('div', {
      style: { padding: '10px 12px', marginBottom: '8px', background: 'rgba(9,14,26,.7)', border: '1px solid var(--line-soft)', borderLeft: '2px solid var(--neon-cyan)' },
    },
      el('div', { class: 'flex between center gap8' },
        el('b', { style: { color: 'var(--tx-hi)', fontSize: '12px' }, text: name }),
        el('button', {
          class: 'btn sm ghost', text: '复制',
          onclick: async () => {
            try { await navigator.clipboard.writeText(expr); } catch { /* ignore */ }
          },
        })),
      el('pre', { class: 'code mt8', style: { fontSize: '11px', borderLeft: 'none', background: 'transparent', padding: '0' }, text: expr }),
      el('div', { class: 'faint xs mt8', text: why }));
    exCard.append(row);
  });
  view.append(exCard);

  /* ---------- 常见错误 ---------- */
  view.append(el('div', { class: 'card rise' },
    el('div', { class: 'card-head' },
      el('div', { class: 'card-title' }, el('i'), el('span', { text: '写法陷阱' }))),
    el('div', { style: { fontSize: '11.5px', lineHeight: '1.95', color: 'var(--tx-dim)' } },
      errRow('忘了负号', '「超跌反转」应该反转因子值的符号：写 <code class="inline">-DELTA(close,20)/DELAY(close,20)</code>，而不是直接 delta（那是动量）。'),
      errRow('用 shift(-n)', '向后看 1 天就是未来函数。语言层面不提供负滞后，只能正数。'),
      errRow('价格水平当分母', '前复权价只进收益率，别拿它当价格水平做比值 —— 会把复权因子的未来部分带进来。VWAP 直接用 vwap 字段。'),
      errRow('窗口太小', '窗口 3~5 日的因子噪声极大，IC 通常不显著。20 日以上才有统计意义。'),
      errRow('没做横截面归一', '同一因子不同股票数量级不同，打分加权前必须 RANK 或 ZSCORE，否则大市值票会吃掉权重。'),
      errRow('0 填充 NaN', '缺失值填 0 = 把停牌票当成中位标的选中。一律保留 NaN，让引擎按掩码剔除。'))));
}

function errRow(title, desc) {
  return el('div', { class: 'mb12' },
    el('div', { style: { color: 'var(--neon-yellow)', fontWeight: '600' }, text: '× ' + title }),
    el('div', { class: 'mt8', style: { paddingLeft: '10px' }, html: desc }));
}