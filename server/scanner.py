"""选股漏斗与盘后扫描（5.4）。
  L1 -> ① 交易池 L2 -> ② 市场环境闸门 + 行业强弱(打分) -> ③ RPS 强度(打分) -> ④ 形态扫描 -> ⑤ 风险剔除
     -> ⑥ 综合打分取 Top N + 候选取舍规则 -> 次日观察清单（触发价 / 止损位 / 风险金额 / 建议仓位）
每个运行写 scan_runs（含 config 快照、run_id、闸门状态）；闸门 INCOMPLETE 时不写正式存档（宁可不出结果）。"""
from __future__ import annotations

import json
import threading
from bisect import bisect_right
from datetime import datetime

import numpy as np
import pandas as pd

from . import db, execution, features as feats, market_calendar as mc, markets, memtrim, quality, selection, settings, setups, universe
from .panel import load_panel

LOOKBACK = 430          # MA200 / 252 日高点 / 120 日布林分位所需预热


def config_snapshot() -> dict:
    c = settings.cfg()
    return {k: c[k] for k in ("universe", "gate", "features", "regime", "funnel", "setups", "execution", "exits",
                              "portfolio", "limit_rules")} | {"features_version": feats.FEATURES_VERSION,
                                                              "market": settings.current_market()}


def load_bench(conn, symbol: str, upto: str) -> pd.Series | None:
    df = pd.read_sql_query("SELECT date, close FROM index_bar WHERE symbol=? AND date<=? ORDER BY date",
                           conn, params=(symbol, upto))
    return df.set_index("date")["close"] if len(df) else None


def load_industry(conn) -> pd.Series:
    df = pd.read_sql_query("SELECT symbol, industry FROM industry_map", conn)
    return df.set_index("symbol")["industry"] if len(df) else pd.Series(dtype=object)


# 缓存里不留的特征：它们只是 compute_features 里的中间量，之后没有任何地方按名字用过（约占特征内存的 20%）。
# 只在这里丢，回测 / 工具自己调 compute_features，不受影响。tests/test_memory.py 会检查：这些名字没有在别处被引用——
# 以后谁要用其中某一个，测试会失败并提醒他把它从这个清单里拿掉。
CACHE_DROP_FEATURES = ("vol_ma5", "vol_ma10", "vol_ma20", "amt_ma5", "atr20", "atr60", "hv60", "ll5", "ll20", "ext_atr_hh20",
                       "pct_above_ma20_20d", "rs_10", "ind_ret_10", "ind_ret_20", "ind_rs_20")


def build_context(conn, day: str, market: str = "CN", lookback: int = LOOKBACK):
    days = mc.trading_days(conn, None, day)[-lookback:]
    panel = load_panel(conn, days[0] if days else None, day, market=market)
    boards, list_dates, names = universe.load_security_meta(conn)
    l2, cond, flags = universe.l2_mask(panel, boards, list_dates, return_parts=True, market=market)
    if market == "US" and markets.universe_cfg(market).get("index_members_only"):
        from . import us_index                                   # 观察清单只选标普500 ∪ 纳斯达克100（取不到名单就不限制，不能因此扫不出东西）
        try:
            mem = us_index.members()
        except Exception:  # noqa: BLE001
            mem = set()
        if mem:
            is_mem = np.array([sym in mem for sym in panel.symbols], dtype=bool)
            cond["index_member"] = pd.DataFrame(np.broadcast_to(is_mem, (len(panel.dates), len(panel.symbols))), index=l2.index, columns=l2.columns)
            l2 = l2 & cond["index_member"]
    bench = load_bench(conn, settings.cfg()["regime"]["benchmark"], day)
    vix = load_bench(conn, "^VIX", day) if market == "US" else None
    industry = load_industry(conn)
    feat = feats.compute_features(panel, l2, bench, industry, vix=vix)
    for k in CACHE_DROP_FEATURES:
        feat.f.pop(k, None)
    return {"panel": panel, "boards": boards, "names": names, "l2": l2, "cond": cond, "flags": flags,
            "feat": feat, "industry": industry, "days": days}


# ---- 全市场上下文（面板 + 特征：A 股约 0.8 GB、美股约 0.55 GB）的进程内缓存 ----
# 页面接口（main._scan_ctx）和盘后选股（_run_scan）共用。钥匙 = (市场, 数据日, 参数指纹)：参数（股票池阈值、特征、形态……）改了，缓存自动失效。
# 槽位数：内存够（物理内存 >= 6 GB）放 A 股、美股各一份，来回切换市场不用每次重建（每次约 12 秒）；内存小（例如 2 GB 的云服务器）只放一份，
# 构建新的之前先放掉旧的，绝不让新旧两份同时在内存里。可以用 config.yaml 的 server.ctx_slots 指定（0 = 自动）。
_shared: dict = {}                 # 市场 -> {"key": 钥匙, "ctx": 上下文}；插入顺序 = 最近使用顺序
_shared_lock = threading.Lock()


def total_ram_mb() -> float | None:
    """本机物理内存（MB），取不到返回 None。优先 psutil；没装就用系统接口。"""
    try:
        import psutil
        return psutil.virtual_memory().total / 1048576
    except Exception:  # noqa: BLE001
        pass
    try:
        import os
        if os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            return ms.ullTotalPhys / 1048576 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)) else None
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024
    except Exception:  # noqa: BLE001
        pass
    return None


def ctx_slots() -> int:
    n = int((settings.cfg().get("server") or {}).get("ctx_slots", 0) or 0)
    if n > 0:
        return n
    ram = total_ram_mb()
    return 2 if ram and ram >= 6000 else 1


def _ctx_key(market: str, day: str) -> tuple:
    return (market, day, settings.config_hash(config_snapshot()))


def _build_and_store(conn, day: str, market: str, store: bool):
    """调用方须持有 _shared_lock。先放掉要被顶掉的旧那份、再构建：绝不让新旧两份同一市场的全市场数据同时在内存里（只放一份的机器上，所有旧的都先放掉）。"""
    if ctx_slots() <= 1:
        _shared.clear()
    else:
        _shared.pop(market, None)
    memtrim.trim()
    ctx = build_context(conn, day, market)
    memtrim.trim()                                       # 构建中用过的临时内存还给系统
    if store:
        _shared[market] = {"key": _ctx_key(market, day), "ctx": ctx}
    return ctx


def shared_context(market: str):
    """页面接口用：返回 (ctx, 数据日)；缓存没有（或参数变了）才构建。并发请求排队等同一份，不各建一份。"""
    with db.market_db(market) as c:
        day = db.get_meta(c, "data_asof") or c.execute("SELECT MAX(date) FROM daily_bar").fetchone()[0]
        if not day:
            return None, None
        with _shared_lock:
            hit = _shared.get(market)
            if not hit or hit["key"] != _ctx_key(market, day):
                _build_and_store(c, day, market, store=True)
            else:
                _shared[market] = _shared.pop(market)    # 刚用过：排到最近使用的位置
            return _shared[market]["ctx"], day


def _held_symbols(market: str) -> set[str]:
    with db.portfolio_db() as p:
        return {r["symbol"] for r in p.execute("SELECT symbol FROM positions WHERE market=? AND status='open'", (market,))}


