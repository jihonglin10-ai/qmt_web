/* ==========================================================================
   QuantPulse — Canvas 图表引擎（零依赖、自绘、支持 DPR / 悬停 / 霓虹发光）
   图表类型：line（可多条）、area、bar、heatmap
   ========================================================================== */

const C = {
  cyan: '#00f0ff',
  magenta: '#ff2d95',
  violet: '#a855f7',
  green: '#39ff88',
  red: '#ff3b5c',
  yellow: '#ffe14d',
  orange: '#ff9f1c',
  grid: 'rgba(169,194,217,0.08)',
  axis: 'rgba(169,194,217,0.22)',
  text: '#5d7590',
  textHi: '#a9c2d9',
};
export const PALETTE = [C.cyan, C.magenta, C.violet, C.green, C.yellow, C.orange, C.red];

/* ------------------------------------------------------------------ 基类 */
class BaseChart {
  constructor(host, opt = {}) {
    this.host = host;
    this.opt = Object.assign({ height: 240, pad: { t: 14, r: 16, b: 22, l: 52 } }, opt);
    this.canvas = document.createElement('canvas');
    this.canvas.style.height = this.opt.height + 'px';
    host.innerHTML = '';
    host.classList.add('chart-box');
    host.append(this.canvas);
    this.ctx = this.canvas.getContext('2d');
    this.hover = null;
    this._bindEvents();
    this._ro = new ResizeObserver(() => this.draw());
    this._ro.observe(host);
  }

  _bindEvents() {
    const move = e => {
      const r = this.canvas.getBoundingClientRect();
      this.hover = { x: e.clientX - r.left, y: e.clientY - r.top };
      this.draw();
    };
    this.canvas.addEventListener('mousemove', move);
    this.canvas.addEventListener('mouseleave', () => { this.hover = null; this.draw(); });
  }

  _setup() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    const w = this.host.clientWidth || 600;
    const h = this.opt.height;
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(h * dpr);
    this.canvas.style.width = w + 'px';
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.W = w; this.H = h;
    this.ctx.clearRect(0, 0, w, h);
  }

  _plotBox() {
    const p = this.opt.pad;
    return { x: p.l, y: p.t, w: this.W - p.l - p.r, h: this.H - p.t - p.b };
  }

  _grid(box, yTicks = 5) {
    const ctx = this.ctx;
    ctx.save();
    ctx.strokeStyle = C.grid;
    ctx.lineWidth = 1;
    for (let i = 0; i <= yTicks; i++) {
      const y = box.y + (box.h * i) / yTicks;
      ctx.beginPath(); ctx.moveTo(box.x, y + .5); ctx.lineTo(box.x + box.w, y + .5); ctx.stroke();
    }
    ctx.restore();
  }

  _glow(color, blur = 8) {
    const ctx = this.ctx;
    ctx.shadowColor = color;
    ctx.shadowBlur = blur;
  }

  _noGlow() { this.ctx.shadowBlur = 0; this.ctx.shadowColor = 'transparent'; }

  draw() {}
  destroy() { this._ro?.disconnect(); }
}

/* ================================================================== 折线 */
export class LineChart extends BaseChart {
  /**
   * @param {HTMLElement} host
   * @param {object} opt
   *   series: [{name, points:[[x,y],...], color, width, dash, fill}]
   *   xLabels: 可选，自定义 x 轴刻度
   *   yFmt: (v)=>string
   *   yMin/yMax: 可选
   *   markers: [{x, y, label, color}]
   */
  constructor(host, opt = {}) {
    super(host, Object.assign({ height: 260, yFmt: v => v.toFixed(2) }, opt));
    this.draw();
  }

