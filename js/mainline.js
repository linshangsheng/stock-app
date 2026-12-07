// 「主线雷达」（行情页独立懒加载标签）：基于本机 9 年实测的熊转牛右侧行业结构强度、低拥挤与缩量回踩排序，默认严选好股排雷（剔 ST/次新/亏损/微盘）并展开前 5 优质龙头直达 K 线。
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
const fmtMv = v => (!isNum(v) ? '—' : v >= 1000 ? `${(v / 1000).toFixed(1)}千亿` : `${Math.round(v)}亿`);

export function mainlinePanel() {
  const S = { day: null, level: 'industry', strict: true, sort: 'score', filter: 'all', openKey: null, data: null };
  const el = h('div', { class: 'ml' });
  let alive = true;

  const load = async () => {
    clear(el).append(h('div', { class: 'card' },
      h('div', { class: 'empty' }, h('span', { class: 'spinner' }), ' 扫描全市场行业结构并做基本面排雷…（首次约 3~7 秒）'),
      skeleton(4, 'table')));
    let d;
    try {
      d = await get('/market/mainline', {
        day: S.day || undefined,
        level: S.level,
        strict: S.strict ? 1 : 0,
      }, { cache: false, timeout: 120000 });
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

  const leaderDrawer = (s, d) => {
    const leaders = s.leaders || [];
    const showFund = d.live_quality || leaders.some(x => isNum(x.pe_ttm) || isNum(x.roe));
    const heads = showFund
      ? [
          ['优质龙头（点击看K线）', ''],
          ['收盘', 'r'],
          ['流通市值', 'r'],
          ['PE(TTM)', 'r'],
          ['隐含ROE', 'r'],
          ['20日', 'r'],
          ['60日', 'r'],
          ['右侧与质地', ''],
        ]
      : [
          ['优质龙头（点击看K线）', ''],
          ['收盘', 'r'],
          ['估算市值', 'r'],
          ['5日', 'r'],
          ['20日', 'r'],
          ['60日', 'r'],
          ['右侧结构', ''],
          ['当日成交额', 'r'],
        ];

    return h('tr', { class: 'ml-detail' }, h('td', { colspan: '10' },
      h('div', { class: 'ml-box' },
        h('div', { class: 'row between wrap ml-box-head' },
          h('div', { class: 'small' },
            h('b', {}, s.name),
            h('span', { class: 'muted' }, ` · ${s.n} 只成分股` +
              (d.strict && s.filtered_out ? `（已排雷过滤 ${s.filtered_out} 只）` : '') +
              ` · MA120 占比 ${isNum(s.ab120) ? Math.round(s.ab120 * 100) + '%' : '—'} · 近60日新高 ${isNum(s.near_hh60) ? Math.round(s.near_hh60 * 100) + '%' : '—'}`)),
          h('span', { class: 'badge ' + (STAGE_BADGE[s.stage_key] || '') }, s.stage)),
        h('p', { class: 'hint ml-note' }, s.stage_note || ''),
        leaders.length
          ? h('div', { class: 'tbl-wrap mt-s' },
              h('table', { class: 'mini ml-leaders' },
                h('thead', {}, h('tr', {}, heads.map(([t, cls]) => h('th', { class: cls }, t)))),
                h('tbody', {}, leaders.map(st => {
                  const tags = [];
                  if (st.above_ma60) tags.push(h('span', { class: 'badge ok' }, 'MA60上'));
                  if (st.near_hh60) tags.push(h('span', { class: 'badge accent' }, '近60日高'));
                  (st.quality_tags || []).slice(0, 3).forEach(qt => {
                    const warn = qt.includes('下滑') || qt.includes('偏高');
                    tags.push(h('span', { class: warn ? 'tag warn-tag' : 'tag' }, qt));
                  });
                  if (!tags.length) tags.push(h('span', { class: 'muted tiny' }, '待站回均线'));

                  const cells = showFund
                    ? [
                        h('td', {}, h('b', {}, st.name), ' ', h('span', { class: 'muted small num' }, st.code)),
                        h('td', { class: 'num r' }, fmtPrice(st.close)),
                        h('td', { class: 'num r muted small' }, fmtMv(st.float_mv)),
                        h('td', { class: 'num r' }, isNum(st.pe_ttm) ? fmtNum(st.pe_ttm, 1) : '—'),
                        h('td', { class: 'num r' + (isNum(st.roe) && st.roe >= 0.12 ? ' ml-cool' : '') }, isNum(st.roe) ? (st.roe * 100).toFixed(1) + '%' : '—'),
                        h('td', { class: 'num r ' + dirClass(st.ret_20) }, fmtPct(st.ret_20, 1)),
                        h('td', { class: 'num r ' + dirClass(st.ret_60) }, fmtPct(st.ret_60, 1)),
                        h('td', {}, h('div', { class: 'row wrap', style: 'gap:4px' }, tags)),
                      ]
                    : [
                        h('td', {}, h('b', {}, st.name), ' ', h('span', { class: 'muted small num' }, st.code)),
                        h('td', { class: 'num r' }, fmtPrice(st.close)),
                        h('td', { class: 'num r muted small' }, fmtMv(st.float_mv)),
                        h('td', { class: 'num r ' + dirClass(st.ret_5) }, fmtPct(st.ret_5, 1)),
                        h('td', { class: 'num r ' + dirClass(st.ret_20) }, fmtPct(st.ret_20, 1)),
                        h('td', { class: 'num r ' + dirClass(st.ret_60) }, fmtPct(st.ret_60, 1)),
                        h('td', {}, h('div', { class: 'row wrap', style: 'gap:4px' }, tags)),
                        h('td', { class: 'num r muted small' }, isNum(st.amount) ? fmtAmount(st.amount) : '—'),
                      ];
                  return h('tr', {
                    class: 'ml-st',
                    onclick: () => { location.hash = '#/screener/' + encodeURIComponent(st.symbol); },
                  }, cells);
                }))))
          : h('p', { class: 'hint mt-s' }, d.strict ? '该行业暂无同时通过「严选好股（非ST/盈利/市值≥50亿）」排雷条件的个股，可切到「全部股票」查看。' : '该行业当日无活跃个股。'))));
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
          h('span', { class: 'badge ' + (REGIME_BADGE[rg.key] || '') }, rg.label || '—'),
          d.strict ? h('span', { class: 'badge ok', title: '已自动剔除 ST/退市、次新(<1年)、亏损股(PE≤0)、微盘(<50亿)及超高估值(PE>120)' },
            `严选好股${sm.filtered_out ? ` · 已排雷 ${sm.filtered_out} 只` : ''}`) : null),
        h('div', { class: 'row wrap tiny muted num', style: 'gap:12px' },
          isNum(rg.b20) ? h('span', {}, '全市场温度(MA20) ', h('b', { style: 'color:var(--text)' }, (rg.b20 * 100).toFixed(1) + '%')) : null,
          isNum(rg.b60) ? h('span', {}, '中期宽度(MA60) ', h('b', { style: 'color:var(--text)' }, (rg.b60 * 100).toFixed(1) + '%')) : null,
          h('span', {}, `数据日 ${d.day}`))),
      h('p', { class: 'hint mt-s', style: 'margin-bottom:10px' }, rg.tip || ''),
      h('div', { class: 'ml-chip-wrap' },
        chipRow('主线蓄势 Top3：', sm.top_setup, 'ok', 'all', x => `${fmtNum(x.score, 0)}分`),
        chipRow('主线领涨：', sm.top_rally, 'accent', 'all', x => `MA60 ${Math.round((x.ab60 || 0) * 100)}%`),
        chipRow('拥挤警示：', sm.top_overheat, 'warn', 'all', x => `占比${sgn(x.share_exp, 0)}`))));

    const daySel = d.days?.length
      ? h('select', {
          class: 'sm',
          title: '选择复盘交易日',
          onchange: e => { S.day = e.target.value; S.openKey = null; load(); },
        }, [...d.days].reverse().map(dt => h('option', { value: dt, selected: dt === d.day ? true : null }, dt)))
      : null;

    const strictSeg = h('div', { class: 'seg', title: '严选模式剔除 ST/次新/亏损股/微盘与纯题材超高估值，按 ROE + 市值 + 右侧趋势选真龙头' }, [
      [true, '严选好股'],
      [false, '全部股票'],
    ].map(([v, l]) => h('button', {
      type: 'button',
      class: S.strict === v ? 'on' : '',
      onclick: () => { if (S.strict !== v) { S.strict = v; load(); } },
    }, l)));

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
      if (isOpen) tbody.push(leaderDrawer(s, d));
    });

    el.append(h('div', { class: 'card mt' },
      h('div', { class: 'row between wrap ml-ctl' },
        h('div', { class: 'row wrap', style: 'gap:8px;align-items:center' }, filterSeg, sortSeg),
        h('div', { class: 'row wrap', style: 'gap:8px;align-items:center' }, strictSeg, lvlSeg, daySel)),
      list.length
        ? h('div', { class: 'tbl-wrap mt-s' },
            h('table', { class: 'mini ml-tbl' },
              h('thead', {}, h('tr', {}, [
                ['行业（点开看优质龙头）', ''],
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
        h('summary', { class: 'small muted' }, '查看好股排雷规则与本机 9 年回测依据（2017–2026）'),
        h('div', { class: 'hint mt-s', style: 'line-height:1.7' },
          h('p', { style: 'margin:0 0 6px' }, d.evidence || ''),
          h('p', { style: 'margin:0' },
            '· 严选好股硬排雷：自动剔除 ST/*ST/退市、上市不足 1 年次新、低价股(<2元)、流通市值 <50 亿且日均成交 <8000 万的微盘股，以及最新财报亏损(PE≤0)、资不抵债(PB≤0)或超高估值纯题材(PE>120)。',
            h('br'),
            '· 龙头排序 = 中期右侧趋势 + 站上 MA60 结构 + 隐含 ROE（PB÷PE_TTM）+ 流通市值体量 + 合理估值，并惩罚 5 日急涨 >18% 的追高风险。',
            h('br'),
            '· 注意：选择历史复盘日时仅启用本地日线排雷（不引入当日之后的财务数据，保证无未来函数）。')))));
  };

  return {
    el,
    mount() { load(); },
    destroy() { alive = false; },
  };
}
