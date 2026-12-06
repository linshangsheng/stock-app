"""本版本升级的专项测试：
  1. 宽基指数趋势择时：斜率×R²动量、轮动缓冲带（进前 2 买 / 出前 3 卖）、KAMA 与 ATR 带宽均无未来函数
  2. 低风险组合：单行业持股上限（max_per_industry）在 select_targets 与实盘/回测中生效
  3. 组合配置沙盒（server/blend.py 与 POST /api/backtest/blend）：多策略联合曲线、相关性矩阵、普通账号可只读调用
  4. Webhook 多通道推送：企微/飞书/钉钉/Bark/通用协议识别、密钥地址绝不外泄、盘后链路按日去重推送
"""
from __future__ import annotations

import json
import urllib.request
import warnings

import numpy as np
import pandas as pd
import pytest

warnings.filterwarnings("ignore", category=DeprecationWarning)

from fastapi.testclient import TestClient  # noqa: E402
from server import blend, db, factor_portfolio as fp, market_calendar as mc, market_view as mv, notify, settings  # noqa: E402


def _px(close):
    idx = pd.Index([f"2022-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(len(close))])
    c = pd.Series(close, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c * 1.01, "low": c * 0.99, "close": c})


def test_slope_r2_prefers_smooth_trend_and_rank_buffer_hysteresis():
    idx = pd.Index([f"2023-01-{i + 1:02d}" for i in range(30)])
    # A 平稳每天涨 0.5%；B 前 29 天横盘震荡、最后一天脉冲到同等涨幅
    smooth = np.cumprod(np.full(30, 1.005)) * 100
    choppy = np.array([100 + ((-1) ** i) * 3.0 for i in range(29)] + [smooth[-1]])
    closes = pd.DataFrame({"A": smooth, "B": choppy}, index=idx)
    sc = mv.momentum_score(closes, n=20, mode="slope_r2")
    assert sc["A"].iloc[-1] > sc["B"].iloc[-1]

    # 轮动缓冲带：进前 2 买，持仓后掉到第 3 继续拿着，掉到第 4 才卖，空仓时第 3 不重买
    px = _px([100.0] * 10 + [115.0] * 20)
    b = pd.Series(0.5, index=px.index)
    ranks = pd.Series([1.0] * 15 + [3.0] * 5 + [4.0] * 5 + [3.0] * 5, index=px.index)
    rule = {"cost_per_side": 0.0, "trend": {"weight": 0.5, "ma": 5, "band": 0.02, "top_k": 2, "rank_buffer": 3},
            "washout": {"weight": 0.5, "enter_below": 0.15, "exit_above": 0.8, "max_hold_days": 10, "stop_atr_k": 3.0, "atr_n": 3}}
    sim = mv.simulate(px, b, rule, rank_s=ranks)
    assert sim["trend"].iloc[12] == 1.0       # 第 1 名 + 站上均线 -> 持有
    assert sim["trend"].iloc[17] == 1.0       # 掉到第 3 名 -> 缓冲带内继续持有
    assert sim["trend"].iloc[22] == 0.0       # 掉到第 4 名 -> 卖出
    assert sim["trend"].iloc[27] == 0.0       # 空仓时回升到第 3 名 -> 未进前 2，不买


def test_kama_and_atr_band_have_no_lookahead():
    rng = np.random.default_rng(7)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.015, 60))
    px = _px(close)
    b = pd.Series(0.5, index=px.index)
    rule = {"cost_per_side": 0.0, "trend": {"weight": 0.5, "ma": 10, "band": 0.02, "trend_mode": "kama", "band_atr_k": 1.0},
            "washout": {"weight": 0.5, "enter_below": 0.15, "exit_above": 0.8, "max_hold_days": 10, "stop_atr_k": 3.0, "atr_n": 5}}
    full = mv.simulate(px, b, rule)["pos"]
    cut = mv.simulate(px.iloc[:40], b.iloc[:40], rule)["pos"]
    assert (full.iloc[:40].to_numpy() == cut.to_numpy()).all()


