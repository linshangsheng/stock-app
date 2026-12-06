// 选股（默认首页，4.5.3）：状态条（数据完整性 / 市场环境 / run_id 与清单有效期 / 持仓告警）+ 今日观察清单（按形态分组）
// + 低风险组合（定期调仓的名单与操作）+ 次日执行清单（可复制到券商端设置条件单）+ 条件筛选面板 + 历史扫描回看。
// 清单来自后端存档，前端不做任何计算。
import { get, post, put, state } from './api.js';
import { h, clear, fmtPrice, fmtPct, fmtNum, fmtMoney, dirClass, code, toast, copyText, esc, shortDate, lotName, evBadge, ico, skeleton } from './util.js';
import { prefs } from './db.js';
import { showDetail } from './detail.js';
import { openTradeForm } from './portfolio.js';
import { loadMarketView, marketBrief, valuationActs } from './marketpanel.js';
import { loadFactorPlan, factorTab, factorLine, factorEvidenceBlock } from './factor.js';
import { loadKeyMa, keyMaBrief } from './keyma.js';
import { loadVix, vixBrief } from './vix.js';
import { newsTab, newsRight } from './news.js';
import { loadHkOverview, hkBrief, hkActs } from './hk.js';

const REGIME = { NORMAL: ['正常', '正常开仓'], CAUTION: ['谨慎', '仓位上限减半，只做最强候选'], DEFENSIVE: ['防守', '不开新仓'], UNKNOWN: ['未知', '基准数据缺失，按谨慎处理'] };
const SETUP_ORDER = ['oversold', 'vcp', 'breakout', 'pullback'];
const SETUP_LABEL = { breakout: '突破', pullback: '回踩', vcp: '波动收缩突破', oversold: '强势超跌' };
const FILTER_PRESETS = [
  { name: '临界蓄势待突破', tip: '8年IS/OOS验证：距10日箱顶≤2.5%，次日盘中突破条件单', cond: { near_box10: true, above_ma50: true, max_dist_52w_high: '25', max_atr_pct: '5', sort: 'box_gap' } },
  { name: '大阳后缩量低吸', tip: '近5日出现过≥7%强阳，今日缩量回踩贴近均线', cond: { had_big_yang_5d: true, max_vol_ratio: '0.85', above_ma20: true, max_ret1: '3', min_ret1: '-3', sort: 'bias_ma5' } },
  { name: '温和放量突破', tip: '突破20日高点 + 量比1.3~3.5防爆天量 + 单日≤6%防追高', cond: { breakout20: true, min_vol_ratio: '1.3', max_vol_ratio: '3.5', max_ret1: '6', above_ma50: true, sort: 'lowrisk' } },
  { name: '低波慢牛底仓', tip: '站上MA50且多头排列，按低换手+低波动排序', cond: { above_ma50: true, ma20_gt_ma50: true, max_dist_52w_high: '25', sort: 'lowrisk' } },
];

