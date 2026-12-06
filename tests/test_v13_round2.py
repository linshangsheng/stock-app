"""本轮全面优化专项测试：
  1. yfinance_index 熔断器隔离（批量 yfinance 熔断不影响美股指数/VIX抓取）
  2. 港股名单新浪备用源（fetch_list_sina）解析与东财失败/截断自动回退
  3. 向量化 rolling_trend_r2 与 pandas rolling.corr² 数值与 NaN 完全一致
  4. FastAPI lifespan 迁移（无 on_event 弃用警告）
  5. 实盘净值曲线（Modified Dietz 链式 TWR 剔除出入金 + 基准对齐）、普通用户写入权限与跨市场 CNY 资产总览
  6. Webhook 临近触发预警（near_signal_message）与每日盘后摘要（daily_digest_message），且默认关闭不扰动原推送行为
  7. /api/kline 返回 20 日布林带（bb）与 10 日收缩箱体（box10）
"""
from __future__ import annotations

import json
import time
import warnings

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from server import db, features, hk_stocks, notify, portfolio, settings, throttle


def test_yfinance_index_breaker_isolated_from_bulk():
    from server.datasource_us import UsSource
    src = UsSource()
    assert src.th is not src.th_index
    assert src.th.name == "yfinance"
    assert src.th_index.name == "yfinance_index"
    # 模拟批量通道熔断，指数通道仍保持健康
    src.th._open_until = time.monotonic() + 300
    try:
        assert src.th_index.status()["breaker_open"] is False
        assert src.th.status()["breaker_open"] is True
    finally:
        src.th._open_until = 0.0
        src.th._fails = 0


