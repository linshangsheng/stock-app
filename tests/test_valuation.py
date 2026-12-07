"""宽基指数估值与分批建仓参考（server/valuation.py）：全部用合成数据 + 假的网络接口，不联网。"""
import json
import warnings
from datetime import date, datetime, timedelta, timezone

import pytest

warnings.filterwarnings("ignore", category=DeprecationWarning)
from fastapi.testclient import TestClient  # noqa: E402

from server import db, valuation  # noqa: E402


def weekly(low=20.0, high=40.0, end="2026-11-05", years=10, low_at=2):
    """每周一个点，从 end 往前 years 年：中间一个最低点（离 end 约 low_at 年）、一个最高点。"""
    e = date.fromisoformat(end)
    n = int(years * 52)
    rows = []
    for k in range(n):
        d = e - timedelta(weeks=n - 1 - k)
        v = 30.0 + 2 * ((k % 7) - 3)                               # 24~36 之间来回
        rows.append([d.isoformat(), v])
    rows[n - int(low_at * 52)][1] = low
    rows[n // 3][1] = high
    rows[-1][1] = 30.0
    return rows


def cur_of(pe, date_="2026-11-06", pct=0.5):
    return {"pe": pe, "pb": 1.5, "pe_pct": pct, "pb_pct": 0.3, "yield": 0.02, "date": date_}


# ---------------------------------------------------------------- 规则
def test_gap_is_relative_to_the_ten_year_low_and_boundary_counts():
    rows = weekly(low=20.0)
    r = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(22.0))
    assert r["low"] == 20.0 and r["in_zone"] is True and abs(r["gap"] - 0.10) < 1e-9          # 最低 20：22 正好在建仓区的边上
    assert r["enter_price"] == 22.0 and r["batches_now"] == 1 and "第 1 批" in r["advice"]
    out = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(22.2))
    assert out["in_zone"] is False and out["batches_now"] == 0 and "还没到" in out["advice"] and "22.00" in out["advice"]


@pytest.mark.parametrize("pe,batches", [(23.0, 0), (22.0, 1), (21.5, 1), (21.3, 1), (21.2, 2), (21.0, 2), (20.7, 2), (20.6, 3), (20.5, 3), (20.2, 3), (20.1, 4), (20.0, 4)])
def test_tiers_accumulate_batches(pe, batches):
    r = valuation.analyze_one("sh.000300", "沪深300", weekly(low=20.0), cur_of(pe))
    assert r["batches_now"] == batches and r["batches_total"] == 5


def test_new_low_counts_as_the_bottom_and_keeps_last_batch_in_reserve():
    r = valuation.analyze_one("sz.399006", "创业板指", weekly(low=20.0), cur_of(18.5))
    assert r["low"] == 18.5 and r["gap"] == 0 and r["batches_now"] == 4 and "机动" in r["advice"]


def test_low_only_looks_at_the_last_ten_years():
    rows = weekly(low=20.0, years=12)
    rows[0][1] = 5.0                                                                          # 12 年前的极低值：不算
    r = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(22.0))
    assert r["low"] == 20.0


def test_not_enough_history_gives_nothing():
    assert valuation.analyze_one("sh.000300", "沪深300", [["2026-01-01", 10.0]] * 5, None) is None
    assert valuation.analyze_one("sh.000300", "沪深300", [], None) is None


def test_current_replaces_same_day_point_and_extends_history():
    rows = weekly(low=20.0)
    r = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(25.0, date_="2026-11-05"))      # 同一天：以最新接口值为准
    assert r["pe"] == 25.0 and r["asof"] == "2026-11-05" and r["points"] == len(rows)
    r2 = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(25.0, date_="2026-11-09"))
    assert r2["asof"] == "2026-11-09" and r2["points"] > r["points"] - 1


def test_percentile_is_share_of_history_at_or_below_current():
    rows = weekly(low=20.0)
    r = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(20.0))
    assert r["pct"] < 0.01
    r = valuation.analyze_one("sh.000300", "沪深300", rows, cur_of(39.0))
    assert r["pct"] > 0.99


def test_plan_follows_config(monkeypatch):
    cfg = {"tiers": [0.2, 0.1], "batches": 4, "min_days_between": 5}
    p = valuation.plan_for(0.15, cfg)
    assert p["batches_now"] == 1 and p["batches_total"] == 4 and p["per_batch_pct"] == 0.25 and p["min_days"] == 5