export const screener = {
  layout: 'split',
  async mount(ctx) {
    const HK = state.market === 'HK';      // 港股和 A 股 / 美股是同一个页面（左边清单、右边概览 / 个股详情），只是港股没有的东西不显示、港股特有的东西加上
    const cur = HK ? '港元' : state.market === 'US' ? '美元' : '元';
    const S = { tab: ctx.openTab || 'list', data: null, preview: false, sel: null, navSyms: [], filterItems: [], actOpen: false };      // ctx.openTab：从别处（如旧的 #/news 链接）指定要打开的标签
    ctx.openTab = null;      // 默认先看「个股观察」（A 股美股一样）：这样右侧一直是「市场概览」，不会一打开就被低风险组合的回测证据顶掉
    const el = ctx.listEl;
    const gen = ctx.gen;
    const alive = () => ctx.gen === gen;     // 切换市场 / 页面后，这一份页面的后台请求回来也不再画（否则 A股的数据会盖住美股）
    ctx.refreshList = () => load();

    async function load(preview = false) {
      S.preview = preview;
      clear(el);
      el.append(skeleton(5, 'list'));
      let d, jobs, health;
      try {
        [d, jobs, health] = await Promise.all([
          get('/scan', preview ? { preview: 1 } : {}),
          HK ? null : get('/jobs').catch(() => null),
          HK ? null : get('/portfolio/health').catch(() => null),
        ]);
        if (HK) S.hkst = await get('/hk/stocks/status', { market: 'HK' }, { cache: false }).catch(() => null);
      } catch (e) { if (!alive()) return; clear(el); el.append(h('div', { class: 'empty' }, h('div', { class: 'big' }, '无法加载'), e.message)); return; }
      if (!alive()) return;
      S.data = d; S.jobs = jobs; S.health = health;
      render();
      loadFp();
    }

    // 低风险组合：单独加载，不阻塞观察清单；回测证据在后台计算时每 20 秒刷新一次（最多 2 分钟多）
    let fpTimer = null, fpTries = 0;
    async function loadFp() {
      clearTimeout(fpTimer);
      if (state.market !== 'CN') { S.fp = null; return; }          // 低风险组合只在 A 股提供
      try { S.fp = await loadFactorPlan(); } catch (e) { S.fp = { status: 'error', message: e.message }; }
      if (!alive()) return;
      if (S.data && document.body.contains(el)) render();
      if (S.tab === 'factor' && !ctx.currentSymbol && document.body.contains(el)) showFpEvidence();
      if (S.fp?.backtest?.status === 'computing' && fpTries++ < 8) fpTimer = setTimeout(() => { if (alive()) loadFp(); }, 20000);
      else fpTries = 0;
    }

    // 市场温度 + 宽基指数规则：单独加载，不阻塞观察清单。
    // 宽屏：放在右侧（没点开股票时那块原本是空白）；窄屏（手机）：放在左列顶部。
    const brief = h('div', {});
    const wide = () => matchMedia('(min-width: 900px)').matches;
    // 长线趋势（关键均线）摘要：单独加载一次
    const kmSlot = h('div', {});
    (async () => {
      if (HK) return;
      try { S.km = await loadKeyMa(); } catch { S.km = null; }
      if (!alive()) return;
      const b = keyMaBrief(S.km);
      if (b) kmSlot.append(b);
      if (state.market === 'US') {                         // 美股：再加一行 VIX
        try { const v = vixBrief(await loadVix()); if (v && alive()) kmSlot.append(v); } catch { /* VIX 失败不影响概览 */ }
      }
    })();
    function showOverview() {
      if (!wide()) return;
      ctx.currentSymbol = null; S.sel = null;
      [...el.querySelectorAll('.list-item.sel')].forEach(x => x.classList.remove('sel'));
      S.rightEv?.destroy(); S.rightEv = null; S.right = 'overview';
      clear(ctx.detailEl);
      ctx.detailEl.append(h('div', { class: 'pane-body overview' },
        h('div', { class: 'row between mb' }, h('h2', {}, '市场概览'), h('a', { href: '#/market', class: 'small' }, '完整版（行情页）→')),
        HK ? hkBrief(S.hk) : S.mv ? marketBrief(S.mv) : h('div', { class: 'empty' }, h('span', { class: 'spinner' }), ' 加载市场温度…'),
        S.mv?.portfolio?.health ? h('div', { class: 'alert small mt ' + ({ 警告: 'bad', 注意: 'warn' }[S.mv.portfolio.health.status] || 'ok') },
          h('b', {}, `ETF 规则健康度：${S.mv.portfolio.health.status}。`), S.mv.portfolio.health.text,
          `（当前回撤 ${fmtPct(S.mv.portfolio.health.current_dd, 1)}，10 年最大 ${fmtPct(S.mv.portfolio.health.max_dd, 1)}）`, ' ',
          h('a', { href: '#/market' }, '分年度表现 →')) : null,
        kmSlot,
        h('p', { class: 'hint mt' }, '点左侧清单里的股票，这里会换成它的详情和「明天怎么操作」；点详情顶部的「← 市场概览」回到这里。')));
    }
    // 右侧（宽屏、没点开股票时）：「低风险组合」标签下显示组合的回测证据，其余标签显示市场概览
    function showFpEvidence() {
      if (!wide()) return;
      ctx.currentSymbol = null; S.sel = null;
      S.rightEv?.destroy();
      clear(ctx.detailEl);
      const b = factorEvidenceBlock(S.fp);
      ctx.detailEl.append(h('div', { class: 'pane-body overview' },
        h('div', { class: 'row between mb' }, h('h2', {}, '低风险组合 · 回测证据'), h('a', { href: '#', class: 'small', onclick: e => { e.preventDefault(); showOverview(); } }, '市场概览 →')), b.el));
      requestAnimationFrame(() => b.init());
      S.rightEv = b; S.right = 'factor';
    }
    // 资讯标签：右侧显示「事件之后的价格表现」
    function showNewsRight() {
      if (!wide() || !S.news) return;
      ctx.currentSymbol = null; S.sel = null;
      S.rightEv?.destroy(); [...el.querySelectorAll('.list-item.sel')].forEach(x => x.classList.remove('sel'));
      clear(ctx.detailEl);
      const r = newsRight(S.news);
      ctx.detailEl.append(h('div', { class: 'pane-body overview' }, h('div', { class: 'row between mb' }, h('h2', {}, '资讯 · 事件流')), r.el));
      requestAnimationFrame(() => r.init());
      S.rightEv = r; S.right = 'news';
    }
    // 右侧（没点开股票时）随标签变：低风险组合 → 回测证据；资讯 → 事件之后的价格表现；其余 → 市场概览
    const rightKindOf = tab => (tab === 'factor' && S.fp?.status === 'ok' ? 'factor' : tab === 'news' ? 'news' : 'overview');
    const showRight = () => {
      const k = rightKindOf(S.tab) === 'news' && !S.news ? 'overview' : rightKindOf(S.tab);
      ctx.overviewLabel = { factor: '低风险组合', news: '资讯', overview: '市场概览' }[k];
      return k === 'factor' ? showFpEvidence() : k === 'news' ? showNewsRight() : showOverview();
    };
    ctx.showOverview = showRight;
    (async () => {
      if (HK) {                                              // 港股：市场概览 = 指数走势一览 + 指数估值（没有「市场温度」「宽基 ETF 规则」）
        try { S.hk = await loadHkOverview(alive); } catch (e) { S.hk = { v: { status: 'error', message: e.message }, o: null }; }
        if (!alive()) return;
        clear(brief); brief.append(hkBrief(S.hk));
        if (S.data) render();
        if (!ctx.currentSymbol) showRight();
        return;
      }
      try { S.mv = await loadMarketView(); } catch (e) { S.mv = { status: 'error', message: e.message }; }
      if (!alive()) return;
      clear(brief); brief.append(marketBrief(S.mv));
      if (S.data) render();
      if (!ctx.currentSymbol && S.right !== 'factor' && S.right !== 'news') showRight();
    })();

    /** 「明天要做什么」：按有/无动作智能折叠，无动作时收成一行胶囊，把首屏空间留给股票清单。 */
    function renderActLines(items, headRight, day, extraNote) {
      const active = items.filter(x => x.tone === 'hot' || x.tone === 'warn');
      const idle = items.filter(x => x.tone !== 'hot' && x.tone !== 'warn');
      const mkLine = it => {
        const [main, ...rest] = typeof it.body === 'string' ? it.body.split(' —— ') : [it.body];
        return h('div', { class: `act-line act-${it.tone}` + (it.onclick ? ' link' : ''), onclick: it.onclick },
          h('span', { class: 'act-ico' }, ico(it.ico)), h('div', { class: 'min0' }, h('div', { class: 'act-t' }, it.title),
            h('div', { class: 'act-b' }, main, rest.length ? h('span', { class: 'act-s' }, h('span', { class: 'act-dash' }, ' · '), rest.join(' · ')) : null)));
      };
      if (!active.length && !S.actOpen) {
        return h('div', { class: 'act-card act-compact', onclick: () => { S.actOpen = true; render(); } },
          h('div', { class: 'row between' },
            h('span', { class: 'row', style: 'gap:8px;min-width:0' },
              h('span', { class: 'act-ico sm' }, ico('bars')),
              h('span', { class: 'small' }, h('b', {}, `明天（${day}）`), h('span', { class: 'muted' }, ' 暂无待办操作'))),
            h('span', { class: 'row', style: 'gap:6px;flex:none' }, headRight, h('span', { class: 'tiny muted' }, `展开 ${items.length} 项 ▾`))));
      }
      const shown = S.actOpen ? items : active;
      return h('div', { class: 'act-card' },
        h('div', { class: 'row between' },
          h('b', { class: 'small' }, `明天（${day}）要做什么`),
          h('span', { class: 'row', style: 'gap:6px' }, headRight,
            idle.length ? h('button', { class: 'btn sm ghost', style: 'padding:1px 6px;font-size:11px', onclick: () => { S.actOpen = !S.actOpen; render(); } }, S.actOpen ? '收起 ▴' : `全部 ${items.length} 项 ▾`) : null)),
        ...shown.map(mkLine),
        extraNote);
    }

    function actionCardHK(d) {
      const run = d.run;
      const day = run?.valid_until ? shortDate(run.valid_until) : '下一交易日';
      const acts = hkActs(S.hk);
      const buys = (d.candidates || []).filter(c => c.fit !== false && run?.official && !run?.is_stale);
      const items = [
        S.hk ? { ico: 'tag', title: '指数估值：分批建仓', body: acts.length ? acts.join('；') + ' —— 每批间隔两周以上' : '三个指数均未进入建仓区', tone: acts.length ? 'warn' : 'idle' } : null,
        { ico: 'trend', title: '个股观察（未回测，只观察）', body: buys.length
          ? buys.map(c => `${c.name}（止损 ${fmtPrice(c.stop_price)}${c.op?.planned_shares ? '，约 ' + c.op.planned_shares + ' 股' : ''}）`).join('；')
          : (run?.is_stale ? '清单已过期，待新清单' : '今日无符合条件个股'),
          onclick: buys.length ? () => selectSym(buys[0].symbol) : null, tone: buys.length ? 'hot' : 'idle' },
      ].filter(Boolean);
      const badge = run?.regime?.state ? h('span', { class: 'pill-state ' + run.regime.state }, '大盘 ' + (REGIME[run.regime.state]?.[0] || '')) : null;
      const note = d.account?.equity ? null : h('div', { class: 'tiny', style: 'margin-top:6px;color:var(--warn)' }, '未填账户资金：在下方填一次即可算股数');
      return renderActLines(items, badge, day, note);
    }

    function actionCard(d) {
      if (HK) return actionCardHK(d);
      const mv = S.mv, run = d.run;
      const day = run?.valid_until ? shortDate(run.valid_until) : '下一交易日';
      const etfActs = mv?.status === 'ok' ? mv.indices.filter(i => i.next_open?.actions?.length).map(i => `${i.name}：${i.next_open.actions.join('、')}`) : null;
      const valsActs = valuationActs(mv);
      const buys = (d.candidates || []).filter(c => c.fit !== false && run?.official && !run?.is_stale);
      const must = S.health?.summary?.levels?.must ?? 0, watch = S.health?.summary?.levels?.watch ?? 0;
      const fl = factorLine(S.fp), al = S.fp?.allocation;
      const swing0 = al && al.swing === 0;
      const items = [
        { ico: 'bars', title: '宽基 ETF', body: etfActs == null ? '市场温度计算中…' : etfActs.length ? etfActs.join('；') + ' —— 开盘按市价成交' : '无买卖信号',
          onclick: () => { location.hash = '#/market'; }, tone: etfActs?.length ? 'hot' : 'idle' },
        valsActs.length ? { ico: 'tag', title: '指数估值：分批建仓', body: valsActs.join('；') + ' —— 每批间隔两周以上', onclick: () => { location.hash = '#/market'; }, tone: 'warn' } : null,
        state.market === 'CN' ? { ico: 'layers', title: '低风险组合' + (al?.sleeve ? `（${fmtMoney(al.sleeve)}）` : ''), body: fl.body,
          onclick: () => { S.tab = 'factor'; render(); if (!ctx.currentSymbol) showRight(); }, tone: fl.urgent ? 'hot' : 'idle' } : null,
        { ico: 'trend', title: swing0 ? '个股波段（仅观察）' : '个股波段', body: buys.length
          ? buys.map(c => `${c.name}${swing0 ? '' : ' ' + (c.op?.planned_shares ? c.op.planned_shares + '股' : '')}（止损 ${fmtPrice(c.stop_price)}）`).join('；')
          : (run?.is_stale ? '清单已过期' : '今日无突破候选'),
          onclick: buys.length ? () => selectSym(buys[0].symbol) : null, tone: (buys.length && !swing0) ? 'hot' : 'idle' },
        { ico: 'briefcase', title: '持仓体检', body: must ? `${must} 只需要处理${watch ? `，${watch} 只关注` : ''}` : watch ? `${watch} 只需要关注` : '无需处理',
          onclick: () => { location.hash = '#/portfolio'; }, tone: must ? 'warn' : watch ? 'hot' : 'idle' },
      ].filter(Boolean);
      const badge = mv?.status === 'ok' ? h('span', { class: 'zone-pill z' + mv.thermometer.zone }, `${mv.thermometer.zone_name} ${fmtPct(mv.thermometer.b20, 0, false)}`) : null;
      const warn = mv?.portfolio?.health?.status === '警告' ? h('div', { class: 'alert bad small mt-s' }, 'ETF 规则：', mv.portfolio.health.text) : null;
      const note = warn || (d.account?.equity ? null : h('div', { class: 'tiny', style: 'margin-top:6px;color:var(--warn)' }, '未填账户资金：在下方填一次即可算出股数'));
      return renderActLines(items, badge, day, note);
    }

    function render() {
      clear(el);
      const d = S.data, run = d.run;
      if (!brief.firstChild) brief.append(HK ? hkBrief(S.hk) : S.mv ? marketBrief(S.mv) : h('div', { class: 'mkt-brief hint' }, h('span', { class: 'spinner' }), ' 市场温度…'));
      el.append(actionCard(d), wide() ? null : brief, statusBar(d, S.jobs, ctx, recompute), tabsBar());
      if (d._stale) el.append(h('div', { class: 'alert warn', style: 'margin:10px 16px' }, '后端未连接：显示的是最近一次缓存快照（数据延迟）'));
      S.fpView?.destroy(); S.fpView = null;
      if (S.tab === 'list') renderList(d);
      else if (S.tab === 'factor') renderFactor();
      else if (S.tab === 'panic') renderPanic(d);
      else if (S.tab === 'news') renderNews();
      else if (S.tab === 'exec') renderExec(d);
      else if (S.tab === 'filter') renderFilter();
      else renderHistory();
    }

    function renderNews() {
      if (!S.news) {
        S.news = newsTab({
          onPick: sym => { S.sel = sym; S.rightEv?.destroy(); S.rightEv = null; S.right = 'detail'; showDetail(ctx, sym); },
          onFilter: () => { if (S.right === 'news') showNewsRight(); },
        });
        if (!ctx.currentSymbol) showRight();
      }
      el.append(S.news.el);
    }

    function renderFactor() {
      const v = factorTab(S.fp, { onPick: sym => { S.sel = sym; S.rightEv?.destroy(); S.rightEv = null; S.right = 'detail'; showDetail(ctx, sym); }, reload: load, noEvidence: wide() });
      S.fpView = v;
      el.append(h('div', { style: 'padding:4px 12px 16px' }, v.el));
    }

    function tabsBar() {
      // 左栏很窄：标签用短名（鼠标停留显示全名），均分宽度，放得下就不出现横向滚动
      // 「个股观察」放第一个（默认打开的标签）；后面按证据强弱：低风险组合 / 恐慌日（资金方案里真正用到的）在前
      const tabs = HK ? [['list', '个股观察', '个股观察清单（只观察）'], ['exec', '次日', '次日执行'], ['hist', '历史', '历史回看']]
        : [['list', '个股观察', '个股观察清单（只观察）'], ...(state.market === 'CN' ? [['factor', '低风险', '低风险组合']] : []), ['panic', '恐慌日', '恐慌日'], ['news', '资讯', '资讯 · 公告 / 新闻 / 财报日历'],
        ['exec', '次日', '次日执行'], ['filter', '筛选', '条件筛选'], ['hist', '历史', '历史回看']];
      return h('div', { class: 'tabs', style: 'padding:0 8px;margin:0;align-items:center' }, ...tabs.map(([k, l, full]) =>
        h('button', { class: S.tab === k ? 'on' : '', title: full, onclick: () => { const was = S.tab; if (was === 'news' && k !== 'news') { S.news?.destroy(); S.news = null; } S.tab = k; render(); if (!ctx.currentSymbol && rightKindOf(was) !== rightKindOf(k)) showRight(); } }, l)),
        null);
    }

    async function recompute(e) {
      const b = e.currentTarget; b.disabled = true; b.textContent = '计算中…';
      try {
        await post('/scan/run', {}, { timeout: 300000 });
        if (!alive()) return;
        if (!HK) { try { S.mv = await loadMarketView(); if (!alive()) return; clear(brief); brief.append(marketBrief(S.mv)); } catch { /* 市场温度失败不影响清单 */ } }
        toast('已重新计算', 'ok');
        await load();
      } catch (err) { toast(err.message, 'bad'); b.disabled = false; b.textContent = '↻ 重新计算'; }
    }

    function renderList(d) {
      const run = d.run;
      if (!run) { el.append(HK ? emptyNoRunHK(d, S.hkst, load) : emptyNoRun(d, ctx, load, S.jobs)); return; }
      if (!run.official && !S.preview) {
        el.append(h('div', { style: 'padding:16px' },
          h('div', { class: 'alert bad' }, h('b', {}, '数据完整性闸门未通过，不生成观察清单。'),
            h('ul', { style: 'margin:6px 0 0 18px;padding:0' }, (run.gate.reasons || []).map(r => h('li', {}, r)))),
          h('div', { class: 'row mt' },
            h('button', { class: 'btn', onclick: () => load(true) }, '仅供参考：查看即时计算结果'),
            HK ? null : h('button', { class: 'btn admin-only', onclick: () => runJob('daily') }, '重新运行盘后任务（补拉数据）')),      // 港股没有盘后任务链（这个接口会被当成 A 股的），要补数据到「设置 → 数据更新」
          h('p', { class: 'hint mt' }, '宁可不出结果：上游数据缺失会让市场宽度与 RPS 排名悄悄失真（需求书 3.25.1）。「仅供参考」的结果不写入正式存档。')));
        return;
      }
      if (S.preview) el.append(h('div', { class: 'alert warn', style: 'margin:10px 16px' }, '仅供参考：数据不完整，此结果不计入正式存档。'));
      if (run.is_stale) el.append(h('div', { class: 'alert warn', style: 'margin:10px 16px' },
        `这是 ${run.scan_date} 收盘的清单，有效期至 ${run.valid_until || '下一交易日'} 开盘前——该交易日已过，仅作记录，不再作为可执行清单。`));
      const cands = d.candidates || [];
      const sum = run.summary || {};
      const preList = run.official && !run.is_stale ? (sum.pre_breakout || []) : [];
      S.navSyms = [...cands.map(c => c.symbol), ...preList.map(p => p.symbol)];
      if (sum.sentiment) el.append(sentimentBar(sum.sentiment));
      if (run.regime?.new_positions_allowed === false) {
        el.append(h('div', { class: 'alert bad', style: 'margin:10px 16px' }, h('b', {}, '市场环境：防守。'), ` 不开新仓（本次共有 ${sum.suppressed_by_regime ?? 0} 个形态信号被闸门挡下）。`));
      }
      if (!cands.length && !preList.length) {
        el.append(h('div', { class: 'empty' }, h('div', { class: 'big' }, '今日没有符合条件的候选'),
          h('div', {}, `交易池 ${sum.universe_l2 ?? '—'} 只，形态信号 ${sum.signals_today ?? 0} 个，风险剔除后 ${sum.n_after_exclusion ?? 0} 个。`), funnelNote(sum)),
          HK ? evidenceNoteHK() : evidenceNote(sum, S.fp?.allocation));
        return;
      }
      el.append(accountBox(d), h('div', { class: 'row between wrap small muted', style: 'padding:6px 16px' },
        h('span', {}, `交易池 ${sum.universe_l2} 只 → 突破 ${cands.length} 只` + (preList.length ? ` · 临界蓄势 ${preList.length} 只` : '')),
        h('span', { class: 'kbd-tip' }, '快捷键：↑/↓ 翻图' + (HK ? '' : ' · S 自选'))));
      el.append(HK ? evidenceNoteHK() : evidenceNote(sum, S.fp?.allocation));
      const groups = {};
      for (const c of cands) (groups[c.setup] ||= []).push(c);
      for (const g of SETUP_ORDER.filter(k => groups[k])) {
        el.append(h('div', { class: 'group-h' }, h('span', {}, SETUP_LABEL[g]), h('span', {}, groups[g].length + ' 只')));
        for (const c of groups[g]) el.append(candRow(c));
      }
      if (preList.length) {
        const copyPre = () => copyText('代码\t名称\t箱顶触发价\t短线止损\t建议股数\n' +
          preList.map(p => `${code(p.symbol)}\t${p.name}\t${fmtPrice(p.trigger_price)}\t${fmtPrice(p.stop_price)}\t${p.shares != null ? p.shares + '股' : '—'}`).join('\n'));
        el.append(h('div', { class: 'group-h' },
          h('span', {}, '临界蓄势 · 次日突破条件单 ', h('span', { class: 'badge ok', title: '8年A股IS/OOS实证：盘中突破10日箱顶条件单在2023~2026样本外 T+5 平均+0.95%/胜率54%，优于追高次日开盘' }, '实证优')),
          h('span', { class: 'row', style: 'gap:6px' }, h('span', {}, preList.length + ' 只'),
            h('button', { class: 'btn sm ghost', onclick: copyPre }, '复制条件单'))));
        for (const pb of preList) el.append(preBreakoutRow(pb));
      }
      el.append(funnelNote(sum));
    }

    function sentimentBar(st) {
      const isCN = state.market === 'CN';
      const tone = st.tone || 'flat';
      const pillCls = tone === 'bad' ? 'bad' : tone === 'warn' ? 'warn' : tone === 'ok' ? 'ok' : 'gray';
      const items = isCN
        ? [
          `涨停 ${st.limit_up ?? 0} / 跌停 ${st.limit_down ?? 0}`,
          st.broken_rate != null ? `炸板 ${(st.broken_rate * 100).toFixed(0)}%` : null,
          st.prev_lu_close != null ? `昨涨停溢价 ${fmtPct(st.prev_lu_close, 1)}` : null,
          st.max_streak ? `最高 ${st.max_streak} 连板` : null,
          st.amt_ratio_5d ? `量能 ${st.amt_ratio_5d.toFixed(2)}x` : null,
        ].filter(Boolean)
        : [
          `大涨(≥7%) ${st.limit_up ?? 0} / 大跌 ${st.limit_down ?? 0}`,
          st.adv_ratio != null ? `上涨占比 ${(st.adv_ratio * 100).toFixed(0)}%` : null,
          st.amt_ratio_5d ? `量能 ${st.amt_ratio_5d.toFixed(2)}x` : null,
        ].filter(Boolean);
      return h('div', { class: `sent-bar sent-${tone}` },
        h('div', { class: 'row between wrap', style: 'gap:6px' },
          h('span', { class: 'row', style: 'gap:6px' }, h('b', { class: 'small' }, '短线情绪'), h('span', { class: 'badge ' + pillCls }, st.phase || '—')),
          h('span', { class: 'small num muted' }, items.join(' · '))),
        st.note ? h('div', { class: 'tiny muted', style: 'margin-top:3px' }, st.note) : null);
    }

    function preBreakoutRow(pb) {
      return h('button', { class: 'list-item' + (S.sel === pb.symbol ? ' sel' : ''), dataset: { symbol: pb.symbol },
        onclick: () => selectSym(pb.symbol) },
        h('div', { class: 't1' },
          h('span', { class: 'name' }, pb.name), h('span', { class: 'code num' }, code(pb.symbol)),
          pb.watched ? h('span', { class: 'badge' }, '★') : null,
          pb.ind_sig_cnt >= 2 ? h('span', { class: 'badge accent', title: `所属行业「${pb.industry}」今日共有 ${pb.ind_sig_cnt} 只突破/蓄势共振` }, `共振×${pb.ind_sig_cnt}`) : null,
          h('span', { class: 'grow' }), h('span', { class: 'badge ok num' }, `距箱顶 +${((pb.gap_to_trigger || 0) * 100).toFixed(1)}%`)),
        h('div', { class: 'row wrap gap-s', style: 'margin-top:3px' },
          pb.industry ? h('span', { class: 'tag gray' }, pb.industry + (pb.ind_ret_5 != null ? ` 5日${fmtPct(pb.ind_ret_5, 1)}` : '')) : null,
          pb.vol_ratio != null ? h('span', { class: 'tag' }, `量比 ${pb.vol_ratio.toFixed(1)}`) : null,
          pb.atr_pct != null ? h('span', { class: 'tag' }, `ATR ${(pb.atr_pct * 100).toFixed(1)}%`) : null),
        h('div', { class: 't2 num' },
          h('span', { title: '券商条件单：次日盘中价格 ≥ 触发价才买入，没突破不买' }, '箱顶触发 ', h('b', {}, fmtPrice(pb.trigger_price))),
          h('span', {}, '紧止损 ', h('b', {}, fmtPrice(pb.stop_price)), `（-${((pb.stop_dist_pct || 0) * 100).toFixed(1)}%）`),
          pb.shares != null ? h('span', {}, `建议 ${pb.shares} 股`) : null));
    }

    function selectSym(sym) {
      S.sel = sym;
      [...el.querySelectorAll('.list-item, tr[data-symbol]')].forEach(x => x.classList.toggle('sel', x.dataset.symbol === sym));
      el.querySelector(`[data-symbol="${CSS.escape(sym)}"]`)?.scrollIntoView({ block: 'nearest' });
      showDetail(ctx, sym);
    }

    // 买法（取自当次扫描的配置）：next_open = 次日开盘直接买（默认，回测按此验证）；stop_entry = 价格 ≥ 触发价才买（条件单）
    const nextOpen = () => (S.data?.run?.entry_mode || 'next_open') === 'next_open';

    function candRow(c) {
      const row = h('button', { class: 'list-item' + (c.fit === false ? ' dim' : '') + (S.sel === c.symbol ? ' sel' : ''), dataset: { symbol: c.symbol },
        onclick: () => selectSym(c.symbol) },
        h('div', { class: 't1' },
          h('span', { class: 'name' }, c.name), h('span', { class: 'code num' }, code(c.symbol)),
          c.held ? h('span', { class: 'badge accent' }, '持仓') : null,
          c.watched ? h('span', { class: 'watch-star', title: '已自选' }, ico('starFill')) : null,
          c.ind_sig_cnt >= 2 ? h('span', { class: 'badge accent', title: `同行业「${c.industry}」今日共有 ${c.ind_sig_cnt} 只突破/蓄势共振` }, `共振×${c.ind_sig_cnt}`) : null,
          h('span', { class: 'grow' }), h('span', { class: 'score' }, fmtNum(c.score, 0))),
        h('div', { class: 't2 num' },
          nextOpen() ? h('span', { title: '次日开盘买，参考今日收盘价' }, '参考 ', h('b', {}, fmtPrice(c.entry_ref ?? c.close)))
            : h('span', { title: '条件单触发价' }, '触发 ', h('b', {}, fmtPrice(c.trigger_price))),
          h('span', {}, '止损 ', h('b', {}, fmtPrice(c.stop_price)), `（${fmtPct(-(c.stop_dist_pct ?? NaN), 1)}）`),
          c.shares != null ? h('span', {}, `建议 ${c.shares} 股`) : null,
          HK && c.lot ? h('span', {}, `每手 ${c.lot} 股`) : null),
        h('div', { class: 'row wrap gap-s', style: 'margin-top:4px' },
          c.industry ? h('span', { class: 'tag' }, c.industry + (c.ind_ret_5 != null ? ` ${fmtPct(c.ind_ret_5, 1)}` : '')) : null,
          ...(c.reasons || []).slice(1, 3).map(r => h('span', { class: 'tag' }, r)),
          ...(c.warn_tags || []).map(w => h('span', { class: 'tag warn-tag' }, w))),
        HK && !c.lot ? h('div', { class: 'small', style: 'color:var(--warn);margin-top:2px' }, '每手股数未查到，下单前请按整手取整') : null,
        c.fit === false ? h('div', { class: 'small', style: 'color:var(--warn);margin-top:2px' }, '未列入执行：' + c.skip_reason) : null,
        c.outcome && c.outcome.filled ? h('div', { class: 't2 num' }, h('span', {}, '后续：'),
          ...[['1d', 'ret_1d'], ['5d', 'ret_5d'], ['20d', 'ret_20d']].map(([l, k]) => c.outcome[k] != null ? h('span', { class: dirClass(c.outcome[k]) }, `${l} ${fmtPct(c.outcome[k])}`) : null)) : null);
      return row;
    }

    /** 没录入账户资金时：清单顶部直接填，填完自动算每只股票的操作。 */
    function accountBox(d) {
      if (d.account?.equity && HK) {
        let v = '';
        return h('div', { class: 'small muted', style: 'padding:6px 16px' }, `按账户资金 ${fmtMoney(d.account.equity)}、每笔最多亏 ${fmtPct(d.account.risk_per_trade, 2, false)}（${fmtMoney(d.account.equity * d.account.risk_per_trade)}）计算操作。`,
          h('input', { type: 'number', min: 1000, step: 1000, placeholder: '改资金', style: 'width:100px;margin:0 6px', oninput: e => { v = e.target.value; } }),
          h('button', { class: 'btn sm', onclick: async () => {
            if (!(+v >= 1000)) { toast(`请输入资金（${cur}），至少 1000`, 'bad'); return; }
            try { await put('/account', { equity: +v, cash: +v, risk_per_trade: d.account.risk_per_trade }); toast('已保存，正在计算', 'ok'); load(); } catch (e) { toast(e.message, 'bad'); }
          } }, '保存'));
      }
      if (d.account?.equity) {
        return h('div', { class: 'small muted', style: 'padding:6px 16px' }, `按账户资金 ${fmtMoney(d.account.equity)}、每笔最多亏 ${fmtPct(d.account.risk_per_trade, 2, false)}（${fmtMoney(d.account.equity * d.account.risk_per_trade)}）计算操作。`,
          h('a', { href: '#/portfolio', style: 'margin-left:6px' }, '修改'));
      }
      const f = { eq: '' };
      return h('div', { class: 'alert info', style: 'margin:8px 16px;font-size:12px' },
        h('div', {}, h('b', {}, '填一下账户资金，就能算出每只股票明天买几股：'), HK ? `每笔最多亏 = 资金 × 0.75%（100 万 = 7,500 港元；这个比例是 A 股回测校准的，港股还没有验证过）。` : '每笔最多亏 = 资金 × 0.75%（10 万 = 750 元，回测校准；可在「持仓」页改）。'),
        h('div', { class: 'row mt-s', style: 'gap:6px' },
          h('input', { type: 'number', min: 1000, step: 1000, placeholder: HK ? '例如 1000000' : '例如 100000', style: 'width:140px', oninput: e => { f.eq = e.target.value; } }), h('span', {}, cur),
          h('button', { class: 'btn sm primary', onclick: async () => {
            const eq = +f.eq;
            if (!(eq >= 1000)) { toast(`请输入资金（${cur}），至少 1000`, 'bad'); return; }
            try { await put('/account', { equity: eq, cash: eq, risk_per_trade: d.account?.risk_per_trade ?? 0.0075 }); toast('已保存，正在计算', 'ok'); load(); }
            catch (e) { toast(e.message, 'bad'); }
          } }, '保存并计算')));
    }

    // 恐慌日（ETF 优先）：A 股市场温度 < 15% / 美股 VIX >= 25 的日子。回测里这种日子之后直接买宽基指数 / ETF 明显好于平时；
    // 站上 200 日线且 RSI14<30 的超跌股名单相对直接买指数没有显著的额外好处，所以折叠在下面当「进攻版」，仅供参考（config.yaml panic）
    async function renderPanic(d) {
      const p = d.run?.summary?.panic;
      const box = h('div', { style: 'padding:12px 16px' });
      el.append(box);
      const pct0 = v => (v == null ? '—' : (v * 100).toFixed(0) + '%');
      const sgn = v => (v == null ? '—' : (v > 0 ? '+' : '') + (v * 100).toFixed(1) + '%');
      if (!p) { box.append(h('div', { class: 'alert warn' }, '最近一次扫描里没有恐慌日数据（这个功能上线之前的扫描）。重新扫描一次即可。')); return; }
      const vix = p.trigger === 'vix';
      const title = p.active
        ? (vix ? `恐慌日：VIX ${p.vix?.toFixed(1)}（不低于 ${p.cut}）` : `恐慌日：市场温度 ${pct0(p.b20)}（低于 ${pct0(p.cut)}）`)
        : (vix ? `今天不是恐慌日（VIX ${p.vix?.toFixed(1) ?? '—'}，触发线 ${p.cut}）` : `今天不是恐慌日（市场温度 ${pct0(p.b20)}，触发线 ${pct0(p.cut)}）`);
      const items = p.etf?.items || [];
      const mv = S.mv?.status === 'ok' ? S.mv : null;
      const ruleOf = it => mv?.indices?.find(i => it.name.startsWith(i.name))?.washout;
      const etfLine = (lab, x) => (x ? h('div', { class: 'pe-row' }, h('span', { class: 'pe-lab' }, lab),
        h('div', {}, h('div', { class: 'num pe-main' }, h('b', { class: dirClass(x.mean) }, sgn(x.mean)), ` · 胜率 ${pct0(x.win)}`),
          h('div', { class: 'tiny muted' }, `平时 ${sgn(x.base_mean)} · ${pct0(x.base_win)}；多出 ${sgn(x.diff_mean)}（${sgn(x.diff_lo)} ~ ${sgn(x.diff_hi)}）`))) : null);
      const etfTable = items.length ? h('div', { class: 'mt-s' }, items.map(it => {
        const w = ruleOf(it);
        return h('div', { class: 'pe-item' },
          h('div', { class: 'row between' }, h('b', {}, it.name), h('span', { class: 'tiny muted' }, it.etf)),
          etfLine('5 天', it.hold?.['5']), etfLine('20 天', it.hold?.['20']),
          h('div', { class: 'tiny muted', style: 'margin-top:3px' }, `最差的一段（按行情段平均）：5 天 ${sgn(it.hold?.['5']?.worst)}，20 天 ${sgn(it.hold?.['20']?.worst)}`),
          it.real ? h('div', { class: 'tiny', style: 'margin-top:3px' }, h('b', {}, `实际可买的 ${it.real.code} ${it.real.name}（真实成交价，${it.real.from} 起）：`),
            `5 天比平时多 ${sgn(it.real.hold?.['5']?.diff)}（${sgn(it.real.hold?.['5']?.lo)} ~ ${sgn(it.real.hold?.['5']?.hi)}），20 天多 ${sgn(it.real.hold?.['20']?.diff)}（${sgn(it.real.hold?.['20']?.lo)} ~ ${sgn(it.real.hold?.['20']?.hi)}）。`
            + (it.real.hold?.['20']?.vs_us ? `QDII 有溢价和汇率：同一批恐慌日里，它比 ${it.real.hold['20'].vs_us.ticker} 平均少涨 ${sgn(-it.real.hold['20'].vs_us.mean_gap)}（20 天），单次相差最多 ${sgn(it.real.hold['20'].vs_us.worst)}，买入价可能明显偏离净值。` : '')) : null,
          w ? h('div', { class: 'tiny', style: 'margin-top:3px' }, h('b', {}, 'ETF 规则里的抄底仓：'), w.text) : null);
      })) : null;
      const stale = p.evidence_age_days != null && p.evidence_age_days > 180;
      const note = h('p', { class: 'hint mt-s' }, `回测 2018~2026，按「行情段」统计（相隔不超过 5 个交易日的恐慌日算一段，每段一个结果；A 股约 34 段、美股约 25 段），次日开盘买入、扣 0.1% 成本。`
        + '「平时」= 非恐慌日；「多」= 恐慌日之后比平时多出的平均涨跌，括号是 90% 可信范围——范围不含 0 才算有把握。样本内（前 60%）和样本外（后 40%）方向一致。'
        + '注意这是「每段平均」：如果只在每轮恐慌的第一个恐慌日一次买完，结果没有这么好，见下面「怎么买更好」。这是历史统计，不是保证，也不是投资建议。',
        h('span', { style: stale ? 'color:var(--warn)' : '' }, ` 统计生成于 ${p.etf?.generated ?? '—'}${stale ? `（已 ${p.evidence_age_days} 天没更新，建议重新运行 tools/panic_etf_baseline.py --write）` : ''}。`));

      // 怎么买：本轮恐慌第几天 + 每天买 1/10 的计划 + 长历史检验
      const run = p.run, plan = p.plan?.items || [];
      const budgetKey = 'panicBudget.' + state.market;
      let budget = prefs.get(budgetKey, '');
      const perShare = h('span', { class: 'num muted' });
      const showShare = () => { perShare.textContent = +budget > 0 ? `每份约 ${fmtMoney(+budget / 10)}` : ''; };
      showShare();
      const planItem = it => {
        const f5 = it.first?.['5'], f20 = it.first?.['20'], d5 = it.dca?.['5'], d20 = it.dca?.['20'];
        return h('div', { class: 'pe-item' }, h('div', {}, h('b', {}, it.name), h('span', { class: 'tiny muted' }, '  ' + it.span)),
          f5 ? h('div', { class: 'small', style: 'margin-top:4px' }, h('b', {}, '第一个恐慌日一次买完：'),
            `5 天平均 ${sgn(f5.first_mean)}（比平时多 ${sgn(f5.first_diff)}，${sgn(f5.first_lo)} ~ ${sgn(f5.first_hi)}）；20 天平均 ${sgn(f20?.first_mean)}（多 ${sgn(f20?.first_diff)}，${sgn(f20?.first_lo)} ~ ${sgn(f20?.first_hi)}）。共 ${f5.segs} 轮，一轮恐慌的中位数 ${f5.median_days} 天；`
            + `最差几次（20 天）：${(f20?.first_worst || []).slice(0, 3).map(w => `${w[0]} ${sgn(w[1])}`).join('、')}。`) : null,
          d5 ? h('div', { class: 'small', style: 'margin-top:4px' }, h('b', {}, '恐慌持续时每天买 1/10、最多买 10 天：'),
            `买到的部分，5 天比平时多 ${sgn(d5.diff)}（${sgn(d5.lo)} ~ ${sgn(d5.hi)}）；20 天多 ${sgn(d20?.diff)}（${sgn(d20?.lo)} ~ ${sgn(d20?.hi)}）。`) : null);
      };
      const planBox = h('div', { class: 'mt-s' },
        p.active && run ? h('div', { class: 'alert info', style: 'font-size:12.5px' }, h('b', {}, `本轮恐慌第 ${run.n} 个恐慌日（${run.start} 起）。`),
          run.n <= 10 ? `按计划：今天买预算的 1/10（第 ${run.n}/10 份）；恐慌结束就停。` : '已经买满 10 份，本轮不再加仓。',
          h('div', { class: 'row mt-s', style: 'gap:6px;flex-wrap:wrap' }, '你打算用多少钱买（元）：',
            h('input', { type: 'number', min: 0, step: 1000, value: budget, style: 'width:120px', oninput: e => { budget = e.target.value; prefs.set(budgetKey, budget); showShare(); } }), perShare)) : null,
        h('details', { class: 'mt-s', open: p.active ? true : null }, h('summary', {}, '怎么买更好？长历史检验（美股 1990 年起、沪深300 2005 年起）'),
          h('div', { class: 'small', style: 'margin:6px 0;line-height:1.7' }, h('b', {}, '结论（保守口径）：'),
            '① 别在第一个恐慌日一次买完——这样买没有优势，而且 2008、2015、2020 年曾在 20 天内亏 17%~31%；'
            + '② 恐慌持续的每个交易日买一小份、最多买 10 天，历史上这样买到的部分，比平时买多赚约 0.8~1.7 个百分点；'
            + '③ 恐慌往往只持续几天（一轮的中位数美股约 9 天、A 股约 3 天），预算常常用不完，所以它更像「把本来就要买的钱，放到恐慌日买」，不是额外的收益来源，剩下的钱照常处理，不要为了抄底借钱或加杠杆；'
            + '④ A 股 2005~2016 的检验里（温度没有这么早的数据，用走势近似）持有 20 天没有优势，所以 A 股只建议当 5 天以内的依据。'),
          ...plan.map(planItem)));
      box.append(h('div', { class: 'card ' + (p.active ? '' : 'soft'), style: p.active ? 'border-left:3px solid var(--warn)' : '' },
        h('div', { class: 'row between' }, h('h3', {}, title),
          evBadge('中', '平均而言有效：约 25~80 段行情、样本内外方向一致、美股拉到 1990 年也成立。但买入时点难选（第一个恐慌日一次买入没有优势）、A 股 2005~2016 的 20 天不成立；做过很多次检验，已按保守口径处理。')),
        h('div', { class: p.active ? 'act-b mt-s' : 'small mt-s' }, p.active ? '宽基 ETF 可以分批加仓（每个恐慌日买一小份）。' : '平时这一栏不用做任何事。恐慌日来了，会提示宽基 ETF 可以分批加仓。'),
        planBox, p.active ? null : h('div', { class: 'hint mt' }, '下面是历史上恐慌日之后，直接买宽基指数 / ETF 的表现：'), etfTable, note));

      // 超跌股名单（进攻版）：折叠，仅供参考
      const rows = (p.rows || []).map(r => h('tr', { style: 'cursor:pointer', onclick: () => showDetail(ctx, r.symbol) }, h('td', {}, r.name || r.symbol),
        h('td', { class: 'small muted' }, code(r.symbol)), h('td', { class: 'num' }, fmtPrice(r.close)), h('td', { class: 'num' }, r.rsi14 == null ? '—' : r.rsi14.toFixed(0)),
        h('td', { class: 'num ' + dirClass(r.ret_5) }, fmtPct(r.ret_5, 1))));
      box.append(h('details', { class: 'card mt' }, h('summary', {}, p.active ? `超跌股名单（进攻版，仅供参考）· ${p.total} 只` : '超跌股名单（进攻版，仅供参考）· 今天没有'),
        h('p', { class: 'hint mt-s' }, p.evidence),
        p.active ? h('div', { class: 'small', style: 'margin:6px 0' }, `站上 200 日线、RSI14<30 的超跌股共 ${p.total} 只（按成交额从大到小列前 ${(p.rows || []).length} 只）。名单平均涨幅可能更高，但波动大得多，相对直接买指数没有显著的额外好处；想参与建议小仓位、分散、自己设止损。`) : null,
        p.active ? h('table', { class: 'tbl small' }, h('thead', {}, h('tr', {}, ['名称', '代码', '收盘', 'RSI14', '5日涨跌'].map(x => h('th', {}, x)))), h('tbody', {}, rows)) : null));

      const hist = h('div', { class: 'mt' }, h('span', { class: 'spinner' }));
      box.append(hist);
      let r;
      try { r = await get('/scan/history'); } catch (e) { clear(hist); hist.append(h('div', { class: 'alert bad' }, e.message)); return; }
      clear(hist);
      const o = r.panic_overall || {}, E = r.panic_etf || {};
      const seg = (x, k) => (x?.[k]?.win != null ? `${pct0(x[k].win)}（${x[k].segs} 段）` : '—');
      const line = (name, x, a5, a20) => h('tr', {}, h('td', {}, h('b', {}, name)), h('td', { class: 'num ' + dirClass(a5) }, sgn(a5)), h('td', { class: 'num' }, seg(x, 's5')),
        h('td', { class: 'num ' + dirClass(a20) }, sgn(a20)), h('td', { class: 'num' }, seg(x, 's20')));
      hist.append(h('div', { class: 'card soft' }, h('h3', {}, '恐慌日之后的真实结果（软件自己存档的）'),
        h('div', { class: 'tbl-wrap mt-s' }, h('table', { class: 'tbl small' }, h('thead', {}, h('tr', {}, ['买什么', 'T+5 平均', 'T+5 按行情段胜率', 'T+20 平均', 'T+20 按行情段胜率'].map((t, i) => h('th', { class: i ? 'r' : '' }, t)))),
          h('tbody', {}, ...Object.entries(E).map(([n, x]) => line(n, x, x.a5, x.a20)), line('超跌股名单', o, o.a5, o.a20)))),
        h('p', { class: 'hint mt-s' }, `只记录这个功能上线之后真正出现的恐慌日：次日开盘买入，T+5 / T+20 = 第 5 / 20 个交易日收盘相对买入价的涨跌（前复权，未扣交易成本）。超跌股名单共 ${o.n5 ?? 0} 只有 T+5 结果、${o.n20 ?? 0} 只有 T+20 结果。`
          + '同一个恐慌日里的股票同涨同跌，相隔不超过 5 个交易日的恐慌日也是同一段行情，所以看「按行情段」（一段 = 一个结果）。上面的历史统计能否重现要看这里；样本少时请勿下结论。')));
      if (!(r.panic || []).length) { hist.append(h('div', { class: 'empty mt' }, '还没有出现过恐慌日的存档。')); return; }
      hist.append(h('h3', { class: 'mt' }, '每个恐慌日的超跌股名单结果'), h('div', { class: 'tbl-wrap mt-s' }, h('table', {}, h('thead', {}, h('tr', {}, ['恐慌日', state.market === 'US' ? 'VIX' : '温度', '只数', 'T+5 平均', 'T+5 胜率', 'T+20 平均', 'T+20 胜率'].map((t, i) => h('th', { class: i ? 'r' : '' }, t)))),
        h('tbody', {}, r.panic.map(x => h('tr', {}, h('td', { class: 'num' }, x.date), h('td', { class: 'num' }, state.market === 'US' ? (x.vix?.toFixed(1) ?? '—') : pct0(x.b20)), h('td', { class: 'num' }, x.n),
          h('td', { class: 'num ' + dirClass(x.a5) }, fmtPct(x.a5, 1)), h('td', { class: 'num' }, x.w5 != null ? fmtPct(x.w5, 0, false) : '待回填'),
          h('td', { class: 'num ' + dirClass(x.a20) }, fmtPct(x.a20, 1)), h('td', { class: 'num' }, x.w20 != null ? fmtPct(x.w20, 0, false) : '待回填')))))));
    }

    function funnelNote(sum) {
      const ex = sum.excluded || {};
      const bits = [];
      if (ex.held) bits.push(`已持有 ${ex.held}`); if (ex.limit_up) bits.push(`涨停/次日难成交 ${ex.limit_up}`);
      if (ex.earnings) bits.push(`财报窗口 ${ex.earnings}`); if (ex.anomaly) bits.push(`数据异常 ${ex.anomaly}`);
      return h('div', { class: 'hint', style: 'padding:10px 16px' },
        bits.length ? '风险剔除：' + bits.join('，') + '。' : '',
        HK ? ' 港股没有财报日历和行业数据：不排除「马上要发财报」的股票，请自己看一眼公告；同行业最多几只的限制也不起作用。' : '',
        sum.earnings_data === false ? (sum.earnings_failed ? ` ⚠ ${sum.earnings_failed} 只候选的财报日历获取失败（上游不可用），未做财报窗口排除。` : '') : '');
    }

    function renderExec(d) {
      const cands = (d.candidates || []).filter(c => c.fit !== false);
      if (!d.run?.official || !cands.length) { el.append(h('div', { class: 'empty' }, '没有可执行的清单。')); return; }
      const acct = cands.some(c => c.shares != null);
      const no = nextOpen();
      const buyCol = no ? '参考价（今日收盘）' : '触发价';
      const buyPx = c => (no ? (c.entry_ref ?? c.close) : c.trigger_price);
      const lines = cands.map(c => `${code(c.symbol)}\t${c.name}\t${no ? '次日开盘买，参考价' : '触发价'} ${fmtPrice(buyPx(c))}\t止损价 ${fmtPrice(c.stop_price)}\t${c.shares != null ? c.shares + '股' : '—'}`);   // 港股同样适用
      el.append(h('div', { style: 'padding:12px 16px' },
        h('div', { class: 'row between' }, h('h3', {}, `次日（${d.run.valid_until || '下一交易日'}）执行参数`),
          h('button', { class: 'btn sm', onclick: () => copyText(`代码\t名称\t${buyCol}\t止损价\t股数\n` + lines.join('\n')) }, '一键复制')),
        h('div', { class: 'alert info small', style: 'margin:6px 0 8px' }, no
          ? h('span', {}, h('b', {}, '怎么买：'), '下一个交易日开盘买入（集合竞价或开盘后挂单）。参考价是今天的收盘价，只用来算止损距离和股数。',
            h('br'), h('b', {}, '高开了怎么办：'), '照样买，但要少买——股数 = 「最多亏」÷（开盘价 − 止损价），按整手向下取整，只少不多。这样无论高开多少，打到止损时亏的钱都不超过计划；高开太多、算出来不足一手就放弃。' + (HK ? '（这是 A 股回测验证过的做法；港股没有验证过。）' : '（回测验证：这样做回撤更小、收益基本不变；「高开就不买」没有稳定好处。）'),
            h('br'), h('b', {}, '怎么卖：'), HK ? '买入后在券商端挂条件单「价格 ≤ 止损价 卖出」。港股的持仓与移动止损还没做，要自己盯着；止损价已按港交所价位取整。' : '买入后在券商端挂两张条件单：「价格 ≤ 止损价 卖出」和「价格 ≥ 止盈价 卖出」（止盈价 = 你的实际买入价 × 1.10）；之后到「持仓」页看每天更新的移动止损。')
          : h('span', {}, h('b', {}, '怎么买：'), '在券商端设条件单「价格 ≥ 触发价 买入」，只在下一个交易日有效，没触发就作废（追不上就不追）。',
            h('br'), h('b', {}, '怎么卖：'), '成交后设「价格 ≤ 止损价 卖出」的条件单。')),
        h('p', { class: 'hint' }, (HK ? '港股股数按每手股数取整；每手没查到的是理论股数，下单前请自己按券商里的每手取整。' : state.market === 'US' ? '美股按整股取整。' : 'A 股股数已按整手取整。') + '系统不接券商下单。',
          acct ? '' : (HK ? ' 尚未录入账户资金，股数为空（回到「个股观察」标签，在清单上方填一次）。' : ' 尚未录入账户净值，股数为空（到「持仓」页录入账户参数）。')),
        ...cands.map(c => {
          const tp = c.take_profit ?? (c.entry_ref ? c.entry_ref * 1.10 : null);
          return h('div', { class: 'exec-card' },
            h('div', { class: 'row between' }, h('span', {}, h('b', {}, c.name), h('span', { class: 'muted num' }, ' ' + code(c.symbol))),
              HK ? null : h('button', { class: 'btn sm primary', title: '在券商成交后点这里记录（填实际成交价，表单会提示最多该买几股）', onclick: () => openTradeForm({
                symbol: c.symbol, name: c.name, side: 'buy', price: c.entry_ref, initial_stop: c.stop_price, setup: c.setup, signal_run_id: d.run.run_id,
                planned_trigger: c.trigger_price, shares: c.shares, risk_amount: c.op?.risk_budget ?? c.risk_amount, regime: d.run.regime?.state, onDone: load }) }, '成交了')),
            h('div', { class: 'num small' }, `${no ? '参考价' : '触发价'} `, h('b', {}, fmtPrice(buyPx(c))), '　止损 ', h('b', {}, fmtPrice(c.stop_price)),
              HK ? null : ['　止盈 ', h('b', { title: '按参考价估算；实际 = 你的买入价 × 1.10' }, fmtPrice(tp))]),
            h('div', { class: 'num small muted' }, c.shares != null ? `平开买 ${c.shares} 股 · 碰到止损最多亏 ${fmtMoney(c.risk_amount)}` : '填账户资金后显示股数',
              '　', h('a', { href: '#', onclick: e => { e.preventDefault(); S.tab = 'list'; S.sel = c.symbol; render(); showDetail(ctx, c.symbol); } }, '各种开盘价买多少 →')));
        }),
        HK ? null : h('div', { class: 'row mt' }, h('button', { class: 'btn', onclick: async () => {
          const syms = cands.filter(c => !c.watched).map(c => ({ symbol: c.symbol })); if (!syms.length) return toast('都已在自选');
          await put('/watchlist', { add: syms }); await ctx.reloadWatch(); toast(`已加入 ${syms.length} 只到自选`, 'ok'); load();
        } }, '全部加入自选'))));
    }

    async function renderFilter() {
      const baseF = () => ({ min_rps20: '', min_vol_ratio: '', max_vol_ratio: '', max_atr_pct: '', min_ret1: '', max_ret1: '', min_ret5: '', max_ret5: '',
        min_turnover: '', max_turnover: '', max_bias_ma5: '', max_rsi14: '', max_dist_52w_high: '', min_amount_wan: '', industry: '',
        above_ma20: false, above_ma50: true, ma20_gt_ma50: false, breakout20: false, near_box10: false, had_big_yang_5d: false, sort: 'lowrisk' });
      const F = S.filter ||= baseF();
      const num = (k, label, ph) => h('label', { class: 'f' }, label, h('input', { type: 'number', step: 'any', placeholder: ph || '', value: F[k] ?? '', oninput: e => { F[k] = e.target.value; } }));
      const chk = (k, label) => h('label', { class: 'chk' }, h('input', { type: 'checkbox', checked: F[k] ? true : null, onchange: e => { F[k] = e.target.checked; } }), label);
      const userPresets = () => prefs.get('filterPresets', []);
      const applyPreset = cond => { Object.assign(F, baseF(), cond); render(); };
      const savePreset = () => {
        const name = prompt('给当前短线筛选方案起个名字：');
        if (!name || !name.trim()) return;
        const list = userPresets().filter(x => x.name !== name.trim());
        list.unshift({ name: name.trim(), cond: { ...F } });
        prefs.set('filterPresets', list.slice(0, 12));
        toast('方案已保存', 'ok'); render();
      };
      const indSel = h('select', { onchange: e => { F.industry = e.target.value; } },
        [['', '全部行业'], ...(S.industries || []).map(x => [x, x])].map(([v, l]) => h('option', { value: v, selected: F.industry === v ? true : null }, l)));
      const out = h('div', {});
      const presetBar = h('div', { class: 'preset-bar' },
        ...FILTER_PRESETS.map(p => h('button', { class: 'btn sm', title: p.tip, onclick: () => { applyPreset(p.cond); } }, p.name)),
        ...userPresets().map(p => h('span', { class: 'row', style: 'gap:2px' },
          h('button', { class: 'btn sm ghost', onclick: () => applyPreset(p.cond) }, '★ ' + p.name),
          h('button', { class: 'btn sm ghost danger', title: '删除方案', onclick: () => { prefs.set('filterPresets', userPresets().filter(x => x.name !== p.name)); render(); } }, '×'))));
      el.append(h('div', { style: 'padding:12px 16px' },
        h('div', { class: 'row between wrap' }, h('b', { class: 'small' }, '短线快捷模板'), h('span', { class: 'kbd-tip' }, '↑/↓ 翻图 · S 自选')),
        presetBar,
        h('div', { class: 'grid c2 mt-s' },
          num('min_ret1', '当日涨幅 ≥（%）'), num('max_ret1', '当日涨幅 ≤（%，防追高）'),
          num('min_ret5', '5日涨幅 ≥（%）'), num('max_ret5', '5日涨幅 ≤（%）'),
          num('min_vol_ratio', '量比 ≥'), num('max_vol_ratio', '量比 ≤（防爆量/缩量）'),
          num('min_turnover', '换手率 ≥（%）'), num('max_turnover', '换手率 ≤（%）'),
          num('max_bias_ma5', '距MA5乖离 ≤（%）'), num('max_atr_pct', 'ATR% ≤（%）'),
          num('min_rps20', 'RPS20 ≥'), num('max_rsi14', 'RSI14 ≤'),
          num('max_dist_52w_high', '距52周高 ≤（%）'), num('min_amount_wan', '20日均额 ≥（万元）'),
          h('label', { class: 'f' }, '所属行业', indSel),
          h('label', { class: 'f' }, '排序方式', h('select', { onchange: e => { F.sort = e.target.value; } }, [
            ['lowrisk', '低换手 + 低波动（推荐）'], ['box_gap', '距10日箱顶最近（蓄势）'], ['bias_ma5', '贴近MA5优先（低吸）'],
            ['ret_1', '当日涨幅'], ['ret_5', '5日涨幅'], ['vol_ratio', '量比'], ['rps_20', 'RPS20'], ['ret_20', '20日涨幅'],
          ].map(([v, l]) => h('option', { value: v, selected: F.sort === v ? true : null }, l))))),
        h('div', { class: 'row wrap mt-s', style: 'gap:10px' },
          chk('near_box10', '临界蓄势（距10日箱顶≤2.5%）'), chk('had_big_yang_5d', '近5日有强阳（≥7%）'),
          chk('above_ma20', '收盘 > MA20'), chk('above_ma50', '收盘 > MA50'), chk('ma20_gt_ma50', 'MA20 > MA50'), chk('breakout20', '突破20日高点')),
        h('div', { class: 'row wrap mt', style: 'gap:8px' },
          h('button', { class: 'btn primary', onclick: run }, '筛选'),
          h('button', { class: 'btn sm', onclick: savePreset }, '保存方案'),
          h('button', { class: 'btn sm ghost', onclick: () => { S.filter = baseF(); render(); } }, '重置')), out));
      async function run() {
        clear(out); out.append(h('div', { class: 'empty' }, h('span', { class: 'spinner' })));
        try {
          const r = await post('/analysis', { conditions: F, sort: F.sort, limit: 120 });
          if (r.industries?.length && !S.industries?.length) {
            S.industries = r.industries;
            indSel.replaceChildren(...[['', '全部行业'], ...S.industries.map(x => [x, x])].map(([v, l]) => h('option', { value: v, selected: F.industry === v ? true : null }, l)));
          }
          S.filterItems = r.items || [];
          S.navSyms = S.filterItems.map(it => it.symbol);
          clear(out);
          out.append(h('div', { class: 'row between wrap mt', style: 'gap:6px' },
            h('span', { class: 'hint' }, `交易池 ${r.universe} 只，命中 ${r.total} 只${r.total > r.items.length ? `（显示前 ${r.items.length}）` : ''} · ${r.date}`),
            r.items.length ? h('button', { class: 'btn sm', onclick: async () => {
              const add = r.items.slice(0, 30).filter(x => !ctx.watchSet.has(x.symbol)).map(x => ({ symbol: x.symbol }));
              if (!add.length) return toast('前 30 只均已在自选');
              await put('/watchlist', { add }); await ctx.reloadWatch(); toast(`已批量加入 ${add.length} 只到自选`, 'ok');
            } }, `批量加自选（前${Math.min(30, r.items.length)}）`) : null),
            h('div', { class: 'tbl-wrap mt-s' }, h('table', {}, h('thead', {}, h('tr', {}, ['名称', '现价', '当日', '5日', '量比', '换手', '距箱顶'].map((t, i) => h('th', { class: i ? 'r' : '' }, t)))),
              h('tbody', {}, r.items.map(it => h('tr', { class: S.sel === it.symbol ? 'sel' : '', dataset: { symbol: it.symbol }, style: 'cursor:pointer', onclick: () => selectSym(it.symbol) },
                h('td', {}, it.name, h('span', { class: 'muted small num' }, ' ' + code(it.symbol))),
                h('td', { class: 'num' }, fmtPrice(it.close)),
                h('td', { class: 'num ' + dirClass(it.ret_1) }, fmtPct(it.ret_1, 1)),
                h('td', { class: 'num ' + dirClass(it.ret_5) }, fmtPct(it.ret_5, 1)),
                h('td', { class: 'num' }, fmtNum(it.vol_ratio, 1)),
                h('td', { class: 'num' }, it.turnover != null ? it.turnover.toFixed(1) + '%' : '—'),
                h('td', { class: 'num' }, it.box_gap != null && it.box_gap >= 0 ? `+${(it.box_gap * 100).toFixed(1)}%` : '已破')))))));
        } catch (e) { clear(out); out.append(h('div', { class: 'alert bad mt' }, e.message)); }
      }
      if (S.filterItems?.length && S.tab === 'filter') S.navSyms = S.filterItems.map(it => it.symbol);
    }

    async function renderHistory() {
      const box = h('div', { style: 'padding:12px 16px' }, h('span', { class: 'spinner' }));
      el.append(box);
      let r;
      try { r = await get('/scan/history'); } catch (e) { clear(box); box.append(h('div', { class: 'alert bad' }, e.message)); return; }
      clear(box);
      const o = r.overall || {};
      box.append(h('div', { class: 'hint', style: 'margin-bottom:10px' }, '下面只是平均涨跌，没有和「同期买指数」比。要看信号到底有没有比不用它更好 → ', h('a', { href: '#/market/backtest/score' }, '实盘成绩单')));
      box.append(h('div', { class: 'card soft' }, h('h3', {}, '选股器自身表现（真实前向收益）'),
        h('div', { class: 'grid c4 mt-s' }, ...[['T+1', 'a1'], ['T+3', 'a3'], ['T+5', 'a5'], ['T+10', 'a10']].map(([l, k]) => kvEl('平均 ' + l, fmtPct(o[k]), dirClass(o[k])))),
        h('div', { class: 'grid c4 mt-s' }, kvEl('T+20 平均', fmtPct(o.a20), dirClass(o.a20)), kvEl('T+5 胜率', o.w5 != null ? fmtPct(o.w5, 0, false) : '—'), kvEl('T+20 胜率', o.w20 != null ? fmtPct(o.w20, 0, false) : '—'), kvEl('样本', String(o.n ?? 0))),
        h('p', { class: 'hint mt-s' }, '这不是回测：这里是每天盘后真实给出、并存档的观察清单，按「次日开盘价买入」记下之后第 1 / 3 / 5 / 10 / 20 个交易日的实际涨跌——相当于选股器自己的实盘成绩单。'
          + '用的是当时存档的清单，不是拿今天的数据重算。样本少时请勿下结论。')));
      box.append(h('div', { class: 'tbl-wrap mt' }, h('table', {}, h('thead', {}, h('tr', {}, ['日期', '状态', '环境', '候选', 'T+5', 'T+20', ''].map((t, i) => h('th', { class: i > 2 && i < 6 ? 'r' : '' }, t)))),
        h('tbody', {}, r.runs.map(x => h('tr', {}, h('td', { class: 'num' }, x.scan_date), h('td', {}, h('span', { class: 'badge ' + (x.official ? 'ok' : 'bad') }, x.official ? 'PASS' : 'INCOMPLETE')),
          h('td', {}, REGIME[x.regime]?.[0] || x.regime), h('td', { class: 'num' }, x.n_candidates), h('td', { class: 'num ' + dirClass(x.outcome?.a5) }, fmtPct(x.outcome?.a5, 1)),
          h('td', { class: 'num ' + dirClass(x.outcome?.a20) }, fmtPct(x.outcome?.a20, 1)),
          h('td', {}, h('button', { class: 'btn sm ghost', onclick: async () => { S.tab = 'list'; const dd = await get('/scan', { run_id: x.run_id }); S.data = dd; render(); } }, '查看'))))))));
    }

    async function runJob(task) {
      const r = await post('/jobs/' + task, {}); toast(r.message || '已启动', r.ok ? 'ok' : 'bad');
      ctx.pollJobs?.();
    }

    const onKey = async e => {
      if (!alive() || !document.body.contains(el)) return;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const tag = document.activeElement?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || document.activeElement?.isContentEditable) return;
      if (S.tab !== 'list' && S.tab !== 'filter') return;
      if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && S.navSyms.length) {
        e.preventDefault();
        const i = S.navSyms.indexOf(S.sel);
        const nxt = i < 0 ? 0 : (i + (e.key === 'ArrowDown' ? 1 : -1) + S.navSyms.length) % S.navSyms.length;
        selectSym(S.navSyms[nxt]);
      } else if ((e.key === 's' || e.key === 'S') && S.sel && !HK) {
        e.preventDefault();
        const watched = ctx.watchSet.has(S.sel);
        try {
          await put('/watchlist', watched ? { remove: [S.sel] } : { add: [{ symbol: S.sel }] });
          await ctx.reloadWatch();
          toast(watched ? `已移出自选 ${code(S.sel)}` : `已加入自选 ${code(S.sel)}`, 'ok');
        } catch (err) { toast(err.message, 'bad'); }
      }
    };
    document.addEventListener('keydown', onKey);
    this._offKey = () => document.removeEventListener('keydown', onKey);

    await load();
    if (!ctx.currentSymbol) showRight();
    ctx.onEnter = load;
  },
  cleanup() { this._offKey?.(); this._offKey = null; },
};