def _account(market: str) -> dict | None:
    with db.portfolio_db() as p:
        r = p.execute("SELECT * FROM account WHERE market=?", (market,)).fetchone()
        return dict(r) if r else None


def _portfolio_state(market: str) -> dict:
    with db.portfolio_db() as p:
        pos = [dict(r) for r in p.execute("SELECT * FROM positions WHERE market=? AND status='open'", (market,))]
    return {"positions": pos}


def _earnings_blocked(conn, day: str, window: int, margin: int = 0) -> set[str]:
    """未来 window 个交易日内有财报披露的股票。实际披露日用 window；预计 / 法定截止日（不确定）额外放宽 margin 个交易日。"""
    nxt = mc.trading_days(conn, day, None)[1:window + margin + 1]
    if not nxt:
        return set()
    exact_end = nxt[min(window, len(nxt)) - 1]
    rows = conn.execute(
        "SELECT DISTINCT symbol FROM events WHERE event_type='EARNINGS' AND event_time>=? AND "
        "((source IN ('baostock','yfinance') AND event_time<=?) OR (source IN ('proj','deadline') AND event_time<=?))",
        (nxt[0], exact_end, nxt[-1])).fetchall()
    return {r[0] for r in rows}


def _ensure_earnings_safe(conn, symbols: list[str], market: str = "CN") -> dict:
    """按需补齐财报日历；上游不可用时不阻塞扫描，返回失败数供界面标注。"""
    from . import ingest
    from .datasource_cn import get_source
    src = get_source(market)
    try:
        r = ingest.ensure_earnings(conn, src, symbols, market=market)
        return {"checked": r["ok"] + r["cached"], "failed": r["failed"]}
    except Exception:  # noqa: BLE001 - 熔断 / 网络错误
        return {"checked": 0, "failed": len(symbols)}
    finally:
        if hasattr(src, "close"):
            src.close()


PANIC_EVIDENCE = {
    "CN": "2018~2026 回测，按行情段统计（相隔不超过 5 个交易日的恐慌日算同一段，约 28 段，每段一个结果）。全市场温度低于 15% 的日子，次日开盘买入这类超跌股："
          "持有 5 天平均 +2.7%、胜率 67%；持有 20 天平均 +6.1%、胜率 68%。但同一天随便买一只合格股票，胜率也有 64% / 60%（平均 +2.4% / +4.3%）——"
          "恐慌日买入本身就比平时好（平时 5 天胜率约 45%），「超跌」这个条件额外多出来的很少：5 天平均只多 0.35 个百分点（可信范围 −0.6~+1.3），"
          "20 天多 1.8 个百分点（0~3.5）。直接买沪深300：5 天平均 +1.4%、胜率 77%，最差一段仅 −1.5%；买创业板指：+2.2%、72%、−5.4%。"
          "这份名单平均涨幅更高，但波动大得多（最差一段 5 天 −8.6%、20 天 −16.2%），和创业板指比差别不显著。"
          "样本外（2023-04 起）只有约 10 段，5 天没有跑赢同期随便买一只。温度高于 30% 时没有优势。",
    "US": "2018~2026 回测，按行情段统计（约 27 段）。VIX 收盘不低于 25 的日子，次日开盘买入标普500 + 纳指100 里的超跌股：5 天平均 +1.8%、胜率 65%；20 天平均 +3.5%、胜率 65%。"
          "同一天随便买一只合格股票：5 天 +1.6%、65%；直接买 SPY：5 天 +1.4%、胜率 75%，20 天 +2.8%、78%；买 QQQ：5 天 +1.6%、68%，20 天 +3.0%、73%。"
          "超跌这个条件相对随便买一只、相对直接买指数 ETF 都没有显著的额外好处（5 天比 SPY 多 0.4 个百分点，范围 −0.1~+1.0；20 天多 0.7，范围 −0.6~+2.0）。"
          "所以对美股，恐慌日的价值在于「VIX 高时可以考虑分批买宽基 ETF」，不在于挑这些超跌股，名单仅供参考。成分股名单是「现在的」，回测有幸存者偏差。",
}


_ETF_EV: dict | None = None


