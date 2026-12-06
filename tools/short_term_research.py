"""A 股短线（1~5 日）选股形态、临界蓄势条件单与防透支过滤的 8 年样本内外实证（零未来函数）。

用法：
  python -m tools.short_term_research
"""
from __future__ import annotations

import time
import numpy as np
import pandas as pd

from server import db, features as feats, market_calendar as mc, settings, setups, universe
from server.panel import load_panel


def _eval_event(panel, l2: pd.DataFrame, sig: pd.DataFrame, *, mode: str = "next_open",
                trigger_df: pd.DataFrame | None = None, oos_start: str = "2023-01-01",
                cost: float = 0.0025):
    """按信号日等权聚合（避免牛市一天出 50 只绑架均值），对比同日全池 L2 随机入场基线，分别统计 IS / OOS 的 T+1/3/5/10 净收益与胜率。"""
    o = panel.adj["open"].to_numpy(dtype=np.float64)
    h = panel.adj["high"].to_numpy(dtype=np.float64)
    l = panel.adj["low"].to_numpy(dtype=np.float64)
    c = panel.adj["close"].to_numpy(dtype=np.float64)
    ro = panel.raw["open"].to_numpy(dtype=np.float64)
    rc = panel.raw["close"].to_numpy(dtype=np.float64)
    st = panel.status.to_numpy(dtype=np.int8)
    s_arr = (sig & l2).fillna(False).to_numpy(dtype=bool)
    l2_arr = l2.fillna(False).to_numpy(dtype=bool)
    trig = trigger_df.to_numpy(dtype=np.float64) if trigger_df is not None else None
    dates = list(panel.dates)
    T, N = c.shape

    # 简化涨停开盘识别（开盘相对昨收 >= 9.5% 视为买不进）
    prev_rc = np.vstack([np.full((1, N), np.nan), rc[:-1]])
    lim_up_open = (ro / np.where(prev_rc > 0, prev_rc, np.nan) - 1.0) >= 0.095

    # 预计算全池每天次日开盘随机买持有 k 天收益（基准）
    day_base = {k: np.full(T, np.nan) for k in (1, 3, 5, 10)}
    for t in range(T - 11):
        m = l2_arr[t] & (st[t + 1] > 0) & (~lim_up_open[t + 1]) & (o[t + 1] > 0)
        if m.sum() < 20:
            continue
        for k in (1, 3, 5, 10):
            rr = c[t + k, m] / o[t + 1, m] - 1.0 - cost
            rr = rr[np.isfinite(rr)]
            if len(rr):
                day_base[k][t] = float(np.mean(rr))

    recs = []
    for t in range(T - 11):
        js = np.where(s_arr[t])[0]
        if not len(js):
            continue
        vals = {k: [] for k in (1, 3, 5, 10)}
        for j in js:
            if st[t + 1, j] <= 0 or lim_up_open[t + 1, j] or not (o[t + 1, j] > 0):
                continue
            if mode == "stop_entry" and trig is not None:
                tr = trig[t, j]
                if not np.isfinite(tr) or h[t + 1, j] < tr:
                    continue
                entry = max(o[t + 1, j], tr)
            else:
                entry = o[t + 1, j]
            if not (entry > 0):
                continue
            for k in (1, 3, 5, 10):
                ck = c[t + k, j]
                if np.isfinite(ck):
                    vals[k].append(ck / entry - 1.0 - cost)
        if not vals[3]:
            continue
        rec = {"date": dates[t], "n": len(vals[3])}
        for k in (1, 3, 5, 10):
            rec[f"r{k}"] = float(np.mean(vals[k])) if vals[k] else np.nan
            rec[f"w{k}"] = float(np.mean([x > 0 for x in vals[k]])) if vals[k] else np.nan
            rec[f"ex{k}"] = rec[f"r{k}"] - day_base[k][t] if np.isfinite(day_base[k][t]) else np.nan
        recs.append(rec)
    df = pd.DataFrame(recs)
    if df.empty:
        return None

    def _agg(sub):
        if len(sub) == 0:
            return {"days": 0, "n": 0}
        out = {"days": len(sub), "n": int(sub["n"].sum())}
        for k in (1, 3, 5, 10):
            out[f"r{k}"] = float(sub[f"r{k}"].mean())
            out[f"ex{k}"] = float(sub[f"ex{k}"].mean())
            out[f"w{k}"] = float(sub[f"w{k}"].mean())
        return out

    return {"is": _agg(df[df["date"] < oos_start]), "oos": _agg(df[df["date"] >= oos_start])}


