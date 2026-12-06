"""多因子正交增量、美股指数规则独立校准与宽度平滑实证研究（严格样本内 / 样本外，零未来函数）。

用法：
  python -m tools.factor_alpha_research --us --cn-regime
  python -m tools.factor_alpha_research --factor
"""
from __future__ import annotations

import argparse
import time
from copy import deepcopy

import numpy as np
import pandas as pd

from server import db, factor_portfolio as fp, market_calendar as mc, market_view as mv, settings, universe
from server.panel import load_panel


def _perf_split(r: pd.Series, pos: pd.Series, cut: str):
    return {
        "all": mv.perf(r, pos),
        "is": mv.perf(r[r.index < cut], pos[pos.index < cut]),
        "oos": mv.perf(r[r.index >= cut], pos[pos.index >= cut]),
    }


def _fmt_p(p: dict) -> str:
    if not p:
        return "—"
    return f"CAGR {p['cagr']*100:+5.2f}% | MDD {p['mdd']*100:+6.2f}% | Sh {p.get('sharpe', 0) or 0:5.2f} | Exp {p.get('exposure', 1)*100:4.0f}%"


# ---- 实验 B：美股宽基指数趋势规则独立校准 -------------------------------------------

def run_us_calibration():
    print("\n=== 实验 B：美股宽基指数（SPY/QQQ/IWM/DIA）独立样本内外校准 ===")
    with settings.market_ctx("US"), db.market_db("US") as conn:
        syms = ["SPY", "QQQ", "IWM", "DIA"]
        pxs = {}
        for s in syms:
            df = mv._index_px(conn, s)
            if len(df) >= 260:
                pxs[s] = df
        if not pxs:
            print("us.db 无指数数据，跳过")
            return
        common = sorted(set.intersection(*(set(df.index) for df in pxs.values())))
        pxs = {s: df.loc[common] for s, df in pxs.items()}
        cut = common[int(len(common) * 0.6)]
        print(f"区间：{common[0]} ~ {common[-1]}（{len(common)} 日），IS/OOS 切分：{cut}")
        br = pd.DataFrame({"b20": np.nan}, index=common)
        base_rule = deepcopy(mv.mv_cfg()["index_rule"])
        base_rule["washout"]["weight"] = 0.0
        base_rule["trend"]["weight"] = 1.0
        cost = 0.0005

        variants = [
            ("Buy&Hold 等权", None),
            ("CN默认 MA20±2% top3(buf3)", dict(ma=20, band=0.02, top_k=3, rank_buffer=3, mom_mode="slope_r2")),
            ("MA50±2% 无轮动", dict(ma=50, band=0.02, top_k=0, rank_buffer=0, mom_mode="slope_r2")),
            ("MA50±2% top2(buf3)", dict(ma=50, band=0.02, top_k=2, rank_buffer=3, mom_mode="slope_r2")),
            ("MA120±2% 无轮动", dict(ma=120, band=0.02, top_k=0, rank_buffer=0, mom_mode="slope_r2")),
            ("MA120±2% top2(buf3)", dict(ma=120, band=0.02, top_k=2, rank_buffer=3, mom_mode="slope_r2")),
            ("MA200±2% 无轮动", dict(ma=200, band=0.02, top_k=0, rank_buffer=0, mom_mode="slope_r2")),
            ("MA200±2% top2(buf3)", dict(ma=200, band=0.02, top_k=2, rank_buffer=3, mom_mode="slope_r2")),
            ("MA200±0% 无轮动(Faber)", dict(ma=200, band=0.0, top_k=0, rank_buffer=0, mom_mode="slope_r2")),
        ]
        closes = pd.DataFrame({s: df["close"] for s, df in pxs.items()})
        start_i = 205
        for name, cfg_t in variants:
            if cfg_t is None:
                rs = [mv.daily_returns(df.iloc[start_i:], pd.Series(1.0, index=df.index[start_i:]), 0.0) for df in pxs.values()]
                r = pd.concat(rs, axis=1).mean(axis=1)
                pos = pd.Series(1.0, index=r.index)
                turn = 0.0
            else:
                rule = deepcopy(base_rule)
                rule["trend"].update(cfg_t)
                rk_df = mv.momentum_score(closes, rule["trend"].get("mom_days", 20), rule["trend"].get("mom_mode", "slope_r2")).rank(axis=1, ascending=False, method="min") if cfg_t["top_k"] else None
                rs, ps, turns = [], [], []
                for s, df in pxs.items():
                    sim = mv.simulate(df, br["b20"], rule, rank_s=(rk_df[s] if rk_df is not None else None))
                    p = df.iloc[start_i:]
                    pos_s = sim["pos"].iloc[start_i:]
                    rs.append(mv.daily_returns(p, pos_s, cost))
                    ps.append(pos_s)
                    turns.append(float(pos_s.diff().abs().sum()) / (len(p) / 244))
                r = pd.concat(rs, axis=1).mean(axis=1)
                pos = pd.concat(ps, axis=1).mean(axis=1)
                turn = float(np.mean(turns))
            sp = _perf_split(r, pos, cut)
            print(f"{name:26s} | Turn {turn:4.1f} | IS: {_fmt_p(sp['is'])} || OOS: {_fmt_p(sp['oos'])}")