def panic_etf_evidence(market: str) -> dict:
    """恐慌日之后直接买宽基指数 / ETF 的历史统计（tools/panic_etf_baseline.py 生成 server/panic_etf_evidence.json）。
    {"rule": 文字说明, "items": [{name, symbol, etf, hold: {"5": {...}, "10": {...}, "20": {...}}}]}"""
    global _ETF_EV
    if _ETF_EV is None:
        try:
            _ETF_EV = json.loads((settings.ROOT / "server" / "panic_etf_evidence.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _ETF_EV = {}
    real = _load_json("panic_real_etf_evidence.json").get("etfs") or {}              # 真正会买的 ETF（含 QDII 溢价）的验证（tools/panic_real_etf.py）
    code_of = {"沪深300": "510300", "创业板指": "159915", "标普500（SPY）": "513500", "纳斯达克100（QQQ）": "513100"}
    items = []
    for it in (_ETF_EV.get("markets") or {}).get(market, []):
        r = real.get(code_of.get(it["name"], ""))
        items.append({**it, "real": ({"code": code_of[it["name"]], **r} if r else None)})
    return {"rule": _ETF_EV.get("rule", ""), "generated": _ETF_EV.get("generated"), "items": items}


def panic_etf_forward(conn, market: str, dates: list[str]) -> dict:
    """已存档的恐慌日之后，对应宽基指数 / ETF 的真实前向涨跌：次日开盘买，第 5 / 20 个交易日收盘（未扣成本）。
    每个对象返回 {a5, a20（按恐慌日平均）, n5, n20, s5, s20（按行情段）}。"""
    out = {}
    for it in panic_etf_evidence(market)["items"]:
        bars = pd.read_sql_query("SELECT date, open, close FROM index_bar WHERE symbol=? ORDER BY date", conn, params=(it["symbol"],))
        ds = bars["date"].tolist()
        rows = []
        for d in sorted(dates):
            r = {"date": d, "a5": None, "a20": None}
            i = bisect_right(ds, d)                                  # 信号日之后的第一个交易日 = 买入日
            if i < len(ds) and bars["open"].iloc[i] > 0:
                for k, key in ((5, "a5"), (20, "a20")):
                    if i + k - 1 < len(ds):
                        r[key] = float(bars["close"].iloc[i + k - 1] / bars["open"].iloc[i] - 1)
            rows.append(r)
        res = {}
        for key in ("a5", "a20"):
            v = [r[key] for r in rows if r[key] is not None]
            res[key] = (sum(v) / len(v)) if v else None
            res["n" + key[1:]] = len(v)
        res.update(panic_segments(conn, rows))
        out[it["name"]] = res
    return out


def panic_run(conn, market: str, day: str, cut: float, gap: int = 5) -> dict | None:
    """今天是「本轮恐慌」的第几个恐慌日：相邻恐慌日相隔不超过 gap 个交易日算同一轮（与回测的「行情段」同口径）。今天不是恐慌日返回 None。"""
    if market == "US":
        rows = conn.execute("SELECT date, close AS v FROM index_bar WHERE symbol='^VIX' AND date<=? ORDER BY date DESC LIMIT 400", (day,)).fetchall()
        flag = lambda v: v is not None and v >= cut                          # noqa: E731
    else:
        rows = conn.execute("SELECT date, b20 AS v FROM market_breadth WHERE date<=? ORDER BY date DESC LIMIT 400", (day,)).fetchall()
        flag = lambda v: v is not None and v < cut                           # noqa: E731
    rows = list(reversed(rows))
    if not rows or rows[-1]["date"] != day or not flag(rows[-1]["v"]):
        return None
    n, last, start = 0, len(rows) - 1, day
    for i in range(len(rows) - 1, -1, -1):
        if flag(rows[i]["v"]):
            if last - i > gap:
                break
            n, last, start = n + 1, i, rows[i]["date"]
    return {"n": n, "start": start}


_PLAN_EV: dict | None = None


def _load_json(name: str) -> dict:
    try:
        return json.loads((settings.ROOT / "server" / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def panic_plan_evidence(market: str) -> dict:
    """「恐慌日怎么买」的长历史证据（tools/panic_long_history.py、tools/panic_staging.py 生成的 JSON）：
    first = 每个恐慌行情段「第一个恐慌日」一次性买入；dca = 恐慌持续的每个交易日买 1/10，最多买 10 天（只算已投入的部分）。"""
    lg, st = _load_json("panic_long_evidence.json"), _load_json("panic_staging_evidence.json")

    def first(key, lab):
        o = {}
        for H in ("5", "20"):
            r = (lg.get(key) or {}).get(H, {}).get(lab)
            if r and "first_mean" in r:
                o[H] = {k: r[k] for k in ("segs", "first_mean", "first_win", "first_diff", "first_lo", "first_hi", "first_worst", "median_days", "max_days")}
        return o

    def dca(key, lab, name="每天买(最多10天)·已投部分", tot="每天买(最多10天)·占总预算"):
        o = {}
        for H in ("5", "20"):
            rows = ((st.get(key) or {}).get(H, {}).get(lab) or {}).get("rows") or {}
            if name in rows:
                o[H] = {**{k: rows[name][k] for k in ("n", "mean", "win", "diff", "lo", "hi", "worst")}, "total_diff": (rows.get(tot) or {}).get("diff")}
        return o

    if market == "US":
        items = [{"name": "标普500", "span": "1990~2026", "first": first("US_GSPC", "全部"), "dca": dca("US_GSPC", "全部")},
                 {"name": "纳斯达克100", "span": "1990~2026", "first": first("US_NDX", "全部"), "dca": dca("US_NDX", "全部")}]
    else:
        items = [{"name": "沪深300", "span": "2005~2016（温度没有这么早的数据，用走势近似；次日收盘买）", "first": first("CN_hs300_proxy", "2005~2016（替身）"), "dca": dca("CN_hs300", "2005~2016(替身)")},
                 {"name": "沪深300", "span": "2016-11 至今（真实市场温度；次日收盘买）", "first": first("CN_hs300_real", "2016-11~2026"), "dca": dca("CN_hs300", "2016-11~2026(真实温度)")}]
    return {"items": items, "generated": lg.get("generated") or st.get("generated")}


def _panic_trigger(conn, market: str, day: str, pcfg: dict) -> tuple[bool, dict]:
    """是不是恐慌日。A 股：市场温度 < b20_max；美股：VIX 收盘 >= us_vix_min（美股 VIX 比温度更好：同样的 T+5 胜率，触发日多一倍，对同期基础的优势更大）。"""
    row = conn.execute("SELECT b20 FROM market_breadth WHERE date=?", (day,)).fetchone()
    b20 = None if row is None or row["b20"] is None else float(row["b20"])
    if market == "US":
        r = conn.execute("SELECT close FROM index_bar WHERE symbol='^VIX' AND date=?", (day,)).fetchone()
        vix = None if r is None or r["close"] is None else float(r["close"])
        cut = float(pcfg.get("us_vix_min", 25))
        return (vix is not None and vix >= cut), {"trigger": "vix", "vix": vix, "cut": cut, "b20": b20}
    cut = float(pcfg.get("b20_max", 0.15))
    return (b20 is not None and b20 < cut), {"trigger": "b20", "vix": None, "cut": cut, "b20": b20}


def _panic_list(conn, market: str, day: str, ctx: dict, held: set, unfill) -> dict:
    """恐慌日超跌清单：恐慌日（A 股温度 < 15%；美股 VIX >= 25）列出「站上 200 日线、RSI14 < 30」的股票。
    研究（tools/signal_zoo.py、oversold_deep.py、oversold_breadth.py、panic_vix_compare.py）显示这类信号的优势只出现在恐慌的日子，
    平时与随机买入无异，且按个股特征再排序没有帮助——所以平时清单为空，触发时只按成交额从大到小列出（好成交的在前）。
    只是观察名单：触发日很少，样本小。"""
    pcfg = settings.cfg().get("panic") or {}
    top_n = int(pcfg.get("top_n", 20))
    hit, info = _panic_trigger(conn, market, day, pcfg)
    out = {"active": False, **info, "rows": [], "total": 0, "evidence": PANIC_EVIDENCE.get(market, ""), "etf": panic_etf_evidence(market),
           "plan": panic_plan_evidence(market), "run": panic_run(conn, market, day, info["cut"]) if hit else None}
    ev_date = out["etf"].get("generated")
    out["evidence_age_days"] = (datetime.now().date() - datetime.fromisoformat(ev_date).date()).days if ev_date else None
    if not hit or not pcfg.get("enabled", True):
        return out
    feat, l2, panel = ctx["feat"], ctx["l2"], ctx["panel"]
    F = feat.f
    m = l2.loc[day] & (F["rsi14"].loc[day] < 30) & (F["close"].loc[day] > F["ma200"].loc[day]) & ~unfill.fillna(False).astype(bool)
    syms = [s for s in m.index[m.to_numpy()] if s not in held]
    adv = F["amt_ma20"].loc[day]
    syms.sort(key=lambda s: -(adv.get(s) if pd.notna(adv.get(s)) else 0))
    out.update(active=True, total=len(syms))
    close_raw = panel.raw["close"].loc[day]
    for s in syms[:top_n]:
        out["rows"].append({"symbol": s, "name": ctx["names"].get(s, s), "close": float(close_raw[s]), "rsi14": _f(F["rsi14"].loc[day, s]),
                            "ret_5": _f(F["close"].loc[day, s] / F["close"].shift(5).loc[day, s] - 1)})
    return out


def run_scan(market: str = "CN", scan_date: str | None = None, persist: bool = True,
             include_preview: bool = True) -> dict:
    with settings.market_ctx(market):                       # 按市场取配置：美股参数独立（2.1）
        return _run_scan(market, scan_date, persist, include_preview)


def _short_term_sentiment(panel, l2: pd.DataFrame, flags: dict, feat, market: str, day: str) -> dict:
    """短线情绪周期指标（全用盘后日线现算，零额外内存）：涨跌停家数、炸板率、昨日涨停溢价、最高连板高度、两市量能比与周期阶段。"""
    dates = panel.dates
    if day not in dates:
        return {}
    t = int(dates.get_loc(day))
    mem = l2.iloc[t].fillna(False).to_numpy(dtype=bool)
    rc = panel.raw["close"].to_numpy(dtype=np.float64)
    ro = panel.raw["open"].to_numpy(dtype=np.float64)
    rh = panel.raw["high"].to_numpy(dtype=np.float64)
    amt = panel.amount.to_numpy(dtype=np.float64)
    ret1 = feat.f["ret_1"].iloc[t].to_numpy(dtype=np.float64)
    valid = mem & np.isfinite(ret1)
    up_cnt = int((valid & (ret1 > 0)).sum())
    dn_cnt = int((valid & (ret1 < 0)).sum())
    b20 = feat.m["breadth_ma20"].iloc[t] if "breadth_ma20" in feat.m else np.nan
    b20 = None if pd.isna(b20) else float(b20)

    # 成交额相对前 5 日均额
    amt_today = float(np.nansum(amt[t, mem])) if mem.any() else 0.0
    amt_prev = [float(np.nansum(amt[i, l2.iloc[i].fillna(False).to_numpy(dtype=bool)])) for i in range(max(0, t - 5), t)]
    amt_prev = [x for x in amt_prev if x > 0]
    amt_ratio_5d = round(amt_today / (sum(amt_prev) / len(amt_prev)), 2) if amt_prev and amt_today > 0 else None

    if market == "CN" and "limit_up" in flags:
        lu_df = flags["limit_up"].fillna(False)
        ld_df = flags["limit_down"].fillna(False) if "limit_down" in flags else None
        lu_now = lu_df.iloc[t].to_numpy(dtype=bool) & mem
        ld_now = (ld_df.iloc[t].to_numpy(dtype=bool) & mem) if ld_df is not None else (valid & (ret1 <= -0.095))
        lu_cnt, ld_cnt = int(lu_now.sum()), int(ld_now.sum())
        # 炸板：盘中最高价触及涨停（用前收 × (1 + 涨停阈值近似) 判断），但收盘未封板
        broken_cnt = 0
        if t >= 1:
            prev_c = rc[t - 1]
            # 用板块判断涨停幅度：20%（创业/科创近似用 ret_max >= 19.5% 识别，主板 9.5%）
            is_20 = np.array([s.startswith(("sz.30", "sh.688")) for s in panel.symbols], dtype=bool)
            lim_thr = np.where(is_20, 0.195, 0.095)
            hi_ret = rh[t] / np.where(prev_c > 0, prev_c, np.nan) - 1.0
            touched = mem & np.isfinite(hi_ret) & (hi_ret >= lim_thr)
            broken_cnt = int((touched & ~lu_now).sum())
        broken_rate = round(broken_cnt / max(1, lu_cnt + broken_cnt), 3) if (lu_cnt + broken_cnt) > 0 else 0.0

        # 昨日涨停今日溢价（开盘溢价 & 收盘表现）
        prev_lu_open, prev_lu_close, prev_lu_n = None, None, 0
        if t >= 1:
            prev_lu = lu_df.iloc[t - 1].to_numpy(dtype=bool) & l2.iloc[t - 1].fillna(False).to_numpy(dtype=bool)
            pc = rc[t - 1]
            ok_p = prev_lu & (pc > 0) & np.isfinite(ro[t]) & np.isfinite(rc[t])
            prev_lu_n = int(ok_p.sum())
            if prev_lu_n > 0:
                prev_lu_open = round(float(np.mean(ro[t, ok_p] / pc[ok_p] - 1.0)), 4)
                prev_lu_close = round(float(np.mean(rc[t, ok_p] / pc[ok_p] - 1.0)), 4)

        # 最高连板高度（往前最多扫 15 个交易日）
        max_streak = 0
        if lu_cnt > 0:
            cur = lu_now.copy()
            for k in range(min(15, t + 1)):
                if k == 0:
                    max_streak = 1
                else:
                    cur = cur & lu_df.iloc[t - k].to_numpy(dtype=bool)
                    if cur.any():
                        max_streak = k + 1
                    else:
                        break

        # 情绪周期判定
        if ld_cnt >= 15 or (prev_lu_close is not None and prev_lu_close <= -0.015 and broken_rate >= 0.40) or (ld_cnt > lu_cnt and (b20 or 1.0) < 0.35):
            phase, tone, note = "退潮警示", "bad", "跌停增多或昨涨停亏钱效应显现，短线宜控仓、忌接力追高"
        elif b20 is not None and b20 < 0.15:
            phase, tone, note = "冰点试错", "warn", "全市场温度处于冰点区，宽基 ETF 分批抄底占优，个股短线轻仓试错"
        elif (prev_lu_close is not None and prev_lu_close >= 0.01) and lu_cnt >= 25 and broken_rate <= 0.35:
            phase, tone, note = "活跃发酵", "ok", "涨停溢价为正且封板率良好，短线接力与蓄势突破环境较顺"
        else:
            phase, tone, note = "轮动震荡", "flat", "结构轮动为主，优先用临界蓄势条件单或低吸，避免高位追涨"
        return {
            "market": market, "date": day, "phase": phase, "tone": tone, "note": note,
            "limit_up": lu_cnt, "limit_down": ld_cnt, "broken_up": broken_cnt, "broken_rate": broken_rate,
            "prev_lu_n": prev_lu_n, "prev_lu_open": prev_lu_open, "prev_lu_close": prev_lu_close,
            "max_streak": max_streak, "up": up_cnt, "down": dn_cnt,
            "adv_ratio": round(up_cnt / max(1, up_cnt + dn_cnt), 3),
            "amt_ratio_5d": amt_ratio_5d, "b20": None if b20 is None else round(b20, 4),
        }

    # 美股 / 港股：无涨跌停，用单日大涨 ≥7% / 大跌 ≤-7% 统计短线弹性
    big_up = int((valid & (ret1 >= 0.07)).sum())
    big_dn = int((valid & (ret1 <= -0.07)).sum())
    if big_dn > big_up * 1.5 and big_dn >= 15:
        phase, tone, note = "退潮警示", "bad", "大跌个股明显增多，短线风险偏好走弱"
    elif b20 is not None and b20 < 0.15:
        phase, tone, note = "冰点试错", "warn", "全市场处于短期超跌区，关注企稳修复"
    elif big_up >= 20 and big_up > big_dn * 1.5:
        phase, tone, note = "活跃发酵", "ok", "强势弹性标的活跃，突破胜率相对占优"
    else:
        phase, tone, note = "轮动震荡", "flat", "结构轮动，精选箱体蓄势与强势板块"
    return {
        "market": market, "date": day, "phase": phase, "tone": tone, "note": note,
        "limit_up": big_up, "limit_down": big_dn, "broken_up": None, "broken_rate": None,
        "prev_lu_n": 0, "prev_lu_open": None, "prev_lu_close": None, "max_streak": None,
        "up": up_cnt, "down": dn_cnt, "adv_ratio": round(up_cnt / max(1, up_cnt + dn_cnt), 3),
        "amt_ratio_5d": amt_ratio_5d, "b20": None if b20 is None else round(b20, 4),
    }


def _industry_snapshot(feat, l2: pd.DataFrame, ind_of: pd.Series, day: str) -> dict:
    """当日行业 1 日 / 5 日等权涨跌与排名（现算，不占全市场缓存）。"""
    if ind_of is None or not len(ind_of):
        return {}
    mem = l2.loc[day].fillna(False)
    r1 = feat.f["ret_1"].loc[day].where(mem).clip(-0.25, 0.25)
    r5 = feat.f["ret_5"].loc[day].where(mem).clip(-0.6, 0.8) if "ret_5" in feat.f else pd.Series(np.nan, index=r1.index)
    df = pd.DataFrame({"ind": ind_of.reindex(r1.index), "r1": r1, "r5": r5}).dropna(subset=["ind"])
    if df.empty:
        return {}
    g = df.groupby("ind").agg(r1=("r1", "mean"), r5=("r5", "mean"), n=("r1", "count"))
    g = g[g["n"] >= 2]
    if g.empty:
        return {}
    g["rank5"] = g["r5"].rank(ascending=False, method="min")
    n_ind = len(g)
    return {k: {"r1": _f(row["r1"]), "r5": _f(row["r5"]), "rank5": int(row["rank5"]) if pd.notna(row["rank5"]) else None, "n_ind": n_ind}
            for k, row in g.iterrows()}


def _short_warn_tags(board: str | None, ret1: float | None, ret3: float | None, vol_ratio: float | None) -> list[str]:
    """短线防追高/防爆量提示标签（不硬删除，方便短线主观避坑）。"""
    tags = []
    cap1 = 0.10 if board in ("chinext", "star") else 0.06
    if ret1 is not None and ret1 > cap1:
        tags.append(f"单日涨 {ret1 * 100:.1f}%（防次日回落）")
    if ret3 is not None and ret3 > 0.15:
        tags.append(f"3日连涨 {ret3 * 100:.1f}%")
    if vol_ratio is not None and vol_ratio > 3.5:
        tags.append(f"爆量 {vol_ratio:.1f}x（防滞涨）")
    return tags


def _pre_breakout_list(panel, feat, l2: pd.DataFrame, ind_of: pd.Series, ind_snap: dict,
                       names: dict, boards: pd.Series, score_s: pd.Series, day: str,
                       excluded_syms: set[str], market: str, top_n: int = 12) -> list[dict]:
    """临界蓄势池（已收缩到位、尚未突破、距 10 日箱顶 <= 2.5%）：
    tools/short_term_research.py 8 年 A 股实证：配合次日盘中突破 box_hi10 条件单，样本内外 T+5 均胜过追高已突破 VCP（OOS T+5 +0.95% / 胜率 54% vs -0.22% / 37%）。"""
    F = feat.f
    if not {"atr_ratio", "bb_pct120", "range10_atr", "box_hi10", "box_lo10", "ma50", "dist_52w_high"} <= set(F):
        return []
    p_vcp = settings.cfg()["setups"]["vcp"]
    c = F["close"].loc[day]
    box_hi = F["box_hi10"].loc[day]
    gap = (box_hi - c) / c.replace(0, np.nan)
    m = (l2.loc[day].fillna(False)
         & (F["atr_ratio"].loc[day] <= p_vcp["atr_ratio_max"])
         & (F["bb_pct120"].loc[day] <= p_vcp["bb_pct_max"])
         & (F["range10_atr"].loc[day] <= p_vcp["range10_atr_max"])
         & (F["dist_52w_high"].loc[day] <= p_vcp["high52_dist_max"])
         & (c > F["ma50"].loc[day])
         & (c <= box_hi) & (gap >= 0.0) & (gap <= 0.025))
    syms = [s for s in m.index[m.to_numpy()] if s not in excluded_syms]
    if not syms:
        return []
    # 按综合分降序，同分优先离箱顶更近
    syms.sort(key=lambda s: (-(float(score_s.get(s)) if pd.notna(score_s.get(s)) else 0.0), float(gap.get(s) or 1.0)))
    rc = panel.raw["close"].loc[day]
    ac = F["close"].loc[day]
    out = []
    for s in syms[:top_n]:
        raw_c = float(rc[s])
        adj_c = float(ac[s])
        if not (raw_c > 0 and adj_c > 0):
            continue
        ratio = raw_c / adj_c                       # 复权箱顶还原为现价坐标，便于券商端直接挂条件单
        bhi = float(box_hi[s]) * ratio
        blo = float(F["box_lo10"].loc[day, s]) * ratio if pd.notna(F["box_lo10"].loc[day, s]) else None
        atr_raw = float(F["atr14"].loc[day, s]) * ratio if pd.notna(F["atr14"].loc[day, s]) else None
        board = boards.get(s)
        tk = execution.tick(board, bhi)
        trig = execution.snap(board, bhi + tk, "up") if execution.hk_lot(board) is not None else round(bhi + execution.TICK, 2)
        # 短线结构紧止损：取 10 日箱底下方 1 tick 与 trigger - 1.5*ATR 较紧者，同时受 hard_stop_pct 限制
        hard_pct = float(settings.cfg()["exits"].get("hard_stop_pct") or 0.10)
        cand_stops = [trig * (1 - hard_pct)]
        if blo and blo < trig:
            cand_stops.append(blo - tk)
        if atr_raw and atr_raw > 0:
            cand_stops.append(trig - 1.5 * atr_raw)
        stop_px = max(cand_stops)
        if stop_px >= trig * 0.992:
            stop_px = trig * 0.96
        stop_px = execution.snap(board, stop_px, "down") if execution.hk_lot(board) is not None else round(stop_px, 2)
        ind_name = ind_of.get(s) if len(ind_of) else None
        isn = ind_snap.get(ind_name) or {}
        out.append({
            "symbol": s, "name": names.get(s, s), "board": board, "industry": ind_name,
            "close": round(raw_c, 3 if market == "HK" and raw_c < 10 else 2),
            "box_hi10": round(bhi, 3 if market == "HK" and bhi < 10 else 2),
            "box_lo10": None if blo is None else round(blo, 3 if market == "HK" and blo < 10 else 2),
            "trigger_price": trig, "stop_price": stop_px,
            "gap_to_trigger": round(trig / raw_c - 1.0, 4),
            "stop_dist_pct": round(1.0 - stop_px / trig, 4),
            "score": None if pd.isna(score_s.get(s)) else round(float(score_s[s]), 1),
            "vol_ratio": _f(F["vol_ratio"].loc[day, s]), "atr_pct": _f(F["atr_pct"].loc[day, s]),
            "adv20": _f(F["amt_ma20"].loc[day, s]),
            "ind_ret_1": isn.get("r1"), "ind_ret_5": isn.get("r5"), "ind_rank_5": isn.get("rank5"), "ind_n": isn.get("n_ind"),
        })
    return out


def _run_scan(market: str, scan_date: str | None, persist: bool, include_preview: bool) -> dict:
    started = datetime.now().isoformat(timespec="seconds")
    cfg = settings.cfg()
    fun = cfg["funnel"]
    with db.market_db(market) as conn:
        day = scan_date or db.get_meta(conn, "data_asof") or mc.last_closed_trading_day(conn, market)
        if not day:
            return {"error": "no_data", "message": "尚无行情数据，请先初始化数据（设置页或 python -m server.cli init）"}
        gate = quality.check_gate(conn, market, day)
        latest = db.get_meta(conn, "data_asof") or mc.last_closed_trading_day(conn, market)
        with _shared_lock:                                    # 总是用最新数据、最新参数重新构建（行为不变）；最新交易日的这份顺手交给缓存，页面接口直接用，省一次 40 秒的构建
            if market == "HK":                                # 港股面板很小（约 800 只）：自己建、不动共用缓存槽（槽里是 A 股 / 美股页面在用的大面板，被顶掉要重建 40 秒）
                ctx = build_context(conn, day, market)
            else:
                ctx = _build_and_store(conn, day, market, store=(day == latest))
        panel, feat, l2 = ctx["panel"], ctx["feat"], ctx["l2"]
        if day not in panel.dates:
            return {"error": "no_bar", "message": f"{day} 无行情数据"}
        last = day
        F = feat.f

        # ④ 形态 + 冷却期
        sigs = setups.detect_all(feat)
        sigs = {k: setups.apply_cooldown(v & l2, fun["cooldown_days"]) for k, v in sigs.items()}
        any_sig, primary = setups.merge_setups(sigs)
        sig_today = any_sig.loc[last]
        names_en = list(sigs)

        regime = str(feat.regime.loc[last]) if feat.regime is not None else "UNKNOWN"
        reg_detail = {k: (None if pd.isna(v.loc[last]) else round(float(v.loc[last]), 4))
                      for k, v in feat.m.items() if k in ("breadth_ma20", "breadth_ma50", "breadth_ma200", "adv_ratio",
                                                          "bench_close", "bench_ma50", "bench_ma200", "pool_size", "new_high_cnt")}

        # ⑤ 风险剔除
        held = _held_symbols(market)
        flags = ctx["flags"]
        unfill = (flags["oneword"].loc[last] & flags["limit_up"].loc[last]) | flags["limit_up"].loc[last]
        earn = set()
        bad = set(gate["bad_symbols"])
        excl = {"held": 0, "earnings": 0, "limit_up": 0, "anomaly": 0}
        syms = [s for s in sig_today.index[sig_today.to_numpy()]]
        earn_info = {"checked": 0, "failed": 0}
        if market == "HK":                                         # 港股没有财报日历数据源：不做「财报前后回避」，界面上标明
            pass
        elif fun["risk_exclusion"]["hard"] and syms:               # 财报日历只对「漏斗候选」按需拉取（3.17）
            earn_info = _ensure_earnings_safe(conn, syms, market)
            earn = _earnings_blocked(conn, day, fun["risk_exclusion"]["earnings_window_days"],
                                     fun["risk_exclusion"].get("projection_margin_days", 0))
        keep = []
        for s in syms:
            if s in held:
                excl["held"] += 1
            elif s in bad:
                excl["anomaly"] += 1
            elif bool(unfill.get(s, False)):
                excl["limit_up"] += 1
            elif s in earn:
                excl["earnings"] += 1
            else:
                keep.append(s)

        # ⑥ 打分 + 行业共振 + 临界蓄势池
        score = setups.score_frame(feat).loc[last]
        ind_of = ctx["industry"]
        ind_snap = _industry_snapshot(feat, l2, ind_of, last)
        sentiment = _short_term_sentiment(panel, l2, flags, feat, market, last)
        pre_brk = _pre_breakout_list(panel, feat, l2, ind_of, ind_snap, ctx["names"], ctx["boards"], score, last,
                                     held | bad | set(syms) | earn, market)
        # 统计同行业今日共振只数（已突破 + 临界蓄势）
        ind_sig_cnt: dict[str, int] = {}
        for s in keep:
            ik = ind_of.get(s) if len(ind_of) else None
            if ik:
                ind_sig_cnt[ik] = ind_sig_cnt.get(ik, 0) + 1
        for pb in pre_brk:
            ik = pb.get("industry")
            if ik:
                ind_sig_cnt[ik] = ind_sig_cnt.get(ik, 0) + 1
        for pb in pre_brk:
            pb["ind_sig_cnt"] = ind_sig_cnt.get(pb.get("industry") or "", 0)

        rows = []
        close_raw, high_raw = panel.raw["close"].loc[last], panel.raw["high"].loc[last]
        t_pos = int(panel.dates.get_loc(last))
        c_adj = F["close"]
        for s in keep:
            prim = int(primary.loc[last, s])
            tags = [setups.SETUP_LABEL[n] for i, n in enumerate(names_en) if bool(sigs[n].loc[last, s])]
            ind_name = ind_of.get(s) if len(ind_of) else None
            isn = ind_snap.get(ind_name) or {}
            r1_v = _f(F["ret_1"].loc[last, s])
            r3_v = _f(float(c_adj.iloc[t_pos][s] / c_adj.iloc[t_pos - 3][s] - 1.0)) if t_pos >= 3 and pd.notna(c_adj.iloc[t_pos - 3][s]) and c_adj.iloc[t_pos - 3][s] > 0 else None
            vr_v = _f(F["vol_ratio"].loc[last, s])
            rows.append({
                "symbol": s, "name": ctx["names"].get(s, s), "board": ctx["boards"].get(s),
                "industry": ind_name,
                "setup": names_en[prim - 1], "setup_label": setups.SETUP_LABEL[names_en[prim - 1]], "all_setups": tags,
                "score": None if pd.isna(score.get(s)) else float(score[s]),
                "close": float(close_raw[s]), "high": float(high_raw[s]),
                "atr14": float(F["atr14"].loc[last, s]), "atr_pct": float(F["atr_pct"].loc[last, s]),
                "vol_ratio": vr_v, "close_pos": _f(F["close_pos"].loc[last, s]),
                "ret_1": r1_v, "ret_3": r3_v, "ret_5": _f(F["ret_5"].loc[last, s]) if "ret_5" in F else None,
                "rps_20": _f(F["rps_20"].loc[last, s]), "rps_60": _f(F["rps_60"].loc[last, s]),
                "ind_rps_20": _f(F["ind_rps_20"].loc[last, s]) if "ind_rps_20" in F else None,
                "ind_ret_1": isn.get("r1"), "ind_ret_5": isn.get("r5"), "ind_rank_5": isn.get("rank5"), "ind_n": isn.get("n_ind"),
                "ind_sig_cnt": ind_sig_cnt.get(ind_name or "", 0),
                "warn_tags": _short_warn_tags(ctx["boards"].get(s), r1_v, r3_v, vr_v),
                "rs_20": _f(F["rs_20"].loc[last, s]) if "rs_20" in F else None,
                "ret_20": _f(F["ret_20"].loc[last, s]), "dist_52w_high": _f(F["dist_52w_high"].loc[last, s]),
                "adv20": _f(F["amt_ma20"].loc[last, s]),
                "struct_low": _f((F["ll5_incl"] if names_en[prim - 1] in ("pullback", "oversold") else F["struct_low_breakout"]).loc[last, s]),
            })
        cand = pd.DataFrame(rows)
        summary = {"universe_l2": int(l2.loc[last].sum()), "signals_today": int(sig_today.sum()),
                   "excluded": excl, "n_after_exclusion": len(keep), "regime": regime,
                   "l2_exclusions": universe.l2_exclusion_stats(ctx["cond"]),
                   "by_setup": {n: int(sigs[n].loc[last].sum()) for n in names_en},
                   "earnings_data": market != "HK" and earn_info["failed"] == 0 and (earn_info["checked"] > 0 or not syms),
                   "earnings_failed": earn_info["failed"],
                   "sentiment": sentiment, "pre_breakout": pre_brk}
        if market == "HK":
            summary["earnings_skipped"] = True                     # 港股没有财报日历：没有排除「马上要发财报」的股票

        summary["panic"] = ({"active": False, "rows": [], "total": 0, "unsupported": True} if market == "HK"       # 港股的恐慌日规则没有研究过
                            else _panic_list(conn, market, last, ctx, held, unfill))

        # ② 市场环境闸门（硬）
        port_factor, new_allowed = 1.0, True
        if regime == "DEFENSIVE":
            new_allowed = False
        elif regime in ("CAUTION", "UNKNOWN"):
            port_factor = cfg["portfolio"]["caution_position_factor"]
        results: list[dict] = []
        if len(cand):
            cand = cand.sort_values(["score", "atr_pct", "adv20"], ascending=[False, True, False], na_position="last") \
                .reset_index(drop=True)
            if market == "HK":                                     # 每手股数因股票而异：把查到的写进「板块」（hk400），没查到的是 hk
                from . import hk_scan
                cand = hk_scan.attach_lots(conn, cand)
            if new_allowed:
                results = select_and_size(cand, market, port_factor, regime, day, ctx["boards"])
            else:
                summary["suppressed_by_regime"] = len(cand)
        official = gate["status"] == "PASS"
        run_id = f"{market}-{day.replace('-', '')}-{settings.config_hash(config_snapshot())[:6]}-{datetime.now().strftime('%H%M%S')}"
        res_regime = {"state": regime, "detail": reg_detail, "position_factor": port_factor, "new_positions_allowed": new_allowed}
        out = {"run_id": run_id, "market": market, "scan_date": day, "data_asof": day, "entry_mode": cfg["execution"]["entry_mode"],
               "gate": {k: gate[k] for k in ("status", "checks", "reasons")}, "official": official, "regime": res_regime,
               "summary": summary, "candidates": results, "started_at": started,
               "valid_until": mc.next_trading_day(conn, day), "is_stale": _is_stale(conn, market, day)}
        if persist:
            conn.execute("INSERT INTO scan_runs(run_id,market,scan_date,config_hash,data_asof,data_gate_status,gate_detail,regime,"
                         "regime_detail,started_at,finished_at,official,universe_size,n_candidates,config,summary) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, market, day, settings.config_hash(config_snapshot()), day, gate["status"],
                          json.dumps(gate, ensure_ascii=False), regime, json.dumps(res_regime, ensure_ascii=False),
                          started, datetime.now().isoformat(timespec="seconds"), int(official), summary["universe_l2"],
                          len(results), json.dumps(config_snapshot(), ensure_ascii=False, default=str),
                          json.dumps(summary, ensure_ascii=False)))
            if official:
                for r in results:
                    conn.execute("INSERT INTO scan_results(run_id,symbol,setup,score,reasons,trigger_price,stop_price,risk_amount,shares,extra) "
                                 "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                 (run_id, r["symbol"], r["setup"], r["score"], json.dumps(r["reasons"], ensure_ascii=False),
                                  r["trigger_price"], r["stop_price"], r["risk_amount"], r["shares"],
                                  json.dumps({k: r.get(k) for k in ("name", "industry", "close", "atr14", "rps_20", "rps_60", "vol_ratio",
                                                                    "fit", "skip_reason", "entry_ref", "setup_label", "board",
                                                                    "stop_dist_pct", "risk_per_lot", "all_setups", "adv20", "atr_pct", "ind_rps_20",
                                                                    "ret_1", "ret_3", "ret_5", "ind_ret_1", "ind_ret_5", "ind_rank_5", "ind_n",
                                                                    "ind_sig_cnt", "warn_tags")}, ensure_ascii=False)))
            pn = summary.get("panic") or {}
            if official and pn.get("active"):
                conn.execute("DELETE FROM panic_picks WHERE date=? AND ret_1d IS NULL AND filled IS NULL", (day,))
                for r in pn["rows"]:
                    conn.execute("INSERT OR IGNORE INTO panic_picks(date,symbol,name,close,b20,vix) VALUES(?,?,?,?,?,?)",
                                 (day, r["symbol"], r["name"], r["close"], pn["b20"], pn.get("vix")))
            db.set_meta(conn, "last_scan_run", run_id)
        if not official and not include_preview:
            out["candidates"] = []
        return out


def rescan_if_config_changed(market: str = "CN") -> dict | None:
    """最新一份正式清单若是用旧参数（配置哈希不同）算的，且就是当前数据日，则按现行参数重扫一次（升级 / 改参数后立即生效）。
    不同交易日的历史清单不动（那是当时真实给出的，历史回看要用）。"""
    with settings.market_ctx(market), db.market_db(market) as c:
        asof = db.get_meta(c, "data_asof")
        row = c.execute("SELECT config_hash, scan_date FROM scan_runs WHERE market=? AND official=1 ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT 1",
                        (market,)).fetchone()
        if not row or not asof or row["scan_date"] != asof or row["config_hash"] == settings.config_hash(config_snapshot()):
            return None
    return run_scan(market, scan_date=asof)


def _f(v):
    return None if v is None or (isinstance(v, float) and np.isnan(v)) else float(round(float(v), 4))


def _is_stale(conn, market: str, day: str) -> bool:
    """清单对应的「下一交易日」是否已过（补跑出的旧清单仅作记录，不再作为可执行清单，3.26.5）。"""
    nxt = mc.next_trading_day(conn, day)
    if not nxt:
        return False
    return mc.today_str(market) > nxt or (mc.today_str(market) == nxt and mc.market_closed_at(conn, market, nxt))


def select_and_size(cand: pd.DataFrame, market: str, port_factor: float, regime: str, day: str,
                    boards: pd.Series) -> list[dict]:
    """从账户 / 持仓读取状态，调用与回测共用的 selection.select_and_size。"""
    cfg = settings.cfg()
    pcfg = cfg["portfolio"]
    acct = _account(market)
    equity = acct["equity"] if acct and acct.get("equity") else None
    rpt = (acct.get("risk_per_trade") if acct else None) or pcfg["risk_per_trade"]
    pos = _portfolio_state(market)["positions"]
    max_pos = max(1, int(round(pcfg["max_positions"] * port_factor)))
    held_ind: dict = {}
    risk_used = 0.0
    with db.market_db(market) as conn:
        imap = load_industry(conn)
        for p in pos:
            ind = imap.get(p["symbol"])
            held_ind[ind] = held_ind.get(ind, 0) + 1
            if p.get("current_stop") and p.get("qty"):
                lastc = conn.execute("SELECT close FROM daily_bar WHERE symbol=? ORDER BY date DESC LIMIT 1", (p["symbol"],)).fetchone()
                if lastc:
                    risk_used += max(0.0, (lastc[0] - p["current_stop"]) * p["qty"])
    if regime in ("CAUTION", "UNKNOWN"):
        cand = cand.head(max(1, int(np.ceil(len(cand) * port_factor))))       # 只做最强候选
    risk_cap = (equity * pcfg["max_total_risk"] * port_factor) if equity else None
    out = selection.select_and_size(cand.to_dict("records"), slots=max_pos - len(pos), held_ind=held_ind,
                                    risk_used=risk_used, risk_cap=risk_cap, equity=equity, risk_pct=rpt,
                                    top_n=cfg["funnel"]["top_n"])
    for rec in out:
        rec["reasons"] = _reasons(rec)
    return out


def _reasons(r: dict) -> list[str]:
    t = [f"{r['setup_label']}"]
    if len(r.get("all_setups", [])) > 1:
        t.append("同时满足：" + "、".join(r["all_setups"]))
    if r.get("vol_ratio"):
        t.append(f"量比 {r['vol_ratio']:.1f}")
    if r.get("rps_20") is not None:
        t.append(f"RPS20 {r['rps_20']:.0f}")
    if r.get("ind_rps_20") is not None:
        t.append(f"行业强度 {r['ind_rps_20']:.0f}")
    if r.get("dist_52w_high") is not None:
        t.append(f"距52周高 {r['dist_52w_high'] * 100:.0f}%")
    return t


# ---- scan_outcomes 回填（T+1/3/5/10/20）--------------------------------------

def backfill_outcomes(market: str = "CN") -> dict:
    """对正式存档的清单，按期回填真实前向收益（5.4）。入场基准 = T+1 开盘价（next_open）或触发价（stop_entry）；
    ret_kd = 第 k 个交易日收盘 / 入场价 - 1；MAE / MFE 取入场后 20 日内的最低 / 最高相对入场价。是回测之外最无偏的证据。"""
    ks = (1, 3, 5, 10, 20)
    updated = 0
    with db.market_db(market) as conn:
        runs = conn.execute("SELECT run_id, scan_date FROM scan_runs WHERE official=1 AND market=?", (market,)).fetchall()
        mode = settings.cfg()["execution"]["entry_mode"]
        for run_id, d in runs:
            res = conn.execute("SELECT r.symbol, r.trigger_price, o.ret_20d FROM scan_results r LEFT JOIN scan_outcomes o "
                               "ON o.run_id=r.run_id AND o.symbol=r.symbol WHERE r.run_id=? AND (o.filled IS NULL OR o.filled=1)",
                               (run_id,)).fetchall()
            todo = [r for r in res if r[2] is None]
            if not todo:
                continue
            days = mc.trading_days(conn, d, None)
            fut = days[1:22]
            if not fut:
                continue
            for sym, trig, _ in todo:
                bars = pd.read_sql_query(
                    "SELECT date, open, high, low, close, adj_factor, trade_status FROM daily_bar WHERE symbol=? AND date>? AND date<=? ORDER BY date",
                    conn, params=(sym, d, fut[-1]))
                if bars.empty:
                    continue
                base = pd.read_sql_query("SELECT adj_factor FROM daily_bar WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 1",
                                         conn, params=(sym, d))
                f0 = base["adj_factor"].iloc[0] if len(base) else 1.0
                ratio = bars["adj_factor"] / f0                     # 以信号日因子为基准的复权比例
                o, h, l, c = (bars[k] * ratio for k in ("open", "high", "low", "close"))
                first = bars.iloc[0]
                filled = int(first["trade_status"] > 0)
                if mode == "stop_entry":
                    filled = int(filled and first["high"] >= trig)
                    entry = max(o.iloc[0], trig) if filled else np.nan
                else:
                    entry = o.iloc[0] if filled else np.nan
                if not filled or entry != entry:
                    conn.execute("INSERT OR REPLACE INTO scan_outcomes(run_id,symbol,filled) VALUES(?,?,0)", (run_id, sym))
                    continue
                vals = {}
                for k in ks:
                    vals[k] = float(c.iloc[k - 1] / entry - 1) if len(c) >= k else None
                win = slice(0, min(20, len(c)))
                mae = float(l.iloc[win].min() / entry - 1)
                mfe = float(h.iloc[win].max() / entry - 1)
                conn.execute("INSERT OR REPLACE INTO scan_outcomes(run_id,symbol,ret_1d,ret_3d,ret_5d,ret_10d,ret_20d,mae,mfe,filled) "
                             "VALUES(?,?,?,?,?,?,?,?,?,1)", (run_id, sym, vals[1], vals[3], vals[5], vals[10], vals[20], mae, mfe))
                updated += 1
        updated += _backfill_panic(conn)
    return {"updated": updated}


def panic_segments(conn, rows: list[dict], gap: int = 5) -> dict:
    """把恐慌日按「行情段」归并（相邻恐慌日相隔不超过 gap 个交易日算同一段），每段一个结果 = 段内各恐慌日整体平均涨跌的平均。
    同一段里的股票同涨同跌，只数、天数都不是独立样本，行情段才是。返回 {"s5": {segs, win, mean}, "s20": {...}}（只统计已有收益的段）。"""
    tdays = mc.trading_days(conn)
    pos = {d: i for i, d in enumerate(tdays)}
    out = {}
    for key, col in (("s5", "a5"), ("s20", "a20")):
        segs, last = [], None
        for x in sorted((r for r in rows if r.get(col) is not None), key=lambda r: r["date"]):
            p = pos.get(x["date"])
            if not segs or last is None or p is None or p - last > gap:
                segs.append([])
            segs[-1].append(x[col])
            last = p if p is not None else last
        means = [sum(v) / len(v) for v in segs]
        out[key] = {"segs": len(means), "win": (sum(m > 0 for m in means) / len(means)) if means else None,
                    "mean": (sum(means) / len(means)) if means else None}
    return out


def _backfill_panic(conn) -> int:
    """恐慌日清单的前向收益：次日开盘买入，之后第 1 / 3 / 5 / 10 / 20 个交易日收盘（前复权，以信号日因子为基准）。"""
    n = 0
    for d, sym in conn.execute("SELECT date, symbol FROM panic_picks WHERE ret_20d IS NULL AND (filled IS NULL OR filled=1)").fetchall():
        fut = mc.trading_days(conn, d, None)[1:22]
        if len(fut) < 2:
            continue
        bars = pd.read_sql_query("SELECT open, close, adj_factor, trade_status FROM daily_bar WHERE symbol=? AND date>? AND date<=? ORDER BY date",
                                 conn, params=(sym, d, fut[-1]))
        if bars.empty:
            continue
        base = pd.read_sql_query("SELECT adj_factor FROM daily_bar WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 1", conn, params=(sym, d))
        ratio = bars["adj_factor"] / (base["adj_factor"].iloc[0] if len(base) else 1.0)
        o, c = bars["open"] * ratio, bars["close"] * ratio
        if bars["trade_status"].iloc[0] <= 0 or not o.iloc[0] > 0:
            conn.execute("UPDATE panic_picks SET filled=0 WHERE date=? AND symbol=?", (d, sym))
            continue
        v = {k: (float(c.iloc[k - 1] / o.iloc[0] - 1) if len(c) >= k else None) for k in (1, 3, 5, 10, 20)}
        conn.execute("UPDATE panic_picks SET ret_1d=?, ret_3d=?, ret_5d=?, ret_10d=?, ret_20d=?, filled=1 WHERE date=? AND symbol=?",
                     (v[1], v[3], v[5], v[10], v[20], d, sym))
        n += 1
    return n
