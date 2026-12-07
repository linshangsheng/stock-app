// 市场温度 + 宽基指数 / ETF 择时（选股页摘要、行情页完整版共用）。数据全部来自 /api/market/view，前端不做计算。
// 「温度」= 全A站上 20 日线的股票比例：A 股市场级信号是逆向的——冰点之后历史上涨概率最高，过热之后最低（见后端 market_view.py）。
import { get, state } from './api.js';
import { h, clear, fmtPct, fmtNum, dirClass, evBadge } from './util.js';
import { prefs } from './db.js';
import { lineChart, themeColors } from './chart.js';

export const ZONE_NAMES = ['冰点', '偏冷', '中性', '偏热', '过热'];

export async function loadMarketView() {
  return get('/market/view', {}, { cache: false, timeout: 120000 });
}

const pct0 = v => (v == null ? '—' : fmtPct(v, 0, false));
const money = v => (v == null ? '—' : '¥' + Math.round(v).toLocaleString('zh-CN'));

/** 温度计：5 段色带 + 当前位置标记。 */
export function gauge(b20, cuts) {
  const edges = [0, ...cuts, 1];
  return h('div', { class: 'gauge', title: `全A站上 20 日线比例 ${pct0(b20)}` },
    ...edges.slice(0, -1).map((e, i) => h('i', { class: 'z' + i, style: `width:${(edges[i + 1] - e) * 100}%` })),
    b20 != null ? h('b', { style: `left:${Math.min(99.5, Math.max(0.5, b20 * 100))}%` }) : null);
}

export function zonePill(z, name) {
  return h('span', { class: 'zone-pill z' + z }, name);
}

/** 某个指数「明天」的情景：开盘跳空不改变信号；明天收盘到多少会触发买 / 卖；盘中跌破先不卖。 */
export function tomorrowTable(i) {
  const t = i.next_open?.tomorrow || [];
  if (!t.length) return null;
  return h('div', { class: 'tmr-box' },
    h('table', { class: 'mini' }, h('thead', {}, h('tr', {}, h('th', {}, '时间'), h('th', {}, '如果'), h('th', {}, '那么'))),
      h('tbody', {}, t.map(r => h('tr', {}, h('td', { style: 'white-space:nowrap' }, r.when), h('td', { class: 'num' }, r.level), h('td', {}, r.then))))),
    h('div', { class: 'tiny muted' }, `点位都是指数点位；对应 ETF 按「较今收」的百分比换算。近两年开盘跳空中位数 ${fmtPct(i.next_open.gap_median, 2, false)}。`));
}

/** 已经进入「分批建仓区」或触发「估值 + 温度共振」的指数。给「明天要做什么」卡用。 */
export function valuationActs(d) {
  if (!d || d.status !== 'ok') return [];
  return valRows(d).filter(i => i.valuation.in_zone || i.valuation.resonance?.active).map(i => {
    const v = i.valuation;
    if (v.in_zone) return `${i.name} 累计 ${v.batches_now}/${v.batches_total} 批（市盈率 ${fmtNum(v.pe, 1)}，距${v.window_text || '近 10 年'}最低 ${fmtPct(v.gap, 1)}）`;
    return `${i.name} ${v.resonance.label}（${v.composite_label}，温度 ${pct0(v.resonance.b20)}）`;
  });
}

/** 估值表的行：每个有估值的宽基指数 + 只有估值的指数（A 股页面里的港股：恒生指数 / 国企指数 / 恒生科技）。 */
function valRows(d) {
  return [...(d?.indices || []).filter(i => i.valuation).map(i => ({ name: i.name, etf: i.etf, valuation: i.valuation })),
    ...(d?.valuation?.extra || []).map(x => ({ name: x.name, etf: x.etf, valuation: x, hk: true }))];
}