function kvEl(k, v, cls = '') { return h('div', { class: 'kv' }, h('span', { class: 'k' }, k), h('span', { class: 'v num ' + cls }, v)); }

function emptyNoRun(d, ctx, reload, jobs) {
  const noData = jobs ? !jobs.has_data : /初始化/.test(d.message || '');
  if (noData) {
    const step = (n, title, body, action) => h('div', { class: 'onb-step' }, h('span', { class: 'onb-n' }, n), h('div', {}, h('b', {}, title), h('div', { class: 'small muted' }, body), action));
    return h('div', { class: 'onboard' }, h('h2', {}, '欢迎使用顺势'), h('p', { class: 'hint' }, '三步开始：'),
      step('1', '初始化数据', 'A 股全市场 10 年日线，约 6~9 小时；想先试用可以只随机拉 100 只（几分钟）。可以随时中断，下次接着下。',
        h('a', { class: 'btn sm primary mt-s', href: '#/settings/data' }, '去设置页初始化')),
      step('2', '填账户资金', '例如 100000。软件按它算每只股票买多少股、每个指数投多少钱；每笔碰到止损最多亏资金的 0.75%。',
        h('a', { class: 'btn sm mt-s', href: '#/portfolio' }, '去持仓页填写')),
      step('3', '每天收盘后看这里', '软件会自动更新数据、选股、体检持仓。最上方的「明天要做什么」告诉你第二天开盘该做什么。', null),
      h('p', { class: 'hint mt' }, '详细说明见项目目录里的 README.md（使用手册）。'));
  }
  return h('div', { class: 'empty' }, h('div', { class: 'big' }, '还没有观察清单'), h('div', {}, d.message || ''),
    h('div', { class: 'row', style: 'justify-content:center;margin-top:12px' },
      h('button', { class: 'btn primary admin-only', onclick: async () => {
        toast('正在扫描…');
        try { await post('/scan/run', {}, { timeout: 300000 }); toast('扫描完成', 'ok'); reload(); } catch (e) { toast(e.message, 'bad'); }
      } }, '立即扫描'), h('a', { class: 'btn', href: '#/settings/data' }, '去设置页初始化数据')));
}

