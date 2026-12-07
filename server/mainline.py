"""「右侧主线雷达」：用盘面结构强度筛出熊转牛右侧真主线行业，并用「好股硬排雷 + 质地打分」联动各行业前 5 优质龙头。

回测依据（本机 A 股 2017–2026 年、419 周、62 个证监会行业无未来函数验证）：
  · 有效正因子（样本内 <=2023 与样本外 >=2024 方向一致）：
    1) 中期趋势剔近月（ret_120_20，过去 6 个月剔除近 20 日）：避免追高短期暴涨，全周期 120 日超额 +0.74%，样本外 60 日胜率 53.0%；
    2) 低拥挤度（-share_exp，近 20 日成交额占比未相对前 60 日大幅扩张）：全周期 IC60 +0.070、冰点区 60 日胜率 60.5%；
    3) 缩量回踩（-turn_ratio，近 20 日换手/成交额相对 60 日休整降温）：全周期 60 日超额 +0.59%、胜率 56.3%。
    三者合成「趋势回踩 + 低拥挤」在全周期（60 日超额 +0.71%）与冰点底部区（20 日超额 +0.99%）均稳健为正。
  · 实测反向坑（必须做过热警报而非买入信号）：
    直接追「成交占比暴涨前 5 名」后 60 日超额 -1.62%、胜率仅 28.7%（样本内 30.0%、样本外 25.6%）；
    直接追「20 日涨幅前 5 名」后 60 日超额 -1.03%、胜率仅 38.2%。
  · 龙头好股排雷（严选模式默认开启）：
    1) 本地硬剔除：ST/*ST/退市警示、上市不满 1 年次新、低价股（<2 元）、微盘/冷门股（流通市值 <50 亿或 20 日均额 <8000 万）；
    2) 实时财务质地排雷（A 股复用腾讯批量行情，6 小时缓存，演示/离线自动降级）：硬剔除亏损股（PE_TTM <= 0）、资不抵债（PB <= 0）及超高估值纯题材（PE > 120），
       按「隐含 ROE（PB÷PE_TTM）+ 市值体量 + 右侧趋势」综合选出真龙头。"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime

import numpy as np
import pandas as pd

from . import db, market_calendar as mc, markets, sector_flow, settings

log = logging.getLogger(__name__)

LOOKBACK_DAYS = 155                    # 覆盖 ret_120_20 + 6 周持续性 + 前 60 日成交基准
BASE_DAYS = 60                         # 成交额占比对照期（近 20 日之前的 60 个交易日）
MIN_STOCKS_CN = 8
MIN_STOCKS_US = 5
LEADERS_PER_SECTOR = 5
PRE_CANDS_PER_SECTOR = 14              # 每个行业先按本地规则筛出前 14 只候选，再批量拉实时 PE/PB 排雷
VAL_TTL_SECONDS = 6 * 3600             # 实时 PE/PB/市值缓存 6 小时
_cache: "OrderedDict[tuple, dict]" = OrderedDict()
_val_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()

BENCH_OF = {"CN": "sh.000300", "US": "SPY"}

EVIDENCE_NOTE = (
    "本机 A 股 2017–2026 年（419 周、62 个行业）无未来函数实测："
    "直接追「成交占比暴涨前 5 名」后 60 日跑输市场 -1.62%（胜率仅 28.7%），追「20 日涨幅前 5」跑输 -1.03%；"
    "相反，「中期趋势剔近月 + 低拥挤 + 缩量回踩」全周期 60 日超额 +0.71%、冰点期 20 日超额 +0.99%，样本内外 IC 均为正。"
    "严选好股默认剔除 ST/退市、次新(<1年)、亏损股(PE≤0)、微盘(<50亿)与纯题材高估(PE>120)，并结合隐含 ROE 与龙头市值综合排序。"
)


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _val_cache.clear()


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


def _is_junk_name(name: str | None) -> bool:
    u = str(name or "").upper()
    return ("ST" in u) or ("退" in u) or ("PT" in u)


def _fetch_cn_valuation(symbols: list[str]) -> dict[str, dict]:
    """批量从腾讯行情取 A 股 PE(TTM)、PE(静)、PB、流通市值(亿)、总市值(亿)。演示模式或断网时静默返回空字典。"""
    if not symbols or markets.is_demo("CN"):
        return {}
    now = time.time()
    out: dict[str, dict] = {}
    missing: list[str] = []
    with _lock:
        for s in symbols:
            hit = _val_cache.get(s)
            if hit and now - hit[0] < VAL_TTL_SECONDS:
                out[s] = hit[1]
            else:
                missing.append(s)
    if not missing:
        return out

    try:
        import requests
        ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
        fetched: dict[str, dict] = {}
        for i in range(0, len(missing), 80):
            batch = missing[i:i + 80]
            codes = ",".join(s.replace(".", "") for s in batch)
            r = requests.get("https://qt.gtimg.cn/q=" + codes, timeout=12, headers=ua)
            if r.status_code != 200:
                continue
            txt = r.content.decode("gbk", errors="replace")
            for line in txt.split(";"):
                key, _, body = line.strip().partition("=")
                if not key.startswith("v_") or "~" not in body:
                    continue
                f = body.strip('"').split("~")
                if len(f) <= 46:
                    continue
                sym = key[2:4] + "." + key[4:]
                pe_ttm = _safe_float(f[52], 2) if len(f) > 52 and f[52] != "" else _safe_float(f[39], 2)
                pe_static = _safe_float(f[53], 2) if len(f) > 53 and f[53] != "" else None
                pb = _safe_float(f[46], 2)
                fmv = _safe_float(f[44], 1)
                tmv = _safe_float(f[45], 1)
                roe = _safe_float(pb / pe_ttm, 4) if (pe_ttm and pe_ttm > 0 and pb and pb > 0) else None
                profit_chg = _safe_float(pe_static / pe_ttm - 1.0, 4) if (pe_ttm and pe_ttm > 0 and pe_static and pe_static > 0) else None
                fetched[sym] = {
                    "pe_ttm": pe_ttm,
                    "pe_static": pe_static,
                    "pb": pb,
                    "float_mv": fmv,
                    "total_mv": tmv,
                    "roe": roe,
                    "profit_chg": profit_chg,
                }
        with _lock:
            for s, info in fetched.items():
                _val_cache[s] = (now, info)
                out[s] = info
    except Exception as e:  # noqa: BLE001 - 网络降级不影响主流程
        log.info("mainline cn valuation fetch skipped: %s", e)
    return out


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
            "tip": f"当前全市场温度 {cur_b20 * 100:.1f}%（<25% 冰点区）：大盘仓位仍以宽基左侧分批为主；下方优先把「主线蓄势」里率先抗跌、不拥挤的行业优质龙头加入跟踪，等温度站回 25% 以上再加大右侧个股仓位。",
        }
    if min30 is not None and min30 < 0.25 and cur_b20 < 0.55:
        return {
            "key": "turn", "label": "熊转牛启动窗 · 右侧主线浮出水面", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
            "tip": f"近 30 日温度曾探至 {min30 * 100:.1f}%，现已回升至 {cur_b20 * 100:.1f}%：情绪刚脱离冰点，正是筛选「主线蓄势 / 主线领涨」行业优质龙头的黄金窗口。",
        }
    if cur_b20 >= 0.55:
        return {
            "key": "warm", "label": "右侧推进期 · 顺势持有防拥挤", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
            "tip": f"当前市场温度 {cur_b20 * 100:.1f}%（偏暖）：已有主线持仓顺势跟踪，新开仓重点避开标红的「拥挤过热」板块，优先在「主线蓄势」的缩量回踩行业里找优质龙头。",
        }
    return {
        "key": "neutral", "label": "震荡轮动期 · 精选不拥挤主线", "b20": cur_b20, "b60": cur_b60, "min_b20_30d": min30,
        "tip": f"当前市场温度 {cur_b20 * 100:.1f}%（中性轮动）：A 股震荡期最忌追高短期暴涨板块，优先关注中期趋势向上且成交未拥挤的「主线蓄势」行业龙头。",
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
            "中期趋势为正且成交不拥挤/正在休整回踩，处于本机9年实测最稳健的「趋势回踩+低拥挤」区，适合重点跟踪行业优质龙头。",
        )

    if (ab20 is not None and ab20 >= 0.50) and (sh is None or sh <= 0.25):
        return (
            "turn", "底部企稳",
            "超半数成分股已站上20日线但中期均线尚未完全扭转，先观察能否走出持续强势。",
        )

    return ("weak", "弱势观望", "中期趋势与结构宽度均偏弱，暂不作为右侧主线方向。")


def _pre_candidates(syms: pd.Index, last_idx: int, px: pd.DataFrame, amt: pd.DataFrame, amt_ma20_s: pd.Series,
                    implied_mv_s: pd.Series, st_set: set[str], ipo_bad: set[str], names: dict[str, str],
                    raw_close: pd.Series, market: str, strict: bool,
                    ret5_s: pd.Series, ret20_s: pd.Series, ret60_s: pd.Series, ret_mid_s: pd.Series,
                    ma60_s: pd.Series, ma120_s: pd.Series, hh60_s: pd.Series) -> tuple[pd.DataFrame, int]:
    """先用本地数据硬排雷（ST/次新/低价/微盘/低流动），返回前 PRE_CANDS_PER_SECTOR 只候选及被排除数量。"""
    c_now = px.iloc[last_idx][syms].dropna()
    a_now = amt.iloc[last_idx].reindex(c_now.index).fillna(0.0)
    active = c_now[a_now > 0].index
    if len(active) == 0:
        return pd.DataFrame(), 0

    total_active = len(active)
    pool = active
    if strict:
        # 1) 硬排雷：ST/*ST/退市、次新(<1年)、低价股(<2元 CN / <3美元 US)
        min_px = 2.0 if market == "CN" else 3.0
        keep = []
        for s in active:
            if s in st_set or _is_junk_name(names.get(s)) or s in ipo_bad:
                continue
            rc = raw_close.get(s)
            if pd.notna(rc) and float(rc) < min_px:
                continue
            keep.append(s)
        pool = pd.Index(keep)
        if len(pool) == 0:
            return pd.DataFrame(), total_active

        # 2) 市值与流动性门槛（CN: 优先 流通市值>=50亿 & 20日均额>=8000万；不足则放宽到 25亿 / 3000万，但绝不放宽 ST/次新）
        if market == "CN":
            mv = implied_mv_s.reindex(pool)
            a20 = amt_ma20_s.reindex(pool).fillna(0.0)
            has_mv = mv.notna()
            tier1 = pool[(~has_mv | (mv >= 50.0)) & (a20 >= 8e7)]
            if len(tier1) >= LEADERS_PER_SECTOR:
                pool = tier1
            else:
                tier2 = pool[(~has_mv | (mv >= 25.0)) & (a20 >= 3e7)]
                if len(tier2) >= LEADERS_PER_SECTOR:
                    pool = tier2
                elif len(pool) >= 8:
                    q50 = float(a20.quantile(0.50))
                    pool = pool[a20 >= q50]
        elif len(pool) >= 8:
            a20 = amt_ma20_s.reindex(pool).fillna(0.0)
            pool = pool[a20 >= float(a20.quantile(0.40))]
    else:
        if len(active) >= 8:
            q40 = float(a_now.reindex(active).quantile(0.40))
            liquid = active[a_now.reindex(active) >= q40]
            if len(liquid) >= LEADERS_PER_SECTOR:
                pool = liquid

    sub = pd.DataFrame({
        "px": px.iloc[last_idx].reindex(pool),
        "raw": raw_close.reindex(pool),
        "amt": a_now.reindex(pool),
        "amt20": amt_ma20_s.reindex(pool),
        "mv_est": implied_mv_s.reindex(pool),
        "ret5": ret5_s.reindex(pool),
        "ret20": ret20_s.reindex(pool),
        "ret60": ret60_s.reindex(pool),
        "ret_mid": ret_mid_s.reindex(pool),
        "ma60": ma60_s.reindex(pool),
        "ma120": ma120_s.reindex(pool),
        "hh60": hh60_s.reindex(pool),
    })
    sub["ab60"] = (sub["px"] > sub["ma60"]) & sub["ma60"].notna()
    sub["ab120"] = (sub["px"] > sub["ma120"]) & sub["ma120"].notna()
    sub["near_hh60"] = (sub["px"] >= sub["hh60"] * 0.95) & sub["hh60"].notna()
    sub["hh_ratio"] = (sub["px"] / sub["hh60"]).where(sub["hh60"] > 0)

    rk_mid = sub["ret_mid"].fillna(sub["ret60"]).fillna(sub["ret20"]).rank(pct=True).fillna(0.5)
    rk_r60 = sub["ret60"].fillna(sub["ret20"]).rank(pct=True).fillna(0.5)
    rk_hh = sub["hh_ratio"].rank(pct=True).fillna(0.5)
    rk_mv = sub["mv_est"].fillna(sub["amt20"]).rank(pct=True).fillna(0.5)
    spike_pen = np.where(sub["ret5"].fillna(0) > 0.18, 0.25, 0.0)
    ma_bonus = np.where(sub["ab60"], 0.18, 0.0) + np.where(sub["ab120"], 0.07, 0.0)
    sub["pre_score"] = 0.32 * rk_mid + 0.22 * rk_r60 + 0.16 * rk_hh + 0.20 * rk_mv + ma_bonus - spike_pen

    top_cands = sub.sort_values("pre_score", ascending=False).head(PRE_CANDS_PER_SECTOR)
    return top_cands, max(0, total_active - len(pool))


def _finalize_leaders(cands: pd.DataFrame, val_map: dict[str, dict], turn_ratio_s: pd.Series,
                      names: dict[str, str], strict: bool, local_filtered: int) -> tuple[list[dict], int]:
    """融合实时 PE(TTM)/PB/隐含 ROE/市值完成二次基本面排雷与优质龙头排序。"""
    if cands.empty:
        return [], local_filtered

    df = cands.copy()
    df["pe_ttm"] = [val_map.get(s, {}).get("pe_ttm") for s in df.index]
    df["pb"] = [val_map.get(s, {}).get("pb") for s in df.index]
    df["roe"] = [val_map.get(s, {}).get("roe") for s in df.index]
    df["profit_chg"] = [val_map.get(s, {}).get("profit_chg") for s in df.index]
    df["float_mv"] = [
        val_map.get(s, {}).get("float_mv") if val_map.get(s, {}).get("float_mv") is not None else df.loc[s, "mv_est"]
        for s in df.index
    ]

    fund_filtered = 0
    has_live = any(val_map.get(s) for s in df.index)
    if strict and has_live:
        # 硬剔除：亏损股(PE<=0 或缺 PE)、资不抵债(PB<=0)、超高估值纯题材(PE>120)
        good_mask = []
        for s, r in df.iterrows():
            v = val_map.get(s)
            if not v:
                good_mask.append(True)
                continue
            pe, pb, fmv = v.get("pe_ttm"), v.get("pb"), v.get("float_mv")
            ok = (pe is not None and 0 < pe <= 120) and (pb is None or pb > 0) and (fmv is None or fmv >= 25.0)
            good_mask.append(ok)
        good_s = pd.Series(good_mask, index=df.index)
        fund_filtered = int((~good_s).sum())
        df = df[good_s]
        if df.empty:
            return [], local_filtered + fund_filtered

        # 若有足够 >= 50 亿的大中盘优质股，优先只留 >= 50 亿
        big = df[df["float_mv"].isna() | (df["float_mv"] >= 50.0)]
        if len(big) >= LEADERS_PER_SECTOR:
            fund_filtered += len(df) - len(big)
            df = big

    # 综合好股 + 右侧趋势打分
    rk_mid = df["ret_mid"].fillna(df["ret60"]).fillna(df["ret20"]).rank(pct=True).fillna(0.5)
    rk_r60 = df["ret60"].fillna(df["ret20"]).rank(pct=True).fillna(0.5)
    rk_hh = df["hh_ratio"].rank(pct=True).fillna(0.5)
    rk_mv = df["float_mv"].fillna(df["amt20"]).rank(pct=True).fillna(0.5)
    spike_pen = np.where(df["ret5"].fillna(0) > 0.18, 0.25, 0.0)
    ma_bonus = np.where(df["ab60"], 0.16, 0.0) + np.where(df["ab120"], 0.06, 0.0)

    if strict and df["roe"].notna().any():
        rk_roe = df["roe"].rank(pct=True).fillna(0.5)
        pe_clean = df["pe_ttm"].where((df["pe_ttm"] > 0) & (df["pe_ttm"] <= 120))
        rk_val = (1.0 - pe_clean.rank(pct=True)).fillna(0.5)
        df["lscore"] = (
            0.26 * rk_mid + 0.18 * rk_r60 + 0.14 * rk_hh
            + 0.16 * rk_roe + 0.16 * rk_mv + 0.10 * rk_val
            + ma_bonus - spike_pen
        )
    else:
        df["lscore"] = 0.32 * rk_mid + 0.22 * rk_r60 + 0.16 * rk_hh + 0.20 * rk_mv + ma_bonus - spike_pen

    top = df.sort_values("lscore", ascending=False).head(LEADERS_PER_SECTOR)
    out = []
    for sym, r in top.iterrows():
        pe_v = _safe_float(r["pe_ttm"], 1)
        pb_v = _safe_float(r["pb"], 2)
        roe_v = _safe_float(r["roe"], 4)
        pchg_v = _safe_float(r["profit_chg"], 4)
        fmv_v = _safe_float(r["float_mv"], 1)

        qtags: list[str] = []
        if fmv_v is not None and fmv_v >= 300:
            qtags.append("核心大龙头")
        elif fmv_v is not None and fmv_v >= 100:
            qtags.append("中大盘")
        if roe_v is not None and roe_v >= 0.12:
            qtags.append(f"ROE {roe_v * 100:.0f}%")
        if pchg_v is not None and pchg_v >= 0.10:
            qtags.append("盈利改善")
        elif pchg_v is not None and pchg_v <= -0.25:
            qtags.append("盈利下滑")
        if pe_v is not None and 0 < pe_v <= 20:
            qtags.append("低估值")
        elif pe_v is not None and pe_v >= 60:
            qtags.append("估值偏高")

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
            "turn_ratio": _safe_float(turn_ratio_s.get(sym), 2),
            "float_mv": fmv_v,
            "pe_ttm": pe_v,
            "pb": pb_v,
            "roe": roe_v,
            "profit_chg": pchg_v,
            "quality_tags": qtags,
        })
    return out, local_filtered + fund_filtered


def build(market: str = "CN", day: str | None = None, level: str = "industry", strict: bool = True) -> dict:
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

        key = (market, day, level, bool(strict), last)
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
            f"SELECT d.symbol, d.date, d.close, d.adj_factor, d.adj_close, d.amount, d.turnover, d.trade_status, d.is_st, "
            f"m.{col} AS grp, s.name, s.list_date "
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
        meta_s = df.drop_duplicates("symbol").set_index("symbol")
        names = meta_s["name"].to_dict()
        ind_map = meta_s["grp"]

        # 排雷标记：ST 与次新（上市不满 365 自然日）
        day_dt = datetime.fromisoformat(day)
        ipo_bad: set[str] = set()
        for s, ld in meta_s["list_date"].items():
            if ld:
                try:
                    if (day_dt - datetime.fromisoformat(str(ld)[:10])).days < 365:
                        ipo_bad.add(s)
                except ValueError:
                    pass

        px = df.pivot(index="date", columns="symbol", values="px").sort_index()
        amt = df.pivot(index="date", columns="symbol", values="amount").sort_index()
        has_turn = df["turnover"].notna().mean() > 0.3
        turn = df.pivot(index="date", columns="symbol", values="turnover").sort_index() if has_turn else amt

        if day not in px.index:
            day = px.index[-1]
        last_rows = df[df["date"] == day].drop_duplicates("symbol").set_index("symbol")
        raw_last = last_rows["close"]
        st_set = set(last_rows[last_rows["is_st"].fillna(0).astype(int) == 1].index)
        last_idx = len(px) - 1
        n_days = len(px)

        # 用近 5 日中位换手与成交额推算本地流通市值（亿元）
        if has_turn:
            mv_mat = (amt / (turn.replace(0, np.nan) / 100.0)) / 1e8
            implied_mv_s = mv_mat.tail(5).median()
        else:
            implied_mv_s = pd.Series(np.nan, index=px.columns)
        amt_ma20_s = amt.tail(20).mean()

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
        w_mid = min(120, n_days - 1)
        ret_mid = (px.shift(20) / px.shift(w_mid) - 1.0) if w_mid > 25 else ret60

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

        # 行业分组与最小只数门槛
        ind_map = ind_map.reindex(px.columns)
        all_groups = {g: ind_map[ind_map == g].index for g in sorted(ind_map.dropna().unique())}
        min_n = MIN_STOCKS_CN if market == "CN" else MIN_STOCKS_US
        groups = {g: syms for g, syms in all_groups.items() if int(px.iloc[last_idx][syms].notna().sum()) >= min_n}
        if len(groups) < 5 and min_n > 3:
            groups = {g: syms for g, syms in all_groups.items() if int(px.iloc[last_idx][syms].notna().sum()) >= 3}
        if not groups:
            return {"status": "no_data", "message": "符合最小成分股数量的行业不足，无法生成主线雷达"}

        # 近 6 周持续强势
        check_idxs = [i for i in range(last_idx, max(25, last_idx - 26), -5)][:6]
        wk_mid_matrix = {}
        for g, syms in groups.items():
            vals = []
            for ci in check_idxs:
                v = ret_mid.iloc[ci][syms].mean()
                if pd.isna(v):
                    v = ab60.iloc[ci][syms].mean()
                vals.append(v)
            wk_mid_matrix[g] = vals
        wk_df = pd.DataFrame(wk_mid_matrix).T
        wk_pct = wk_df.rank(pct=True, axis=0)
        persist_counts = (wk_pct >= 0.75).sum(axis=1).to_dict()
        persist_max = len(check_idxs)

        # 1) 先汇总行业指标 + 每个行业的本地预筛候选
        r5_last, r20_last, r60_last = ret5.iloc[last_idx], ret20.iloc[last_idx], ret60.iloc[last_idx]
        rmid_last = ret_mid.iloc[last_idx]
        ma60_last, ma120_last, hh60_last = ma60.iloc[last_idx], ma120.iloc[last_idx], hh60.iloc[last_idx]
        tr_last = turn_ratio.iloc[last_idx]

        pre_map: dict[str, tuple[pd.DataFrame, int]] = {}
        cand_syms: list[str] = []
        for g, syms in groups.items():
            cands, loc_f = _pre_candidates(
                syms, last_idx, px, amt, amt_ma20_s, implied_mv_s, st_set, ipo_bad, names, raw_last,
                market, strict, r5_last, r20_last, r60_last, rmid_last, ma60_last, ma120_last, hh60_last,
            )
            pre_map[g] = (cands, loc_f)
            if not cands.empty:
                cand_syms.extend(cands.index.tolist())

        # 2) 仅在最新交易日且 A 股实盘时，一次性批量拉取候选股实时 PE(TTM)/PB/市值（6小时缓存，避免历史复盘引入未来财务）
        val_map = _fetch_cn_valuation(sorted(set(cand_syms))) if (market == "CN" and day == last) else {}
        live_quality = bool(val_map)

        rows = []
        total_filtered = 0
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

            cands, loc_f = pre_map[g]
            leaders, f_cnt = _finalize_leaders(cands, val_map, tr_last, names, strict, loc_f)
            total_filtered += f_cnt
            rows.append({
                "key": g,
                "name": g,
                "short": sector_flow.short_name(market, g),
                "n": int(px.iloc[last_idx][syms].notna().sum()),
                "filtered_out": f_cnt,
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
            "strict": bool(strict),
            "live_quality": live_quality,
            "benchmark": bench_sym,
            "days": tdays[-60:],
            "regime": regime,
            "summary": {
                "total": len(rows),
                "filtered_out": total_filtered,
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