  draw() {
    if (!this.opt.series || !this.opt.series.length) { this._setup(); return; }
    this._setup();
    const ctx = this.ctx, box = this._plotBox();
    const series = this.opt.series;

    // 值域
    let yMin = Infinity, yMax = -Infinity, xMin = Infinity, xMax = -Infinity;
    for (const s of series) {
      for (const [x, y] of s.points) {
        if (!isFinite(y) || !isFinite(x)) continue;
        if (y < yMin) yMin = y; if (y > yMax) yMax = y;
        if (x < xMin) xMin = x; if (x > xMax) xMax = x;
      }
    }
    if (!isFinite(yMin)) { this._setup(); return; }
    if (yMin === yMax) { yMin -= 1; yMax += 1; }
    const padY = (yMax - yMin) * 0.08;
    if (this.opt.yMin !== undefined) yMin = this.opt.yMin; else yMin -= padY;
    if (this.opt.yMax !== undefined) yMax = this.opt.yMax; else yMax += padY;
    if (this.opt.includeZero && yMin > 0) yMin = 0;

    const X = x => box.x + (xMax === xMin ? box.w / 2 : ((x - xMin) / (xMax - xMin)) * box.w);
    const Y = y => box.y + box.h - ((y - yMin) / (yMax - yMin)) * box.h;

    // 网格 + y 轴文字
    this._grid(box, 5);
    ctx.font = '10px "JetBrains Mono", Consolas, monospace';
    ctx.fillStyle = C.text;
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let i = 0; i <= 5; i++) {
      const v = yMax - ((yMax - yMin) * i) / 5;
      const y = box.y + (box.h * i) / 5;
      ctx.fillText(this.opt.yFmt(v), box.x - 7, y);
    }

