"""「右侧主线雷达」：用盘面结构强度筛出熊转牛右侧真主线行业，并直接联动各行业前 5 只领涨龙头。

回测依据（本机 A 股 2017–2026 年、419 周、62 个证监会行业无未来函数验证）：
  · 有效正因子（样本内 <=2023 与样本外 >=2024 方向一致）：
    1) 中期趋势剔近月（ret_120_20，过去 6 个月剔除近 20 日）：避免追高短期暴涨，全周期 120 日超额 +0.74%，样本外 60 日胜率 53.0%；
    2) 低拥挤度（-share_exp，近 20 日成交额占比未相对前 60 日大幅扩张）：全周期 IC60 +0.070、冰点区 60 日胜率 60.5%；
    3) 缩量回踩（-turn_ratio，近 20 日换手/成交额相对 60 日休整降温）：全周期 60 日超额 +0.59%、胜率 56.3%。
    三者合成「趋势回踩 + 低拥挤」在全周期（60 日超额 +0.71%）与冰点底部区（20 日超额 +0.99%）均稳健为正。
  · 实测反向坑（必须做过热警报而非买入信号）：
    直接追「成交占比暴涨前 5 名」后 60 日超额 -1.62%、胜率仅 28.7%（样本内 30.0%、样本外 25.6%）；
    直接追「20 日涨幅前 5 名」后 60 日超额 -1.03%、胜率仅 38.2%。

数据与性能：只读取近 155 个交易日日线与行业映射，单次构建约 1~2 秒，进程内 LRU 缓存，不阻塞全市场扫描。"""
from __future__ import annotations

import threading
from collections import OrderedDict

import numpy as np
import pandas as pd

from . import db, market_calendar as mc, sector_flow, settings

LOOKBACK_DAYS = 155                    # 覆盖 ret_120_20 + 6 周持续性 + 前 60 日成交基准
BASE_DAYS = 60                         # 成交额占比对照期（近 20 日之前的 60 个交易日）
MIN_STOCKS_CN = 8
MIN_STOCKS_US = 5
LEADERS_PER_SECTOR = 5
_cache: "OrderedDict[tuple, dict]" = OrderedDict()
_lock = threading.Lock()

BENCH_OF = {"CN": "sh.000300", "US": "SPY"}

EVIDENCE_NOTE = (
    "本机 A 股 2017–2026 年（419 周、62 个行业）无未来函数实测："
    "直接追「成交占比暴涨前 5 名」后 60 日跑输市场 -1.62%（胜率仅 28.7%），追「20 日涨幅前 5」跑输 -1.03%；"
    "相反，「中期趋势剔近月 + 低拥挤 + 缩量回踩」全周期 60 日超额 +0.71%、冰点期 20 日超额 +0.99%，样本内外 IC 均为正。"
    "因此主线分优先奖励「中期强但不拥挤/回踩蓄势」的行业，并对成交占比暴涨板块给出「拥挤过热」避坑警示。"
)


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _level_col(market: str, level: str) -> str:
    return "sector" if (market == "US" and level == "sector") else "industry"


def _safe_float(v, digits: int = 4) -> float | None:
    if v is None or (isinstance(v, float) and (np.isnan(v) or np.isinf(v))):
        return None
    try:
        fv = float(v)
        return None if (np.isnan(fv) or np.isinf(fv)) else round(fv, digits)
    except (TypeError, ValueError):
        return None