def test_timestamps_are_beijing_dates():
    assert valuation._day(1793894400000) == "2026-11-06"                                       # 北京时间 0 点


# ---------------------------------------------------------------- 取数与保存
def fake_http(rows_by_code, cur_by_code, fail_codes=(), fail_current=False):
    def http(url, timeout=25):
        if "pe_history/" in url:
            code = url.split("pe_history/")[1].split("?")[0]
            if code in fail_codes:
                raise RuntimeError("boom")
            return {"index_eva_pe_growths": [{"pe": v, "ts": int(datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp() * 1000) - 8 * 3600 * 1000} for d, v in rows_by_code[code]]}
        if fail_current:
            raise RuntimeError("down")
        return {"items": [{"index_code": c, "pe": x["pe"], "pb": 1.5, "pe_percentile": 0.1, "pb_percentile": 0.2, "yeild": 0.02,
                           "ts": int(datetime.fromisoformat(x["date"]).replace(tzinfo=timezone.utc).timestamp() * 1000) - 8 * 3600 * 1000}
                          for c, x in cur_by_code.items()]}
    return http


HK_CODES = [v["code"] for v in valuation.HK_SPEC.values()]


def all_rows(low=20.0):
    rows = {code: weekly(low=low) for code in valuation.CODES.values()}
    rows.update({code: weekly(low=low) for code in HK_CODES})
    rows["HKHSTECH"] = weekly(low=low, years=6, low_at=1)                                      # 恒生科技：只有约 6 年的数据
    return rows


def all_cur(pe=21.0):
    return {code: cur_of(pe) for code in [*valuation.CODES.values(), *HK_CODES]}


def test_refresh_saves_and_merges_with_existing(demo_env, monkeypatch):
    monkeypatch.setattr(valuation, "_http", fake_http(all_rows(), all_cur(21.0)))
    with db.market_db("CN") as c:
        r = valuation.refresh(c)
        assert r["ok"] and not r["errors"]
        v = valuation.view_items(c)
        assert v["status"] == "ok" and set(v["items"]) == set(valuation.CODES) and v["items"]["sh.000300"]["batches_now"] == 2 and not v["stale"]
        # 接口只给最近一部分历史：库里已有的老历史不丢
        short = {code: rows[-20:] for code, rows in all_rows().items()}
        monkeypatch.setattr(valuation, "_http", fake_http(short, all_cur(24.0)))
        valuation.refresh(c)
        v2 = valuation.view_items(c)["items"]["sh.000300"]
        assert v2["low"] == 20.0 and v2["pe"] == 24.0 and v2["points"] > 400


def test_refresh_failure_keeps_old_data_and_never_raises(demo_env, monkeypatch):
    monkeypatch.setattr(valuation, "_http", fake_http(all_rows(), all_cur(21.0)))
    with db.market_db("CN") as c:
        valuation.refresh(c)
        before = db.get_meta(c, valuation.META)
        def down(url, timeout=25):
            raise RuntimeError("网络断了")
        monkeypatch.setattr(valuation, "_http", down)
        r = valuation.refresh(c)
        assert r["ok"] is False and r["errors"] and db.get_meta(c, valuation.META) == before          # 全部失败：原样保留
        monkeypatch.setattr(valuation, "_http", fake_http(all_rows(), all_cur(21.0), fail_codes=("SH000016",), fail_current=True))
        r = valuation.refresh(c)
        assert len(r["errors"]) == 2
        assert valuation.view_items(c)["items"]["sh.000016"]["pe"] == 21.0                           # 失败的那个指数用库里原来的


def test_first_use_starts_background_fetch_then_serves(demo_env, monkeypatch):
    monkeypatch.setattr(valuation, "is_demo", lambda m="CN": False)
    started = []
    monkeypatch.setattr(valuation, "refresh_async", lambda m="CN": started.append(1) or True)
    d = valuation.build()
    assert d["status"] == "loading" and started
    monkeypatch.setattr(valuation, "_http", fake_http(all_rows(), all_cur(21.0)))
    with db.market_db("CN") as c:
        valuation.refresh(c)
    d = valuation.build()
    assert d["status"] == "ok" and [i["name"] for i in d["items"]] == ["上证50", "沪深300", "中证500", "中证1000", "创业板指"]
    assert d["rule"]["enter_gap"] == 0.10 and d["rule"]["batches_total"] == 5 and "没有用历史回测验证" in d["note"]