    // x 轴标签
    const nX = Math.min(7, Math.max(2, Math.floor(box.w / 110)));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let i = 0; i <= nX; i++) {
      const xv = xMin + ((xMax - xMin) * i) / nX;
      const xp = box.x + (box.w * i) / nX;
      ctx.fillText(this.opt.xFmt ? this.opt.xFmt(xv) : String(Math.round(xv)), xp, box.y + box.h + 6);
    }

    // 基线
    if (yMin < 0 && yMax > 0) {
      const y0 = Y(0);
      ctx.save();
      ctx.strokeStyle = 'rgba(169,194,217,0.3)';
      ctx.setLineDash([3, 4]);
      ctx.beginPath(); ctx.moveTo(box.x, y0); ctx.lineTo(box.x + box.w, y0); ctx.stroke();
      ctx.restore();
    }

    // 曲线
    ctx.save();
    ctx.beginPath();
    ctx.rect(box.x, box.y - 4, box.w, box.h + 8);
    ctx.clip();
    for (let si = 0; si < series.length; si++) {
      const s = series[si];
      const color = s.color || PALETTE[si % PALETTE.length];
      const pts = s.points.filter(p => isFinite(p[1]) && isFinite(p[0]));
      if (!pts.length) continue;

      if (s.fill) {
        const grad = ctx.createLinearGradient(0, box.y, 0, box.y + box.h);
        grad.addColorStop(0, hexA(color, 0.28));
        grad.addColorStop(1, hexA(color, 0.01));
        ctx.beginPath();
        ctx.moveTo(X(pts[0][0]), Y(pts[0][1]));
        for (const [x, y] of pts) ctx.lineTo(X(x), Y(y));
        ctx.lineTo(X(pts[pts.length - 1][0]), box.y + box.h);
        ctx.lineTo(X(pts[0][0]), box.y + box.h);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }

      ctx.beginPath();
      pts.forEach(([x, y], i) => i ? ctx.lineTo(X(x), Y(y)) : ctx.moveTo(X(x), Y(y)));
      ctx.strokeStyle = color;
      ctx.lineWidth = s.width || 1.6;
      ctx.setLineDash(s.dash || []);
      ctx.lineJoin = 'round';
      this._glow(color, 7);
      ctx.stroke();
      this._noGlow();
      ctx.setLineDash([]);
    }
    ctx.restore();

    // markers
    if (this.opt.markers) {
      for (const m of this.opt.markers) {
        const xp = X(m.x), yp = Y(m.y);
        ctx.beginPath();
        ctx.arc(xp, yp, 3, 0, Math.PI * 2);
        ctx.fillStyle = m.color || C.yellow;
        this._glow(m.color || C.yellow, 8); ctx.fill(); this._noGlow();
      }
    }

    // 悬停竖线 + 值
    if (this.hover && this.hover.x >= box.x && this.hover.x <= box.x + box.w) {
      const xv = xMin + ((this.hover.x - box.x) / box.w) * (xMax - xMin);
      ctx.save();
      ctx.strokeStyle = 'rgba(0,240,255,0.4)';
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(this.hover.x, box.y); ctx.lineTo(this.hover.x, box.y + box.h);
      ctx.stroke();
      ctx.restore();

      const rows = [];
      for (let si = 0; si < series.length; si++) {
        const s = series[si];
        let best = null, bd = Infinity;
        for (const p of s.points) {
          const d = Math.abs(p[0] - xv);
          if (d < bd) { bd = d; best = p; }
        }
        if (best) rows.push({
          name: s.name || `系列${si + 1}`,
          value: this.opt.yFmt(best[1]),
          color: s.color || PALETTE[si % PALETTE.length],
        });
      }
      if (rows.length) this._tooltip(this.hover.x, box.y + 6, rows,
        this.opt.xFmt ? this.opt.xFmt(xv) : String(Math.round(xv)));
    }
  }

  _tooltip(x, y, rows, title) {
    const ctx = this.ctx;
    const pad = 8, lh = 15;
    ctx.font = '10px "JetBrains Mono", Consolas, monospace';
    let w = ctx.measureText(title).width;
    for (const r of rows) {
      w = Math.max(w, ctx.measureText(`${r.name}`).width + 56);
    }
    w = Math.min(w + pad * 2, 250);
    const h = lh * (rows.length + 1) + pad * 2;
    let bx = x + 12;
    if (bx + w > this.W - 6) bx = x - w - 12;
    const by = Math.min(y, this.H - h - 6);

    ctx.save();
    ctx.fillStyle = 'rgba(6,10,18,0.96)';
    ctx.strokeStyle = 'rgba(0,240,255,0.4)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.rect(bx, by, w, h);
    ctx.fill(); ctx.stroke();

    ctx.fillStyle = C.textHi;
    ctx.textAlign = 'left'; ctx.textBaseline = 'top';
    ctx.fillText(title, bx + pad, by + pad);
    rows.forEach((r, i) => {
      const yy = by + pad + lh * (i + 1);
      ctx.fillStyle = r.color;
      ctx.fillRect(bx + pad, yy + 4, 8, 2);
      ctx.fillStyle = C.text;
      ctx.fillText(r.name.slice(0, 14), bx + pad + 13, yy);
      ctx.fillStyle = C.textHi;
      ctx.textAlign = 'right';
      ctx.fillText(r.value, bx + w - pad, yy);
      ctx.textAlign = 'left';
    });
    ctx.restore();
  }
}

/* ================================================================== 柱状 */
export class BarChart extends BaseChart {
  constructor(host, opt = {}) {
    super(host, Object.assign({ height: 200, yFmt: v => v.toFixed(2) }, opt));
    this.draw();
  }

