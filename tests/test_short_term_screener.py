"""短线选股优化专项测试：
  1. 短线情绪周期指标（涨跌停、炸板率、昨日涨停溢价、连板高度、量能比与周期判定）
  2. 短线防透支/防爆量风险标签（_short_warn_tags）
  3. 扫描结果返回 sentiment / pre_breakout / 行业共振字段，且 /api/scan 按账户资金给临界蓄势池算股数
  4. /api/analysis 短线高频维度筛选（当日/5日涨跌、量比上限、换手率、乖离率、临界蓄势、近5日强阳、按距箱顶排序）
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from server import db, main, scanner


def test_short_warn_tags_by_board_and_volume():
    # 主板 > 6% 提示，创业板 8% 不提示、11% 提示；3 日连涨 > 15%、量比 > 3.5 提示
    assert any("单日涨" in t for t in scanner._short_warn_tags("main", 0.072, 0.08, 1.5))
    assert not scanner._short_warn_tags("chinext", 0.08, 0.10, 2.0)
    tags_20 = scanner._short_warn_tags("star", 0.12, 0.18, 4.2)
    assert len(tags_20) == 3
    assert any("3日连涨" in t for t in tags_20) and any("爆量" in t for t in tags_20)


def test_scan_returns_sentiment_pre_breakout_and_sector_fields(demo_env):
    res = scanner.run_scan("CN", persist=True)
    assert "error" not in res
    summ = res["summary"]
    st = summ.get("sentiment")
    assert st and st["phase"] in ("活跃发酵", "轮动震荡", "冰点试错", "退潮警示")
    assert st["limit_up"] >= 0 and st["limit_down"] >= 0
    assert isinstance(summ.get("pre_breakout"), list)

    cl = TestClient(main.app)
    cl.put("/api/account?market=CN", json={"equity": 200000, "cash": 200000, "risk_per_trade": 0.0075})
    d = cl.get("/api/scan?market=CN").json()
    assert d["run"]["summary"]["sentiment"]["phase"] == st["phase"]
    for pb in d["run"]["summary"].get("pre_breakout") or []:
        assert pb["trigger_price"] >= pb["close"]
        assert pb["stop_price"] < pb["trigger_price"]
        assert pb["shares"] is not None and pb["shares"] >= 0


def test_analysis_short_term_filters_and_sorts(demo_env):
    cl = TestClient(main.app)
    # 1) 温和放量 + 防追高 + 量比上限 + 换手范围
    r = cl.post("/api/analysis?market=CN", json={
        "conditions": {"max_ret1": "8", "min_ret1": "-8", "max_vol_ratio": "5", "above_ma20": True},
        "sort": "box_gap", "limit": 20,
    })
    assert r.status_code == 200
    body = r.json()
    assert "industries" in body and isinstance(body["items"], list)
    for it in body["items"]:
        assert "ret_1" in it and "ret_5" in it and "turnover" in it and "bias_ma5" in it and "box_gap" in it
        if it["ret_1"] is not None:
            assert -0.0801 <= it["ret_1"] <= 0.0801
        if it["vol_ratio"] is not None:
            assert it["vol_ratio"] <= 5.01

    # 2) 临界蓄势 + 近 5 日强阳筛选接口不报错且返回合规结构
    r2 = cl.post("/api/analysis?market=CN", json={"conditions": {"near_box10": True}, "sort": "box_gap", "limit": 20})
    assert r2.status_code == 200
    for it in r2.json()["items"]:
        assert it["box_gap"] is not None and 0.0 <= it["box_gap"] <= 0.0251

    r3 = cl.post("/api/analysis?market=CN", json={"conditions": {"had_big_yang_5d": True}, "sort": "bias_ma5", "limit": 20})
    assert r3.status_code == 200