def test_demo_mode_never_touches_the_network(demo_env, monkeypatch):
    called = []
    monkeypatch.setattr(valuation, "refresh_async", lambda m="CN": called.append(1))
    assert valuation.is_demo() and valuation.build()["status"] == "demo" and valuation.for_view() is None and not called


# ---------------------------------------------------------------- 接口
@pytest.fixture
def client(demo_env, monkeypatch):
    from server import main, market_view
    monkeypatch.setattr(valuation, "is_demo", lambda m="CN": False)
    monkeypatch.setattr(valuation, "refresh_async", lambda m="CN": True)
    monkeypatch.setattr(valuation, "_http", fake_http(all_rows(), all_cur(21.0)))
    with db.market_db("CN") as c:
        valuation.refresh(c)
        market_view.ensure_breadth(c, "CN")
    return TestClient(main.app)


def test_api_valuation_cn(client):
    d = client.get("/api/market/valuation").json()
    assert d["status"] == "ok" and len(d["items"]) == 5 and d["items"][1]["symbol"] == "sh.000300" and d["items"][1]["in_zone"] is True


def test_market_view_carries_valuation_per_index(client):
    d = client.get("/api/market/view").json()
    assert d["status"] == "ok"
    by = {i["symbol"]: i for i in d["indices"]}
    assert by["sh.000300"]["valuation"]["batches_now"] == 2 and by["sz.399006"]["valuation"]["pe"] == 21.0
    assert d["valuation"]["rule"]["batches_total"] == 5 and d["valuation"]["note"]
    assert "extra" not in d["valuation"]                                                         # 港股是独立市场，不混进 A 股页面
    json.dumps(d)                                                                                # 可序列化


# ---------------------------------------------------------------- 美股：只有标普500 / 纳斯达克100
def us_rows(low=16.0):
    return {"SP500": weekly(low=low), "NDX": weekly(low=low + 4)}


def test_us_refresh_uses_its_own_codes_and_storage(us_env, monkeypatch):
    calls = []
    inner = fake_http(us_rows(), {"SP500": cur_of(23.0), "NDX": cur_of(26.0)})

    def spy(url, timeout=25):
        calls.append(url)
        return inner(url, timeout)
    monkeypatch.setattr(valuation, "_http", spy)
    from server import settings
    with settings.market_ctx("US"), db.market_db("US") as c:
        r = valuation.refresh(c, "US")
        assert r["ok"] and not r["errors"]
        v = valuation.view_items(c, "US")
        assert set(v["items"]) == {"SPY", "QQQ"}                                              # 罗素2000 / 道琼斯不显示
        assert v["items"]["SPY"]["name"] == "标普500" and v["items"]["QQQ"]["name"] == "纳斯达克100" and v["items"]["SPY"]["low"] == 16.0
        assert valuation._load(c, "CN") == {}                                                  # 不和 A 股混存
    assert any("pe_history/SP500" in u for u in calls) and any("pe_history/NDX" in u for u in calls) and not any("SH000300" in u for u in calls)


def test_us_market_view_only_marks_spy_and_qqq(us_env, monkeypatch):
    from server import main, market_view, settings
    monkeypatch.setattr(valuation, "is_demo", lambda m="CN": False)
    monkeypatch.setattr(valuation, "refresh_async", lambda m="CN": True)
    monkeypatch.setattr(valuation, "_http", fake_http(us_rows(), {"SP500": cur_of(17.0), "NDX": cur_of(30.0)}))
    with settings.market_ctx("US"), db.market_db("US") as c:
        valuation.refresh(c, "US")
        market_view.ensure_breadth(c, "US")
    d = TestClient(main.app).get("/api/market/view", params={"market": "US"}).json()
    assert d["status"] == "ok"
    by = {i["symbol"]: i.get("valuation") for i in d["indices"]}
    assert by["SPY"]["in_zone"] is True and by["SPY"]["batches_now"] >= 1 and by["QQQ"]["in_zone"] is False
    assert by.get("IWM") is None and by.get("DIA") is None
    api = TestClient(main.app).get("/api/market/valuation", params={"market": "US"}).json()
    assert api["status"] == "ok" and [i["symbol"] for i in api["items"]] == ["SPY", "QQQ"]