  draw() {
    this._setup();
    const box = this._plotBox();
    const items = this.opt.items || [];
    if (!items.length) return;
    const ctx = this.ctx;

    let yMin = 0, yMax = 0;
    for (const it of items) { yMin = Math.min(yMin, it.v); yMax = Math.max(yMax, it.v); }
    if (yMin === yMax) yMax = 1;
    yMax *= 1.1; yMin = yMin < 0 ? yMin * 1.15 : 0;

    const Y = v => box.y + box.h - ((v - yMin) / (yMax - yMin)) * box.h;
    this._grid(box, 4);
    ctx.font = '10px "JetBrains Mono", Consolas, monospace';
    ctx.fillStyle = C.text; ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
    for (let i = 0; i <= 4; i++) {
      const v = yMax - ((yMax - yMin) * i) / 4;
      ctx.fillText(this.opt.yFmt(v), box.x - 7, box.y + (box.h * i) / 4);
    }

    const n = items.length;
    const slot = box.w / n;
    const bw = Math.max(3, Math.min(46, slot * 0.6));
    const y0 = Y(0);

    items.forEach((it, i) => {
      const x = box.x + slot * i + (slot - bw) / 2;
      const y = Y(it.v);
      const h = Math.abs(y - y0);
      const color = it.color || (it.v >= 0 ? C.red : C.green);
      const grad = ctx.createLinearGradient(0, y, 0, y0);
      grad.addColorStop(0, hexA(color, 0.95));
      grad.addColorStop(1, hexA(color, 0.25));
      ctx.fillStyle = grad;
      this._glow(color, 10);
      ctx.fillRect(x, Math.min(y, y0), bw, Math.max(1, h));
      this._noGlow();

      ctx.fillStyle = C.text;
      ctx.textAlign = 'center'; ctx.textBaseline = 'top';
      const label = it.label ?? String(i + 1);
      ctx.fillText(label.length > 8 ? label.slice(0, 7) + '…' : label,
        box.x + slot * i + slot / 2, box.y + box.h + 5);

      if (this.hover && this.hover.x >= box.x + slot * i &&
          this.hover.x < box.x + slot * (i + 1)) {
        ctx.save();
        ctx.strokeStyle = 'rgba(0,240,255,.35)';
        ctx.setLineDash([2, 3]);
        ctx.strokeRect(box.x + slot * i, box.y, slot, box.h);
        ctx.restore();
        ctx.fillStyle = C.textHi;
        ctx.textAlign = 'center'; ctx.textBaseline = 'bottom';
        ctx.fillText(this.opt.yFmt(it.v), box.x + slot * i + slot / 2, y - 4);
      }
    });
  }
}

/* ================================================================== 热力图 */
export class Heatmap {
  /**
   * opt: { rows: [{label, cells:[{v,label}...]}], cols: string[], maxAbs }
   */
  constructor(host, opt = {}) {
    this.host = host;
    this.opt = opt;
    this.draw();
  }

  draw() {
    const { rows, cols } = this.opt;
    if (!rows || !rows.length) { this.host.innerHTML = '<div class="empty">暂无数据</div>'; return; }
    let maxAbs = this.opt.maxAbs;
    if (!maxAbs) {
      maxAbs = 0;
      for (const r of rows) for (const c of r.cells) if (isFinite(c.v)) maxAbs = Math.max(maxAbs, Math.abs(c.v));
      maxAbs = maxAbs || 0.1;
    }
    const wrap = document.createElement('div');
    wrap.style.cssText = 'overflow-x:auto';
    const grid = document.createElement('div');
    grid.className = 'heatmap';
    grid.style.gridTemplateColumns = `52px repeat(${cols.length}, minmax(30px, 1fr))`;

    grid.append(cellDiv('', 'left', true));
    for (const c of cols) {
      const d = cellDiv(c, 'center', true);
      d.style.color = 'var(--tx-dim)';
      d.style.background = 'transparent';
      grid.append(d);
    }
    for (const r of rows) {
      const lab = cellDiv(r.label, 'right', true);
      lab.style.color = 'var(--tx-dim)';
      lab.style.background = 'transparent';
      lab.style.paddingRight = '6px';
      grid.append(lab);
      for (const c of r.cells) {
        if (c.v === null || !isFinite(c.v)) {
          const d = cellDiv('·', 'center');
          d.style.background = 'rgba(169,194,217,.04)';
          d.style.color = 'var(--tx-faint)';
          grid.append(d);
        } else {
          const t = Math.min(1, Math.abs(c.v) / maxAbs);
          const isPos = c.v >= 0;
          const base = isPos ? '255,59,92' : '57,255,136';
          const alpha = 0.12 + t * 0.78;
          const d = cellDiv(c.text ?? (c.v * 100).toFixed(1), 'center');
          d.style.background = `rgba(${base},${alpha.toFixed(3)})`;
          d.style.color = t > 0.55 ? '#04120a' : (isPos ? '#ffc4cc' : '#a8f0c4');
          d.title = `${r.label} ${c.label ?? ''}: ${(c.v * 100).toFixed(2)}%`;
          grid.append(d);
        }
      }
    }
    wrap.append(grid);
    this.host.innerHTML = '';
    this.host.append(wrap);
  }
}

