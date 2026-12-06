// 主逻辑：路由（hash）、三栏布局、市场切换、涨跌配色 / 主题、键盘导航、离线提示、PWA 注册。
// 前端只做界面与交互；所有数据来自本地 Python 后端（api.js）。
import { get, api, state, onStatus } from './api.js';
import { prefs } from './db.js';
import { $, $$, h, clear, mountIcons, toast, modal, setMarketFmt } from './util.js';
import { destroyDetail, themeChanged } from './detail.js';
import { restyleCharts } from './chart.js';
import { screener } from './screener.js';
import { restartBackend, manualRestartHelp } from './restart.js';
import { watchlist } from './watchlist.js';
import { portfolio } from './portfolio.js';
import { settingsView } from './settings.js';
import { marketView } from './market.js';
import { klineView } from './kline.js';
import { hkMarketView, hkKlineView, hkPlaceholder } from './hk.js';
import { showDetail } from './detail.js';
import { ensureLogin, loginScreen, forcePasswordScreen, loginShowing } from './auth.js';
import './install.js';                                 // 越早 import 越好：要在浏览器发出「可以安装」事件之前就开始监听

const VIEWS = { screener, watchlist, portfolio, settings: settingsView, market: marketView, kline: klineView };
const appEl = $('#app');

export const ctx = {
  listEl: $('#col-list'), detailEl: $('#col-detail'), pageEl: $('#col-page'),
  watchSet: new Set(), detailPeriod: 'D', currentSymbol: null, refreshList: null, pollJobs: null,
  setMobileDetail(on) { appEl.dataset.mobile = on ? 'detail' : ''; },
  async reloadWatch() {
    if (state.market === 'HK') { ctx.watchSet = new Set(); return; }
    try { const d = await get('/watchlist', {}, { cache: false }); ctx.watchSet = new Set(d.items.map(i => i.symbol)); } catch { /* 未初始化 / US */ }
  },
  applyColors, applyTheme,
};

// ---------- 涨跌配色（4.4.1）：随市场自适应，可改全局统一 ----------
function applyColors() {
  const mode = prefs.get('colorMode', 'auto');
  const up = mode === 'red' ? 'red' : mode === 'green' ? 'green' : (state.market === 'US' ? 'green' : 'red');                  // 港股和 A 股一样红涨绿跌
  document.documentElement.dataset.up = up;
  themeChanged();
  restyleCharts();                               // 行情页等其他图表：刷新底色 / 网格 / 文字 / K 线涨跌色
}

