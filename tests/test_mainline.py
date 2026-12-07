"""熊转牛右侧主线雷达（server/mainline.py + /api/market/mainline）单元测试。"""
from __future__ import annotations

import json
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)
from fastapi.testclient import TestClient  # noqa: E402

from server import db, mainline, market_view  # noqa: E402


def test_classify_stage_covers_overheat_rally_setup_turn_weak():
    # 1) 拥挤过热（上涨放量扎堆）与放量拥挤（下跌分歧）
    k1, l1, _ = mainline._classify_stage({"share_exp": 0.48, "ret_20": 0.14, "ret_120_20": 0.2, "turn_ratio": 1.3, "ab60": 0.7, "ab120": 0.7, "ab20": 0.7}, 0.8)
    assert k1 == "overheat" and l1 == "拥挤过热"
    k2, l2, _ = mainline._classify_stage({"share_exp": 0.55, "ret_20": -0.12, "ret_120_20": 0.1, "turn_ratio": 1.2, "ab60": 0.2, "ab120": 0.2, "ab20": 0.2}, 0.6)
    assert k2 == "overheat" and l2 == "放量拥挤"

    # 2) 主线领涨（中期宽度过半且近 20 日逆势收正，未极度拥挤）
    k3, l3, _ = mainline._classify_stage({"share_exp": 0.15, "ret_20": 0.02, "ret_120_20": 0.08, "turn_ratio": 1.0, "ab60": 0.65, "ab120": 0.70, "ab20": 0.6}, 0.7)
    assert k3 == "rally" and l3 == "主线领涨"

    # 3) 主线蓄势（中期趋势为正且成交不拥挤/休整回踩）
    k4, l4, _ = mainline._classify_stage({"share_exp": -0.18, "ret_20": -0.04, "ret_120_20": 0.15, "turn_ratio": 0.85, "ab60": 0.35, "ab120": 0.42, "ab20": 0.30}, 0.75)
    assert k4 == "setup" and l4 == "主线蓄势"

    # 4) 负收益行业即使相对分位靠前，也不误判为主线蓄势
    k5, l5, _ = mainline._classify_stage({"share_exp": -0.20, "ret_20": -0.08, "ret_120_20": -0.02, "turn_ratio": 0.9, "ab60": 0.15, "ab120": 0.20, "ab20": 0.20}, 0.60)
    assert k5 == "weak" and l5 == "弱势观望"

    # 5) 底部企稳（超半数站上 MA20 但中期均线未扭转）
    k6, l6, _ = mainline._classify_stage({"share_exp": 0.05, "ret_20": 0.03, "ret_120_20": -0.05, "turn_ratio": 0.95, "ab60": 0.30, "ab120": 0.25, "ab20": 0.58}, 0.40)
    assert k6 == "turn" and l6 == "底部企稳"