function cellDiv(text, align, head = false) {
  const d = document.createElement('div');
  d.className = 'heat-cell';
  d.textContent = text;
  d.style.textAlign = align;
  if (head) d.style.fontWeight = '500';
  return d;
}

/* ============================================================== 散点（额外） */
export class ScatterChart extends BaseChart {
  constructor(host, opt = {}) {
    super(host, Object.assign({ height: 240, yFmt: v => v.toFixed(3) }, opt));
    this.draw();
  }
  draw() {
    this._setup();
    const box = this._plotBox();
    const pts = this.opt.points || [];
    if (!pts.length) return;
    const ctx = this.ctx;
    let xMin = Infinity, xMax = -Infinity, yMin = Infinity, yMax = -Infinity;
    for (const p of pts) {
      xMin = Math.min(xMin, p[0]); xMax = Math.max(xMax, p[0]);
      yMin = Math.min(yMin, p[1]); yMax = Math.max(yMax, p[1]);
    }
    const px = (xMax - xMin) * .06 || 1, py = (yMax - yMin) * .08 || 1;
    xMin -= px; xMax += px; yMin -= py; yMax += py;
    const X = x => box.x + ((x - xMin) / (xMax - xMin)) * box.w;
    const Y = y => box.y + box.h - ((y - yMin) / (yMax - yMin)) * box.h;

    this._grid(box, 4);
    ctx.font = '10px "JetBrains Mono", Consolas, monospace';
    ctx.fillStyle = C.text; ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
    for (let i = 0; i <= 4; i++) {
      const v = yMax - ((yMax - yMin) * i) / 4;
      ctx.fillText(this.opt.yFmt(v), box.x - 7, box.y + (box.h * i) / 4);
    }
    if (yMin < 0 && yMax > 0) {
      ctx.save(); ctx.strokeStyle = 'rgba(169,194,217,.26)';
      ctx.setLineDash([3, 4]);
      ctx.beginPath(); ctx.moveTo(box.x, Y(0)); ctx.lineTo(box.x + box.w, Y(0)); ctx.stroke();
      ctx.restore();
    }
    for (const p of pts) {
      const color = p.c || C.cyan;
      ctx.beginPath();
      ctx.arc(X(p[0]), Y(p[1]), p.r || 3, 0, Math.PI * 2);
      ctx.fillStyle = hexA(color, .8);
      this._glow(color, 6); ctx.fill(); this._noGlow();
    }
  }
}

/* ---------------------------------------------------------------- 工具 */
function hexA(hex, a) {
  if (hex.startsWith('rgba') || hex.startsWith('rgb')) return hex;
  const h = hex.replace('#', '');
  const n = h.length === 3 ? h.split('').map(c => c + c).join('') : h;
  const r = parseInt(n.slice(0, 2), 16);
  const g = parseInt(n.slice(2, 4), 16);
  const b = parseInt(n.slice(4, 6), 16);
  return `rgba(${r},${g},${b},${a})`;
}
export { hexA };

export const COLORS = C;