function applyTheme() {
  const t = prefs.get('theme', 'auto');
  const dark = t === 'dark' || (t === 'auto' && matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  document.querySelector('meta[name=theme-color]')?.setAttribute('content', dark ? '#0b0e17' : '#f2f4f8');
  themeChanged();
  restyleCharts();                               // 行情页等其他图表：刷新底色 / 网格 / 文字 / K 线涨跌色
}
matchMedia('(prefers-color-scheme: dark)').addEventListener?.('change', () => { if (prefs.get('theme', 'auto') === 'auto') applyTheme(); });

// 演示数据徽标：按当前市场的数据源显示
let _demo = {};
function refreshDemoBadge() {
  const on = !!_demo[state.market];
  $('#demo-badge').hidden = !on;
  document.title = '顺势 · 趋势波段' + (on ? '（演示数据）' : '');
}

// ---------- 路由 ----------
let current = null;
async function route() {
  const parts = location.hash.replace(/^#\/?/, '').split('/');
  const name = parts[0] || 'screener';
  if (name === 'news') { ctx.openTab = 'news'; location.replace('#/screener'); return; }       // 资讯已并入「选股」页的一个标签：旧链接 / 书签跳过去
  if (name === 'backtest') { location.replace('#/market/backtest' + (parts[1] === 'score' ? '/score' : '')); return; }   // 回测已并入「行情」页的「回测与验证」标签：旧链接 / 书签跳过去
  const deepSymbol = parts[1] ? decodeURIComponent(parts[1]) : null;      // #/screener/sh.600519：从行情 / 资讯页点进个股详情
  const view = state.market === 'HK' ? (name === 'settings' ? VIEWS.settings : (name === 'screener' || !VIEWS[name]) ? screener : name === 'market' ? hkMarketView : name === 'kline' ? hkKlineView : hkPlaceholder(name)) : (VIEWS[name] || VIEWS.screener);   // 港股：设置通用；选股页和 A 股是同一个页面（js/screener.js 里按市场区分）；其余页面还在建设中
  ctx.gen = (ctx.gen || 0) + 1;              // 每次进入页面（含切换 A股 / 美股）加一：旧页面迟到的数据不能再画到新页面上
  current?.cleanup?.();
  ctx.cleanup?.(); ctx.cleanup = null;
  destroyDetail();
  for (const k of ['listEl', 'detailEl', 'pageEl']) clear(ctx[k]);
  ctx.refreshList = null; ctx.currentSymbol = null; ctx.pollJobs = null;
  appEl.dataset.view = name; appEl.dataset.layout = view.layout; ctx.setMobileDetail(false);
  $$('.nav a').forEach(a => a.classList.toggle('on', a.dataset.nav === name));
  if (view.layout === 'split') {
    ctx.detailEl.append(h('div', { class: 'empty' }, h('div', { class: 'big' }, '选择一只股票查看详情'), '日 / 周 K 线、均线、触发价与止损线、关键指标。'));
  }
  current = view;
  ctx.deep = deepSymbol; ctx.deep2 = parts[2] || null;                       // #/页面/xxx 里的 xxx：选股 / 自选直接打开这只股票的详情；设置、K线页自己解释（view.ownDeepLink）
  try { await view.mount(ctx); if (deepSymbol && view.layout === 'split' && !view.ownDeepLink) showDetail(ctx, deepSymbol); } catch (e) { console.error(e); (view.layout === 'page' ? ctx.pageEl : ctx.listEl).append(h('div', { class: 'alert bad', style: 'margin:16px' }, '页面加载失败：' + e.message)); }
}
window.addEventListener('hashchange', route);

// ---------- 市场切换（单颗液态玻璃圆钮 + macOS 毛玻璃浮层）----------
const MARKET_ORB_LABEL = { CN: 'A股', HK: '港股', US: '美股' };
const marketOrb = $('#market-orb'), marketPop = $('#market-pop');
function closeMarketPop() {
  if (!marketPop || marketPop.hidden) return;
  marketPop.hidden = true;
  marketOrb?.setAttribute('aria-expanded', 'false');
}
function openMarketPop() {
  if (!marketPop || !marketOrb) return;
  const r = marketOrb.getBoundingClientRect();
  marketPop.hidden = false;
  if (window.innerWidth <= 860) {
    marketPop.style.left = Math.max(12, Math.round((window.innerWidth - 204) / 2)) + 'px';
    marketPop.style.top = Math.round(r.bottom + 8) + 'px';
  } else {
    marketPop.style.left = Math.round(r.right + 10) + 'px';
    marketPop.style.top = Math.round(Math.max(10, r.top)) + 'px';
  }
  marketOrb.setAttribute('aria-expanded', 'true');
}
function syncMarketSwitch() {
  const btns = [...$$('.market-pop button[data-market]')];
  const i = Math.max(0, btns.findIndex(x => x.classList.contains('on')));
  const cur = btns[i]?.dataset.market || state.market || 'CN';
  btns.forEach(x => x.setAttribute('aria-selected', x.classList.contains('on') ? 'true' : 'false'));
  const txt = marketOrb?.querySelector('.orb-txt');
  if (txt) txt.textContent = MARKET_ORB_LABEL[cur] || cur;
  const ico = marketOrb?.querySelector('.mt-ico');
  if (ico) ico.textContent = cur;
}
marketOrb?.addEventListener('click', e => {
  e.stopPropagation();
  if (marketPop?.hidden) openMarketPop(); else closeMarketPop();
});
document.addEventListener('click', e => { if (!e.target.closest('#market-switch')) closeMarketPop(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMarketPop(); });
window.addEventListener('resize', closeMarketPop);
$$('.market-pop button[data-market]').forEach(b => b.addEventListener('click', async () => {
  closeMarketPop();
  if (state.market === b.dataset.market) return;
  state.market = b.dataset.market;
  prefs.set('market', state.market);
  setMarketFmt(state.market);
  refreshDemoBadge();
  $$('.market-pop button[data-market]').forEach(x => x.classList.toggle('on', x === b));
  syncMarketSwitch();
  applyColors();
  await ctx.reloadWatch();
  route();                                   // 自选 / 选股 / 持仓 / 回测整体切换到该市场（2.1 A股/美股分开原则）
}));

// ---------- 键盘：方向键选择、回车看详情、Esc 返回（4.6）----------
document.addEventListener('keydown', e => {
  if (/INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName)) return;
  if (appEl.dataset.layout !== 'split') return;
  const items = $$('.list-item', ctx.listEl);
  if (e.key === 'Escape') { ctx.setMobileDetail(false); return; }
  if (!items.length || !['ArrowDown', 'ArrowUp', 'Enter'].includes(e.key)) return;
  let i = items.findIndex(x => x.classList.contains('sel'));
  if (e.key === 'Enter') { if (i >= 0) items[i].click(); return; }
  e.preventDefault();
  i = e.key === 'ArrowDown' ? Math.min(items.length - 1, i + 1) : Math.max(0, i - 1);
  items[i].click(); items[i].scrollIntoView({ block: 'nearest' });
});
ctx.listEl.addEventListener('click', e => {                 // 统一维护选中态
  const it = e.target.closest('.list-item');
  if (!it || !it.dataset.symbol) return;
  $$('.list-item', ctx.listEl).forEach(x => x.classList.toggle('sel', x === it));
}, true);

// ---------- 离线 / 数据延迟提示（4.6）----------
const offBar = h('div', { class: 'alert warn', id: 'offline-bar', hidden: true, style: 'position:fixed;left:50%;top:8px;transform:translateX(-50%);z-index:70;box-shadow:var(--shadow)' });
document.body.append(offBar);
onStatus(s => { offBar.hidden = !s.offline; offBar.textContent = s.offline ? `${s.lastError || '离线'}：显示最近一次缓存快照（数据延迟）` : ''; });

// ---------- 登录（js/auth.js）：会话过期 / 在别处登录被顶下线 / 账号被暂停 / 要先改密码 ----------
window.addEventListener('need-login', e => {
  if (loginShowing()) return;
  loginScreen(e.detail?.code && e.detail.code !== 'none' ? e.detail.message : '').then(() => location.reload());
});
window.addEventListener('must-change', () => { if (!loginShowing()) forcePasswordScreen().then(() => location.reload()); });
const pwBar = h('div', { class: 'alert warn', id: 'pw-bar', hidden: true }, h('span', {}, '你还在用默认密码（root / 123456），别人也能猜到。'),
  h('button', { class: 'btn sm primary', onclick: () => { location.hash = '#/settings/account'; pwBar.hidden = true; } }, '去修改'), h('button', { class: 'btn sm', onclick: () => { pwBar.hidden = true; } }, '知道了'));
document.body.append(pwBar);

// ---------- 预警（4.6）：页面内提醒，仅在页面打开时生效 ----------
const alerted = new Set(prefs.get('alerted', []));
/** 浏览器系统通知（页面打开时；首次触发预警时请求权限）。邮件 / 手机推送不在范围内——持仓止损以券商条件单为准。 */
function notify(title, body) {
  try {
    if (!('Notification' in window)) return;
    if (Notification.permission === 'granted') new Notification(title, { body, icon: 'icon.svg' });
    else if (Notification.permission === 'default') Notification.requestPermission().then(p => { if (p === 'granted') new Notification(title, { body, icon: 'icon.svg' }); });
  } catch { /* 不支持通知的环境 */ }
}
async function checkAlerts() {
  if (state.market !== 'CN' || state.offline) return;
  try {
    const r = await get('/alerts', {}, { cache: false });
    for (const a of r.items) {
      if (!a.triggered) continue;
      const key = `${a.id}@${r.data_asof}`;
      if (alerted.has(key)) continue;
      alerted.add(key); prefs.set('alerted', [...alerted].slice(-200));
      const [kind, val] = a.rule.split(':');
      notify('价格预警', `${a.name} ${a.rule.replace(':', ' ')}（最新 ${a.quote?.close}）`);
      toast(`预警：${a.name} ${({ price_above: '收盘价 ≥', price_below: '收盘价 ≤', pct_above: '涨幅 ≥', pct_below: '跌幅 ≤' })[kind]} ${val} 已触发（最新 ${a.quote?.close}）`, 'ok');
    }
  } catch { /* 未初始化 / 无预警 */ }
}
setInterval(() => { if (!document.hidden) checkAlerts(); }, 60000);          // 标签页在后台时不查
document.addEventListener('visibilitychange', () => { if (!document.hidden) checkAlerts(); });

// ---------- 软件更新提示：后端重启后若代码 / 配置变了，顶部出现「点这里刷新」（不必 Ctrl+F5）----------
let _build = null;
const updMsg = h('span', {}, '软件已更新');
const updBtn = h('button', { class: 'btn sm primary', onclick: () => location.reload() }, '点这里刷新');
const rstBtn = h('button', { class: 'btn sm primary admin-only', hidden: true, onclick: () => restartBackend() }, '立即重启');       // 后端自己退出再启动，不用再去任务管理器结束 Python
const howBtn = h('button', { class: 'btn sm primary admin-only', hidden: true, onclick: () => manualRestartHelp() }, '怎么重启');       // 旧版后端没有重启接口：给出手动步骤
const updBar = h('div', { class: 'alert info', id: 'update-bar', hidden: true }, updMsg, updBtn, rstBtn, howBtn);        // 样式见 style.css #update-bar（底部居中的提示条，不再盖住页面标题）
document.body.append(updBar);
async function checkUpdate() {
  try {
    const p = await api('/ping', { market: false, cache: false });
    if (p.disk_build && p.build && p.disk_build !== p.build) {
      // 磁盘上的代码比正在运行的后端新：只刷新页面不够，必须重启后端
      const canRestart = p.pid !== undefined;                       // 新版后端的 ping 才带进程号，也只有它有 /api/restart
      updMsg.textContent = canRestart ? '软件文件已更新，需要重启后端才生效' : '软件文件已更新，需要重启后端才生效（当前后端是旧版，这一次要手动重启）';
      updBtn.hidden = true; rstBtn.hidden = !canRestart; howBtn.hidden = canRestart; updBar.hidden = false;
    } else if (_build && p.build && p.build !== _build) {
      updMsg.textContent = '软件已更新'; updBtn.hidden = false; rstBtn.hidden = true; howBtn.hidden = true; updBar.hidden = false;
    }
    _build = _build || p.build;
  } catch { /* 后端未启动 */ }
}
setInterval(() => { if (!document.hidden) checkUpdate(); }, 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) checkUpdate(); });