/** 指数估值与分批建仓参考（支持复合低估锚、股息利差、近 1 年隐含盈利增速与估值+温度共振）。compact = 选股页窄栏精简版。 */
export function valuationBlock(d, { compact = false, standalone = false } = {}) {
  const items = valRows(d);
  if (!items.length) return null;
  const rule = d.valuation?.rule || {}, total = rule.batches_total || 5, enter = rule.enter_gap ?? 0.1;
  const bond = d.valuation?.bond || null;
  const BK = 'valBudget';
  let budget = prefs.get(BK, '');
  const hot = items.filter(i => i.valuation.in_zone);
  const resHot = items.filter(i => !i.valuation.in_zone && i.valuation.resonance?.active);
  const compOnly = items.filter(i => !i.valuation.in_zone && !i.valuation.resonance?.active && i.valuation.composite_low);
  const summary = hot.length
    ? h('div', { class: 'act-b' }, h('b', {}, `${hot.map(i => i.name).join('、')} 进入分批建仓区`), `（市盈率离近 10 年最低不超过 ${fmtPct(enter, 0, false)}）。分 ${total} 批，每批 ${fmtPct(1 / total, 0, false)}，批与批之间至少隔 ${rule.min_days || 10} 个交易日。`)
    : resHot.length
      ? h('div', { class: 'act-b' }, h('b', {}, `${resHot.map(i => i.name).join('、')} 触发「估值 + 温度共振」`), `（估值处于低位且全市场温度 ${pct0(resHot[0].valuation.resonance.b20)} 偏冷）。本机 10 年实测该共振区间半年胜率约 69%，适合左侧分批布局（左侧 60%、右侧站回均线补 40%）。`)
      : compOnly.length
        ? h('div', { class: 'small muted' }, `${compOnly.map(i => `${i.name}（${i.valuation.composite_label}）`).join('、')}估值已偏低，但尚未到 10 年 PE 极值且当前温度不冷，可小额定投或等待温度回落至 25% 以下分批加仓。`)
        : h('div', { class: 'small muted' }, `现在没有指数进入分批建仓区（要市盈率降到离近 10 年最低 ${fmtPct(enter, 0, false)} 以内，或触发「复合低估 + 市场温度 < 25%」共振）。平时这一栏不用做任何事。`);
  const sgn = v => (v == null ? '—' : (v > 0 ? '+' : '') + (v * 100).toFixed(1) + '%');
  const detail = (i) => {
    const v = i.valuation, box = h('div', { class: 'small', style: 'line-height:1.7' });
    const paint = () => {
      const each = +budget > 0 ? +budget / v.batches_total : 0;
      const rs = v.resonance;
      clear(box).append(h('div', {}, v.advice),
        v.composite_note ? h('div', { class: 'tiny mt-s' }, h('b', {}, `复合低估诊断（${v.style_name || '宽基'} · ${v.composite_label}）：`), v.composite_note,
          v.div_spread != null ? `（股息率 ${fmtPct(v.dividend_yield, 2, false)} − 国债 ${fmtNum(v.bond_yield, 2)}% = ${v.div_spread >= 0 ? '+' : ''}${fmtNum(v.div_spread, 2)}%）` : '') : null,
        v.eps_yoy != null ? h('div', { class: 'tiny mt-s' }, h('b', {}, '近 1 年隐含盈利增速：'),
          h('span', { class: 'num ' + dirClass(v.eps_yoy), style: 'font-weight:600' }, fmtPct(v.eps_yoy, 1)),
          v.eps_note ? `（${v.eps_note}；由指数点位 ÷ 市盈率反推）` : '') : null,
        rs?.reason ? h('div', { class: 'tiny mt-s' }, h('b', {}, `估值 + 温度共振${rs.label ? '（' + rs.label + '）' : ''}：`), rs.reason) : null,
        h('div', { class: 'tiny muted mt-s' }, `${v.window_text || '近 10 年'}：最低 ${fmtNum(v.low, 2)}（${v.low_date}）· 中位 ${fmtNum(v.median, 2)} · 最高 ${fmtNum(v.high, 2)}（${v.high_date}）；建仓区上沿 ${fmtNum(v.enter_price, 2)}。`),
        v.spread != null ? h('div', { class: 'tiny mt-s' }, h('b', {}, '股债利差：'), `盈利收益率 ${fmtNum(v.ey, 2)}% − ${bond?.name || '10 年期国债'} ${fmtNum(v.bond_yield, 2)}% = `, h('b', {}, `${fmtNum(v.spread, 2)}%`),
          v.spread_pct != null ? `（近 10 年分位 ${pct0(v.spread_pct)}，中位 ${fmtNum(v.spread_median, 2)}%，${v.spread_label}）。` : '。') : null,
        h('div', { class: 'tiny muted' }, `PE 历史分位 ${pct0(v.pct)}${v.pb_pct != null ? ` · PB 分位 ${pct0(v.pb_pct)}` : ''}${v.dividend_yield != null ? ` · 股息率 ${fmtPct(v.dividend_yield, 2, false)}` : ''}；数据截至 ${v.asof}。`),
        each ? h('div', { class: 'tiny mt-s' }, `按预算 ${money(+budget)}：每批约 ${money(each)}；PE 极值档位累计 ${v.batches_now} 批 = ${money(each * v.batches_now)}（共振建仓建议左侧最多 3 批 = ${money(each * 3)}，右侧站回均线再补 2 批）。`) : null);
    };
    paint();
    return { el: box, paint };
  };
  const painters = [];
  const rows = items.flatMap(i => {
    const v = i.valuation, dt = detail(i); painters.push(dt.paint);
    const sub = h('tr', { class: 'tmr', hidden: true }, h('td', { colspan: compact ? 6 : 8 }, dt.el));
    const rs = v.resonance;
    const tag = v.in_zone
      ? [h('span', { class: 'badge ok' }, `分批 ${v.batches_now}/${v.batches_total} 批`), rs?.active ? h('div', { class: 'tiny', style: 'color:var(--green)' }, rs.label) : null]
      : rs?.active
        ? [h('span', { class: 'badge ' + (rs.level === 'strong' ? 'ok' : 'accent'), title: rs.reason }, rs.label), h('div', { class: 'tiny muted' }, v.composite_label)]
        : v.composite_low
          ? [h('span', { class: 'badge warn', title: v.composite_note }, v.composite_label), rs?.label ? h('div', { class: 'tiny muted' }, rs.label) : null]
          : h('span', { class: 'muted small' }, v.composite_label === '偏贵' ? '偏贵' : '还没到');
    const divSub = v.style_key === 'value' && v.div_spread != null
      ? h('div', { class: 'tiny', style: 'white-space:nowrap;color:' + (v.div_spread >= 1.2 ? 'var(--green)' : 'var(--muted)'), title: `大盘红利安全垫：股息率 ${fmtPct(v.dividend_yield, 2, false)} − 国债 ${fmtNum(v.bond_yield, 2)}%` }, `股息${v.div_spread >= 0 ? '+' : ''}${fmtNum(v.div_spread, 1)}%`)
      : (v.spread_label ? h('div', { class: 'tiny', style: 'white-space:nowrap;color:' + (v.spread_label === '股票相对便宜' ? 'var(--green)' : v.spread_label === '股票相对偏贵' ? 'var(--warn)' : 'var(--muted)') }, v.spread_label.replace('股票相对', '')) : null);
    const pctCell = h('td', { class: 'num r', style: 'white-space:nowrap', title: v.style_key === 'small' ? '中小盘以 PB 分位为主、PE 为辅（盈利波动大）' : '近 10 年历史分位（0% = 最便宜）' },
      h('div', { style: v.style_key === 'small' ? 'color:var(--muted)' : '' }, `PE ${pct0(v.pct)}`),
      v.pb_pct != null ? h('div', { class: 'tiny', style: v.style_key === 'small' ? 'font-weight:700;color:' + (v.pb_pct <= 0.2 ? 'var(--green)' : 'var(--text)') : 'color:var(--muted)' }, `PB ${pct0(v.pb_pct)}`) : null);
    const epsCell = h('td', { class: 'num r', style: 'white-space:nowrap', title: v.eps_note || '近 1 年隐含盈利增速（由指数点位 ÷ PE 反推）' },
      v.eps_yoy != null ? h('span', { class: dirClass(v.eps_yoy) }, fmtPct(v.eps_yoy, 1)) : h('span', { class: 'muted' }, '—'));
    return [h('tr', { style: 'cursor:pointer', title: '点开看复合低估诊断、盈利增速与共振分批建议', onclick: () => { sub.hidden = !sub.hidden; } },
      h('td', {}, h('span', { class: 'muted' }, '▸ '), h('b', {}, i.name), h('div', { class: 'tiny faint' }, (i.hk ? '港股 · ' : (v.style_name ? v.style_name + ' · ' : '')) + (i.etf || '').split(' ')[0])),
      h('td', { class: 'num r' }, fmtNum(v.pe, 1)),
      h('td', { class: 'num r', title: `${v.window_text || '近 10 年'}最低，出现在 ${v.low_date}` }, fmtNum(v.low, 1), v.span_years < 9.4 ? h('span', { class: 'tiny', style: 'color:var(--warn)', title: `这个指数只有约 ${v.span_years} 年的数据（${v.since} 起），不是 10 年` }, '*') : null),
      h('td', { class: 'num r', style: v.in_zone ? 'font-weight:700' : '' }, sgn(v.gap)),
      h('td', { class: 'num r', style: 'white-space:nowrap', title: v.spread != null ? `盈利收益率 ${fmtNum(v.ey, 2)}% − ${bond?.name || '国债'} ${fmtNum(v.bond_yield, 2)}%；${v.spread_label ? '近 10 年分位 ' + pct0(v.spread_pct) + '，' + v.spread_label : ''}` : '暂无国债数据' },
        v.spread != null ? [fmtNum(v.spread, 1) + '%', divSub] : '—'),
      ...(compact ? [] : [pctCell, epsCell]),
      h('td', { style: 'white-space:nowrap' }, tag)), sub];
  });
  const budgetIn = h('input', { type: 'number', min: 0, step: 1000, value: budget, style: 'width:110px', oninput: e => { budget = e.target.value; prefs.set(BK, budget); painters.forEach(f => f()); } });
  const tiers = (rule.tiers || []).map(t => `距最低 ≤ ${fmtPct(t.gap, 1, false)} → 累计 ${t.batches} 批`);
  const how = h('details', { class: 'mt-s' }, h('summary', {}, '怎么看四维估值与分批节奏？'),
    h('div', { class: 'small', style: 'margin:6px 0;line-height:1.7' },
      h('b', {}, '① 按指数属性选对主锚：'), '大盘价值（上证50/沪深300）重点看「股息率 − 10 年国债收益率」现金流安全垫；中小盘（中证500/1000）盈利波动大，重点看 PB 市净率分位（防止盈利低谷撑高 PE 错失底部）；成长（创业板/纳指）要求 PE 与 PB 双低。',
      h('br'), h('b', {}, '② 估值 + 温度共振（本机 10 年实证）：'), '单看估值分位容易买在阴跌半山腰（半年胜率约 55%）；叠加全市场温度偏冷（b20 < 25%）后，半年胜率提升至约 69%、一年均涨 17%~18%。',
      h('br'), h('b', {}, '③ 近 1 年隐含盈利：'), '用指数点位 ÷ 市盈率反推成分股盈利同比，帮你分辨「低 PE 是真便宜还是盈利顶点」以及「高 PE 是贵还是盈利低谷」。',
      h('br'), h('b', {}, `④ 分 ${total} 批与左 6 右 4 节奏：`), tiers.join('；'), `。每批至少隔 ${rule.min_days || 10} 个交易日；建议左侧低估/共振最多买 3 批（60%），留 2 批（40%）等指数站回均线右侧确认后再补。`,
      h('br'), h('b', {}, '提醒：'), d.valuation?.note),
    h('div', { class: 'row mt-s', style: 'gap:6px;flex-wrap:wrap' }, '这个指数你打算一共投入多少钱（元，可不填）：', budgetIn));
  return h('div', { class: 'card mt-s', style: (hot.length || resHot.length) ? 'border-left:3px solid var(--warn)' : '' },
    h('div', { class: 'row between' }, h('b', {}, '指数估值 · 四维低点布局参考'),
      evBadge('中', '本机 2019~2025 滚动实测：PE 距低点 ≤10% 一年胜率 82%（但仅 4 指数触发）；复合低估 + 市场温度 <25% 覆盖全部 5 宽基，半年胜率 69%、一年均涨 17%~18%。分批节奏仍以纪律控风险为主。')),
    h('div', { class: 'mt-s' }, summary),
    bond ? h('div', { class: 'tiny muted mt-s' }, `${bond.name} ${fmtNum(bond.yield, 2)}%（${bond.asof}）`, bond.chg_1y != null ? `，比一年前${bond.chg_1y >= 0 ? '高' : '低'} ${fmtNum(Math.abs(bond.chg_1y), 2)} 个百分点` : '', bond.note ? '。' + bond.note : '') : null,
    h('div', { class: 'tbl-wrap mt-s' }, h('table', { class: 'mini' },
      h('thead', {}, h('tr', {}, h('th', {}, '指数（点开）'), h('th', { class: 'r', title: '成分股整体滚动市盈率' }, '市盈率'),
        h('th', { class: 'r', title: '近 10 年最低（每周一个点）' }, '10年最低'),
        h('th', { class: 'r', title: '现在比近 10 年最低高出多少；≤ 10% 进入建仓区' }, '距最低'),
        h('th', { class: 'r', title: '股债利差 = 盈利收益率 − 国债收益率；大盘价值下方附注「股息率 − 国债收益率」' }, '股债/股息'),
        ...(compact ? [] : [
          h('th', { class: 'r', title: 'PE 与 PB 在近 10 年的历史分位（中小盘加粗 PB 分位）' }, 'PE/PB分位'),
          h('th', { class: 'r', title: '近 1 年隐含盈利增速（由指数点位 ÷ 市盈率反推）' }, '1年盈利'),
        ]),
        h('th', {}, '建议'))), h('tbody', {}, rows))),
    how,
    h('div', { class: 'tiny faint mt-s' }, `数据：蛋卷基金指数估值（第三方）${d.valuation?.refreshed_at ? '，' + d.valuation.refreshed_at.replace('T', ' ').slice(5, 16) + ' 更新' : ''}${d.valuation?.stale ? '（已超过半天没更新，后台正在刷新）' : ''}`));
}

