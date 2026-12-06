// K 线上的画线工具：支持「两点线段」「水平支撑/阻力线」「区间测距尺（涨跌幅 + 振幅 + 交易日数）」，可选颜色、吸附 OHLC，
// 以及可选「记住画线（持久化到本机 localStorage）」（默认关闭，保持临时画线习惯）。
// lightweight-charts 没有画线接口：在图上盖一层透明 canvas，用图表自己的坐标换算实时重画，缩放拖动完全跟随。
import { h, fmtPrice, fmtPct, dirClass } from './util.js';
import { prefs } from './db.js';

export const PALETTE = ['#f59e0b', '#2563eb', '#8b5cf6', '#0ea5a4', '#e11d48', '#64748b'];
const store = new Map();                         // key -> [{ id, kind: 'seg'|'hline'|'measure', color, a: { t, p }, b: { t, p } }]
const PERSIST_PREFIX = 'drawLines.';
let uid = 0;

/** 标签文字用黑还是白：按底色亮度挑，浅色底上也看得清 */
function ink(hex) {
  const [r, g, b] = [1, 3, 5].map(i => { const v = parseInt(hex.slice(i, i + 2), 16) / 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.25 ? '#0b1220' : '#ffffff';
}

function loadPersisted(key) {
  const saved = prefs.get(PERSIST_PREFIX + key, null);
  return Array.isArray(saved) ? saved.map(x => ({ ...x, id: ++uid, kind: x.kind || 'seg' })) : [];
}

function savePersisted(key, lines) {
  if (lines.length) prefs.set(PERSIST_PREFIX + key, lines.map(({ kind, color, a, b }) => ({ kind: kind || 'seg', color, a, b })));
  else prefs.set(PERSIST_PREFIX + key, []);
}

/**
 * 给一张 K 线图加画线功能。
 *  mainEl     图表所在的容器（画布盖在它上面，需要是定位元素）
 *  chart / series  取得当前图表 / K 线系列的函数（主题切换会重建图表，所以每次现取）
 *  dates      每根 K 线的日期（和图表数据同序）；bars：[[开, 高, 低, 收], …]，用于「吸附」和测距振幅
 *  key        这张图的画线存放位置，例如 CN|sh.600519|D
 * 返回 { toolbar, legend, destroy }：toolbar 放在图上方的工具条里，legend 放在图下面（线的清单）。
 */
export function createDrawing({ mainEl, chart, series, dates, bars, key }) {
  const persist0 = prefs.get('drawPersist', false);
  if (!store.has(key)) store.set(key, persist0 ? loadPersisted(key) : []);
  const lines = store.get(key);
  const idxOf = new Map(dates.map((t, i) => [t, i]));
  const n = dates.length;
  const S = { mode: null, color: prefs.get('drawColor', PALETTE[0]), magnet: prefs.get('drawMagnet', true), persist: persist0, start: null, hover: null, down: null };
  let raf = 0, sig = '', dead = false, lastChart = null;

  const cv = h('canvas', { class: 'draw-cv' });
  mainEl.append(cv);

  const syncPersist = () => { if (S.persist) savePersisted(key, lines); };

  // ---------- 坐标换算 ----------
  const plot = () => {
    const c = chart();
    const W = mainEl.clientWidth, Hh = mainEl.clientHeight;
    let aw = 64, th = 26;
    try { aw = c.priceScale('right').width() || aw; th = c.timeScale().height() || th; } catch { /* 图表正在重建 */ }
    return { W, H: Hh, w: W - aw, h: Hh - th };
  };
  const xOf = i => chart().timeScale().logicalToCoordinate(i);
  const yOf = p => series().priceToCoordinate(p);

  function pick(px, py) {
    const lg = chart().timeScale().coordinateToLogical(px);
    if (lg == null || !n) return null;
    const i = Math.min(n - 1, Math.max(0, Math.round(lg)));
    let p = series().coordinateToPrice(py);
    if (p == null) return null;
    if (S.magnet && bars[i]) {
      let best = null, bd = 12;
      for (const v of bars[i]) { const y = yOf(v); if (y != null && Math.abs(y - py) < bd) { bd = Math.abs(y - py); best = v; } }
      if (best != null) p = best;
    }
    return { t: dates[i], p };
  }

  function rangeStats(ta, tb) {
    const ia = idxOf.get(ta), ib = idxOf.get(tb);
    if (ia == null || ib == null) return null;
    const lo = Math.min(ia, ib), hi = Math.max(ia, ib);
    let maxH = -Infinity, minL = Infinity;
    for (let i = lo; i <= hi; i++) {
      if (!bars[i]) continue;
      if (bars[i][1] > maxH) maxH = bars[i][1];
      if (bars[i][2] < minL) minL = bars[i][2];
    }
    const amp = minL > 0 && Number.isFinite(maxH) ? (maxH / minL - 1) : null;
    return { count: hi - lo + 1, maxH, minL, amp };
  }

  // ---------- 绘制 ----------
  function paint() {
    const g = cv.getContext('2d'), dpr = window.devicePixelRatio || 1, { W, H, w, h: ph } = plot();
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); cv.style.width = W + 'px'; cv.style.height = H + 'px'; }
    g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
    g.save(); g.beginPath(); g.rect(0, 0, w, ph); g.clip();
    g.font = '600 11px ui-sans-serif, system-ui, "Microsoft YaHei"'; g.textBaseline = 'middle';
    const pts = o => { const i = idxOf.get(o.t); if (i == null) return null; const x = xOf(i), y = yOf(o.p); return x == null || y == null ? null : { x, y }; };
    const pill = (x, y, txt, color) => {
      const tw = g.measureText(txt).width + 12, hh = 18;
      const cx = Math.max(2, Math.min(w - tw - 2, x));
      const cy = Math.max(hh / 2 + 2, Math.min(ph - hh / 2 - 2, y));
      g.fillStyle = color; g.beginPath(); g.roundRect(cx, cy - hh / 2, tw, hh, 5); g.fill();
      g.fillStyle = ink(color); g.fillText(txt, cx + 6, cy + 0.5);
    };
    const label = (pt, price, color, side) => {
      const txt = fmtPrice(price), tw = g.measureText(txt).width + 10;
      const x = side === 'left' ? pt.x - 8 - tw : pt.x + 8;
      pill(x, pt.y, txt, color);
    };
    const dot = (pt, color) => { g.fillStyle = color; g.beginPath(); g.arc(pt.x, pt.y, 3.5, 0, 7); g.fill(); g.strokeStyle = '#ffffff'; g.lineWidth = 1.2; g.stroke(); };

    const drawOne = (L, preview = false) => {
      const kind = L.kind || 'seg';
      if (kind === 'hline') {
        const y = yOf(L.a.p);
        if (y == null) return;
        g.strokeStyle = L.color; g.lineWidth = 1.6; g.setLineDash([6, 4]);
        g.beginPath(); g.moveTo(0, y); g.lineTo(w, y); g.stroke(); g.setLineDash([]);
        pill(w - 72, y, fmtPrice(L.a.p), L.color);
        return;
      }
      const a = pts(L.a), b = L.b && pts(L.b);
      if (!a || !b) return;
      if (kind === 'measure') {
        const x1 = Math.min(a.x, b.x), y1 = Math.min(a.y, b.y), rw = Math.abs(b.x - a.x), rh = Math.abs(b.y - a.y);
        g.fillStyle = L.color + '22'; g.fillRect(x1, y1, rw, rh);
        g.strokeStyle = L.color; g.lineWidth = 1.5; if (preview) g.setLineDash([5, 4]);
        g.strokeRect(x1, y1, rw, rh); g.setLineDash([]);
        dot(a, L.color); dot(b, L.color);
        const pct = L.a.p ? (L.b.p / L.a.p - 1) : 0;
        const st = rangeStats(L.a.t, L.b.t);
        const info = `${fmtPct(pct, 1)} · ${st ? st.count + '根' : ''}${st?.amp != null ? ' · 振幅' + (st.amp * 100).toFixed(1) + '%' : ''}`;
        pill(x1 + rw / 2 - g.measureText(info).width / 2 - 6, y1 - 12, info, L.color);
        return;
      }
      g.strokeStyle = L.color; g.lineWidth = 2; g.lineCap = 'round';
      if (preview) g.setLineDash([6, 4]);
      g.beginPath(); g.moveTo(a.x, a.y); g.lineTo(b.x, b.y); g.stroke();
      g.setLineDash([]);
      dot(a, L.color); dot(b, L.color);
      const aLeft = a.x <= b.x;
      label(a, L.a.p, L.color, aLeft ? 'left' : 'right'); label(b, L.b.p, L.color, aLeft ? 'right' : 'left');
    };

    for (const L of lines) drawOne(L, false);
    if (S.mode === 'hline' && S.hover) {
      drawOne({ kind: 'hline', color: S.color, a: S.hover }, true);
    } else if (S.mode && S.start) {
      if (S.hover) drawOne({ kind: S.mode, color: S.color, a: S.start, b: S.hover }, true);
      else { const a = pts(S.start); if (a) { dot(a, S.color); label(a, S.start.p, S.color, 'left'); } }
    } else if (S.mode && S.hover) {
      const b = pts(S.hover);
      if (b) { dot(b, S.color); label(b, S.hover.p, S.color, 'right'); }
    }
    g.restore();
  }

  function tick() {
    raf = 0;
    if (dead) return;
    let s = '';
    try {
      const c = chart(), ts = c.timeScale(), { W, H } = plot();
      s = [W, H, c === lastChart ? 1 : 0, ts.logicalToCoordinate(0), ts.logicalToCoordinate(n - 1), S.mode, S.start?.t, S.start?.p, S.hover?.t, S.hover?.p, lines.length,
        ...lines.flatMap(L => [yOf(L.a.p), L.b ? yOf(L.b.p) : 0])].join('|');
      lastChart = c;
    } catch { /* 图表正在重建：下一帧再来 */ }
    if (s !== sig) { sig = s; try { paint(); } catch { /* 同上 */ } }
    if (lines.length || S.mode) raf = requestAnimationFrame(tick);
  }
  const kick = () => { sig = ''; if (!raf && !dead) raf = requestAnimationFrame(tick); };

  // ---------- 鼠标 / 触屏 ----------
  const rel = e => { const r = mainEl.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
  const inPlot = p => { const a = plot(); return p.x >= 0 && p.y >= 0 && p.x <= a.w && p.y <= a.h; };
  const onDown = e => { if (S.mode) S.down = rel(e); };
  const onMove = e => {
    if (!S.mode) return;
    const p = rel(e);
    S.hover = inPlot(p) ? pick(p.x, p.y) : null;
    kick();
  };
  const onUp = e => {
    if (!S.mode || !S.down) return;
    const p = rel(e), d = S.down; S.down = null;
    if (Math.hypot(p.x - d.x, p.y - d.y) > 5 || !inPlot(p)) return;
    const pt = pick(p.x, p.y);
    if (!pt) return;
    if (S.mode === 'hline') {
      lines.push({ id: ++uid, kind: 'hline', color: S.color, a: pt, b: pt });
      syncPersist(); renderLegend(); kick(); return;
    }
    if (!S.start) S.start = pt;
    else if (S.start.t !== pt.t || S.start.p !== pt.p) {
      lines.push({ id: ++uid, kind: S.mode, color: S.color, a: S.start, b: pt });
      S.start = null; syncPersist(); renderLegend();
    }
    S.hover = pt; kick();
  };
  const onKey = e => {
    if (!S.mode || e.key !== 'Escape' || /INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName)) return;
    if (S.start) { S.start = null; kick(); } else setMode(null);
  };
  mainEl.addEventListener('pointerdown', onDown); mainEl.addEventListener('pointermove', onMove); mainEl.addEventListener('pointerup', onUp);
  mainEl.addEventListener('pointerleave', () => { if (S.mode) { S.hover = null; kick(); } });
  document.addEventListener('keydown', onKey);

  // ---------- 工具条 / 清单 ----------
  const mkBtn = (mode, label, tip) => h('button', { class: 'btn sm draw-btn', dataset: { mode }, title: tip, onclick: () => setMode(S.mode === mode ? null : mode) }, label);
  const segBtn = mkBtn('seg', '✎ 线段', '点两下画一条趋势线段；Esc 取消');
  const hlineBtn = mkBtn('hline', '─ 水平线', '点一下画一条水平支撑 / 阻力位；Esc 取消');
  const measBtn = mkBtn('measure', '⇄ 测距尺', '点起点和终点，测算区间涨跌幅、振幅和交易日数；Esc 取消');
  const modeBtns = [segBtn, hlineBtn, measBtn];
  const swatches = PALETTE.map(c => h('button', { class: 'draw-sw', style: `background:${c}`, title: '线的颜色', 'aria-label': '颜色 ' + c, onclick: () => setColor(c) }));
  const picker = h('input', { type: 'color', class: 'draw-pick', value: S.color, title: '自选颜色', oninput: e => setColor(e.target.value) });
  const magnetBox = h('label', { class: 'chk small', title: '鼠标靠近某根 K 线的开 / 高 / 低 / 收盘价时，自动吸到那个价格上' },
    h('input', { type: 'checkbox', checked: S.magnet ? true : null, onchange: e => { S.magnet = e.target.checked; prefs.set('drawMagnet', S.magnet); } }), '吸附价格');
  const persistBox = h('label', { class: 'chk small', title: '开启后画线会保存在本机浏览器里，刷新页面或重启后仍在' },
    h('input', { type: 'checkbox', checked: S.persist ? true : null, onchange: e => { S.persist = e.target.checked; prefs.set('drawPersist', S.persist); if (S.persist) syncPersist(); else prefs.set(PERSIST_PREFIX + key, []); } }), '记住画线');
  const clearBtn = h('button', { class: 'btn sm ghost', title: '删除这张图上的所有线', onclick: () => { lines.length = 0; S.start = null; syncPersist(); renderLegend(); kick(); } }, '清除全部');
  const hint = h('span', { class: 'hint draw-hint', hidden: true });
  const toolbar = h('div', { class: 'draw-tools' }, segBtn, hlineBtn, measBtn, h('span', { class: 'draw-colors' }, swatches, picker), magnetBox, persistBox, clearBtn, hint);
  const legend = h('div', { class: 'draw-legend' });

  function setColor(c) {
    S.color = c; prefs.set('drawColor', c); picker.value = c;
    swatches.forEach((b, i) => b.classList.toggle('on', PALETTE[i].toLowerCase() === c.toLowerCase()));
    kick();
  }
  function setMode(mode) {
    S.mode = mode; S.start = null; S.hover = null;
    modeBtns.forEach(b => b.classList.toggle('on', b.dataset.mode === mode));
    mainEl.classList.toggle('draw-on', !!mode);
    hint.hidden = !mode;
    hint.textContent = mode === 'hline' ? '在图上点一下定水平位（Esc 取消）' : mode === 'measure' ? '点一下定起点，再点一下测区间涨跌与振幅（Esc 取消）' : '点一下定起点，再点一下定终点（Esc 取消）';
    kick();
  }
  function renderLegend() {
    clearBtn.hidden = !lines.length;
    legend.replaceChildren(...lines.map((L, k) => {
      const kind = L.kind || 'seg';
      if (kind === 'hline') {
        const lastC = bars.length ? bars[bars.length - 1][3] : null;
        const dist = lastC ? (L.a.p / lastC - 1) : null;
        return h('div', { class: 'draw-row' },
          h('span', { class: 'draw-dot', style: `background:${L.color}` }),
          h('span', { class: 'num' }, `水平 ${k + 1}`),
          h('b', { class: 'num' }, fmtPrice(L.a.p)),
          dist != null ? h('span', { class: 'num small muted' }, `（距最新收 ${fmtPct(dist, 1)}）`) : null,
          h('span', { class: 'grow' }),
          h('button', { class: 'btn sm ghost', title: '删除这条线', onclick: () => { lines.splice(lines.indexOf(L), 1); syncPersist(); renderLegend(); kick(); } }, '删除'));
      }
      const ia = idxOf.get(L.a.t), ib = idxOf.get(L.b.t), pct = L.b.p / L.a.p - 1;
      const out = ia == null || ib == null;
      const st = kind === 'measure' ? rangeStats(L.a.t, L.b.t) : null;
      return h('div', { class: 'draw-row' },
        h('span', { class: 'draw-dot', style: `background:${L.color}` }),
        h('span', { class: 'num' }, `${kind === 'measure' ? '测距' : '线'} ${k + 1}`),
        h('span', { class: 'num' }, `起 ${fmtPrice(L.a.p)}`, h('span', { class: 'faint' }, ` (${L.a.t})`)),
        h('span', { class: 'faint' }, '→'),
        h('span', { class: 'num' }, `终 ${fmtPrice(L.b.p)}`, h('span', { class: 'faint' }, ` (${L.b.t})`)),
        h('span', { class: 'num ' + dirClass(pct) }, fmtPct(pct)),
        st?.amp != null ? h('span', { class: 'small muted num' }, `振幅 ${(st.amp * 100).toFixed(1)}%`) : null,
        out ? h('span', { class: 'badge warn', title: '这条线的起点或终点早于当前图上的数据，图上不显示' }, '超出范围') : h('span', { class: 'faint num' }, `${Math.abs(ia - ib) + (kind === 'measure' ? 1 : 0)} 根`),
        h('span', { class: 'grow' }),
        h('button', { class: 'btn sm ghost', title: '删除这条线', onclick: () => { lines.splice(lines.indexOf(L), 1); syncPersist(); renderLegend(); kick(); } }, '删除'));
    }));
  }
  setColor(S.color); renderLegend(); if (lines.length) kick();

  return {
    toolbar, legend,
    destroy() { dead = true; cancelAnimationFrame(raf); document.removeEventListener('keydown', onKey); mainEl.classList.remove('draw-on'); mainEl.removeEventListener('pointerdown', onDown); mainEl.removeEventListener('pointermove', onMove); mainEl.removeEventListener('pointerup', onUp); cv.remove(); },
  };
}

/** 测试 / 排错用：当前内存里有多少条线 */
export const _drawStore = store;