// ---------- 全屏 ----------
// 桌面快捷方式（启动股票.vbs）打开的窗口本身就是全屏的（没有标题栏）。但 Edge 在这种「窗口全屏」下，鼠标移到屏幕最上沿会滑出一条标题栏；
// 网页级全屏（requestFullscreen）没有这个问题，只是浏览器规定必须先有一次点击 / 按键。所以：启动后第一次点击 / 按键，自动升级成网页级全屏，
// Esc 退出（回到窗口全屏，F11 才能退出窗口全屏）；Esc 退出后本次会话不再自动进入；右下角 ⛶ 按钮随时切换。设置页可关闭「自动全屏」。
const fsSupported = !!document.documentElement.requestFullscreen;
const isFs = () => !!document.fullscreenElement;
function enterFs() { if (fsSupported && !isFs()) document.documentElement.requestFullscreen({ navigationUI: 'hide' }).catch(() => { /* 某些嵌入环境不允许 */ }); }
function toggleFs() { if (isFs()) document.exitFullscreen(); else { sessionStorage.removeItem('fsExited'); enterFs(); } }
ctx.toggleFullscreen = toggleFs;
function autoFsOnce(e) {
  if (e.type === 'keydown' && (e.key === 'Escape' || e.key === 'F11')) return;
  removeEventListener('pointerdown', autoFsOnce, true); removeEventListener('keydown', autoFsOnce, true);
  if (prefs.get('autoFullscreen', true) && !sessionStorage.getItem('fsExited')) enterFs();
}
if (fsSupported) {
  addEventListener('pointerdown', autoFsOnce, true); addEventListener('keydown', autoFsOnce, true);
  let was = false;
  document.addEventListener('fullscreenchange', () => {
    if (was && !isFs()) sessionStorage.setItem('fsExited', '1');
    was = isFs();
    const b = $('#fs-btn'); if (b) b.title = isFs() ? '退出全屏（Esc）' : '全屏';
  });
}

