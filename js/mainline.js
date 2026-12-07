// 「主线雷达」（行情页独立懒加载标签）：基于本机 9 年实测的熊转牛右侧行业结构强度、低拥挤与缩量回踩排序，点击任意行业直接展开前 5 领涨龙头并跳转 K 线。
import { get, state } from './api.js';
import { h, clear, fmtPrice, fmtPct, fmtNum, fmtAmount, dirClass, isNum, skeleton } from './util.js';

const STAGE_BADGE = {
  setup: 'ok',
  rally: 'accent',
  overheat: 'warn',
  turn: '',
  weak: '',
};

const REGIME_BADGE = {
  ice: 'accent',
  turn: 'ok',
  warm: 'warn',
  neutral: '',
  unknown: '',
};

const SORTS = [
  ['score', '回测蓄势分'],
  ['ab60', '站上MA60'],
  ['rs_60', '60日超额RS'],
  ['share_exp', '拥挤避坑'],
];

const FILTERS = [
  ['all', '全部'],
  ['setup', '主线蓄势'],
  ['rally', '主线领涨'],
  ['overheat', '拥挤警示'],
];

const sgn = (v, d = 1) => (isNum(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v * 100).toFixed(d) + '%' : '—');

export function mainlinePanel() {
  const S = { day: null, level: 'industry', sort: 'score', filter: 'all', openKey: null, data: null };
  const el = h('div', { class: 'ml' });
  let alive = true;

  const load = async () => {
    clear(el).append(h('div', { class: 'card' },
      h('div', { class: 'empty' }, h('span', { class: 'spinner' }), ' 扫描全市场行业结构与领涨龙头…（首次约 3~6 秒）'),
      skeleton(4, 'table')));
    let d;
    try {
      d = await get('/market/mainline', { day: S.day || undefined, level: S.level }, { cache: false, timeout: 120000 });
    } catch (e) {
      d = { status: 'error', message: e.message };
    }
    if (!alive) return;
    S.data = d;
    S.day = d.day || S.day;
    if (d.status === 'ok' && d.sectors?.length && !S.openKey) {
      const first = d.sectors.find(x => x.stage_key === 'setup' || x.stage_key === 'rally') || d.sectors[0];
      S.openKey = first?.key || null;
    }
    render();
  };

  const filtered = () => {
    const arr = [...(S.data?.sectors || [])];
    const sub = S.filter === 'all' ? arr : arr.filter(x => x.stage_key === S.filter);
    const val = (x, k) => (isNum(x[k]) ? x[k] : -9e9);
    if (S.sort === 'ab60') sub.sort((a, b) => val(b, 'ab60') - val(a, 'ab60') || val(b, 'rs_60') - val(a, 'rs_60'));
    else if (S.sort === 'rs_60') sub.sort((a, b) => val(b, 'rs_60') - val(a, 'rs_60') || val(b, 'ab60') - val(a, 'ab60'));
    else if (S.sort === 'share_exp') sub.sort((a, b) => val(b, 'share_exp') - val(a, 'share_exp'));
    else sub.sort((a, b) => val(b, 'score') - val(a, 'score') || val(b, 'ret_120_20') - val(a, 'ret_120_20'));
    return sub;
  };

  const focusSector = (key, filter = 'all') => {
    S.filter = filter;
    S.openKey = key;
    render();
    requestAnimationFrame(() => {
      const tr = el.querySelector(`tr[data-sec="${CSS.escape(key)}"]`);
      tr?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    });
  };

  const leaderDrawer = (s) => {
    const leaders = s.leaders || [];
    return h('tr', { class: 'ml-detail' }, h('td', { colspan: '10' },
      h('div', { class: 'ml-box' },
        h('div', { class: 'row between wrap ml-box-head' },
          h('div', { class: 'small' },
            h('b', {}, s.name),
            h('span', { class: 'muted' }, ` · ${s.n} 只成分股 · MA120 占比 ${isNum(s.ab120) ? Math.round(s.ab120 * 100) + '%' : '—'} · 近60日新高占比 ${isNum(s.near_hh60) ? Math.round(s.near_hh60 * 100) + '%' : '—'} · 当前成交占比 ${isNum(s.share_now) ? (s.share_now * 100).toFixed(2) + '%' : '—'}`)),
          h('span', { class: 'badge ' + (STAGE_BADGE[s.stage_key] || '') }, s.stage)),
        h('p', { class: 'hint ml-note' }, s.stage_note || ''),
        leaders.length
          ? h('div', { class: 'tbl-wrap mt-s' },
              h('table', { class: 'mini ml-leaders' },
                h('thead', {}, h('tr', {},
                  ['行业领涨龙头（点击看K线）', '收盘', '5日', '20日', '60日', '右侧结构', '当日成交额'].map((t, i) =>
                    h('th', { class: i >= 1 && i <= 4 || i === 6 ? 'r' : '' }, t)))),
                h('tbody', {}, leaders.map(st => {
                  const tags = [];
                  if (st.above_ma60) tags.push(h('span', { class: 'badge ok' }, 'MA60上'));
                  if (st.above_ma120) tags.push(h('span', { class: 'tag' }, 'MA120上'));
                  if (st.near_hh60) tags.push(h('span', { class: 'badge accent' }, '近60日高'));
                  if (!tags.length) tags.push(h('span', { class: 'muted tiny' }, '待站回均线'));
                  return h('tr', {
                    class: 'ml-st',
                    onclick: () => { location.hash = '#/screener/' + encodeURIComponent(st.symbol); },
                  },
                  h('td', {}, h('b', {}, st.name), ' ', h('span', { class: 'muted small num' }, st.code)),
                  h('td', { class: 'num r' }, fmtPrice(st.close)),
                  h('td', { class: 'num r ' + dirClass(st.ret_5) }, fmtPct(st.ret_5, 1)),
                  h('td', { class: 'num r ' + dirClass(st.ret_20) }, fmtPct(st.ret_20, 1)),
                  h('td', { class: 'num r ' + dirClass(st.ret_60) }, fmtPct(st.ret_60, 1)),
                  h('td', {}, h('div', { class: 'row wrap', style: 'gap:4px' }, tags)),
                  h('td', { class: 'num r muted small' }, isNum(st.amount) ? fmtAmount(st.amount) : '—'));
                }))))
          : h('p', { class: 'hint mt-s' }, '该行业当日无满足流动性条件的活跃个股。'))));
  };

  const render = () => {
    clear(el);
    const d = S.data;
    if (!d || d.status !== 'ok') {
      el.append(h('div', { class: 'card' },
        h('div', { class: 'empty' },
          h('div', { class: 'big' }, d?.status === 'no_data' ? '暂无主线雷达数据' : '加载主线雷达失败'),
          d?.message || '请先在设置页初始化或更新行情数据')));
      return;
    }

    const rg = d.regime || {};
    const sm = d.summary || {};

    // 1. 顶部熊转牛阶段与速览卡片
    const chipRow = (title, items, cls, targetFilter, fmtVal) => !items?.length ? null : h('div', { class: 'ml-chips' },
      h('span', { class: 'tiny muted' }, title),
      ...items.map(x => h('button', {
        type: 'button',
        class: 'ml-chip ' + cls,
        onclick: () => focusSector(x.key, targetFilter),
      }, h('b', {}, x.short), ' ', h('span', { class: 'num' }, fmtVal(x)))));

    el.append(h('div', { class: 'card ml-hero' },
      h('div', { class: 'row between wrap', style: 'gap:8px' },
        h('div', { class: 'row wrap', style: 'gap:8px;align-items:center' },
          h('h2', { style: 'margin:0' }, '熊转牛右侧主线雷达'),
          h('span', { class: 'badge ' + (REGIME_BADGE[rg.key] || '') }, rg.label || '—')),
        h('div', { class: 'row wrap tiny muted num', style: 'gap:12px' },
          isNum(rg.b20) ? h('span', {}, '全市场温度(MA20) ', h('b', { style: 'color:var(--text)' }, (rg.b20 * 100).toFixed(1) + '%')) : null,
          isNum(rg.b60) ? h('span', {}, '中期宽度(MA60) ', h('b', { style: 'color:var(--text)' }, (rg.b60 * 100).toFixed(1) + '%')) : null,
          h('span', {}, `数据日 ${d.day}`))),
      h('p', { class: 'hint mt-s', style: 'margin-bottom:10px' }, rg.tip || ''),
      h('div', { class: 'ml-chip-wrap' },
        chipRow('主线蓄势 Top3：', sm.top_setup, 'ok', 'all', x => `${fmtNum(x.score, 0)}分`),
        chipRow('主线领涨：', sm.top_rally, 'accent', 'all', x => `MA60 ${Math.round((x.ab60 || 0) * 100)}%`),
        chipRow('拥挤警示：', sm.top_overheat, 'warn', 'all', x => `占比${sgn(x.share_exp, 0)}`))));

    // 2. 控制条 + 行业表
    const daySel = d.days?.length
      ? h('select', {
          class: 'sm',
          title: '选择复盘交易日',
          onchange: e => { S.day = e.target.value; S.openKey = null; load(); },
        }, [...d.days].reverse().map(dt => h('option', { value: dt, selected: dt === d.day ? true : null }, dt)))
      : null;

    const lvlSeg = state.market === 'US'
      ? h('div', { class: 'seg' }, [['industry', '细分行业'], ['sector', '11大板块']].map(([k, l]) =>
          h('button', { type: 'button', class: S.level === k ? 'on' : '', onclick: () => { if (S.level !== k) { S.level = k; S.openKey = null; load(); } } }, l)))
      : null;

    const filterSeg = h('div', { class: 'seg' }, FILTERS.map(([k, l]) => {
      const cnt = k === 'all' ? sm.total : sm[k];
      return h('button', {
        type: 'button',
        class: S.filter === k ? 'on' : '',
        onclick: () => { S.filter = k; render(); },
      }, `${l}${isNum(cnt) ? `(${cnt})` : ''}`);
    }));

    const sortSeg = h('div', { class: 'seg' }, SORTS.map(([k, l]) =>
      h('button', {
        type: 'button',
        class: S.sort === k ? 'on' : '',
        onclick: () => { S.sort = k; render(); },
      }, l)));

    const list = filtered();
    const tbody = [];
    list.forEach((s, idx) => {
      const isOpen = S.openKey === s.key;
      const shHot = isNum(s.share_exp) && s.share_exp > 0.35;
      const shCool = isNum(s.share_exp) && s.share_exp <= 0;
      const trCool = isNum(s.turn_ratio) && s.turn_ratio < 0.95;
      tbody.push(h('tr', {
        class: 'ml-row' + (isOpen ? ' sel' : ''),
        'data-sec': s.key,
        onclick: () => { S.openKey = isOpen ? null : s.key; render(); },
      },
      h('td', {},
        h('span', { class: 'muted tiny num', style: 'display:inline-block;width:20px' }, `${idx + 1}`),
        h('span', { class: 'ml-chev' }, isOpen ? '▾' : '▸'),
        h('b', { title: s.name }, s.short),
        h('span', { class: 'faint tiny' }, ` ${s.n}只`)),
      h('td', {}, h('span', { class: 'badge ' + (STAGE_BADGE[s.stage_key] || '') }, s.stage)),
      h('td', { class: 'num r' }, h('b', {}, fmtNum(s.score, 1))),
      h('td', { class: 'num r ' + dirClass(s.ret_120_20) }, sgn(s.ret_120_20, 1)),
      h('td', { class: 'num r ' + dirClass(s.ret_20) }, sgn(s.ret_20, 1)),
      h('td', { class: 'num r ' + dirClass(s.rs_60) }, sgn(s.rs_60, 1)),
      h('td', { class: 'num r' },
        h('div', { class: 'ml-ab' },
          h('span', {}, isNum(s.ab60) ? Math.round(s.ab60 * 100) + '%' : '—'),
          h('i', {}, h('b', { style: `width:${Math.round((s.ab60 || 0) * 100)}%` })))),
      h('td', { class: 'num r hide-m' },
        h('span', { class: s.persist_6w >= 4 ? 'up' : 'muted' }, `${s.persist_6w}/${s.persist_max}周`)),
      h('td', { class: 'num r' + (shHot ? ' ml-hot' : shCool ? ' ml-cool' : '') }, sgn(s.share_exp, 0)),
      h('td', { class: 'num r hide-m' + (trCool ? ' ml-cool' : '') }, isNum(s.turn_ratio) ? s.turn_ratio.toFixed(2) + 'x' : '—')));
      if (isOpen) tbody.push(leaderDrawer(s));
    });

    el.append(h('div', { class: 'card mt' },
      h('div', { class: 'row between wrap ml-ctl' },
        h('div', { class: 'row wrap', style: 'gap:8px;align-items:center' }, filterSeg, sortSeg),
        h('div', { class: 'row wrap', style: 'gap:8px;align-items:center' }, lvlSeg, daySel)),
      list.length
        ? h('div', { class: 'tbl-wrap mt-s' },
            h('table', { class: 'mini ml-tbl' },
              h('thead', {}, h('tr', {}, [
                ['行业（点开看前5龙头）', ''],
                ['阶段', ''],
                ['主线分', 'r'],
                ['6m剔近月', 'r'],
                ['近20日', 'r'],
                ['60日超额', 'r'],
                ['站上MA60', 'r'],
                ['持续强势', 'r hide-m'],
                ['成交拥挤度', 'r'],
                ['缩量回踩', 'r hide-m'],
              ].map(([t, cls]) => h('th', { class: cls }, t)))),
              h('tbody', {}, tbody)))
        : h('div', { class: 'empty' }, '当前筛选条件下暂无符合的行业，可切换「全部」查看。'),
      h('details', { class: 'mt-s ml-ev' },
        h('summary', { class: 'small muted' }, '查看口径说明与本机 9 年回测依据（2017–2026）'),
        h('div', { class: 'hint mt-s', style: 'line-height:1.7' },
          h('p', { style: 'margin:0 0 6px' }, d.evidence || ''),
          h('p', { style: 'margin:0' },
            '· 主线分（0~100）= 40%×6个月剔近月趋势分位 + 25%×低拥挤分位 + 20%×缩量回踩分位 + 15%×近20日未急涨分位。',
            h('br'),
            '· 成交拥挤度 = 行业近20日成交占比相对前60日基准的扩张幅度（>+35% 触发避坑警示）；缩量回踩 = 近20日换手÷近60日换手（<0.95x 代表温和休整）。',
            h('br'),
            '· 展开任意行业可一键查看前5只流动性达标的右侧领涨龙头，点击个股直接跳入 K 线与筹码详情。')))));
  };

  return {
    el,
    mount() { load(); },
    destroy() { alive = false; },
  };
}