# ---- 实验 C：A股指数宽度平滑与波动率目标缩放 -----------------------------------------

def run_cn_regime_test():
    print("\n=== 实验 C：A股 5 宽基指数宽度平滑 & 波动率目标缩放（IS 60% / OOS 40%）===")
    with settings.market_ctx("CN"), db.market_db("CN") as conn:
        mv.ensure_breadth(conn, "CN")
        br = pd.read_sql_query("SELECT date, b20 FROM market_breadth ORDER BY date", conn).set_index("date")
        syms = [it["symbol"] for it in mv.mv_cfg()["indices_cn"]]
        pxs = {s: mv._index_px(conn, s) for s in syms}
        common = sorted(set.intersection(*(set(df.index) for df in pxs.values())) & set(br.index))
        pxs = {s: df.loc[common] for s, df in pxs.items()}
        b20 = br["b20"].reindex(common)
        cut = common[int(len(common) * 0.6)]
        print(f"区间：{common[0]} ~ {common[-1]}（{len(common)} 日），IS/OOS 切分：{cut}")
        base_rule = deepcopy(mv.mv_cfg()["index_rule"])
        cost = base_rule["cost_per_side"]
        closes = pd.DataFrame({s: df["close"] for s, df in pxs.items()})
        rk_df = mv.momentum_score(closes, base_rule["trend"].get("mom_days", 20), base_rule["trend"].get("mom_mode", "slope_r2")).rank(axis=1, ascending=False, method="min")
        start_i = 60

        def eval_variant(label: str, b_ser: pd.Series, vol_target: float | None = None):
            rs, ps = [], []
            for s, df in pxs.items():
                sim = mv.simulate(df, b_ser, base_rule, rank_s=rk_df[s])
                pos_s = sim["pos"].copy()
                if vol_target:
                    rv = df["close"].pct_change().rolling(20, min_periods=15).std() * np.sqrt(244)
                    scale = (vol_target / rv.replace(0, np.nan)).clip(0.4, 1.0).fillna(1.0)
                    pos_s = pos_s * scale
                p = df.iloc[start_i:]
                pos_s = pos_s.iloc[start_i:]
                rs.append(mv.daily_returns(p, pos_s, cost))
                ps.append(pos_s)
            r = pd.concat(rs, axis=1).mean(axis=1)
            pos = pd.concat(ps, axis=1).mean(axis=1)
            sp = _perf_split(r, pos, cut)
            print(f"{label:28s} | IS: {_fmt_p(sp['is'])} || OOS: {_fmt_p(sp['oos'])}")

        eval_variant("当前基线(b20硬阈值+slope_r2)", b20, None)
        eval_variant("宽度3日EMA平滑(ema3<15%)", b20.ewm(span=3, adjust=False).mean(), None)
        eval_variant("波动率目标缩放(tv=18%)", b20, 0.18)
        eval_variant("波动率目标缩放(tv=22%)", b20, 0.22)
        eval_variant("ema3平滑 + tv=20%", b20.ewm(span=3, adjust=False).mean(), 0.20)


# ---- 实验 A：A股低风险多因子正交增量研究（全市场 2018~2026，分块无爆内存）------------