// ---------- 桌面端可拖拽分栏（记忆左栏宽度，双击恢复默认 440px）----------
(function initSplitter() {
  const mainEl = $('#main');
  if (!mainEl) return;
  const setW = w => {
    const v = Math.max(320, Math.min(620, Math.round(w)));
    document.documentElement.style.setProperty('--list-w', v + 'px');
    prefs.set('listWidth', v);
  };
  const savedW = prefs.get('listWidth', 0);
  if (savedW >= 320 && savedW <= 620) document.documentElement.style.setProperty('--list-w', savedW + 'px');
  const bar = h('div', { class: 'col-resizer', title: '拖动调整左栏宽度（双击恢复默认）' });
  mainEl.append(bar);
  let drag = null;
  bar.addEventListener('pointerdown', e => {
    if (window.innerWidth <= 860) return;
    e.preventDefault();
    drag = { x0: e.clientX, w0: ctx.listEl.getBoundingClientRect().width };
    bar.classList.add('dragging');
    bar.setPointerCapture?.(e.pointerId);
  });
  bar.addEventListener('pointermove', e => { if (drag) setW(drag.w0 + e.clientX - drag.x0); });
  const stop = () => { if (!drag) return; drag = null; bar.classList.remove('dragging'); };
  bar.addEventListener('pointerup', stop);
  bar.addEventListener('pointercancel', stop);
  bar.addEventListener('dblclick', () => setW(440));
})();

