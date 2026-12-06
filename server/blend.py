"""组合配置沙盒（策略联合回测器）：把软件里相互低相关的几块规则（宽基 ETF 规则 / 低风险组合 / 美股关键均线 / 现金货基）
按用户自由设定的资金比例拼成一个组合，算出联合净值曲线、样本内外表现、子策略相关性矩阵和分年度拆解。

口径说明：
  * 宽基 ETF 规则：与 market_view.py 完全一致（5 宽基等分、次日开盘执行、含单边万 5 成本）
  * 低风险组合：复用 factor_portfolio 缓存的全市场真实回测净值（约每 5 个交易日一个采样点，按交易日对数插值或前向对齐到共同区间，仅用于组合配置测算）
  * 美股 200 日线（可选）：标普 500 + 纳斯达克 100 的 200 日均线择时等权（来自本地 key_ma 缓存或美股库，单边 0.1% 成本，不含汇率波动）
  * 现金 / 货基：按固定年化收益率（默认 1.5%）逐日计息
  * 再平衡：none（买入持有）/ monthly（每 20 交易日）/ quarterly（每 60 交易日）
只读历史/缓存数据、不修改配置，单次计算 < 0.5 秒。"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from . import db, factor_portfolio as fp, key_ma, market_view as mv, settings


def _etf_sleeve(market: str = "CN") -> tuple[pd.Series, pd.Series]:
    """返回 (宽基规则日收益, 一直持有日收益)。"""
    with settings.market_ctx(market), db.market_db(market) as conn:
        br = mv.load_breadth(conn)
        if br.empty:
            return pd.Series(dtype=float), pd.Series(dtype=float)
        rule = mv.mv_cfg()["index_rule"]
        items = mv.index_list(market)
        ranks = mv.rotation_ranks(conn, items, rule)
        pairs = []
        for it in items:
            res = mv.analyze_index(conn, it, br, ranks)
            if res and "_r" in res:
                pairs.append(res["_r"])
        if not pairs:
            return pd.Series(dtype=float), pd.Series(dtype=float)
        r_rule = pd.concat([a for a, _ in pairs], axis=1).sort_index().dropna(how="all").fillna(0).mean(axis=1)
        r_hold = pd.concat([b for _, b in pairs], axis=1).sort_index().reindex(r_rule.index).fillna(0).mean(axis=1)
        return r_rule, r_hold


def _factor_sleeve(market: str = "CN", ref_index: pd.Index | None = None) -> tuple[pd.Series, str | None]:
    """从低风险组合回测缓存提取日收益序列（若没有缓存返回空序列与提示）。"""
    if market != "CN":
        return pd.Series(dtype=float), "低风险组合仅在 A 股提供"
    cached = fp._read_cache(market)
    if not cached or not cached.get("curve"):
        return pd.Series(dtype=float), "低风险组合回测缓存尚未生成（请先打开一次「选股 → 低风险组合」）"
    pts = cached["curve"]
    s = pd.Series({p["date"]: float(p["port"]) for p in pts if p.get("port") is not None}).sort_index()
    if len(s) < 20:
        return pd.Series(dtype=float), "低风险组合曲线样本不足"
    if ref_index is not None and len(ref_index):
        idx = ref_index[(ref_index >= s.index[0]) & (ref_index <= s.index[-1])]
        if len(idx) >= 20:
            # 缓存按每 5 个交易日采样：对对数净值在交易日轴上线性插值（总收益和阶段走势严格保真）
            log_s = np.log(s.reindex(idx.union(s.index)).sort_index())
            log_s = log_s.interpolate(method="linear").reindex(idx)
            s = np.exp(log_s)
    return s.pct_change().dropna(), None


def _us_ma200_sleeve() -> tuple[pd.Series, str | None]:
    """美股标普500 + 纳斯达克100 的 200 日线规则等权日收益（优先取本地美股库与缓存中历史更长的一份，不主动联网）。"""
    import json
    series = []
    for syms, key in ((("^GSPC", "SPY"), "spx"), (("^NDX", "QQQ"), "ndx")):
        best = pd.Series(dtype=float)
        # 1) 本地美股库（通常有 10 年完整历史）
        try:
            with db.market_db("US") as conn:
                for sym in syms:
                    df = pd.read_sql_query("SELECT date, close FROM index_bar WHERE symbol=? ORDER BY date", conn, params=(sym,))
                    if len(df) > len(best):
                        best = df.set_index("date")["close"].astype(float).sort_index()
        except Exception:  # noqa: BLE001
            pass
        # 2) key_ma 缓存（近 3 年，作为无美股库时的兜底）
        f = key_ma._cache_file(key)
        if f.exists():
            try:
                c = json.loads(f.read_text(encoding="utf-8"))
                if c.get("rows") and len(c["rows"]) > len(best):
                    best = pd.Series({d: float(v) for d, v in c["rows"]}).sort_index()
            except Exception:  # noqa: BLE001
                pass
        if len(best) >= 220:
            ma = best.rolling(200).mean()
            pos = (best > ma).astype(float).shift(1).fillna(0.0)
            r = pos * best.pct_change().fillna(0.0) - pos.diff().abs().fillna(0.0) * 0.001
            series.append(r.iloc[200:])
    if not series:
        return pd.Series(dtype=float), "未找到本地美股指数历史数据（可先打开一次行情页「关键均线」）"
    r_us = pd.concat(series, axis=1).sort_index().dropna(how="all").fillna(0.0).mean(axis=1)
    return r_us, None


def _perf(r: pd.Series) -> dict:
    r = r.dropna()
    if len(r) < 20:
        return {}
    eq = (1 + r).cumprod()
    yrs = len(r) / 244.0
    cagr = float(eq.iloc[-1] ** (1 / yrs) - 1) if eq.iloc[-1] > 0 else -1.0
    vol = float(r.std() * math.sqrt(244))
    mdd = float((eq / eq.cummax() - 1).min())
    sharpe = round(float(r.mean() * 244 / vol), 2) if vol > 1e-12 else None
    calmar = round(cagr / abs(mdd), 2) if mdd < -1e-6 else None
    return {"from": str(r.index[0]), "to": str(r.index[-1]), "days": int(len(r)),
            "total": round(float(eq.iloc[-1] - 1), 4), "cagr": round(cagr, 4),
            "mdd": round(mdd, 4), "vol": round(vol, 4), "sharpe": sharpe, "calmar": calmar}


def _combine_returns(df: pd.DataFrame, weights: dict[str, float], rebalance: str = "monthly") -> pd.Series:
    """按给定目标权重和再平衡周期合成组合日收益。rebalance: none | monthly (20d) | quarterly (60d)。"""
    cols = [k for k, w in weights.items() if w > 0 and k in df.columns]
    if not cols:
        return pd.Series(0.0, index=df.index)
    w0 = np.array([weights[k] for k in cols], dtype=float)
    w0 = w0 / w0.sum()
    R = df[cols].fillna(0.0).to_numpy(dtype=float)
    step = {"monthly": 20, "quarterly": 60, "none": 0}.get(rebalance, 20)
    T = len(R)
    cur = w0.copy()
    out = np.zeros(T, dtype=float)
    for t in range(T):
        if step and t > 0 and t % step == 0:
            cur = w0.copy()
        r_day = float(np.dot(cur, R[t]))
        out[t] = r_day
        cur = cur * (1.0 + R[t])
        s = cur.sum()
        if s > 1e-12:
            cur /= s
    return pd.Series(out, index=df.index)


def run_blend(market: str = "CN", weights: dict | None = None, rebalance: str = "monthly",
              oos_start: str = "2023-01-01", cash_yield: float = 0.015) -> dict:
    """运行多策略联合配置回测。weights 支持键：etf / factor / us_ma200 / cash。"""
    raw_w = {"etf": 0.70, "factor": 0.30, "us_ma200": 0.0, "cash": 0.0, **(weights or {})}
    req = {k: max(0.0, float(v or 0.0)) for k, v in raw_w.items() if k in ("etf", "factor", "us_ma200", "cash")}
    if sum(req.values()) <= 0:
        return {"error": "invalid_weights", "message": "请至少给一个策略分配大于 0 的权重"}

    etf_r, hold_r = _etf_sleeve(market)
    if etf_r.empty:
        return {"error": "no_data", "message": "尚无宽基指数宽度数据，请先初始化行情并打开一次行情页"}

    fac_r, fac_note = _factor_sleeve(market, etf_r.index)
    us_r, us_note = _us_ma200_sleeve()
    cash_r = pd.Series(float(cash_yield) / 244.0, index=etf_r.index)

    avail = {
        "etf": {"name": "宽基 ETF 规则", "series": etf_r, "ok": True, "note": None},
        "factor": {"name": "低风险组合", "series": fac_r, "ok": len(fac_r) >= 20, "note": fac_note},
        "us_ma200": {"name": "美股 200 日线", "series": us_r, "ok": len(us_r) >= 20, "note": us_note},
        "cash": {"name": "现金 / 货基", "series": cash_r, "ok": True, "note": f"按年化 {cash_yield * 100:.1f}% 估算"},
    }
    warnings_list = []
    eff_w = {}
    for k, w in req.items():
        if w <= 0:
            continue
        if not avail[k]["ok"]:
            warnings_list.append(f"已忽略「{avail[k]['name']}」：{avail[k]['note']}")
            continue
        eff_w[k] = w
    if not eff_w:
        return {"error": "no_sleeve", "message": "所选策略均暂无可用历史曲线：" + "；".join(warnings_list)}
    tot_w = sum(eff_w.values())
    eff_w = {k: round(v / tot_w, 4) for k, v in eff_w.items()}

    # 取所有选中策略的共同日期区间（美股按前向对齐到 A 股交易日，非美股交易日计 0）
    start = max(avail[k]["series"].index[0] for k in eff_w)
    end = min(avail[k]["series"].index[-1] for k in eff_w)
    idx = etf_r.index[(etf_r.index >= start) & (etf_r.index <= end)]
    if len(idx) < 40:
        return {"error": "short_overlap", "message": f"选中策略的共同历史不足 40 个交易日（{start} ~ {end}）"}

    cols_df = {}
    for k in eff_w:
        s = avail[k]["series"]
        cols_df[k] = s.reindex(idx).fillna(0.0) if k == "us_ma200" else s.reindex(idx).fillna(0.0)
    df = pd.DataFrame(cols_df, index=idx)
    bench = hold_r.reindex(idx).fillna(0.0)
    port_r = _combine_returns(df, eff_w, rebalance)

    split = oos_start if oos_start and str(idx[0]) < oos_start <= str(idx[-1]) else None

    def segs(r: pd.Series) -> dict:
        out = {"all": _perf(r)}
        if split:
            out["is"] = _perf(r[r.index < split])
            out["oos"] = _perf(r[r.index >= split])
        return out

    rows = [{"key": "blend", "name": "联合组合", "weight": 1.0, "main": True, **segs(port_r)}]
    for k, w in eff_w.items():
        rows.append({"key": k, "name": avail[k]["name"], "weight": w, **segs(df[k])})
    rows.append({"key": "bench", "name": "宽基一直持有", "weight": None, **segs(bench)})

    # 相关性矩阵（排除零方差的现金）
    corr_keys = [k for k in eff_w if k != "cash" and df[k].std() > 1e-12]
    corr_matrix = []
    if len(corr_keys) >= 2:
        cm = df[corr_keys].corr()
        for a in corr_keys:
            corr_matrix.append({"key": a, "name": avail[a]["name"],
                                "values": {b: round(float(cm.loc[a, b]), 2) for b in corr_keys}})

    # 分年度
    by_year = []
    for y in sorted({str(d)[:4] for d in idx}):
        m = idx.str.startswith(y)
        if int(m.sum()) < 15:
            continue
        p_y = (1 + port_r[m]).cumprod()
        b_y = (1 + bench[m]).cumprod()
        row = {"year": y, "partial": int(m.sum()) < 200,
               "blend": round(float(p_y.iloc[-1] - 1), 4),
               "blend_dd": round(float((p_y / p_y.cummax() - 1).min()), 4),
               "bench": round(float(b_y.iloc[-1] - 1), 4),
               "sleeves": {}}
        for k in eff_w:
            sy = (1 + df[k][m]).cumprod()
            row["sleeves"][k] = round(float(sy.iloc[-1] - 1), 4)
        by_year.append(row)

    eq_p = (1 + port_r).cumprod()
    eq_b = (1 + bench).cumprod()
    dd_p = eq_p / eq_p.cummax() - 1
    step = max(1, len(idx) // 400)
    pts = list(range(0, len(idx), step)) + ([len(idx) - 1] if (len(idx) - 1) % step else [])
    curve = [{"date": str(idx[i]), "blend": round(float(eq_p.iloc[i]), 4),
              "bench": round(float(eq_b.iloc[i]), 4), "dd": round(float(dd_p.iloc[i]), 4)} for i in pts]

    return {
        "status": "ok", "market": market, "from": str(idx[0]), "to": str(idx[-1]), "oos_start": split,
        "rebalance": rebalance, "weights": eff_w, "available": {k: {"name": v["name"], "ok": v["ok"], "note": v["note"]} for k, v in avail.items()},
        "warnings": warnings_list, "rows": rows, "corr_keys": [{"key": k, "name": avail[k]["name"]} for k in corr_keys],
        "corr": corr_matrix, "by_year": by_year, "curve": curve,
        "note": "组合沙盒把软件已有子策略的日收益按目标权重合成；低风险组合取自全市场缓存曲线，美股 200 日线不含汇率波动。回测不代表未来。",
    }