def _regime_banner(conn, day: str) -> dict:
    """结合 market_breadth 的 b20 / b60 判断当前是否处于熊转牛右侧窗口。"""
    rows = conn.execute(
        "SELECT date, b20, b60 FROM market_breadth WHERE date <= ? ORDER BY date DESC LIMIT 30",
        (day,),
    ).fetchall()
    if not rows:
        return {"key": "unknown", "label": "温度数据未就绪", "b20": None, "b60": None, "min_b20_30d": None,
                "tip": "暂缺全市场温度宽度记录，仅展示行业相对结构强度。"}
    cur_b20 = _safe_float(rows[0][1], 4)
    cur_b60 = _safe_float(rows[0][2], 4)
    b20_vals = [float(r[1]) for r in rows if r[1] is not None]
    min30 = round(min(b20_vals), 4) if b20_vals else cur_b20
    if cur_b20 is None:
        return {"key": "unknown", "label": "温度数据未就绪", "b20": None, "b60": cur_b60, "min_b20_30d": None,
                "tip": "暂缺最新市场温度记录，仅展示行业相对结构强度。"}
    if cur_b20 < 0.25:
        return {
            "key": "ice", "label": "左侧冰点期 · 提前锁定潜力主线", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
            "tip": f"当前全市场温度 {cur_b20 * 100:.1f}%（<25% 冰点区）：大盘仓位仍以宽基左侧分批为主；下方优先把「主线蓄势」里率先抗跌、不拥挤的行业加入跟踪，等温度站回 25% 以上再加大右侧个股仓位。",
        }
    if min30 is not None and min30 < 0.25 and cur_b20 < 0.55:
        return {
            "key": "turn", "label": "熊转牛启动窗 · 右侧主线浮出水面", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
            "tip": f"近 30 日温度曾探至 {min30 * 100:.1f}%，现已回升至 {cur_b20 * 100:.1f}%：情绪刚脱离冰点，正是筛选「主线蓄势 / 主线拉升」领涨行业与龙头的黄金窗口。",
        }
    if cur_b20 >= 0.55:
        return {
            "key": "warm", "label": "右侧推进期 · 顺势持有防拥挤", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
            "tip": f"当前市场温度 {cur_b20 * 100:.1f}%（偏暖）：已有主线持仓顺势跟踪，新开仓重点避开标红的「拥挤过热」板块，优先在「主线蓄势」的缩量回踩行业里找龙头。",
        }
    return {
        "key": "neutral", "label": "震荡轮动期 · 精选不拥挤主线", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
        "tip": f"当前市场温度 {cur_b20 * 100:.1f}%（中性轮动）：A 股震荡期最忌追高短期暴涨板块，优先关注中期趋势向上且成交未拥挤的「主线蓄势」行业。",
    }


def _classify_stage(row: dict, rk_mid: float) -> tuple[str, str, str]:
    """根据中期趋势、宽度与拥挤度给行业打阶段标签。返回 (stage_key, stage_label, note)。"""
    sh = row.get("share_exp")
    r20 = row.get("ret_20")
    rmid = row.get("ret_120_20")
    tr = row.get("turn_ratio")
    ab60 = row.get("ab60")
    ab120 = row.get("ab120")
    ab20 = row.get("ab20")

    overheated = (sh is not None and sh > 0.35) or (
        r20 is not None and r20 >= 0.15 and tr is not None and tr > 1.25
    )
    if overheated:
        if r20 is not None and r20 < 0:
            return (
                "overheat", "放量拥挤",
                f"下跌中成交占比相对前60日扩张 {sh * 100:+.0f}%（放量分歧/杀跌）；本机9年实测高拥挤前5名后60日胜率仅28.7%，暂不接飞刀。",
            )
        parts = []
        if sh is not None and sh > 0.35:
            parts.append(f"成交占比相对前60日扩张 {sh * 100:+.0f}%")
        if r20 is not None and r20 >= 0.15:
            parts.append(f"近20日急涨 {r20 * 100:+.1f}%")
        return (
            "overheat", "拥挤过热",
            f"{'、'.join(parts)}；本机9年实测高拥挤前5名后60日跑输概率超70%，切忌追高，等缩量降温。",
        )

    if ((ab60 is not None and ab60 >= 0.50) or (ab120 is not None and ab120 >= 0.50)) and (r20 is not None and r20 >= 0.0):
        return (
            "rally", "主线领涨",
            "行业中期均线宽度过半且近20日逆势收正，属于当下盘面最硬的右侧领涨方向；已有持仓顺势持有，新开仓宜等缩量回踩。",
        )

    mid_strong = ((rmid is not None and rmid > 0) and rk_mid >= 0.55) or (ab120 is not None and ab120 >= 0.45)
    calm = (sh is None or sh <= 0.25) and (r20 is None or r20 < 0.12)
    if mid_strong and calm:
        return (
            "setup", "主线蓄势",
            "中期趋势为正且成交不拥挤/正在休整回踩，处于本机9年实测最稳健的「趋势回踩+低拥挤」区，适合重点跟踪行业前5龙头。",
        )

    if (ab20 is not None and ab20 >= 0.50) and (sh is None or sh <= 0.25):
        return (
            "turn", "底部企稳",
            "超半数成分股已站上20日线但中期均线尚未完全扭转，先观察能否走出持续强势。",
        )

    return ("weak", "弱势观望", "中期趋势与结构宽度均偏弱，暂不作为右侧主线方向。")


