"""流畅性 / 稳定性的几处防护：等不到上游数据时探测间隔逐步拉长、设置页的重查询有缓存、港股日历没变不重建、预热遇到数据库被占用会重试。"""
import time
import warnings

import pytest

warnings.filterwarnings("ignore", category=DeprecationWarning)
from fastapi.testclient import TestClient  # noqa: E402

from server import db, hk_scan, hk_stocks, jobs, market_calendar as mc, settings  # noqa: E402


def _mgr(monkeypatch, started):
    monkeypatch.setattr(mc, "last_closed_trading_day", lambda conn, market, now=None: "2999-01-01")
    monkeypatch.setattr(jobs.JobManager, "_data_ready", staticmethod(lambda conn, market, day: True))
    mgr = jobs.JobManager()
    monkeypatch.setattr(mgr, "start", lambda task, market="CN", **kw: started.append((task, market)))
    return mgr


def test_waiting_for_upstream_data_backs_off_10_20_40_then_60_minutes(demo_env, monkeypatch):
    started = []
    mgr = _mgr(monkeypatch, started)
    mgr.tick()
    assert started == [("catch_up", "CN")]
    waits = []
    for _ in range(6):                                                      # 连续 6 次探测都等不到当日数据
        before = time.monotonic()
        mgr._note_wait("CN", {"daily": {"status": "waiting_data", "day": "2999-01-01"}})
        waits.append(round((mgr._backoff["CN"][1] - before) / 60))
    assert waits == [10, 20, 40, 60, 60, 60]                                # 10 → 20 → 40 → 最多 60 分钟
    started.clear()
    mgr.tick()
    assert started == []                                                    # 间隔没到：不再重复探测
    mgr._note_wait("CN", {"daily": {"status": "ok"}})                       # 等到数据了：清零
    assert "CN" not in mgr._backoff
    mgr.tick()
    assert started == [("catch_up", "CN")]


def test_backoff_does_not_block_a_manual_run_and_is_per_market(demo_env, monkeypatch):
    mgr = jobs.JobManager()
    mgr._note_wait("US", {"daily": {"status": "waiting_data"}})
    assert "US" in mgr._backoff and "CN" not in mgr._backoff               # 只影响美股；手动「运行盘后任务链」走 start()，不看这张表


def test_universe_counts_bars_once_and_jobs_gate_is_cached(demo_env, monkeypatch):
    from server import main, quality
    calls = {"gate": 0}
    real = quality.check_gate

    def counting(*a, **k):
        calls["gate"] += 1
        return real(*a, **k)
    monkeypatch.setattr(quality, "check_gate", counting)
    main._gate_cache.clear()
    main._bars_count.clear()
    cl = TestClient(main.app)
    a = cl.get("/api/jobs").json()
    b = cl.get("/api/jobs").json()
    assert calls["gate"] == 1 and a["gate"] == b["gate"]                    # 同一天的闸门结果 30 秒内只算一次
    u1 = cl.get("/api/universe").json()
    assert main._bars_count["CN"][1] == u1["bars"]
    main._bars_count["CN"] = (time.monotonic(), 12345)
    assert cl.get("/api/universe").json()["bars"] == 12345                  # 10 分钟内直接用缓存，不再扫整张表
    main._bars_count["CN"] = (time.monotonic() - 601, 12345)
    assert cl.get("/api/universe").json()["bars"] == u1["bars"]             # 过期了重新数


def test_hk_calendar_is_not_rebuilt_when_nothing_changed(fresh_env):
    with db.market_db("HK") as c:
        c.execute("INSERT INTO index_bar(symbol,date,open,high,low,close,volume,amount) VALUES('HK.HSI','2026-09-07',1,1,1,1,0,0)")
        c.commit()
        first = hk_scan.ensure_calendar(c)
        assert first["source"] == "xhkg+data" and "skipped" not in first
        assert hk_scan.ensure_calendar(c)["skipped"] is True               # 今天 / 指数最后一天 / 个股最后一天都没变：跳过
        c.execute("INSERT INTO index_bar(symbol,date,open,high,low,close,volume,amount) VALUES('HK.HSI','2026-09-08',1,1,1,1,0,0)")
        c.commit()
        assert "skipped" not in hk_scan.ensure_calendar(c)                 # 有新的一天：重建


def test_lot_of_distinguishes_unknown_from_lot_of_one():
    assert hk_scan.lot_of("hk1") == 1 and hk_scan.lot_of("hk400") == 400 and hk_scan.lot_of("hk") is None and hk_scan.lot_of("main") is None and hk_scan.lot_of(None) is None


def test_hk_library_status_counts_stocks_with_bars_without_a_full_scan(fresh_env):
    with db.market_db("HK") as c:
        c.executemany("INSERT INTO securities(symbol,name,board,status,in_l1,sec_type) VALUES(?,?,'hk','active',1,'stock')", [("hk.00001", "a"), ("hk.00002", "b"), ("hk.00003", "c")])
        c.execute("INSERT INTO daily_bar(symbol,date,open,high,low,close,volume,amount,adj_factor,adj_close,trade_status,source) VALUES('hk.00001','2026-11-06',1,1,1,1,1,1,1,1,1,'t')")
        c.execute("INSERT INTO daily_bar(symbol,date,open,high,low,close,volume,amount,adj_factor,adj_close,trade_status,source) VALUES('hk.00002','2026-11-06',1,1,1,1,1,1,1,1,1,'t')")
        c.commit()
        st = hk_stocks.status(c)
    assert st["with_bars"] == 2 and st["pool"] == 3 and st["ready"] is True


