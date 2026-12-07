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

    # HTTP 接口验证
    cl = TestClient(main.app)
    r = cl.get("/api/market/mainline", params={"market": "CN"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and len(body["sectors"]) == len(d["sectors"])
    assert cl.get("/api/market/mainline", params={"market": "HK"}).status_code == 400