def run_factor_research(start: str = "2018-01-01", oos_start: str = "2023-01-01"):
    print("\n=== 实验 A：A股低风险组合正交因子增量实证（全市场 2018~2026，行业上限=2）===")
    t0 = time.perf_counter()
    orig_ff = fp.factor_frames
    orig_sc = fp.scores

    def _ext_ff(panel):
        F = orig_ff(panel)
        close = panel.adj["close"].astype(np.float32)
        opn = panel.adj["open"].astype(np.float32)
        vol = panel.volume.astype(np.float32)
        ret1 = close / close.ffill(limit=5).shift(1) - 1.0
        F["max_ret20"] = ret1.rolling(20, min_periods=15).max()
        F["skew20"] = ret1.rolling(20, min_periods=15).skew()
        F["intraday20"] = (close / opn.replace(0, np.nan) - 1.0).rolling(20, min_periods=15).mean()
        F["vol_cv20"] = vol.rolling(20, min_periods=15).std() / vol.rolling(20, min_periods=15).mean().replace(0, np.nan)
        return F

    def _ext_sc(F, l2, method="lowrisk"):
        def lo(df):
            return 100 - df.where(l2).rank(axis=1, pct=True) * 100
        s_to, s_atr = lo(F["turnover_ma20"]), lo(F["atr_pct"])
        if method == "lowrisk":
            return ((s_to + s_atr) / 2.0).where(l2)
        if method == "lr_max20":
            return ((s_to + s_atr + 0.5 * lo(F["max_ret20"])) / 2.5).where(l2)
        if method == "lr_skew20":
            return ((s_to + s_atr + 0.5 * lo(F["skew20"])) / 2.5).where(l2)
        if method == "lr_intraday":
            return ((s_to + s_atr + 0.5 * lo(F["intraday20"])) / 2.5).where(l2)
        if method == "lr_volcv":
            return ((s_to + s_atr + 0.5 * lo(F["vol_cv20"])) / 2.5).where(l2)
        if method == "lr_intraday_max":
            return ((s_to + s_atr + 0.5 * lo(F["intraday20"]) + 0.5 * lo(F["max_ret20"])) / 3.0).where(l2)
        return orig_sc(F, l2, method)

    names = ["lowrisk", "lr_max20", "lr_skew20", "lr_intraday", "lr_volcv", "lr_intraday_max"]
    fp.factor_frames, fp.scores = _ext_ff, _ext_sc
    try:
        with settings.market_ctx("CN"), db.market_db("CN") as conn:
            end = db.get_meta(conn, "data_asof") or mc.last_closed_trading_day(conn, "CN")
            D = fp.Data(conn, start, end, market="CN", methods=names)
            rb = set(fp.list_days(conn, start, end, 20))
            print(f"全市场数据就绪（{len(D.dates)} 日 × {len(D.syms)} 股，耗时 {time.perf_counter()-t0:.1f}s）")
            for k in names:
                res = fp.run(D, {"score": k, "n": 10, "rebalance_days": 20, "buffer": 2.0,
                                 "max_per_industry": 2, "skip_unaffordable": True},
                             start=start, end=end, equity0=100_000.0, rb_dates=rb)
                eq = res["curve"]
                r = eq.pct_change().fillna(0.0)
                p_all = mv.perf(r)
                p_is = mv.perf(r[r.index < oos_start])
                p_oos = mv.perf(r[r.index >= oos_start])
                turn = res.get("turnover") or 0.0
                print(f"{k:16s} | Turn {turn:4.1f}x | IS: CAGR {p_is['cagr']*100:+5.2f}% MDD {p_is['mdd']*100:+6.2f}% Sh {p_is['sharpe']:5.2f} "
                      f"|| OOS: CAGR {p_oos['cagr']*100:+5.2f}% MDD {p_oos['mdd']*100:+6.2f}% Sh {p_oos['sharpe']:5.2f} "
                      f"|| ALL: {p_all['cagr']*100:+5.2f}% Sh {p_all['sharpe']:5.2f}")
    finally:
        fp.factor_frames, fp.scores = orig_ff, orig_sc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--us", action="store_true")
    ap.add_argument("--cn-regime", action="store_true")
    ap.add_argument("--factor", action="store_true")
    args = ap.parse_args()
    if not (args.us or args.cn_regime or args.factor):
        args.us = args.cn_regime = args.factor = True
    if args.us:
        run_us_calibration()
    if args.cn_regime:
        run_cn_regime_test()
    if args.factor:
        run_factor_research()


if __name__ == "__main__":
    main()