def test_factor_select_targets_respects_max_per_industry():
    order = [f"s{i}" for i in range(1, 15)]
    # 前 6 名全是券商，后面是电力/银行/医药
    ind = {f"s{i}": ("券商" if i <= 6 else ("电力" if i <= 9 else "医药")) for i in range(1, 15)}
    target, _ = fp.select_targets(order, held=["s3", "s4", "s5"], n=6, buffer=2.0, industry_of=ind, max_per_industry=2)
    assert len(target) == 6
    assert sum(1 for s in target if ind[s] == "券商") == 2
    assert sum(1 for s in target if ind[s] == "电力") == 2
    assert sum(1 for s in target if ind[s] == "医药") == 2
    assert "s3" in target and "s4" in target and "s5" not in target   # 即使已持有，超过单行业上限的也需让位


def test_blend_sandbox_api_and_correlation(demo_env):
    from server import main
    with db.market_db("CN") as c:
        mv.ensure_breadth(c, "CN")
    mv._cache.clear()
    cl = TestClient(main.app)
    r_bad = cl.post("/api/backtest/blend", json={"weights": {"etf": 0, "factor": 0, "us_ma200": 0, "cash": 0}})
    assert r_bad.status_code == 200 and r_bad.json().get("error") == "invalid_weights"

    r = cl.post("/api/backtest/blend", json={"weights": {"etf": 0.7, "cash": 0.3}, "rebalance": "monthly"})
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "ok" and d["curve"] and d["by_year"]
    assert d["rows"][0]["key"] == "blend" and d["rows"][0]["all"]["cagr"] is not None
    assert abs(d["weights"]["etf"] - 0.7) < 1e-3 and abs(d["weights"]["cash"] - 0.3) < 1e-3


def test_webhook_detection_payload_privacy_and_send(demo_env, monkeypatch):
    from server import main
    assert notify.detect_webhook_type("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc") == "wecom"
    assert notify.detect_webhook_type("https://open.feishu.cn/open-apis/bot/v2/hook/xyz") == "feishu"
    assert notify.detect_webhook_type("https://oapi.dingtalk.com/robot/send?access_token=123") == "dingtalk"
    assert notify.detect_webhook_type("https://api.day.app/mykey/") == "bark"
    assert notify.detect_webhook_type("https://example.com/hook") == "generic"

    assert notify.webhook_payload("wecom", "标题", "正文")["msgtype"] == "text"
    assert notify.webhook_payload("feishu", "标题", "正文")["msg_type"] == "text"
    assert notify.webhook_payload("bark", "标题", "正文")["group"] == "顺势"

    cl = TestClient(main.app)
    assert cl.put("/api/notify", json={"webhook_url": "ftp://bad"}).status_code == 400
    secret_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TOPSECRET999"
    r = cl.put("/api/notify", json={"webhook_enabled": True, "webhook_url": secret_url, "webhook_type": "auto"})
    assert r.status_code == 200
    j = r.json()
    assert j["webhook_ready"] is True and j["webhook_url_set"] is True and j["webhook_detected"] == "wecom"
    assert "TOPSECRET999" not in r.text and "TOPSECRET999" not in cl.get("/api/notify").text

    sent = []

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def fake_urlopen(req, timeout=15):
        sent.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    t = cl.post("/api/notify/test", json={"channel": "webhook"}).json()
    assert t["ok"] is True and len(sent) == 1 and sent[0][0] == secret_url and "测试推送" in sent[0][1]["text"]["content"]

    # 仅开启 Webhook（邮件关闭）时，盘后链路也能推送且按日去重
    with db.market_db("CN") as c:
        last = mc.last_closed_trading_day(c, "CN")
    scan = {"summary": {"panic": {"active": True, "trigger": "b20", "b20": 0.1, "cut": 0.15, "run": {"n": 1, "start": last}, "etf": {"items": []}}}}
    monkeypatch.setattr("server.market_view.build", lambda market: {"status": "no_data"})
    r1 = notify.after_scan("CN", last, scan, {"positions": []})
    assert "Webhook已推送" in r1["panic"] and len(sent) == 2
    r2 = notify.after_scan("CN", last, scan, {"positions": []})
    assert r2["panic"] == "已发过" and len(sent) == 2