/** 港股还没有任何清单：行情库没初始化 → 告诉用户去哪初始化；初始化了 → 立即扫描。 */
function emptyNoRunHK(d, st, reload) {
  if (st && !st.ready) {                                    // st 取不到（网络抖了一下）时不下结论，直接给「立即扫描」
    return h('div', { class: 'empty' }, h('div', { class: 'big' }, '港股个股行情库还没初始化'),
      h('div', {}, '先取成交额前 800 只的名单，再下载 10 年日线，约几分钟（可以随时中断，下次接着下）。初始化后，每天收盘后自动出清单。'),
      h('div', { class: 'row', style: 'justify-content:center;margin-top:12px' }, h('a', { class: 'btn primary', href: '#/settings/data' }, '去设置页初始化')));
  }
  return h('div', { class: 'empty' }, h('div', { class: 'big' }, '还没有观察清单'), h('div', {}, d.message || ''),
    h('div', { class: 'row', style: 'justify-content:center;margin-top:12px' },
      h('button', { class: 'btn primary admin-only', onclick: async () => {
        toast('正在扫描…（要联网查候选的每手股数，最多约 1 分钟）');
        try { await post('/scan/run', {}, { timeout: 300000 }); toast('扫描完成', 'ok'); reload(); } catch (e) { toast(e.message, 'bad'); }
      } }, '立即扫描')));
}