def _pick_leaders(syms: pd.Index, last_idx: int, px: pd.DataFrame, amt: pd.DataFrame,
                  turn_ratio_s: pd.Series, ret5_s: pd.Series, ret20_s: pd.Series, ret60_s: pd.Series,
                  ret_mid_s: pd.Series, ma60_s: pd.Series, ma120_s: pd.Series, hh60_s: pd.Series,
                  names: dict[str, str], raw_close: pd.Series) -> list[dict]:
    """在单个行业内挑选前 5 只右侧领涨龙头（兼顾流动性、站上 MA60 与不追高）。"""
    c_now = px.iloc[last_idx][syms].dropna()
    a_now = amt.iloc[last_idx].reindex(c_now.index).fillna(0.0)
    active = c_now[a_now > 0].index
    if len(active) == 0:
        return []

    # 流动性过滤：若行业成分股 >= 8 只，优先在成交额前 60% 的个股中选龙头（剔除极冷门小微票）
    pool = active
    if len(active) >= 8:
        q40 = float(a_now.reindex(active).quantile(0.40))
        liquid = active[a_now.reindex(active) >= q40]
        if len(liquid) >= LEADERS_PER_SECTOR:
            pool = liquid

    sub = pd.DataFrame({
        "px": px.iloc[last_idx].reindex(pool),
        "raw": raw_close.reindex(pool),
        "amt": a_now.reindex(pool),
        "ret5": ret5_s.reindex(pool),
        "ret20": ret20_s.reindex(pool),
        "ret60": ret60_s.reindex(pool),
        "ret_mid": ret_mid_s.reindex(pool),
        "ma60": ma60_s.reindex(pool),
        "ma120": ma120_s.reindex(pool),
        "hh60": hh60_s.reindex(pool),
        "tr": turn_ratio_s.reindex(pool),
    })
    sub["ab60"] = (sub["px"] > sub["ma60"]) & sub["ma60"].notna()
    sub["ab120"] = (sub["px"] > sub["ma120"]) & sub["ma120"].notna()
    sub["dist_ma60"] = (sub["px"] / sub["ma60"] - 1.0).where(sub["ma60"] > 0)
    sub["near_hh60"] = (sub["px"] >= sub["hh60"] * 0.95) & sub["hh60"].notna()
    sub["hh_ratio"] = (sub["px"] / sub["hh60"]).where(sub["hh60"] > 0)

    # 右侧龙头打分：中期趋势 + 站上 MA60 结构 + 接近 60 日高点 + 温和不爆冲（惩罚近5日暴涨>18%追高风险）
    rk_mid = sub["ret_mid"].fillna(sub["ret60"]).fillna(sub["ret20"]).rank(pct=True).fillna(0.5)
    rk_r60 = sub["ret60"].fillna(sub["ret20"]).rank(pct=True).fillna(0.5)
    rk_hh = sub["hh_ratio"].rank(pct=True).fillna(0.5)
    rk_amt = sub["amt"].rank(pct=True).fillna(0.5)
    spike_pen = np.where(sub["ret5"].fillna(0) > 0.18, 0.25, 0.0)
    ma_bonus = np.where(sub["ab60"], 0.18, 0.0) + np.where(sub["ab120"], 0.07, 0.0)

    sub["lscore"] = 0.35 * rk_mid + 0.25 * rk_r60 + 0.20 * rk_hh + 0.10 * rk_amt + ma_bonus - spike_pen
    top = sub.sort_values("lscore", ascending=False).head(LEADERS_PER_SECTOR)

    out = []
    for sym, r in top.iterrows():
        out.append({
            "symbol": sym,
            "code": sym.split(".")[-1],
            "name": names.get(sym) or sym,
            "close": _safe_float(r["raw"] if pd.notna(r["raw"]) else r["px"], 2),
            "ret_5": _safe_float(r["ret5"], 4),
            "ret_20": _safe_float(r["ret20"], 4),
            "ret_60": _safe_float(r["ret60"], 4),
            "above_ma60": bool(r["ab60"]),
            "above_ma120": bool(r["ab120"]),
            "near_hh60": bool(r["near_hh60"]),
            "amount": _safe_float(r["amt"], 0),
            "turn_ratio": _safe_float(r["tr"], 2),
        })
    return out