def _fmt(st: dict) -> str:
    if not st or st["days"] == 0:
        return "无样本"
    return (f"{st['days']:3d}d/{st['n']:4d}笔 | "
            f"T+1 {st['r1']*100:+5.2f}%(超{st['ex1']*100:+4.2f}%) "
            f"T+3 {st['r3']*100:+5.2f}%(超{st['ex3']*100:+4.2f}%,胜{st['w3']*100:4.0f}%) "
            f"T+5 {st['r5']*100:+5.2f}%(超{st['ex5']*100:+4.2f}%,胜{st['w5']*100:4.0f}%)")


def main():
    t0 = time.perf_counter()
    with settings.market_ctx("CN"), db.market_db("CN") as conn:
        end = db.get_meta(conn, "data_asof") or mc.last_closed_trading_day(conn, "CN")
        syms_all = [r[0] for r in conn.execute("SELECT symbol FROM securities WHERE sec_type='stock' AND in_l1=1 ORDER BY symbol")]
        rng = np.random.default_rng(2026)
        sample_syms = sorted(rng.choice(syms_all, size=min(1200, len(syms_all)), replace=False).tolist())
        all_days = mc.trading_days(conn, None, end)
        start = "2018-01-01"
        i0 = max(0, int(np.searchsorted(all_days, start)) - 260)
        panel = load_panel(conn, all_days[i0], end, symbols=sample_syms, only_l1=False, market="CN")
        boards, list_dates, _ = universe.load_security_meta(conn)
        l2 = universe.l2_mask(panel, boards, list_dates, market="CN")
        bench = pd.read_sql_query("SELECT date, close FROM index_bar WHERE symbol='sh.000300' ORDER BY date", conn).set_index("date")["close"]
        ind = pd.read_sql_query("SELECT symbol, industry FROM industry_map", conn).set_index("symbol")["industry"]
        feat = feats.compute_features(panel, l2, bench, ind)
        br = pd.read_sql_query("SELECT date, b20 FROM market_breadth ORDER BY date", conn).set_index("date")["b20"].reindex(panel.dates)
        # 裁掉预热期
        cut_i = int(np.searchsorted(panel.dates, start))
        panel_s = type(panel)(
            dates=panel.dates[cut_i:], symbols=panel.symbols,
            raw={k: v.iloc[cut_i:] for k, v in panel.raw.items()},
            adj={k: v.iloc[cut_i:] for k, v in panel.adj.items()},
            volume=panel.volume.iloc[cut_i:], amount=panel.amount.iloc[cut_i:],
            turnover=panel.turnover.iloc[cut_i:], status=panel.status.iloc[cut_i:],
            is_st=panel.is_st.iloc[cut_i:], has_row=panel.has_row.iloc[cut_i:], is_temp=panel.is_temp.iloc[cut_i:],
        )
        l2_s = l2.iloc[cut_i:]
        F = {k: v.iloc[cut_i:] for k, v in feat.f.items()}
        br_s = br.iloc[cut_i:]
        p_vcp = settings.cfg()["setups"]["vcp"]
        print(f"数据就绪（{len(panel_s.dates)} 日 × {len(panel_s.symbols)} 抽样股，耗时 {time.perf_counter()-t0:.1f}s）")
        print("口径：扣双边成本 0.25%，按信号日等权聚合，IS = 2018~2022，OOS = 2023~2026，括号内为相对同日 L2 随机买的超额收益。\n")

        c = F["close"]
        ret1 = F["ret_1"]
        ret3 = c / c.ffill(limit=5).shift(3) - 1.0
        volr = F["vol_ratio"]
        cpos = F["close_pos"]
        box_hi = F["box_hi10"]
        contraction = (F["atr_ratio"].shift(1) <= p_vcp["atr_ratio_max"]) & (F["bb_pct120"].shift(1) <= p_vcp["bb_pct_max"]) & (F["range10_atr"] <= p_vcp["range10_atr_max"])
        contraction_now = (F["atr_ratio"] <= p_vcp["atr_ratio_max"]) & (F["bb_pct120"] <= p_vcp["bb_pct_max"]) & (F["range10_atr"] <= p_vcp["range10_atr_max"])

        # 1. 基线 VCP
        sig_vcp = setups.vcp(feat, p_vcp).iloc[cut_i:]
        # 2. VCP + 防透支/防爆天量过滤（单日涨<=6%，3日涨<=15%，量比<=3.5）
        sig_vcp_flt = sig_vcp & (ret1 <= 0.06) & (ret3 <= 0.15) & (volr <= 3.5)
        # 3. 临界蓄势池（未突破、距 box_hi10 <= 2%，次日盘中突破 box_hi10 触发条件单）
        gap_box = (box_hi - c) / c
        sig_pre_vcp = contraction_now & (c <= box_hi) & (gap_box >= 0.0) & (gap_box <= 0.02) & (F["dist_52w_high"] <= p_vcp["high52_dist_max"]) & (c > F["ma50"])
        # 4. 大阳/首板后 2~4 日缩量分歧低吸（前 2~5 日有 >=7% 强阳，近 2 日缩量回踩不破 MA10 且当日企稳）
        had_yang = (ret1 >= 0.07).rolling(5, min_periods=1).max().shift(1).fillna(0) > 0
        sig_yang_pb = had_yang & (ret1.shift(1) < 0) & (volr <= 0.85) & (c >= F["ma10"]) & (c > F["ma50"]) & (cpos >= 0.55) & (ret1 >= -0.02) & (ret1 <= 0.03)
        # 5. 趋势中枢内缩量急洗反包（MA60 之上，前 5 日急跌 <=-5%，今日阳线收复 MA5 且量能温和）
        ret5_prev = (c / c.ffill(limit=5).shift(5) - 1.0).shift(1)
        sig_wash_reb = (c > F["ma50"]) & (ret5_prev <= -0.05) & (ret1 > 0.01) & (ret1 <= 0.06) & (c >= F["ma5"]) & (cpos >= 0.65) & (volr >= 0.8) & (volr <= 2.5)
        # 6. 恐慌退潮转修复先手（b20 < 30% 且当日回升，个股 > MA200 且 RSI14 < 35）
        b_turn = (br_s < 0.30) & (br_s > br_s.shift(1))
        sig_panic_turn = ((c > F["ma200"]) & (F["rsi14"] < 35)).mul(b_turn.fillna(False), axis=0)
        # 7. 低波缩量十字/小阳反包（强势股低换手 + 3日连阴后首阳）
        down3 = (ret1.shift(1) < 0) & (ret1.shift(2) < 0) & (ret1.shift(3) < 0)
        sig_3dn_1up = (c > F["ma50"]) & down3 & (ret1 > 0) & (ret1 <= 0.05) & (volr <= 1.5) & (cpos >= 0.6)

        tests = [
            ("1. 基线 VCP (next_open)", sig_vcp, "next_open", None),
            ("2. VCP + 防透支/防爆量", sig_vcp_flt, "next_open", None),
            ("3. 临界蓄势 (盘中突破条件单)", sig_pre_vcp, "stop_entry", box_hi * 1.001),
            ("4. 临界蓄势 (次日直接开盘)", sig_pre_vcp, "next_open", None),
            ("5. 大阳后缩量分歧低吸", sig_yang_pb, "next_open", None),
            ("6. 趋势急洗反包 MA5", sig_wash_reb, "next_open", None),
            ("7. 情绪低位转修复超跌", sig_panic_turn, "next_open", None),
            ("8. 多头3连阴缩量首阳", sig_3dn_1up, "next_open", None),
        ]
        for label, s, mode, tr in tests:
            s_cd = setups.apply_cooldown(s.fillna(False), 5)
            r = _eval_event(panel_s, l2_s, s_cd, mode=mode, trigger_df=tr)
            if not r:
                print(f"{label:28s} | 无信号")
                continue
            print(f"{label}")
            print(f"   IS : {_fmt(r['is'])}")
            print(f"   OOS: {_fmt(r['oos'])}")


if __name__ == "__main__":
    main()