/** 迷你触发距离进度条：越接近触发位越满；距触发 ≤ 2% 用警示色提醒。 */
function distBar(dist, holding) {
  if (dist == null || Number.isNaN(dist)) return null;
  const gap = Math.abs(dist);
  const pct = Math.max(8, Math.min(100, Math.round((1 - Math.min(gap, 0.15) / 0.15) * 100)));
  const cls = holding ? (gap <= 0.02 ? 'near' : 'hold') : (gap <= 0.025 ? 'near' : '');
  return h('div', { class: 'dist-bar ' + cls, title: holding ? `距离场线还有 ${(gap * 100).toFixed(1)}%` : `距买入线还需 ${(gap * 100).toFixed(1)}%` },
    h('span', { class: 'track' }, h('i', { style: `width:${pct}%` })),
    h('span', { class: 'tiny muted num' }, fmtPct(dist, 1)));
}

/** 选股页顶部摘要：温度 + 每个宽基的规则仓位与下一步价位。 */
export function marketBrief(d) {
  if (!d || d.status !== 'ok') {
    return h('div', { class: 'mkt-brief' }, h('span', { class: 'hint' }, d?.message || '市场温度暂不可用'));
  }
  const t = d.thermometer;
  const rows = d.indices.flatMap(i => {
    const next = i.trend.holding ? `跌破 ${fmtNum(i.trend.exit_level, 0)} 卖` : (i.trend.rank_ok === false ? `进前 ${i.trend.top_k} 且站上 ${fmtNum(i.trend.buy_level, 0)}` : `站上 ${fmtNum(i.trend.buy_level, 0)} 买`);
    const dist = i.trend.holding ? i.trend.dist_exit : i.trend.dist_buy;
    const sub = h('tr', { class: 'tmr', hidden: true }, h('td', { colspan: 5 }, tomorrowTable(i)));
    const momTip = i.trend.mom_mode === 'slope_r2' ? '趋势质量(斜率×R²)' : i.trend.mom_mode === 'risk_adj' ? '风险调整动量' : '涨幅';
    const keepNote = i.trend.keep_k && i.trend.keep_k > i.trend.top_k ? `，已持有掉出前 ${i.trend.keep_k} 才卖` : '';
    return [h('tr', { style: 'cursor:pointer', title: '点开看明天的情景（高开 / 低开 / 收盘到多少会触发买卖）', onclick: () => { sub.hidden = !sub.hidden; } },
      h('td', {}, h('span', { class: 'muted' }, '▸ '), h('b', {}, i.name),
        i.trend.rank ? h('span', { class: 'rank-badge' + (i.trend.rank_ok ? ' ok' : ''), title: `近 20 日${momTip}第 ${i.trend.rank} 名；进前 ${i.trend.top_k} 可买${keepNote}` }, '#' + i.trend.rank) : null,
        h('div', { class: 'tiny faint' }, (i.etf || '').split(' ')[0])),
      h('td', { class: 'num r ' + dirClass(i.chg_1d) }, fmtPct(i.chg_1d, 1)),
      h('td', { class: 'r' }, h('span', { class: 'badge ' + (i.position >= 1 ? 'ok' : i.position > 0 ? 'accent' : '') }, fmtPct(i.position, 0, false)),
        i.hold_amount != null ? h('div', { class: 'tiny muted num' }, money(i.hold_amount)) : null),
      h('td', { class: 'small', dataset: { label: '趋势仓下一步' } }, h('div', {}, next), distBar(dist, i.trend.holding)),
      h('td', { class: 'small' + (i.next_open?.actions?.length ? '' : ' muted'), dataset: { label: '明天开盘' } }, i.next_open?.actions?.length ? i.next_open.actions.join('；') : '不操作')), sub];
  });
  const al = d.allocation;
  const allocLine = al ? h('div', { class: 'tiny mt-s' }, h('b', {}, '资金方案：'),
    `总资金 ${money(al.equity)} → 宽基 ETF ${money(al.etf_amount)}（${d.indices.length} 个指数各 ${money(al.per_index)}：趋势仓 ${money(al.trend_amount)} + 抄底仓 ${money(al.washout_amount)}）；`,
    al.factor_amount ? `低风险组合 ${money(al.factor_amount)}（${al.factor_n} 只）；` : '',
    al.stock_amount ? `个股波段 ${money(al.stock_amount)}（最多同时 ${al.stock_max_positions} 只，每笔最多亏 ${money(al.equity * al.stock_risk_per_trade)}）` : '个股波段不分钱（只观察）') : null;
  return h('div', { class: 'mkt-brief' },
    h('div', { class: 'row between' },
      h('div', { class: 'row', style: 'gap:8px' }, h('span', { class: 'k' }, '市场温度'), zonePill(t.zone, t.zone_name),
        h('span', { class: 'num small', title: '全A站上 20 日线的股票比例' }, pct0(t.b20))),
      h('a', { href: '#/market', class: 'small' }, '指数买入位 / 止损位 →')),
    gauge(t.b20, t.cuts),
    h('div', { class: 'tiny muted mt-s' }, t.hint),
    allocLine,
    h('div', { class: 'tbl-wrap mt-s' }, h('table', { class: 'mini etf-tbl' }, h('thead', {}, h('tr', {}, h('th', { title: '#名次 = 近 20 日涨幅强弱；趋势仓只做前 2 名。点指数名展开明天的情景' }, '宽基 / ETF（点开）'), h('th', { class: 'r' }, '今日'), h('th', { class: 'r' }, '规则仓位'), h('th', {}, '趋势仓下一步'),
      h('th', { title: '指数规则只看收盘：明天高开还是低开都不改变信号' }, '明天开盘'))),
      h('tbody', {}, rows))),
    valuationBlock(d, { compact: true }));
}