def test_prewarm_retries_when_database_is_locked(monkeypatch):
    import sqlite3
    from server import main, market_view
    timers = []

    class FakeTimer:
        def __init__(self, secs, fn):
            timers.append((secs, fn))

        def start(self):
            pass
    monkeypatch.setattr(main.threading, "Timer", FakeTimer)

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a):
            class R:
                def fetchone(s):
                    return (1,)
            return R()
    monkeypatch.setattr(main.db, "market_db", lambda m: Conn())

    def locked(c, m):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(market_view, "ensure_breadth", locked)
    main._prewarm()
    assert len(timers) == 1 and timers[0][0] == 60                           # 被占用：1 分钟后再试，而不是直接放弃
    timers.clear()
    main._prewarm(_tries=3)
    assert timers == []                                                      # 试了 3 次还不行就放弃（记日志）


def test_analyze_runs_once_then_waits_two_weeks_or_big_growth(demo_env):
    assert db.analyze_if_stale("CN") is True
    with db.market_db("CN") as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone() is not None
        assert db.get_meta(c, "analyzed_at") and int(db.get_meta(c, "analyzed_rows")) > 0
    assert db.analyze_if_stale("CN") is False                                # 刚做过：不重做
    with db.market_db("CN") as c:
        db.set_meta(c, "analyzed_at", "2020-01-01")
    assert db.analyze_if_stale("CN") is True                                 # 两周以上没做：重做
    with db.market_db("CN") as c:
        db.set_meta(c, "analyzed_rows", "10")                                # 日线行数比上次记录多了很多（初始化刚结束）：重做
    assert db.analyze_if_stale("CN") is True
    assert db.analyze_if_stale("HK") is False                                # 没有日线的库不做


def test_universe_page_uses_the_stored_scan_summary_instead_of_building_the_panel(demo_env, monkeypatch):
    from server import main, scanner
    cl = TestClient(main.app)
    cl.post("/api/scan/run")                                                 # 先出一份正式清单（里面存着 universe_l2 / l2_exclusions）
    built = []
    monkeypatch.setattr(scanner, "shared_context", lambda m: built.append(m) or (_ for _ in ()).throw(AssertionError("不该构建面板")))
    u = cl.get("/api/universe").json()
    assert u["l2"] > 0 and isinstance(u["l2_exclusions"], dict) and built == []


def test_market_overview_is_cached_per_data_day_in_memory_and_on_disk(demo_env, monkeypatch):
    from server import main, scanner
    cl = TestClient(main.app)
    main._overview_cache.clear()
    real = scanner.shared_context
    built = []
    monkeypatch.setattr(scanner, "shared_context", lambda m: built.append(m) or real(m))
    a = cl.get("/api/market/overview").json()
    assert built == ["CN"] and a["indices"] is not None and a["breadth"]["pool"] > 0
    b = cl.get("/api/market/overview").json()
    assert built == ["CN"] and b == a                                        # 第二次：同一个数据日、同一套参数，不再构建面板
    main._overview_cache.clear()                                             # 模拟重启：内存没了，磁盘缓存还在
    c = cl.get("/api/market/overview").json()
    assert built == ["CN"] and c == a                                        # 磁盘缓存读回来和第一次算出来的完全一样
    assert all(isinstance(x["n"], (int, float)) for x in c["industries"])      # 数字还是数字，不是字符串
    from server import settings
    settings.save_user_config({"funnel": {"top_n": 7}})                      # 参数变了：缓存失效、重新算
    cl.get("/api/market/overview")
    assert built == ["CN", "CN"]


def test_scoreboard_rejects_hk_instead_of_500(demo_env):
    from server import main
    assert TestClient(main.app).get("/api/scoreboard", params={"market": "HK"}).status_code == 400


def test_context_cache_keeps_both_markets_when_memory_allows_and_one_when_not(monkeypatch):
    from server import scanner
    monkeypatch.setattr(scanner, "build_context", lambda conn, day, market, lookback=0: {"market": market, "day": day})
    scanner._shared.clear()
    monkeypatch.setattr(scanner, "ctx_slots", lambda: 2)
    scanner._build_and_store(None, "d1", "CN", True)
    scanner._build_and_store(None, "d1", "US", True)
    assert list(scanner._shared) == ["CN", "US"]                              # 内存够：A 股、美股各一份，切换市场不用重建
    scanner._build_and_store(None, "d2", "CN", True)
    assert scanner._shared["CN"]["ctx"]["day"] == "d2" and "US" in scanner._shared      # 同一个市场只放最新的一份
    scanner._build_and_store(None, "d3", "CN", False)
    assert "CN" not in scanner._shared and "US" in scanner._shared            # 补跑过去某天：用完即丢，不动另一个市场
    monkeypatch.setattr(scanner, "ctx_slots", lambda: 1)
    scanner._build_and_store(None, "d1", "CN", True)
    assert list(scanner._shared) == ["CN"]                                    # 内存小：新的构建前先放掉别的
    scanner._shared.clear()


def test_ctx_slots_follow_config_then_physical_memory(monkeypatch):
    from server import scanner, settings
    monkeypatch.setitem(settings.cfg()["server"], "ctx_slots", 1)
    assert scanner.ctx_slots() == 1
    monkeypatch.setitem(settings.cfg()["server"], "ctx_slots", 0)
    monkeypatch.setattr(scanner, "total_ram_mb", lambda: 2000)
    assert scanner.ctx_slots() == 1                                           # 2 GB 的机器：只放一份
    monkeypatch.setattr(scanner, "total_ram_mb", lambda: 16000)
    assert scanner.ctx_slots() == 2
    monkeypatch.setattr(scanner, "total_ram_mb", lambda: None)
    assert scanner.ctx_slots() == 1                                           # 取不到内存大小：保守只放一份
    monkeypatch.undo()
    assert scanner.total_ram_mb() is None or scanner.total_ram_mb() > 100
