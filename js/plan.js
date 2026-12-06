// 个股「明天怎么操作」卡片：点开股票（详情页）时展示。数据来自后端 selection.operation_plan / open_plan，前端只展示。
import { put, state } from './api.js';
import { h, fmtPrice, fmtMoney, fmtPct, toast } from './util.js';

const money = v => (v == null ? '—' : fmtMoney(v));

/** s = 清单里这只股票（含 op / open_plan / take_profit / account）；onSaved = 填完资金后的刷新。 */
export function planCard(s, onSaved) {
  if (!s || !s.open_plan?.length) return null;
  const o = s.op, acct = s.account || {};
  const HK = state.market === 'HK', cur = HK ? '港元' : '元';
  const lotLine = HK ? h('div', { class: 'tiny muted mt-s' }, s.lot ? `每手 ${s.lot} 股，一手约 ${money(s.lot_cost)}（不含佣金和印花税）；股数已按整手向下取整。`
    : '每手股数没查到：股数是理论值，没有按整手取整，下单前请按券商里的每手股数向下取整。') : null;
  const head = o && o.planned_shares
    ? h('div', {}, h('b', {}, '计划：'), `明天开盘买 `, h('b', { class: 'num' }, `${o.planned_shares} 股`), `（约 ${money(o.planned_cost)}），`,
        '跌到 ', h('b', { class: 'num' }, fmtPrice(s.stop_price)), ' 止损，最多亏 ', h('b', { class: 'num' }, money(o.planned_loss)),
        o.capped_by_adv ? '（受成交额容量限制）' : '')
    : h('div', {}, h('b', {}, '计划：'), '明天开盘买，跌到 ', h('b', { class: 'num' }, fmtPrice(s.stop_price)), ' 止损',
        o ? h('span', { style: 'color:var(--danger)' }, `（按你的资金连一手都不够：${o.note || '止损距离太大'}）`) : '');
  const tp = s.take_profit && !HK ? h('div', {}, h('b', {}, '止盈：'), '买入后挂条件单，涨到 ', h('b', { class: 'num' }, fmtPrice(s.take_profit)),
    `（按参考价估算；实际 = 你的买入价 × ${(1 + s.take_profit_pct).toFixed(2)}）全部卖出；没涨到就按「持仓」页每天更新的移动止损走`) : null;
  const rows = s.open_plan.map(r => h('tr', { class: r.shares === 0 ? 'no' : '' },
    h('td', { class: 'c-case', style: 'white-space:nowrap' }, r.case), h('td', { class: 'num c-open', style: 'white-space:nowrap' }, r.open),
    h('td', { class: 'c-act' }, r.action),
    h('td', { class: 'num r c-n', 'data-label': '买 ' }, r.shares == null ? '—' : r.shares ? `${r.shares} 股` : '不买'),
    h('td', { class: 'num r c-cost', 'data-label': '约花 ' }, r.shares ? money(r.cost) : '—'),
    h('td', { class: 'num r c-loss', 'data-label': '最多亏 ' }, r.shares ? money(r.max_loss) : '—')));
  let eq = '';
  const acctBox = o ? h('div', { class: 'tiny muted mt-s' }, `按账户资金 ${money(acct.equity)}、每笔最多亏 ${fmtPct(acct.risk_per_trade, 2, false)}（${money((acct.equity || 0) * (acct.risk_per_trade || 0))}）计算。`, HK ? null : h('a', { href: '#/portfolio' }, '修改'))
    : h('div', { class: 'alert info small mt-s' }, h('b', {}, '填账户资金，表里就会出现具体股数：'),
        h('input', { type: 'number', min: 1000, step: 1000, placeholder: HK ? '例如 1000000' : '例如 100000', style: 'width:130px;margin:0 6px', oninput: e => { eq = e.target.value; } }), cur + ' ',
        h('button', { class: 'btn sm primary', onclick: async () => {
          const v = +eq; if (!(v >= 1000)) { toast(`请输入资金（${cur}），至少 1000`, 'bad'); return; }
          try { await put('/account', { equity: v, cash: v, risk_per_trade: acct.risk_per_trade ?? 0.0075 }); toast('已保存', 'ok'); onSaved?.(); } catch (e) { toast(e.message, 'bad'); }
        } }, '保存并计算'), h('span', { class: 'tiny muted' }, HK ? ' 每笔最多亏 = 资金 × 0.75%（100 万 = 7,500 港元）' : ' 每笔最多亏 = 资金 × 0.75%（10 万 = 750 元）'));
  const refPx = s.entry_ref ?? s.close;
  const stopPx = s.stop_price;
  const calcOut = h('span', { class: 'small num' }, '填入 9:25 实际开盘价，立即算出精确股数与盈亏比');
  function calcLive(raw) {
    const px = +raw;
    if (!raw || !(px > 0) || !stopPx) { calcOut.className = 'small num muted'; calcOut.textContent = '填入 9:25 实际开盘价，立即算出精确股数与盈亏比'; return; }
    const gap = refPx ? (px / refPx - 1) : 0;
    if (px <= stopPx) {
      calcOut.className = 'small num'; calcOut.style.color = 'var(--danger)';
      calcOut.textContent = `低开 ${fmtPct(gap, 1)}，已低于止损价 ${fmtPrice(stopPx)} → 放弃不买`; return;
    }
    const dist = (px - stopPx) / px;
    const tpPct = s.take_profit_pct || 0;
    const rr = tpPct > 0 ? (px * tpPct) / (px - stopPx) : null;
    if (!o || !o.risk_budget) {
      calcOut.style.color = ''; calcOut.className = 'small num';
      calcOut.textContent = `较昨收 ${fmtPct(gap, 1)} · 止损距离 ${(dist * 100).toFixed(1)}%` + (rr ? ` · 止盈 ${fmtPrice(px * (1 + tpPct))}（盈亏比 ${rr.toFixed(2)}:1）` : '');
      return;
    }
    const lot = HK ? (s.lot || 1) : state.market === 'US' ? 1 : /^sh\.688|^688/.test(s.symbol || '') ? 200 : 100;
    const rawSh = Math.floor(o.risk_budget / (px - stopPx));
    const rounded = lot === 1 ? rawSh : lot === 200 ? (rawSh >= 200 ? rawSh : 0) : Math.floor(rawSh / lot) * lot;
    const sh = Math.min(o.planned_shares || rounded, rounded);
    if (sh < lot) {
      calcOut.className = 'small num'; calcOut.style.color = 'var(--danger)';
      calcOut.textContent = `高开 ${fmtPct(gap, 1)}，止损距离 ${(dist * 100).toFixed(1)}%，连一手风险都超预算 → 放弃不买`;
      return;
    }
    calcOut.style.color = 'var(--accent)'; calcOut.className = 'small num';
    const cost = sh * px, loss = sh * (px - stopPx);
    calcOut.textContent = `较昨收 ${fmtPct(gap, 1)} → 应买 ${sh} 股（约 ${money(cost)}）· 止损距 ${(dist * 100).toFixed(1)}% · 最多亏 ${money(loss)}` + (rr ? ` · 盈亏比 ${rr.toFixed(2)}:1` : '');
  }
  const liveCalc = h('div', { class: 'live-calc mt-s' },
    h('b', { class: 'small' }, '9:25 竞价算仓'),
    h('input', { type: 'number', step: 'any', placeholder: refPx ? `如 ${fmtPrice(refPx)}` : '输入开盘价', style: 'width:116px', oninput: e => calcLive(e.target.value) }),
    calcOut);

  return h('div', { class: 'card plan-card mt' },
    h('div', { class: 'card-title' }, h('h3', {}, `明天怎么操作（${s.scan_date || '最新清单'} 收盘生成）`), h('span', { class: 'hint' }, `参考价 ${fmtPrice(s.entry_ref ?? s.close)}（信号日收盘）`)),
    h('div', { class: 'op-line' }, head, tp), acctBox, lotLine, liveCalc,
    h('div', { class: 'tbl-wrap mt-s' }, h('table', { class: 'mini plan' },
      h('thead', {}, h('tr', {}, ['明天开盘', '开盘价', '怎么做', '买多少', '约花', '碰到止损最多亏'].map((t, i) => h('th', { class: i >= 3 ? 'r' : '' }, t)))),
      h('tbody', {}, rows))),
    h('p', { class: 'tiny muted mt-s' }, (HK ? '规则和 A 股 / 美股一样：高开只少买不多买，保证碰到止损时亏的钱不超过计划；低开不加仓；开盘就在止损价下方不买（港股没有涨停）。港股没做过回测，这套规则没有在港股上验证过。买入后在券商挂条件单「价格 ≤ 止损价 卖出」，价格已按港交所价位取整。' : '规则与回测一致：高开只少买不多买，保证碰到止损时亏的钱不超过计划；低开不加仓；开盘就在止损价下方或涨停开盘都不买。买入后在券商挂两张条件单：「价格 ≤ 止损价 卖出」和「价格 ≥ 止盈价 卖出」。')));
}