/** 行情页完整版。返回 { el, init, destroy }：el 挂进页面后再调用 init() 画图（图表需要容器宽度）。 */
export function marketFull(d) {
  const charts = [], inits = [];
  const api = { el: null, init() { for (const f of inits.splice(0)) charts.push(f()); }, destroy() { for (const c of charts.splice(0)) c?.destroy?.(); } };
  if (!d || d.status !== 'ok') {
    api.el = h('div', { class: 'card' }, h('div', { class: 'empty' }, d?.status === 'computing' ? h('span', { class: 'spinner' }) : null, ' ', d?.message || '市场温度暂不可用'));
    return api;
  }
  const t = d.thermometer, rule = d.rule;
  const out = h('div', {});

  // ① 温度
  const kv = (k, v, tip, cls = '') => h('div', { class: 'kv', title: tip || '' }, h('span', { class: 'k' }, k), h('span', { class: 'v num ' + cls }, v));
  const hist = h('div', { class: 'mt', style: 'height:150px' });
  out.append(h('div', { class: 'card' },
    h('div', { class: 'card-title' }, h('h3', {}, '市场温度（全A情绪）'), h('span', { class: 'hint' }, `截至 ${t.date} · 统计 ${t.pool} 只`)),
    h('div', { class: 'row', style: 'gap:14px;align-items:flex-end' },
      h('div', {}, h('div', { class: 'tiny muted' }, '全A站上 20 日线的比例'), h('div', { class: 'big-num' }, pct0(t.b20))),
      h('div', { style: 'flex:1;min-width:200px' }, h('div', { class: 'row between tiny muted' }, ...ZONE_NAMES.map(n => h('span', {}, n))), gauge(t.b20, t.cuts)),
      zonePill(t.zone, t.zone_name)),
    h('div', { class: 'alert info mt' }, h('b', {}, t.hint), h('div', { class: 'small mt-s' }, t.evidence_line)),
    h('div', { class: 'grid c4 mt' },
      kv('站上 60 日线', pct0(t.b60), '中期宽度'), kv('站上 200 日线', pct0(t.b200), '长期宽度'),
      kv('近 10 日上涨家数占比', pct0(t.adv_ratio_10d)), kv('新高 − 新低（250 日）', `${t.new_highs} − ${t.new_lows}`, '创一年新高的股票数减去创一年新低的股票数'),
      kv('全A等权 20 日', fmtPct(t.ew_ret_20d, 1), '所有股票等权平均的涨跌', dirClass(t.ew_ret_20d)), kv('距一年高点', fmtPct(t.ew_dd_250d, 1), '全A等权指数的回撤'),
      kv('成交额（5 日 / 60 日均）', t.amount_ratio == null ? '—' : fmtNum(t.amount_ratio, 2) + ' 倍', '大于 1 = 放量，小于 1 = 缩量'), kv('今日涨 / 跌家数', `${t.up} / ${t.down}`)),
    h('div', { class: 'tiny muted mt' }, '近一年温度走势（虚线为冰点 / 过热分界）'), hist));
  inits.push(() => {
    const c = themeColors();
    const data = t.history.filter(x => x.b20 != null).map(x => ({ time: x.date, value: Math.round(x.b20 * 1000) / 10 }));
    const ch = lineChart(hist, [{ name: '站上20日线 %', color: c.accent || '#2457d6', data }], { height: 150 });
    const s = ch.chart.addLineSeries({ color: 'rgba(0,0,0,0)', lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    s.setData(data);
    for (const [v, col, tl] of [[t.cuts[0], '#2f7ed8', '冰点'], [t.cuts[3], '#E24B4A', '过热']]) s.createPriceLine({ price: v * 100, color: col, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: tl });
    return ch;
  });

  // ② 宽基指数 / ETF：规则仓位、买入位、止损位
  const tw = rule.trend, ww = rule.washout;
  const momName = tw.mom_mode === 'slope_r2' ? '趋势质量（回归斜率×R²）' : tw.mom_mode === 'risk_adj' ? '风险调整动量' : '涨幅';
  const keepK = Math.max(tw.top_k || 0, tw.rank_buffer || 0);
  out.append(h('div', { class: 'card mt' },
    h('div', { class: 'card-title' }, h('h3', {}, '宽基指数 / ETF：规则买入位与止损位'), h('span', { class: 'hint' }, '点位为指数点位；ETF 价格按百分比换算')),
    d.allocation ? h('div', { class: 'small muted' }, h('b', { style: 'color:var(--text)' }, '资金分配：'), `宽基 ETF 共 ${money(d.allocation.etf_amount)}（每个指数 ${money(d.allocation.per_index)}：趋势仓 ${money(d.allocation.trend_amount)} + 抄底仓 ${money(d.allocation.washout_amount)}）`,
      d.allocation.factor_amount ? ` · 低风险组合 ${money(d.allocation.factor_amount)}（${d.allocation.factor_n} 只）` : '',
      d.allocation.stock_amount ? ` · 个股波段 ${money(d.allocation.stock_amount)}` : ' · 个股波段只观察') : null,
    h('details', { class: 'rule-fold mt-s' },
      h('summary', {}, `规则说明：趋势仓 ${fmtPct(tw.weight, 0, false)}（MA${tw.ma}±${(tw.band * 100).toFixed(0)}%${tw.top_k ? ` · 进前${tw.top_k}/出前${keepK}` : ''}）+ 抄底仓 ${fmtPct(ww.weight, 0, false)}（宽度 < ${pct0(ww.enter_below)}）· 点开看细则与跳空处理`),
      h('div', { class: 'small mt-s', style: 'line-height:1.7' },
        `① 趋势仓（${fmtPct(tw.weight, 0, false)}）：收盘站上 MA${tw.ma}×${(1 + tw.band).toFixed(2)} 第二天开盘买；收盘跌破 MA${tw.ma}×${(1 - tw.band).toFixed(2)} 第二天开盘卖。`,
        tw.top_k ? h('span', {}, `（按近 ${tw.mom_days || 20} 日${momName}排序，排前 ${tw.top_k} 才开仓，掉出前 ${keepK} 才卖出——减少临界换手并压低回撤）`) : null,
        h('br'), `② 抄底仓（${fmtPct(ww.weight, 0, false)}）：全A站上 20 日线比例跌破 ${pct0(ww.enter_below)}（恐慌）第二天开盘买；收盘跌破「信号日收盘 − ${ww.stop_atr_k}×ATR${ww.atr_n}」止损；比例回到 ${pct0(ww.exit_above)} 以上止盈，最多持有 ${ww.max_hold_days} 个交易日。`,
        h('br'), `③ 短期止盈：趋势仓离场位随均线上移即移动止盈；抄底仓表格提供 +5% / +10% 参考止盈位（回测中固定止盈反而少赚，不进规则）。`,
        h('br'), h('b', {}, '④ 高开 / 低开怎么办：'), '指数规则所有判断都在收盘时做；今天收盘出信号，明天开盘按市价执行，不论高开低开；盘中跌破止损位先不卖，等收盘确认。规则输出，不构成投资建议。')),
    d.portfolio?.oos ? h('div', { class: 'alert ok mt-s small' }, h('b', {}, `${d.portfolio.n} 个宽基等分资金的组合（规则要整体看）：`),
      `样本外 ${d.portfolio.oos.rule.from} ~ ${d.portfolio.oos.rule.to}：规则 年化 ${fmtPct(d.portfolio.oos.rule.cagr, 1)}、最大回撤 ${fmtPct(d.portfolio.oos.rule.mdd, 1)}、Sharpe ${d.portfolio.oos.rule.sharpe}；`,
      `一直持有 ${fmtPct(d.portfolio.oos.hold.cagr, 1)}、${fmtPct(d.portfolio.oos.hold.mdd, 1)}、${d.portfolio.oos.hold.sharpe}。单个指数的成绩受轮动影响，参考意义有限。`) : null,
    d.portfolio?.health ? healthBox(d.portfolio) : null,
    h('div', { class: 'tbl-wrap mt' }, h('table', {},
      h('thead', {}, h('tr', {}, ['指数 / 对应 ETF', '收盘', '20 日', '规则仓位', '趋势仓', '抄底仓', '明天开盘（高开低开都一样）', '样本外：规则 vs 持有'].map((x, k) => h('th', { class: k > 0 && k < 4 ? 'r' : '' }, x)))),
      h('tbody', {}, d.indices.map(i => indexRow(i)))))));

  const vb = valuationBlock(d);                                            // 指数估值与分批建仓参考（A 股）
  if (vb) out.append(vb);

  // ③ 每个指数：权益曲线、样本内外、最近交易
  for (const i of d.indices) out.append(indexDetail(i, charts));

  // ④ 历史证据
  const ev = d.evidence;
  const xName = ev.extra_index ? idxName(d, ev.extra_index) : null;       // 再多列一个指数（A股 = 创业板指，美股 = 纳斯达克100）
  const evT = hz => h('div', { class: 'tbl-wrap' }, h('table', { class: 'mini' }, h('thead', {}, h('tr', {}, ['温度区间', '天数', `${idxName(d, ev.index)} 平均`, '上涨概率', ...(xName ? [`${xName} 平均`, '上涨概率'] : []), '全A等权 平均', '上涨概率'].map((x, k) => h('th', { class: k ? 'r' : '' }, x)))),
    h('tbody', {}, ev.horizons[hz].map(r => h('tr', { class: r.zone === t.zone ? 'hl' : '' }, h('td', {}, zonePill(r.zone, r.name)), h('td', { class: 'num r' }, r.days),
      h('td', { class: 'num r ' + dirClass(r.idx_mean) }, fmtPct(r.idx_mean, 1)), h('td', { class: 'num r' }, pct0(r.idx_win)),
      ...(xName ? [h('td', { class: 'num r ' + dirClass(r.x2_mean) }, fmtPct(r.x2_mean, 1)), h('td', { class: 'num r' }, pct0(r.x2_win))] : []),
      h('td', { class: 'num r ' + dirClass(r.ew_mean) }, fmtPct(r.ew_mean, 1)), h('td', { class: 'num r' }, pct0(r.ew_win)))))));
  out.append(h('div', { class: 'card mt' },
    h('div', { class: 'card-title' }, h('h3', {}, '历史证据：处在各温度区间之后的涨跌'), h('span', { class: 'hint' }, `${ev.from} ~ ${ev.to}`)),
    h('div', { class: 'small muted' }, '之后 20 个交易日'), evT('20'), h('div', { class: 'small muted mt' }, '之后 60 个交易日'), evT('60'),
    h('p', { class: 'hint mt-s' }, state.market === 'US'
      ? '读法（美股）：近 10 年美股的「逆向」没有 A 股明显——冰点（普跌）之后确实更容易涨（60 天平均约 +7%），但过热（普涨）之后并没有变差，强势行情常常延续。所以美股的温度只用来判断「恐慌时可以分批」，不要用它判断「过热要卖」。样本只有约 10 年，是统计倾向，不是保证。'
      : '读法（A 股）：市场情绪是「逆向」的——大家都在跌（冰点）之后反而更容易涨，普涨（过热）之后更容易跌。这是统计倾向，不是保证；单次结果可能相反。'),
    h('p', { class: 'hint' }, d.note)));

  // ⑤ 风格轮动
  out.append(h('div', { class: 'card mt' }, h('div', { class: 'card-title' }, h('h3', {}, '风格强弱（按 20 日涨跌）')),
    h('div', { class: 'row wrap' }, d.rotation.map((r, k) => h('span', { class: 'tag ' + (k === 0 ? '' : 'gray') }, `${k + 1}. ${r.name}（${r.style}）20日 ${fmtPct(r.ret_20d, 1)} · 60日 ${fmtPct(r.ret_60d, 1)}`))),
    h('p', { class: 'hint mt-s' }, '排在前面的风格近期更强。只作参考：轮动规则没有单独回测验证。')));
  api.el = out;
  return api;
}

/** 策略健康度 + 分年度（压力测试）：让人提前知道「熊市少亏很多、牛市会明显跑输」。 */
function healthBox(pf) {
  const hl = pf.health;
  const cls = hl.status === '警告' ? 'bad' : hl.status === '注意' ? 'warn' : 'ok';
  return h('div', { class: 'grid c2 mt-s', style: 'align-items:start' },
    h('div', { class: 'card soft' }, h('div', { class: 'card-title' }, h('h3', {}, '策略健康度'), h('span', { class: 'badge ' + cls }, hl.status)),
      h('div', { class: 'grid c2' },
        h('div', { class: 'kv' }, h('span', { class: 'k' }, '当前回撤（距最高点）'), h('span', { class: 'v num' }, fmtPct(hl.current_dd, 1))),
        h('div', { class: 'kv' }, h('span', { class: 'k' }, `10 年最大回撤（${hl.max_dd_date}）`), h('span', { class: 'v num' }, fmtPct(hl.max_dd, 1)))),
      h('p', { class: 'small mt-s' }, hl.text),
      h('p', { class: 'tiny muted' }, '超过历史最大回撤 = 出现了回测里没见过的情况，是规则可能失效的信号。')),
    h('div', { class: 'card soft' }, h('div', { class: 'card-title' }, h('h3', {}, '分年度：规则 vs 一直持有'), h('span', { class: 'hint' }, `${pf.n} 个宽基等分`)),
      h('table', { class: 'mini' }, h('thead', {}, h('tr', {}, ['年份', '规则', '规则回撤', '持有', '持有回撤'].map((x, k) => h('th', { class: k ? 'r' : '' }, x)))),
        h('tbody', {}, pf.by_year.map(y => h('tr', {}, h('td', {}, y.year + (y.partial ? '*' : '')),
          h('td', { class: 'num r ' + dirClass(y.rule) }, fmtPct(y.rule, 1)), h('td', { class: 'num r' }, fmtPct(y.rule_dd, 1)),
          h('td', { class: 'num r muted' }, fmtPct(y.hold, 1)), h('td', { class: 'num r muted' }, fmtPct(y.hold_dd, 1)))))),
      h('p', { class: 'tiny muted mt-s' }, '规则的特点：熊市（2018、2022）少亏很多，牛市（2019、2020、2025）明显跑输。这是用收益换平稳，不是失效。* = 不满一年。')));
}

function idxName(d, sym) { return (d.indices.find(i => i.symbol === sym) || {}).name || sym; }

function indexRow(i) {
  const s = i.stats.oos;
  const tr = i.trend, wo = i.washout;
  return h('tr', {},
    h('td', {}, h('b', {}, i.name), h('div', { class: 'tiny muted' }, i.etf, ' · ', i.style)),
    h('td', { class: 'num r' }, fmtNum(i.close, i.close > 1000 ? 0 : 2), h('div', { class: 'tiny ' + dirClass(i.chg_1d) }, fmtPct(i.chg_1d, 2))),
    h('td', { class: 'num r ' + dirClass(i.ret_20d) }, fmtPct(i.ret_20d, 1)),
    h('td', { class: 'r' }, h('span', { class: 'badge ' + (i.position >= 1 ? 'ok' : i.position > 0 ? 'accent' : '') }, fmtPct(i.position, 0, false))),
    h('td', { class: 'small' }, h('span', { class: 'badge ' + (tr.holding ? 'ok' : '') }, tr.holding ? '持有' : '空仓'), ' ',
      tr.rank ? h('span', { class: 'rank-badge' + (tr.rank_ok ? ' ok' : ''), title: `近 20 日强弱第 ${tr.rank} 名；只做前 ${tr.top_k} 名` }, '#' + tr.rank) : null, ' ',
      tr.holding ? h('span', {}, '离场位 ', h('b', { class: 'num' }, fmtNum(tr.exit_level, 0)), h('span', { class: 'tiny muted num' }, ` (${fmtPct(tr.dist_exit, 1)})`))
        : h('span', {}, '买入位 ', h('b', { class: 'num' }, fmtNum(tr.buy_level, 0)), h('span', { class: 'tiny muted num' }, ` (${fmtPct(tr.dist_buy, 1)})`))),
    h('td', { class: 'small' }, h('span', { class: 'badge ' + (wo.holding ? 'ok' : '') }, wo.holding ? '持有' : '等待'), ' ',
      wo.holding ? h('span', {}, '止损 ', h('b', { class: 'num' }, fmtNum(wo.stop, 0)), h('span', { class: 'tiny muted num' }, ` (${fmtPct(wo.dist_stop, 1)}) · 剩 ${wo.days_left} 天`),
        (wo.ref_take_profit || []).length ? h('div', { class: 'tiny muted' }, '参考止盈 ' + wo.ref_take_profit.map(x => `+${Math.round(x.pct * 100)}% ${fmtNum(x.price, 0)}`).join(' · ')) : null)
        : h('span', { class: 'muted' }, `宽度 ${pct0(wo.b20)} → 需 < ${pct0(wo.enter_below)}；触发时止损约 ${fmtNum(wo.stop_if_today, 0)} (${fmtPct(wo.stop_pct_if_today, 1)})`,
          (wo.ref_take_profit || []).length ? `；参考止盈 ${wo.ref_take_profit.map(x => `+${Math.round(x.pct * 100)}% ≈ ${fmtNum(x.price, 0)}`).join(' / ')}` : '')),
    h('td', { class: 'small' }, h('b', {}, i.next_open?.actions?.length ? i.next_open.actions.join('；') : '不操作'),
      i.next_open?.gap_median != null ? h('div', { class: 'tiny muted' }, `近两年开盘跳空中位数 ${fmtPct(i.next_open.gap_median, 2, false)}，超过 1% 的日子 ${fmtPct(i.next_open.gap_gt1, 0, false)}`) : null),
    h('td', { class: 'small num r oos-cell' }, s?.rule?.cagr != null
      ? h('span', {}, h('div', {}, `年化 ${fmtPct(s.rule.cagr, 1)} · 回撤 ${fmtPct(s.rule.mdd, 0)}`), h('div', { class: 'tiny muted' }, `持有 ${fmtPct(s.hold.cagr, 1)} · ${fmtPct(s.hold.mdd, 0)}`)) : '—'));
}

function indexDetail(i, charts) {
  const el = h('div', { style: 'height:180px' });
  const st = i.stats;
  const line = (lab, x) => h('tr', {}, h('td', {}, lab, h('div', { class: 'tiny faint' }, x.rule.from ? `${x.rule.from} ~ ${x.rule.to}` : '')),
    h('td', { class: 'num r' }, fmtPct(x.rule.cagr, 1)), h('td', { class: 'num r' }, fmtPct(x.rule.mdd, 1)), h('td', { class: 'num r' }, x.rule.sharpe ?? '—'), h('td', { class: 'num r' }, pct0(x.rule.exposure)),
    h('td', { class: 'num r muted' }, fmtPct(x.hold.cagr, 1)), h('td', { class: 'num r muted' }, fmtPct(x.hold.mdd, 1)), h('td', { class: 'num r muted' }, x.hold.sharpe ?? '—'));
  const REASON = { trend: '趋势仓', washout: '抄底仓' };
  const det = h('details', { class: 'card mt' },
    h('summary', {}, h('b', {}, i.name), ` · ${i.position_text} · `, h('span', { class: 'small muted' }, i.trend.text)),
    h('div', { class: 'small mt-s' }, '抄底仓：', i.washout.text),
    h('div', { class: 'mt-s' }, h('div', { class: 'small', style: 'font-weight:600' }, '明天的情景'), tomorrowTable(i)),
    h('div', { class: 'grid c4 mt-s' },
      h('div', { class: 'kv' }, h('span', { class: 'k' }, 'ATR20（日均波动）'), h('span', { class: 'v num' }, `${fmtNum(i.atr, 0)} 点 · ${fmtPct(i.atr_pct, 2, false)}`)),
      h('div', { class: 'kv' }, h('span', { class: 'k' }, '距 52 周高点'), h('span', { class: 'v num' }, fmtPct(i.dd_52w, 1))),
      h('div', { class: 'kv' }, h('span', { class: 'k' }, '60 日涨跌'), h('span', { class: 'v num ' + dirClass(i.ret_60d) }, fmtPct(i.ret_60d, 1))),
      h('div', { class: 'kv' }, h('span', { class: 'k' }, '年线（250 日）'), h('span', { class: 'v' }, i.above_ma250 == null ? '—' : i.above_ma250 ? '在年线上方' : '在年线下方'))),
    h('div', { class: 'tiny muted mt' }, '权益曲线：规则（蓝） vs 一直持有（灰），已扣成本，信号次日开盘执行'), el,
    h('div', { class: 'tbl-wrap mt-s' }, h('table', { class: 'mini' },
      h('thead', {}, h('tr', {}, ['区间', '规则 年化', '最大回撤', 'Sharpe', '平均仓位', '持有 年化', '最大回撤', 'Sharpe'].map((x, k) => h('th', { class: k ? 'r' : '' }, x)))),
      h('tbody', {}, line('全部', st.all), line('样本内（选参）', st.is), line('样本外（检验）', st.oos)))),
    h('div', { class: 'small mt-s' }, `抄底仓历史 ${st.washout_trades.n} 笔，胜率 ${pct0(st.washout_trades.win_rate)}，平均每笔 ${fmtPct(st.washout_trades.avg_ret, 1)}`),
    i.recent_trades.length ? h('div', { class: 'tbl-wrap mt-s' }, h('table', { class: 'mini' },
      h('thead', {}, h('tr', {}, ['仓位', '买入（次日开盘）', '卖出（次日开盘）', '原因', '收益'].map((x, k) => h('th', { class: k === 4 ? 'r' : '' }, x)))),
      h('tbody', {}, i.recent_trades.map(x => h('tr', {}, h('td', {}, REASON[x.sleeve]), h('td', { class: 'num' }, `${x.entry_date || '—'} ${fmtNum(x.entry, 0)}`),
        h('td', { class: 'num' }, x.exit_date ? `${x.exit_date} ${fmtNum(x.exit, 0)}` : '—'), h('td', { class: 'small' }, x.reason), h('td', { class: 'num r ' + dirClass(x.ret) }, fmtPct(x.ret, 1))))))) : null);
  let drawn = false;
  det.addEventListener('toggle', () => {
    if (!det.open || drawn) return;
    drawn = true;
    const c = themeColors();
    const pts = i.curve.map(p => ({ time: p.date, rule: p.rule, hold: p.hold }));
    charts.push(lineChart(el, [{ name: '规则', color: c.accent || '#2457d6', data: pts.map(p => ({ time: p.time, value: p.rule })) },
      { name: '持有', color: '#9a9da3', data: pts.map(p => ({ time: p.time, value: p.hold })) }], { height: 180 }));
  });
  return det;
}