def test_hk_stocks_sina_fallback_parsing_and_rescue(demo_env, monkeypatch):
    class _Resp:
        def __init__(self, data): self._data = data
        def raise_for_status(self): pass
        def json(self): return self._data

    def fake_get(url, params=None, headers=None, timeout=25):
        if (params or {}).get("page") == 1:
            return _Resp([
                {"symbol": "00700", "name": "腾讯控股", "amount": "9500000000", "lasttrade": "400.0"},
                {"symbol": "09988", "name": "阿里巴巴-W", "amount": "5200000000", "lasttrade": "90.5"},
                {"symbol": "03690", "name": "美团-W", "amount": "4100000000", "lasttrade": "150.2"},
                {"symbol": "80700", "name": "腾讯控股-R", "amount": "10000000", "lasttrade": "370.0"},   # 人民币双柜台过滤
                {"symbol": "00005", "name": "汇丰控股", "amount": "0", "lasttrade": "70.0"},             # 无成交额过滤
            ])
        return _Resp([])

    monkeypatch.setattr("requests.get", fake_get)
    rows = hk_stocks.fetch_list_sina.real(top=10)
    assert [r["symbol"] for r in rows] == ["hk.00700", "hk.09988", "hk.03690"]
    assert rows[0]["name"] == "腾讯控股"

    # 东财抛出异常时 fetch_list 自动回退新浪
    monkeypatch.setattr(hk_stocks, "fetch_list_sina", lambda top=800, stop=None, progress=None: rows)
    monkeypatch.setattr(hk_stocks, "_get_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("blocked")))
    got = hk_stocks.fetch_list(top=10)
    assert len(got) == 3 and got[0]["symbol"] == "hk.00700"


def test_rolling_trend_r2_matches_pandas_exactly():
    rng = np.random.default_rng(123)
    arr = rng.normal(0.002, 0.025, size=(80, 60)).cumsum(axis=0) + 5.0
    arr[4:10, 1] = np.nan
    arr[:18, 2] = np.nan
    arr[:, 3] = 5.0                  # 常数列 -> 方差为 0 -> NaN
    df = pd.DataFrame(arr)
    t_idx = pd.Series(np.arange(len(df), dtype=float), index=df.index)
    ref = df.rolling(20, min_periods=18).corr(t_idx) ** 2
    got = features.rolling_trend_r2(df, 20, 18, chunk=17)
    assert int((ref.isna() != got.isna()).sum().sum()) == 0
    max_diff = float((ref - got).abs().max().max())
    assert max_diff < 1e-6


def test_fastapi_uses_lifespan_without_on_event_warning():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        from server import main
        dep = [x for x in w if "on_event" in str(x.message)]
        assert not dep
        assert main.app.router.lifespan_context is not None


def test_equity_curve_twr_cashflow_and_cross_market_summary(demo_env):
    from server import main
    cl = TestClient(main.app)
    # 模拟 3 天净值：Day1=100k, Day2=150k (+50k 纯转入 -> TWR 0%), Day3=165k (+10% 真收益)
    r1 = cl.post("/api/portfolio/equity?market=CN", json={"date": "2026-01-05", "equity": 100000, "cash_flow": 0, "note": "初始"})
    r2 = cl.post("/api/portfolio/equity?market=CN", json={"date": "2026-01-12", "equity": 150000, "cash_flow": 50000, "note": "转入"})
    r3 = cl.post("/api/portfolio/equity?market=CN", json={"date": "2026-01-20", "equity": 165000, "cash_flow": 0, "note": "上涨"})
    assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200

    eq = cl.get("/api/portfolio/equity?market=CN").json()
    assert len(eq["curve"]) == 3
    assert eq["curve"][1]["period_ret"] == pytest.approx(0.0, abs=1e-4)       # 纯入金不扭曲收益
    assert eq["curve"][2]["period_ret"] == pytest.approx(0.10, abs=1e-4)      # 真实 +10%
    assert eq["summary"]["twr_return"] == pytest.approx(0.10, abs=1e-4)
    assert eq["summary"]["net_cash_flow"] == pytest.approx(50000.0)
    assert eq["summary"]["total_pnl"] == pytest.approx(15000.0)

    # 删除单条快照
    assert cl.delete("/api/portfolio/equity/2026-01-12?market=CN").status_code == 200
    assert len(cl.get("/api/portfolio/equity?market=CN").json()["curve"]) == 2

    # 跨市场人民币折算总览
    cl.put("/api/account?market=CN", json={"equity": 100000, "cash": 40000, "risk_per_trade": 0.0075})
    cl.put("/api/account?market=US", json={"equity": 10000, "cash": 10000, "risk_per_trade": 0.0075})
    sm = cl.get("/api/portfolio/summary?fx_usd=7.2&fx_hkd=0.92").json()
    assert sm["totals"]["equity_cny"] == pytest.approx(100000 + 10000 * 7.2, rel=1e-3)
    by_m = {x["market"]: x for x in sm["markets"]}
    assert by_m["CN"]["weight_cny"] > 0.5 and by_m["US"]["weight_cny"] > 0.3


def test_notify_near_signal_and_daily_digest(demo_env):
    # 默认配置中两个新事件均为关闭（不破坏既有行为）
    pub = notify.public_config()
    assert pub["events"]["near_signal"] is False
    assert pub["events"]["daily_digest"] is False

    mv = {
        "status": "ok",
        "thermometer": {"b20": 0.165, "zone_name": "偏冷", "cuts": [0.15, 0.30, 0.60, 0.80]},
        "indices": [
            {"name": "沪深300", "close": 4000.0, "position": 0.5,
             "trend": {"on": True, "rank_ok": True},
             "next_open": {"actions": [], "buy_close": 4100.0, "exit_close": 3960.0}},   # 距离场线 1.0% <= 1.5%
            {"name": "中证500", "close": 5000.0, "position": 0.0,
             "trend": {"on": False, "rank_ok": True},
             "next_open": {"actions": [], "buy_close": 5050.0, "exit_close": 4800.0}},   # 距买入线 1.0% <= 1.5%
        ],
    }
    ns = notify.near_signal_message("CN", mv)
    assert ns is not None
    assert "沪深300" in ns[1] and "中证500" in ns[1] and "逼近冰点线" in ns[1]

    dig = notify.daily_digest_message("CN", "2026-12-04", mv, {"regime": "NORMAL", "candidates": [1, 2]}, {"summary": {"levels": {"must": 0, "watch": 1, "ok": 2}}})
    assert dig is not None
    assert "2026-12-04" in dig[0] and "16.5%" in dig[1] and "沪深300" in dig[1]


def test_kline_returns_bollinger_and_box10(demo_env):
    from server import main
    cl = TestClient(main.app)
    with db.market_db("CN") as c:
        sym = c.execute("SELECT symbol FROM daily_bar GROUP BY symbol HAVING COUNT(*)>=30 LIMIT 1").fetchone()[0]
    r = cl.get(f"/api/kline?symbol={sym}&market=CN&period=D").json()
    assert "bb" in r and len(r["bb"]["up"]) > 0 and len(r["bb"]["lo"]) > 0
    assert r["bb"]["up"][-1]["value"] >= r["bb"]["lo"][-1]["value"]
    assert r["box10"] is not None
    assert r["box10"]["hi"] >= r["box10"]["lo"] > 0
    assert r["box10"]["width_pct"] >= 0


def test_us_calibrated_trend_rule_and_user_equity_permission():
    from server import accounts
    with settings.market_ctx("CN"):
        cn_tr = settings.cfg()["market_view"]["index_rule"]["trend"]
    with settings.market_ctx("US"):
        us_tr = settings.cfg()["market_view"]["index_rule"]["trend"]
    assert cn_tr["ma"] == 20 and cn_tr["top_k"] == 2 and cn_tr["rank_buffer"] == 3
    assert us_tr["ma"] == 120 and us_tr["top_k"] == 0 and us_tr["rank_buffer"] == 0
    assert "/api/portfolio/equity" in accounts.USER_WRITE