def test_short_history_is_labelled_honestly():
    rows = weekly(low=20.0, years=6, low_at=1)
    r = valuation.analyze_one("HK.HSTECH", "恒生科技", rows, cur_of(21.0))
    assert r["span_years"] < 7 and "约" in r["window_text"] and "近 10 年" not in r["advice"] and r["window_text"] in r["advice"]
    full = valuation.analyze_one("HK.HSI", "恒生指数", weekly(low=20.0), cur_of(21.0))
    assert full["window_text"] == "近 10 年"


def hk_rows():
    rows = {code: weekly(low=7.0) for code in HK_CODES}
    rows["HKHSTECH"] = weekly(low=14.0, years=6, low_at=1)
    return rows


def test_hk_is_its_own_market_with_its_own_database(demo_env, monkeypatch):
    calls = []
    inner = fake_http(hk_rows(), {c: cur_of(7.5) for c in HK_CODES})

    def spy(url, timeout=25):
        calls.append(url)
        return inner(url, timeout)
    monkeypatch.setattr(valuation, "_http", spy)
    from server import settings
    with settings.market_ctx("HK"), db.market_db("HK") as c:
        r = valuation.refresh(c, "HK")
        assert r["ok"] and not r["errors"]
        v = valuation.view_items(c, "HK")
        assert [x["name"] for x in v["items"].values()] == ["恒生指数", "国企指数", "恒生科技"]
        assert all(x["etf"] and x["style"] for x in v["items"].values()) and v["items"]["HK.HSI"]["in_zone"] is True      # 7.5 / 7.0 = +7%
        assert db.get_meta(c, "valuation_hk") and not db.get_meta(c, "valuation_cn")
    assert (demo_env / "hk.db").exists() and not any("SH000300" in u or "SP500" in u for u in calls)
    with db.market_db("CN") as c:
        assert valuation._load(c, "CN") == {}                                                  # 不和 A 股混存


def test_hk_api_and_unfinished_pages_still_reject_hk(demo_env, monkeypatch):
    from server import main
    monkeypatch.setattr(valuation, "refresh_async", lambda m="CN": True)
    monkeypatch.setattr(valuation, "_http", fake_http(hk_rows(), {c: cur_of(9.0) for c in HK_CODES}))
    with db.market_db("HK") as c:
        valuation.refresh(c, "HK")
    cl = TestClient(main.app)
    d = cl.get("/api/market/valuation", params={"market": "HK"}).json()
    assert d["market"] == "HK" and d["status"] == "ok" and [i["symbol"] for i in d["items"]] == ["HK.HSI", "HK.HSCEI", "HK.HSTECH"]
    assert d["items"][2]["window_text"] != "近 10 年"                                           # 恒生科技只有约 6 年
    assert cl.get("/api/market/view", params={"market": "HK"}).status_code == 400              # 其余接口不接受 HK，不会 500
    assert cl.get("/api/watchlist", params={"market": "HK"}).status_code == 400               # 自选 / 持仓 / 回测还没做（清单、K 线、账户资金已经认港股，见 tests/test_hk_scan.py）
    assert cl.get("/api/scan", params={"market": "HK"}).status_code == 200


def test_missing_index_in_store_counts_as_stale_so_new_indices_get_fetched(demo_env, monkeypatch):
    rows = {k: v for k, v in all_rows().items() if k != "SH000016"}
    cur = {k: v for k, v in all_cur().items() if k != "SH000016"}
    monkeypatch.setattr(valuation, "_http", fake_http(rows, cur))
    with db.market_db("CN") as c:
        valuation.refresh(c)                                                                 # 少一个指数的旧数据：刚取过，但不全
        v = valuation.view_items(c)
        assert "sh.000016" not in v["items"] and v["stale"] is True
        monkeypatch.setattr(valuation, "_http", fake_http(all_rows(), all_cur()))
        valuation.refresh(c)
        assert "sh.000016" in valuation.view_items(c)["items"] and valuation.view_items(c)["stale"] is False