def build(market: str = "CN", day: str | None = None, level: str = "industry") -> dict:
    with settings.market_ctx(market), db.market_db(market) as conn:
        last = db.get_meta(conn, "data_asof") or mc.last_closed_trading_day(conn, market)
        if not last:
            return {"status": "no_data", "message": "尚无行情数据，请先初始化数据"}
        tdays = mc.trading_days(conn, None, last)
        if not tdays:
            return {"status": "no_data", "message": "尚无交易日历数据，请先初始化数据"}
        day = day if day and day <= last else last
        if day not in tdays:
            earlier = [d for d in tdays if d <= day]
            day = earlier[-1] if earlier else tdays[0]

        key = (market, day, level, last)
        with _lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]

        idx_day = tdays.index(day)
        seg = tdays[max(0, idx_day - LOOKBACK_DAYS + 1):idx_day + 1]
        if len(seg) < 25:
            return {"status": "no_data", "message": f"可用历史交易日不足（仅 {len(seg)} 天），无法计算右侧主线强度"}

        col = _level_col(market, level)
        df = pd.read_sql_query(
            f"SELECT d.symbol, d.date, d.close, d.adj_factor, d.adj_close, d.amount, d.turnover, d.trade_status, "
            f"m.{col} AS grp, s.name "
            f"FROM daily_bar d JOIN industry_map m ON m.symbol = d.symbol "
            f"JOIN securities s ON s.symbol = d.symbol "
            f"WHERE d.date >= ? AND d.date <= ? AND m.{col} IS NOT NULL",
            conn, params=(seg[0], day),
        )
        if df.empty:
            return {"status": "no_data", "message": "当前日期范围缺少行业日线数据"}

        df = df[(df["trade_status"] == 1) & (df["amount"] > 0)].copy()
        if df.empty:
            return {"status": "no_data", "message": "当前日期范围无有效成交日线"}

        df["px"] = np.where(df["adj_close"].notna(), df["adj_close"], df["close"] * df["adj_factor"].fillna(1.0))
        names = df.drop_duplicates("symbol").set_index("symbol")["name"].to_dict()
        ind_map = df.drop_duplicates("symbol").set_index("symbol")["grp"]

        px = df.pivot(index="date", columns="symbol", values="px").sort_index()
        amt = df.pivot(index="date", columns="symbol", values="amount").sort_index()
        has_turn = df["turnover"].notna().mean() > 0.3
        turn = df.pivot(index="date", columns="symbol", values="turnover").sort_index() if has_turn else amt
        raw_last = df[df["date"] == day].drop_duplicates("symbol").set_index("symbol")["close"]

        if day not in px.index:
            day = px.index[-1]
            raw_last = df[df["date"] == day].drop_duplicates("symbol").set_index("symbol")["close"]
        last_idx = len(px) - 1
        n_days = len(px)

        # 基准指数（计算相对超额 RS20 / RS60）
        bench_sym = BENCH_OF.get(market, "sh.000300")
        bdf = pd.read_sql_query(
            "SELECT date, close FROM index_bar WHERE symbol=? AND date>=? AND date<=? ORDER BY date",
            conn, params=(bench_sym, seg[0], day),
        )
        b_ret20 = b_ret60 = None
        if len(bdf) >= 21:
            bc = bdf.set_index("date")["close"].reindex(px.index).ffill()
            if pd.notna(bc.iloc[-1]) and pd.notna(bc.iloc[-21]) and bc.iloc[-21] > 0:
                b_ret20 = float(bc.iloc[-1] / bc.iloc[-21] - 1.0)
            if len(bc) >= 61 and pd.notna(bc.iloc[-61]) and bc.iloc[-61] > 0:
                b_ret60 = float(bc.iloc[-1] / bc.iloc[-61] - 1.0)

        # 个股指标（严格仅使用 <= day 的历史数据）
        ret5 = px.pct_change(5, fill_method=None)
        ret20 = px.pct_change(20, fill_method=None)
        w60 = min(60, max(20, n_days - 1))
        ret60 = px.pct_change(w60, fill_method=None)
        # 6 个月剔除近 20 日（若历史不足 121 天则自动退化为可用最长窗口剔近 20 日）
        w_mid = min(120, n_days - 1)
        if w_mid > 25:
            ret_mid = px.shift(20) / px.shift(w_mid) - 1.0
        else:
            ret_mid = ret60

        ma20 = px.rolling(20, min_periods=15).mean()
        ma60 = px.rolling(min(60, n_days), min_periods=min(45, max(15, n_days // 2))).mean()
        ma120 = px.rolling(min(120, n_days), min_periods=min(85, max(20, n_days // 2))).mean()
        hh60 = px.rolling(min(60, n_days), min_periods=min(40, max(15, n_days // 2))).max()

        ab20 = (px > ma20).astype(float).where(ma20.notna())
        ab60 = (px > ma60).astype(float).where(ma60.notna())
        ab120 = (px > ma120).astype(float).where(ma120.notna())
        near_hh60 = ((px >= hh60 * 0.95) & hh60.notna()).astype(float).where(hh60.notna())

        t20 = turn.rolling(20, min_periods=15).mean()
        t60 = turn.rolling(min(60, n_days), min_periods=min(40, max(15, n_days // 2))).mean()
        turn_ratio = t20 / t60.replace(0, np.nan)

        # 全市场每日成交额均值（用于算行业成交占比扩张 share_exp）
        mkt_amt = amt.sum(axis=1)
        mkt_amt20 = mkt_amt.rolling(20, min_periods=15).mean()
        base_win = min(BASE_DAYS, max(20, n_days - 20))
        mkt_amt_base = mkt_amt.shift(20).rolling(base_win, min_periods=max(10, base_win // 2)).mean()

        # 行业分组与最小只数门槛（若测试/小库不满足 8 只则自动降到 5 只）
        ind_map = ind_map.reindex(px.columns)
        all_groups = {g: ind_map[ind_map == g].index for g in sorted(ind_map.dropna().unique())}
        min_n = MIN_STOCKS_CN if market == "CN" else MIN_STOCKS_US
        groups = {g: syms for g, syms in all_groups.items() if int(px.iloc[last_idx][syms].notna().sum()) >= min_n}
        if len(groups) < 5 and min_n > 3:
            groups = {g: syms for g, syms in all_groups.items() if int(px.iloc[last_idx][syms].notna().sum()) >= 3}
        if not groups:
            return {"status": "no_data", "message": "符合最小成分股数量的行业不足，无法生成主线雷达"}

        # 计算近 6 周持续强势：检查 [last_idx, last_idx-5, ..., last_idx-25] 共最多 6 个周截面
        check_idxs = [i for i in range(last_idx, max(25, last_idx - 26), -5)][:6]
        wk_mid_matrix = {}
        for g, syms in groups.items():
            # 每个周截面取 ret_mid（若 NaN 则用 ab60 补）
            vals = []
            for ci in check_idxs:
                v = ret_mid.iloc[ci][syms].mean()
                if pd.isna(v):
                    v = ab60.iloc[ci][syms].mean()
                vals.append(v)
            wk_mid_matrix[g] = vals
        wk_df = pd.DataFrame(wk_mid_matrix).T                         # index=industry, cols=0..k-1
        wk_pct = wk_df.rank(pct=True, axis=0)
        persist_counts = (wk_pct >= 0.75).sum(axis=1).to_dict()
        persist_max = len(check_idxs)

        # 汇总各行业最新指标
        rows = []
        r5_last, r20_last, r60_last = ret5.iloc[last_idx], ret20.iloc[last_idx], ret60.iloc[last_idx]
        rmid_last = ret_mid.iloc[last_idx]
        ma60_last, ma120_last, hh60_last = ma60.iloc[last_idx], ma120.iloc[last_idx], hh60.iloc[last_idx]
        tr_last = turn_ratio.iloc[last_idx]

        for g, syms in groups.items():
            s_amt = amt[syms].sum(axis=1)
            s_amt20 = s_amt.rolling(20, min_periods=15).mean().iloc[last_idx]
            s_amt_base = s_amt.shift(20).rolling(base_win, min_periods=max(10, base_win // 2)).mean().iloc[last_idx]
            sh_now = float(s_amt20 / mkt_amt20.iloc[last_idx]) if pd.notna(s_amt20) and mkt_amt20.iloc[last_idx] > 0 else None
            sh_base = float(s_amt_base / mkt_amt_base.iloc[last_idx]) if pd.notna(s_amt_base) and pd.notna(mkt_amt_base.iloc[last_idx]) and mkt_amt_base.iloc[last_idx] > 0 else None
            sh_exp = (sh_now / sh_base - 1.0) if (sh_now is not None and sh_base and sh_base > 0) else None

            r5_v = _safe_float(r5_last[syms].mean())
            r20_v = _safe_float(r20_last[syms].mean())
            r60_v = _safe_float(r60_last[syms].mean())
            rmid_v = _safe_float(rmid_last[syms].mean())
            ab20_v = _safe_float(ab20.iloc[last_idx][syms].mean())
            ab60_v = _safe_float(ab60.iloc[last_idx][syms].mean())
            ab120_v = _safe_float(ab120.iloc[last_idx][syms].mean())
            nh60_v = _safe_float(near_hh60.iloc[last_idx][syms].mean())
            tr_v = _safe_float(tr_last[syms].mean(), 3)
            rs20_v = _safe_float(r20_v - b_ret20) if (r20_v is not None and b_ret20 is not None) else None
            rs60_v = _safe_float(r60_v - b_ret60) if (r60_v is not None and b_ret60 is not None) else None

            leaders = _pick_leaders(
                syms, last_idx, px, amt, tr_last, r5_last, r20_last, r60_last, rmid_last,
                ma60_last, ma120_last, hh60_last, names, raw_last,
            )
            rows.append({
                "key": g,
                "name": g,
                "short": sector_flow.short_name(market, g),
                "n": int(px.iloc[last_idx][syms].notna().sum()),
                "ret_5": r5_v,
                "ret_20": r20_v,
                "ret_60": r60_v,
                "ret_120_20": rmid_v,
                "rs_20": rs20_v,
                "rs_60": rs60_v,
                "ab20": ab20_v,
                "ab60": ab60_v,
                "ab120": ab120_v,
                "near_hh60": nh60_v,
                "share_now": _safe_float(sh_now, 4),
                "share_exp": _safe_float(sh_exp, 4),
                "turn_ratio": tr_v,
                "persist_6w": int(persist_counts.get(g, 0)),
                "persist_max": persist_max,
                "leaders": leaders,
            })

        # 横截面分位打分（基于 2017–2026 回测有效的 4 项正因子）
        rdf = pd.DataFrame(rows)
        rk_mid = rdf["ret_120_20"].fillna(rdf["ab60"]).rank(pct=True).fillna(0.5)
        rk_sh = rdf["share_exp"].rank(pct=True).fillna(0.5)
        rk_tr = rdf["turn_ratio"].rank(pct=True).fillna(0.5)
        rk_r20 = rdf["ret_20"].rank(pct=True).fillna(0.5)
        scores = (100.0 * (0.40 * rk_mid + 0.25 * (1.0 - rk_sh) + 0.20 * (1.0 - rk_tr) + 0.15 * (1.0 - rk_r20))).round(1)

        for i, row in enumerate(rows):
            row["score"] = float(scores.iloc[i])
            st_key, st_label, st_note = _classify_stage(row, float(rk_mid.iloc[i]))
            row["stage_key"] = st_key
            row["stage"] = st_label
            row["stage_note"] = st_note

        rows.sort(key=lambda x: (-x["score"], -(x["ret_120_20"] or -9)))

        # 顶部速览：前 3 个「主线蓄势」与前 3 个「拥挤过热」
        top_setup = [r for r in rows if r["stage_key"] == "setup"][:3]
        top_rally = [r for r in rows if r["stage_key"] == "rally"][:3]
        top_overheat = sorted([r for r in rows if r["stage_key"] == "overheat"],
                              key=lambda x: -(x["share_exp"] if x["share_exp"] is not None else -9))[:3]

        regime = _regime_banner(conn, day)
        res = {
            "status": "ok",
            "day": day,
            "last": last,
            "level": level,
            "benchmark": bench_sym,
            "days": tdays[-60:],
            "regime": regime,
            "summary": {
                "total": len(rows),
                "setup": sum(1 for r in rows if r["stage_key"] == "setup"),
                "rally": sum(1 for r in rows if r["stage_key"] == "rally"),
                "overheat": sum(1 for r in rows if r["stage_key"] == "overheat"),
                "top_setup": [{"key": r["key"], "short": r["short"], "score": r["score"], "ret_120_20": r["ret_120_20"]} for r in top_setup],
                "top_rally": [{"key": r["key"], "short": r["short"], "score": r["score"], "ab60": r["ab60"]} for r in top_rally],
                "top_overheat": [{"key": r["key"], "short": r["short"], "share_exp": r["share_exp"], "ret_20": r["ret_20"]} for r in top_overheat],
            },
            "sectors": rows,
            "evidence": EVIDENCE_NOTE,
        }
        with _lock:
            _cache[key] = res
            while len(_cache) > 16:
                _cache.popitem(last=False)
        return res
