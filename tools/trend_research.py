"""宽基指数趋势择时与轮动算法对比研究（前 60% 样本内 / 后 40% 样本外，严格次日开盘执行、无未来函数）。

研究问题：
  1. 趋势线：简单均线（SMA20） vs 考夫曼自适应均线（KAMA20）
  2. 滞回带宽：固定 ±2% vs 波动率自适应（±k×ATR20/Close）
  3. 强弱轮动：裸 20 日涨幅 vs 风险调整动量（ret20 / vol20） vs 回归斜率×R²
  4. 轮动缓冲：无缓冲（掉出前 2 即卖） vs 缓冲带（进前 2 买、掉出前 3 才卖）

用法：python tools/trend_research.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from server import db, market_view as mv  # noqa: E402


def kama(close: pd.Series, n: int = 20, fast: int = 2, slow: int = 30) -> pd.Series:
    """考夫曼自适应均线（Kaufman Adaptive Moving Average），无未来函数。"""
    c = close.to_numpy(dtype=float)
    out = np.full(len(c), np.nan, dtype=float)
    if len(c) <= n:
        return pd.Series(out, index=close.index)
    sc_fast = 2.0 / (fast + 1.0)
    sc_slow = 2.0 / (slow + 1.0)
    out[n - 1] = np.nanmean(c[:n])
    for t in range(n, len(c)):
        change = abs(c[t] - c[t - n])
        vol = np.sum(np.abs(np.diff(c[t - n:t + 1])))
        er = (change / vol) if vol > 1e-12 else 0.0
        sc = (er * (sc_fast - sc_slow) + sc_slow) ** 2
        prev = out[t - 1] if np.isfinite(out[t - 1]) else c[t - 1]
        out[t] = prev + sc * (c[t] - prev)
    return pd.Series(out, index=close.index)


def momentum_score(closes: pd.DataFrame, n: int = 20, mode: str = "raw") -> pd.DataFrame:
    if mode == "raw":
        return closes / closes.shift(n) - 1
    lr = np.log(closes / closes.shift(1))
    if mode == "risk_adj":
        vol = lr.rolling(n, min_periods=max(5, int(n * 0.8))).std() * np.sqrt(252)
        return (closes / closes.shift(n) - 1) / vol.replace(0, np.nan)
    if mode == "slope_r2":
        logc = np.log(closes)
        x = np.arange(n, dtype=float)
        x = x - x.mean()
        xx = float(np.sum(x * x))
        out = pd.DataFrame(np.nan, index=closes.index, columns=closes.columns)
        for col in closes.columns:
            arr = logc[col].to_numpy(dtype=float)
            res = np.full(len(arr), np.nan)
            for t in range(n - 1, len(arr)):
                y = arr[t - n + 1:t + 1]
                if np.isnan(y).any():
                    continue
                ym = y - y.mean()
                yy = float(np.sum(ym * ym))
                xy = float(np.sum(x * ym))
                if yy <= 1e-12:
                    res[t] = 0.0
                else:
                    slope = xy / xx
                    r2 = (xy * xy) / (xx * yy)
                    res[t] = slope * r2
            out[col] = res
        return out
    raise ValueError(f"unknown mom mode {mode}")


def sim_variant(px_map: dict[str, pd.DataFrame], b20: pd.Series, base_rule: dict,
                *, trend_mode: str = "sma", band: float = 0.02, band_atr_k: float = 0.0,
                mom_mode: str = "raw", top_k: int = 2, rank_buffer: int = 0) -> dict:
    closes = pd.DataFrame({sym: df["close"] for sym, df in px_map.items()}).sort_index()
    score = momentum_score(closes, int(base_rule["trend"].get("mom_days", 20)), mom_mode)
    ranks = score.rank(axis=1, ascending=False, method="first")
    cost = float(base_rule["cost_per_side"])
    wo = base_rule["washout"]
    tr_w, wo_w = float(base_rule["trend"]["weight"]), float(wo["weight"])
    n_ma = int(base_rule["trend"]["ma"])
    keep_k = max(top_k, rank_buffer) if top_k else 0

    valid_from = b20.index[b20.notna()][0]
    series = []
    turn_sum = 0.0
    for sym, px in px_map.items():
        c = px["close"].to_numpy(dtype=float)
        o = px["open"].to_numpy(dtype=float)
        ma = (kama(px["close"], n_ma) if trend_mode == "kama" else px["close"].rolling(n_ma, min_periods=n_ma).mean()).to_numpy()
        a = mv.atr(px, wo.get("atr_n", 20)).to_numpy()
        b = b20.reindex(px.index).to_numpy(dtype=float)
        rk = ranks[sym].reindex(px.index).to_numpy(dtype=float)
        T = len(c)
        pt, pw = np.zeros(T), np.zeros(T)
        t_on, w_on, t_rule = False, False, False
        w_open: dict = {}
        for t in range(T):
            if not np.isnan(ma[t]):
                bw = (band_atr_k * a[t] / ma[t]) if (band_atr_k > 0 and not np.isnan(a[t]) and ma[t] > 0) else band
                if not t_rule and c[t] > ma[t] * (1 + bw):
                    t_rule = True
                elif t_rule and c[t] < ma[t] * (1 - bw):
                    t_rule = False
            if top_k:
                rk_ok = (not np.isnan(rk[t])) and (rk[t] <= (keep_k if t_on else top_k))
            else:
                rk_ok = True
            t_on = bool(t_rule and rk_ok)
            if w_on:
                held = t - w_open["t"]
                if c[t] < w_open["stop"] or (not np.isnan(b[t]) and b[t] > wo["exit_above"]) or held >= wo["max_hold_days"]:
                    w_on = False
            elif not np.isnan(b[t]) and b[t] < wo["enter_below"] and not np.isnan(a[t]):
                w_on = True
                w_open = {"t": t, "stop": c[t] - wo["stop_atr_k"] * a[t]}
            pt[t], pw[t] = float(t_on), float(w_on)
        pos = pd.Series(tr_w * pt + wo_w * pw, index=px.index)
        start_i = max(int(px.index.searchsorted(valid_from)), n_ma, 60)
        p = px.iloc[start_i:]
        p_pos = pos.iloc[start_i:]
        turn_sum += float(p_pos.diff().abs().sum()) / (len(p) / 244.0)
        series.append((mv.daily_returns(p, p_pos, cost), mv.daily_returns(p, pd.Series(1.0, index=p.index), cost)))

    rule_r = pd.concat([a for a, _ in series], axis=1).sort_index().dropna(how="all").fillna(0).mean(axis=1)
    hold_r = pd.concat([b for _, b in series], axis=1).sort_index().reindex(rule_r.index).fillna(0).mean(axis=1)
    cut = rule_r.index[int(len(rule_r) * 0.6)]
    return {
        "all": mv.perf(rule_r),
        "is": mv.perf(rule_r[rule_r.index < cut]),
        "oos": mv.perf(rule_r[rule_r.index >= cut]),
        "hold_oos": mv.perf(hold_r[hold_r.index >= cut]),
        "turnover": round(turn_sum / len(series), 2),
        "cut": cut,
    }


def main():
    with db.market_db("CN") as conn:
        br = mv.load_breadth(conn)
        items = mv.index_list("CN")
        px_map = {it["symbol"]: mv._index_px(conn, it["symbol"]) for it in items}
        base_rule = mv.mv_cfg()["index_rule"]

    variants = [
        ("0. 基线 SMA20±2% + Top2(裸涨幅)", dict(trend_mode="sma", band=0.02, mom_mode="raw", top_k=2, rank_buffer=0)),
        ("1. + 轮动缓冲(进前2/出前3)", dict(trend_mode="sma", band=0.02, mom_mode="raw", top_k=2, rank_buffer=3)),
        ("2. 风险调整动量(ret/vol) + 无缓冲", dict(trend_mode="sma", band=0.02, mom_mode="risk_adj", top_k=2, rank_buffer=0)),
        ("3. 风险调整动量 + 缓冲(出前3)", dict(trend_mode="sma", band=0.02, mom_mode="risk_adj", top_k=2, rank_buffer=3)),
        ("4. 斜率×R²动量 + 无缓冲", dict(trend_mode="sma", band=0.02, mom_mode="slope_r2", top_k=2, rank_buffer=0)),
        ("5. 斜率×R²动量 + 缓冲(出前3)", dict(trend_mode="sma", band=0.02, mom_mode="slope_r2", top_k=2, rank_buffer=3)),
        ("6. KAMA20±2% + Top2(裸涨幅)", dict(trend_mode="kama", band=0.02, mom_mode="raw", top_k=2, rank_buffer=0)),
        ("7. KAMA20±2% + 风险调整 + 缓冲", dict(trend_mode="kama", band=0.02, mom_mode="risk_adj", top_k=2, rank_buffer=3)),
        ("8. SMA20±1.0×ATR自适应 + Top2", dict(trend_mode="sma", band_atr_k=1.0, mom_mode="raw", top_k=2, rank_buffer=0)),
        ("9. SMA20±1.5×ATR自适应 + 风险+缓冲", dict(trend_mode="sma", band_atr_k=1.5, mom_mode="risk_adj", top_k=2, rank_buffer=3)),
        ("10. KAMA20±1.0×ATR + 风险+缓冲", dict(trend_mode="kama", band_atr_k=1.0, mom_mode="risk_adj", top_k=2, rank_buffer=3)),
    ]
    print(f"{'方案':<36} | {'IS年化':>7} {'IS回撤':>7} {'IS夏普':>6} | {'OOS年化':>7} {'OOS回撤':>7} {'OOS夏普':>6} | {'年换手':>5}")
    print("-" * 105)
    for name, kw in variants:
        r = sim_variant(px_map, br["b20"], base_rule, **kw)
        i, o = r["is"], r["oos"]
        print(f"{name:<36} | {i['cagr']*100:+6.2f}% {i['mdd']*100:+6.2f}% {i['sharpe']:6.2f} | {o['cagr']*100:+6.2f}% {o['mdd']*100:+6.2f}% {o['sharpe']:6.2f} | {r['turnover']:5.2f}")
    ho = r["hold_oos"]
    print("-" * 105)
    print(f"{'对照：5宽基等权一直持有 (OOS起 ' + r['cut'] + ')':<36} | {'—':>7} {'—':>7} {'—':>6} | {ho['cagr']*100:+6.2f}% {ho['mdd']*100:+6.2f}% {ho['sharpe']:6.2f} |")


def run_factor_industry_cap():
    """检验低风险组合增加「单行业持股上限」在 2018~2026 全市场（IS <=2022 / OOS >=2023）上的效果。"""
    from server import execution, factor_portfolio as fp, scanner
    with db.market_db("CN") as conn:
        ind_s = scanner.load_industry(conn)
        lists = fp.list_days(conn, "2018-01-01", None, every=20)
        start, rb = lists[0], set(lists)
        D = fp.Data(conn, fp._load_start(conn, start), None, "CN", methods=["lowrisk"])
    inds = [ind_s.get(s) for s in D.syms]
    costs = fp.settings.cfg()["costs"]["cn"]
    slip = float(fp.settings.cfg()["execution"]["slippage"])
    S = D.score("lowrisk")
    dates = D.dates
    i_start = next(i for i, d in enumerate(dates) if d >= start)
    i_end = len(dates) - 1
    rb_i = {i for i, d in enumerate(dates) if d in rb}

    print(f"\n{'单行业上限':<18} | {'IS年化':>7} {'IS回撤':>7} {'IS夏普':>6} | {'OOS年化':>7} {'OOS回撤':>7} {'OOS夏普':>6} | {'全程年化':>7} {'全程回撤':>7}")
    print("-" * 100)
    for cap in (0, 3, 2, 1):
        cash, hold, pend_sell, pend_buy = 30000.0, {}, set(), {}
        last_c = np.full(D.C.shape[1], np.nan)
        curve = []
        for t in range(i_start, i_end + 1):
            for j in list(pend_sell):
                if j not in hold:
                    pend_sell.discard(j)
                    continue
                if D.status[t, j] == 0 or D.ol_dn[t, j] or not np.isfinite(D.O[t, j]):
                    continue
                h = hold.pop(j)
                p_adj = h["units"] * D.O[t, j] * (1 - slip)
                fee = execution.trade_fees("sell", p_adj / max(h["shares"], 1), h["shares"], costs, "CN")
                cash += p_adj - fee
                pend_sell.discard(j)
            for j, amt in list(pend_buy.items()):
                if j in hold:
                    pend_buy.pop(j)
                    continue
                if D.status[t, j] == 0 or D.ol_up[t, j] or not np.isfinite(D.rO[t, j]) or D.rO[t, j] <= 0:
                    pend_buy.pop(j)
                    continue
                px = D.rO[t, j] * (1 + slip)
                sh = execution.lot_round(D.board[j], min(amt, cash) / px)
                while sh > 0 and sh * px + execution.trade_fees("buy", px, sh, costs, "CN") > cash:
                    sh = execution.lot_round(D.board[j], sh - execution.lot_step(D.board[j]))
                pend_buy.pop(j)
                if sh <= 0:
                    continue
                fee = execution.trade_fees("buy", px, sh, costs, "CN")
                cash -= sh * px + fee
                hold[j] = {"units": sh * (D.rO[t, j] / D.O[t, j]), "shares": sh}
            c = D.C[t]
            ok = np.isfinite(c)
            last_c[ok] = c[ok]
            mv_val = sum(h["units"] * last_c[j] for j, h in hold.items() if np.isfinite(last_c[j]))
            eq = cash + mv_val
            curve.append((dates[t], eq))
            if t in rb_i and t < i_end:
                order = fp.rank_order(S[t])
                if not len(order):
                    continue
                per = eq / 10
                with np.errstate(invalid="ignore"):
                    afford = D.rC[t] * D.minlot * (1 + slip) <= per
                order = [int(j) for j in order if afford[j] or int(j) in hold]
                rank = {j: r for r, j in enumerate(order, 1)}
                keep = sorted((j for j in hold if rank.get(j, 10 ** 9) <= 20), key=lambda j: rank[j])
                target, cnt, ks = [], {}, set()
                for j in keep:
                    ik = inds[j]
                    if cap and ik and cnt.get(ik, 0) >= cap:
                        continue
                    target.append(j)
                    ks.add(j)
                    if ik:
                        cnt[ik] = cnt.get(ik, 0) + 1
                for j in order:
                    if len(target) >= 10:
                        break
                    if j in ks:
                        continue
                    ik = inds[j]
                    if cap and ik and cnt.get(ik, 0) >= cap:
                        continue
                    target.append(j)
                    ks.add(j)
                    if ik:
                        cnt[ik] = cnt.get(ik, 0) + 1
                tset = set(target)
                pend_sell = {j for j in hold if j not in tset}
                pend_buy = {j: per for j in target if j not in hold}
        s = pd.Series([x[1] for x in curve], index=[x[0] for x in curve])
        ma, mi, mo = fp.metrics(s), fp.metrics(s[s.index < "2023-01-01"]), fp.metrics(s[s.index >= "2023-01-01"])
        lbl = "不限 (基线)" if cap == 0 else f"每行业最多 {cap} 只"
        print(f"{lbl:<18} | {mi['cagr']*100:+6.2f}% {mi['mdd']*100:+6.2f}% {mi['sharpe']:6.2f} | "
              f"{mo['cagr']*100:+6.2f}% {mo['mdd']*100:+6.2f}% {mo['sharpe']:6.2f} | {ma['cagr']*100:+6.2f}% {ma['mdd']*100:+6.2f}%")


if __name__ == "__main__":
    if "--factor" in sys.argv:
        run_factor_industry_cap()
    else:
        main()