def test_composite_valuation_by_index_style():
    rows = weekly(low=20.0)
    bond = [[d, 1.55] for d, _ in rows] + [["2026-11-06", 1.55]]
    # 1) 大盘价值：股息率 3.2% − 国债 1.55% = +1.65%，且 PB 不高 -> 股息优势（复合低估）
    r_val = valuation.analyze_one("sh.000300", "沪深300", rows,
                                  {"pe": 30.0, "pb": 1.3, "pe_pct": 0.5, "pb_pct": 0.25, "yield": 0.032, "date": "2026-11-06"}, bond=bond)
    assert r_val["style_key"] == "value" and r_val["div_spread"] == pytest.approx(1.65, abs=1e-2)
    assert r_val["composite_low"] is True and "股息" in r_val["composite_label"]

    # 2) 中小盘：PE 分位偏高但 PB 分位极低（8%）-> PB极低（盈利低谷）
    r_sm = valuation.analyze_one("sh.000852", "中证1000", rows,
                                 {"pe": 30.0, "pb": 1.8, "pe_pct": 0.5, "pb_pct": 0.08, "yield": 0.013, "date": "2026-11-06"}, bond=bond)
    assert r_sm["style_key"] == "small" and r_sm["composite_low"] is True and "PB极低" in r_sm["composite_label"]

    # 3) 成长：PE 低但 PB 高 -> 警告“单PE低（防盈利顶）”，不误判为复合低估
    r_gr_trap = valuation.analyze_one("sz.399006", "创业板指", rows,
                                      {"pe": 23.0, "pb": 6.0, "pe_pct": 0.1, "pb_pct": 0.65, "yield": 0.01, "date": "2026-11-06"}, bond=bond)
    assert r_gr_trap["style_key"] == "growth" and r_gr_trap["composite_low"] is False and "防盈利顶" in r_gr_trap["composite_label"]
    # 成长 PE+PB 双低 -> 复合低估
    r_gr_ok = valuation.analyze_one("sz.399006", "创业板指", rows,
                                    {"pe": 23.0, "pb": 3.5, "pe_pct": 0.1, "pb_pct": 0.12, "yield": 0.01, "date": "2026-11-06"}, bond=bond)
    assert r_gr_ok["composite_low"] is True and "PE+PB双低" in r_gr_ok["composite_label"]


def test_implied_eps_yoy_and_temperature_resonance(demo_env):
    rows = weekly(low=20.0, end="2026-11-05")
    with db.market_db("CN") as c:
        c.execute("DELETE FROM index_bar WHERE symbol='sz.399006'")
        # 1 年前收盘 2000 / PE 30 -> 隐含 EPS 66.67；当前收盘 2300 / PE 23 -> 隐含 EPS 100.0（+50%）
        c.execute("INSERT INTO index_bar(symbol,date,open,high,low,close) VALUES('sz.399006','2025-11-06',2000,2000,2000,2000)")
        c.execute("INSERT INTO index_bar(symbol,date,open,high,low,close) VALUES('sz.399006','2026-11-06',2300,2300,2300,2300)")
        rows_adj = [[d, 30.0 if d.startswith("2025-11") else v] for d, v in rows]
        item = valuation.analyze_one("sz.399006", "创业板指", rows_adj,
                                     {"pe": 23.0, "pb": 3.5, "pe_pct": 0.1, "pb_pct": 0.12, "yield": 0.01, "date": "2026-11-06"})
        # 温度 0.18 (< 0.25) + 复合低估 -> 共振激活
        valuation._attach_eps_and_resonance(c, "sz.399006", item, rows_adj, b20=0.18)
        assert item["eps_yoy"] == pytest.approx(0.50, abs=0.05) and "盈利高增" in (item["eps_note"] or "")
        assert item["resonance"]["active"] is True

        # 温度 0.55 (>= 0.25) + 复合低估 -> 低估待冷（不激活共振）
        valuation._attach_eps_and_resonance(c, "sz.399006", item, rows_adj, b20=0.55)
        assert item["resonance"]["active"] is False and item["resonance"]["label"] == "低估待冷"

        # 估值中性（PE 50%, PB 50%）即使温度很冷也不激活共振
        mid = valuation.analyze_one("sh.000905", "中证500", rows_adj,
                                    {"pe": 30.0, "pb": 2.0, "pe_pct": 0.5, "pb_pct": 0.5, "yield": 0.015, "date": "2026-11-06"})
        valuation._attach_eps_and_resonance(c, "sh.000905", mid, rows_adj, b20=0.18)
        assert mid["composite_low"] is False and mid["resonance"]["active"] is False