/** 港股没有做过回测：写明证据强度「无」。 */
function evidenceNoteHK() {
  return h('details', { class: 'alert warn', style: 'margin:6px 16px 10px;font-size:12px', open: true },
    h('summary', {}, evBadge('无', '港股还没有做过回测：形态规则、止损倍数、风险比例都是沿用 A 股 / 美股的默认值，没有在港股上验证过。'), ' 港股还没有回测——只观察，别当成有胜率的信号'),
    h('div', { style: 'margin-top:4px;line-height:1.7' }, '默认只用「波动收缩突破」（它在 A 股抽样回测里期望值为正但幅度小、未达统计显著，在港股上没验证过）。这份清单只是「按规则筛出来的观察名单」；金额小一点，先观察、对账。港股的回测做完后，参数会重新校准。'));
}

const RISK_NOTE = { breakout: '「突破」显著差于同日随机买入', pullback: '「回踩」显著差于同日随机买入', oversold: '「强势超跌」在完整成交规则下样本外为负' };
/** 个股形态的回测证据（tools/calibrate.py，A 股 2018~2026 抽样）：让新手知道清单的可信度。 */
function evidenceNote(sum, al) {
  const on = Object.keys(sum.by_setup || {});
  const risky = on.filter(k => k === 'breakout' || k === 'pullback' || k === 'oversold');
  const swing0 = al && al.swing === 0;
  return h('details', { class: 'alert ' + (risky.length ? 'warn' : 'info'), style: 'margin:6px 16px 10px;font-size:12px' },
    h('summary', {}, evBadge('弱', '观察清单（波动收缩突破）：A 股 2018~2026 抽样回测里样本内外的期望值都为正，但幅度小、未达统计显著；突破 / 回踩比同一天随便买还差。只建议观察，默认资金方案不给它分钱。'),
      ' ', risky.length ? `含「${risky.map(k => SETUP_LABEL[k]).join('、')}」，回测里不如随便买——只观察` : swing0 ? '只观察、练手，默认不分钱' : '仓位宜小，严格按止损执行', '　（点开看原因）'),
    risky.length
      ? h('div', { style: 'margin-top:4px' }, `这份清单含「${risky.map(k => SETUP_LABEL[k]).join('、')}」。A 股回测（2018~2026 抽样）里，${risky.map(k => RISK_NOTE[k]).join('；')}——只建议观察，不建议照单下单。`)
      : h('div', { style: 'margin-top:4px' }, '个股清单默认只用「波动收缩突破」：A 股 2018~2026 抽样回测里，样本内外的期望值都为正，但幅度小、未达统计显著。仓位宜小，严格按止损执行。'),
    swing0 ? h('div', { style: 'margin-top:4px' }, h('b', {}, '默认资金方案不给个股波段分钱'),
      `（宽基 ETF ${Math.round(al.etf * 100)}% + 低风险组合 ${Math.round(al.factor * 100)}%）：回测里把这部分钱放进「低风险组合」比做波段更好。这份清单只供观察、练手；想做的话到「设置 → 资金方案」给波段留一部分。`) : null);
}