def test_mainline_build_and_api_on_demo_env(demo_env):
    from server import main

    mainline.clear_cache()
    with db.market_db("CN") as c:
        market_view.ensure_breadth(c, "CN")

    d = mainline.build("CN")
    assert d["status"] == "ok" and d["sectors"]
    assert d["regime"]["key"] in ("ice", "turn", "warm", "neutral", "unknown")
    assert d["summary"]["total"] == len(d["sectors"])
    assert "2017" in d["evidence"]

    # 校验分值区间、排序与每个行业前 5 领涨龙头
    scores = [s["score"] for s in d["sectors"]]
    assert scores == sorted(scores, reverse=True)
    assert all(0.0 <= sc <= 100.0 for sc in scores)
    for s in d["sectors"]:
        assert 1 <= len(s["leaders"]) <= mainline.LEADERS_PER_SECTOR
        assert s["stage_key"] in ("setup", "rally", "overheat", "turn", "weak")
        for st in s["leaders"]:
            assert st["symbol"] and st["code"] and st["close"] is not None

    # 缓存命中返回同一对象，且完整可序列化为 JSON
    assert mainline.build("CN") is d
    json.dumps(d, allow_nan=False)

    # HTTP 接口验证（含严选模式与全部股票模式）
    cl = TestClient(main.app)
    r = cl.get("/api/market/mainline", params={"market": "CN", "strict": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["strict"] is True and len(body["sectors"]) == len(d["sectors"])
    r0 = cl.get("/api/market/mainline", params={"market": "CN", "strict": 0})
    assert r0.status_code == 200 and r0.json()["strict"] is False
    assert cl.get("/api/market/mainline", params={"market": "HK"}).status_code == 400


def test_strict_quality_filter_rejects_loss_and_bubble_and_rewards_roe():
    import pandas as pd

    assert mainline._is_junk_name("*ST某某") and mainline._is_junk_name("退市海越") and not mainline._is_junk_name("贵州茅台")

    cands = pd.DataFrame({
        "px": [100.0, 20.0, 30.0, 80.0, 50.0],
        "raw": [100.0, 20.0, 30.0, 80.0, 50.0],
        "amt": [5e8, 4e8, 3e8, 6e8, 2e8],
        "amt20": [5e8, 4e8, 3e8, 6e8, 2e8],
        "mv_est": [400.0, 120.0, 80.0, 500.0, 60.0],
        "ret5": [0.02, 0.03, 0.05, 0.01, 0.02],
        "ret20": [0.05, 0.08, 0.12, 0.04, 0.03],
        "ret60": [0.18, 0.25, 0.35, 0.15, 0.10],
        "ret_mid": [0.22, 0.30, 0.40, 0.20, 0.12],
        "ma60": [90.0, 18.0, 25.0, 75.0, 48.0],
        "ma120": [85.0, 17.0, 22.0, 70.0, 46.0],
        "hh60": [102.0, 21.0, 31.0, 82.0, 52.0],
        "ab60": [True, True, True, True, True],
        "ab120": [True, True, True, True, True],
        "near_hh60": [True, True, True, True, True],
        "hh_ratio": [0.98, 0.95, 0.97, 0.98, 0.96],
    }, index=["sh.600001", "sz.300002", "sz.300003", "sh.600004", "sz.002005"])

    val_map = {
        "sh.600001": {"pe_ttm": 15.0, "pe_static": 18.0, "pb": 3.0, "float_mv": 420.0, "roe": 0.20, "profit_chg": 0.20},   # 优质龙头
        "sz.300002": {"pe_ttm": -12.0, "pe_static": -15.0, "pb": 4.0, "float_mv": 120.0, "roe": None, "profit_chg": None}, # 亏损股 -> 剔除
        "sz.300003": {"pe_ttm": 260.0, "pe_static": 300.0, "pb": 12.0, "float_mv": 80.0, "roe": 0.046, "profit_chg": 0.15},# 超高估值题材 -> 剔除
        "sh.600004": {"pe_ttm": 18.0, "pe_static": 19.0, "pb": 2.7, "float_mv": 520.0, "roe": 0.15, "profit_chg": 0.056},  # 优质大盘
        "sz.002005": {"pe_ttm": 45.0, "pe_static": 30.0, "pb": 2.2, "float_mv": 65.0, "roe": 0.049, "profit_chg": -0.33},  # 低ROE且盈利下滑
    }
    names = {"sh.600001": "优质龙头", "sz.300002": "亏损股", "sz.300003": "故事泡沫", "sh.600004": "稳健大盘", "sz.002005": "微利下滑"}
    tr_s = pd.Series([0.9] * 5, index=cands.index)

    leaders, filtered = mainline._finalize_leaders(cands, val_map, tr_s, names, strict=True, local_filtered=2)
    syms = [x["symbol"] for x in leaders]
    assert "sz.300002" not in syms and "sz.300003" not in syms
    assert filtered == 4                                        # 本地 2 + 财务排雷 2
    assert syms[0] == "sh.600001"                               # 高ROE + 盈利改善 + 大龙头排第一
    assert "核心大龙头" in leaders[0]["quality_tags"] and "盈利改善" in leaders[0]["quality_tags"]
    assert "盈利下滑" in [x for x in leaders if x["symbol"] == "sz.002005"][0]["quality_tags"]