// ---------- 启动 ----------
(async function boot() {
  mountIcons();
  const saved = prefs.get('market', 'CN');
  if (saved === 'US' || saved === 'CN' || saved === 'HK') {
    state.market = saved; setMarketFmt(saved);
    $$('.market-pop button[data-market]').forEach(x => x.classList.toggle('on', x.dataset.market === saved));
    syncMarketSwitch();
  }
  applyTheme(); applyColors();
  if (fsSupported) $('#fs-btn').addEventListener('click', toggleFs); else $('#fs-btn').hidden = true;
  $('#reload-btn').addEventListener('click', () => location.reload());
  const openAbout = () => import('./about.js').then(m => m.openAbout());
  $('.brand')?.addEventListener('click', openAbout);
  $('.brand')?.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openAbout(); } });
  $('#theme-btn').addEventListener('click', () => {
    const cur = document.documentElement.dataset.theme;
    prefs.set('theme', cur === 'dark' ? 'light' : 'dark'); applyTheme();
  });
  await ensureLogin();                                  // 没登录就停在登录页，登录成功才往下走（后端没启动时返回，下面 api.js 会提示离线）
  pwBar.hidden = !(state.user?.default_password && state.auth);
  try {
    const p = await api('/ping', { market: false, cache: false });
    _build = p.build || null;
    _demo = p.demo || {};
    checkUpdate();
    refreshDemoBadge();
  } catch { /* 后端未启动：api.js 已触发离线提示 */ }
  await ctx.reloadWatch();
  checkAlerts();
  if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1')) {
    navigator.serviceWorker.register('sw.js').catch(() => { /* 非 HTTPS 的局域网访问不允许注册，仅影响离线 / 安装 */ });
  }
  const bootEl = document.getElementById('boot');
  const fromSplash = document.documentElement.classList.contains('splash');
  if (fromSplash) history.replaceState(null, '', location.pathname + location.hash);   // 去掉 ?splash=1，刷新时不再显示
  try { await route(); } finally {
    if (fromSplash && bootEl) { setTimeout(() => { bootEl.classList.add('hide'); setTimeout(() => bootEl.remove(), 700); }, 150); }
    else bootEl?.remove();
  }
})();