function statusBar(d, jobs, ctx, recompute) {
  const run = d.run;
  const gate = run?.gate?.status;
  const reg = run?.regime?.state;
  const gateTip = (run?.gate?.checks || []).map(c => `${c.ok ? '✓' : '✗'} ${c.name}: ${c.msg}`).join('\n');
  const regTip = run?.regime?.reason || (run?.regime?.detail?.breadth_ma50 != null ? `宽度 ${fmtPct(run.regime.detail.breadth_ma50, 0, false)}` : '');
  const asof = shortDate(jobs?.data_asof || d.data_asof || run?.scan_date);
  return h('div', { class: 'status-strip' },
    h('a', { class: 'st-item', href: '#/settings/data', title: (gate === 'PASS' ? '数据完整性通过\n' : '数据不完整\n') + gateTip },
      h('i', { class: 'st-dot ' + (gate === 'PASS' ? 'ok' : gate ? 'bad' : '') }),
      h('span', { class: 'num' }, `数据 ${asof}`)),
    h('span', { class: 'st-sep' }, '·'),
    h('span', { class: 'st-item', title: regTip || REGIME[reg]?.[1] || '' },
      h('span', { class: 'muted' }, '闸门'),
      reg ? h('span', { class: 'pill-state ' + reg, style: 'padding:0 7px;font-size:11px' }, REGIME[reg]?.[0] || reg) : '—'),
    run?.valid_until ? [h('span', { class: 'st-sep' }, '·'), h('span', { class: 'tiny muted num', title: `扫描编号 ${run.run_id}` }, `至 ${shortDate(run.valid_until)}`)] : null,
    h('span', { class: 'grow' }),
    recompute ? h('button', { class: 'btn sm ghost admin-only st-ref', title: '按当前参数重新计算今日观察清单与市场温度', onclick: recompute }, ico('refresh'), '重算') : null);
}
