"""服务入口（FastAPI）：静态托管前端 + 数据接口（2.6）。默认仅监听 127.0.0.1；开放局域网必须设置访问口令（1.6）。
所有接口带 market 参数（CN / US），返回带 data_asof；扫描 / 回测类接口另带 run_id。
启动：python -m server.main    （或双击「启动股票.vbs」）"""
from __future__ import annotations

import functools
import hmac
import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .deps import require as _require_deps

_require_deps()                                    # 缺第三方依赖时给出中文说明并退出（新电脑没运行「安装.bat」的最常见情况）

import numpy as np  # noqa: E402
import pandas as pd
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import APP_NAME, AUTHOR, COPYRIGHT, EMAIL, LICENSE, __version__
from . import accounts, upgrade, backup, backtest, daily_view, data_health, execution, memtrim, pinyin_search, restart, risk_view, datasource_events as ev_mod, db, ingest, markets, features as feats, market_calendar as mc, portfolio, quality, scanner, settings, \
    selection, setups, throttle, universe
from .datasource_cn import get_source
from .jobs import manager
from .panel import load_panel

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _startup()
    yield


ROOT = settings.ROOT
app = FastAPI(title=f"{APP_NAME} · 本地后端", version=__version__, contact={"name": AUTHOR, "email": EMAIL},
              license_info={"name": f"{LICENSE} License", "url": "/LICENSE"},
              description=f"{COPYRIGHT}，{LICENSE} 许可开源。个人研究工具，规则输出不构成投资建议。",
              lifespan=_lifespan)


# ---- 工具 ---------------------------------------------------------------------

def _market(m: str) -> str:
    m = (m or "CN").upper()
    if m not in ("CN", "US"):
        raise HTTPException(400, "market 须为 CN / US")
    return m


def _hk_ok(m: str) -> str:
    """只给「港股」已经做好的接口用：允许 market=HK（港股的个股行情库、选股等还在做，其余接口仍然只认 CN / US）。"""
    if (m or "").upper() == "HK":
        return "HK"
    return _market(m)


def _scan_ok(m: str) -> str:
    """选股页用到的接口（观察清单 / K 线 / 账户资金）：A 股、美股、港股都认，并把它设为本次请求的配置上下文。其余接口仍然只认 CN / US（港股的自选、持仓、回测还在做）。"""
    if (m or "").upper() == "HK":
        settings.set_market("HK")
        return "HK"
    return _need_cn(m)


def _need_cn(m: str) -> str:
    """校验 market 并把它设为本次请求的配置上下文（A股 / 美股参数各自独立，2.1）。名称沿用历史，现已支持 CN / US。"""
    m = _market(m)
    settings.set_market(m)
    return m


def _asof(market: str = "CN") -> str | None:
    try:
        with db.market_db(market) as c:
            return db.get_meta(c, "data_asof") or c.execute("SELECT MAX(date) FROM daily_bar").fetchone()[0]
    except Exception:
        return None


def _clean(o: Any):
    """JSON 友好：NaN / Inf -> None，numpy 标量 -> Python。"""
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        v = float(o)
        return None if (v != v or v in (float("inf"), float("-inf"))) else v
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, pd.Timestamp):
        return o.isoformat()
    return o


class CleanJSON(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(_clean(content), ensure_ascii=False, allow_nan=False, default=str).encode("utf-8")


class CleanRoute(APIRoute):
    """绕过 FastAPI 的 jsonable_encoder（它不认识 numpy 标量，也不处理 NaN）：端点返回值统一经 _clean -> CleanJSON。"""

    def __init__(self, path, endpoint, **kw):
        @functools.wraps(endpoint)
        def wrapped(*a, **k):
            res = endpoint(*a, **k)
            return res if isinstance(res, Response) else CleanJSON(res)

        super().__init__(path, wrapped, **kw)


app.router.route_class = CleanRoute


def _wrap(market: str, **kw):
    return {"market": market, "data_asof": _asof(market), **kw}


# ---- 账号与登录（server/accounts.py）---------------------------------------------

def _set_session_cookie(resp, token: str, request: Request) -> None:
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.set_cookie(accounts.COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=https, path="/")


def _clear_session_cookie(resp, request: Request) -> None:
    """退出登录时删 Cookie：删除用的 Set-Cookie 要和登录时设的属性一致（HttpOnly / Secure / SameSite / Path）。严格的浏览器（Safari 等）对「属性对不上的覆盖 / 删除」不认账，退出看起来成功、Cookie 却还在。"""
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.delete_cookie(accounts.COOKIE, path="/", httponly=True, samesite="lax", secure=https)


def _auth_fail(status: int, code: str) -> JSONResponse:
    return JSONResponse({"detail": accounts.MESSAGES.get(code, "请先登录"), "code": code}, status_code=status)


@app.exception_handler(accounts.AuthError)
async def _auth_error(request: Request, exc: accounts.AuthError):
    return JSONResponse({"detail": exc.message, "code": exc.code}, status_code=exc.status)


@app.middleware("http")
async def auth(request: Request, call_next):
    mk = (request.query_params.get("market") or "CN").upper()
    settings.set_market(mk if mk in ("CN", "US", "HK") else "CN")
    p = request.url.path
    utok, touched, session_token = None, False, request.cookies.get(accounts.COOKIE)
    if p.startswith("/api/") and accounts.auth_required() and p not in accounts.PUBLIC_API:
        user, why = accounts.authenticate(session_token)
        if not user:
            return _auth_fail(401, why)
        touched = bool(user.pop("_touched", False))
        if accounts.needs_change(user, request) and p not in accounts.MUST_CHANGE_OK:
            return JSONResponse({"detail": "请先修改密码", "code": "must_change"}, status_code=403)
        err = accounts.access_error(user, request.method, p)
        if err:
            return JSONResponse({"detail": err, "code": "forbidden"}, status_code=403)
        request.state.user = user
        utok = settings.set_user(user)                 # 个人库 / 个人数据从这一刻起按这个账号读写
    try:
        resp = await call_next(request)
    finally:
        if utok is not None:
            settings.reset_user(utok)
    if touched and session_token:
        _set_session_cookie(resp, session_token, request)               # 会话在服务端是「30 天没用才过期」，浏览器里的 Cookie 也跟着往后推
    p = request.url.path
    if p in ("/sw.js", "/", "/index.html", "/manifest.json") or p.startswith(("/js/", "/css/")):
        resp.headers["Cache-Control"] = "no-cache"          # 每次向本机后端校验（ETag），更新代码后不会用到过期的前端文件
    return resp


def _build_id() -> str:
    """前端（js / css / index.html / sw.js）与后端代码、配置的最新修改时间：页面据此发现「软件已更新」并提示刷新（不必 Ctrl+F5）。"""
    files = [*ROOT.glob("js/*.js"), *ROOT.glob("css/*.css"), ROOT / "index.html", ROOT / "sw.js", *ROOT.glob("server/*.py"), ROOT / "server" / "config.yaml"]
    return str(int(max((f.stat().st_mtime for f in files if f.exists()), default=0)))


BUILD_ID = _build_id()
STARTED_AT = datetime.now().isoformat(timespec="seconds")


@app.post("/api/auth/login")
def auth_login(request: Request, body: dict = Body(...)):
    """用户名 + 密码登录。成功后设一个 HttpOnly 的会话 Cookie；同一账号在别处的登录被顶下线（kicked=true 时告诉你）。"""
    if not accounts.auth_required():
        return {"ok": True, "auth": False}
    r = accounts.login(body.get("username"), body.get("password"), accounts.client_ip(request), request.headers.get("user-agent", ""))
    resp = JSONResponse({"ok": True, "user": r["user"], "kicked": r["kicked"], "must_change": accounts.needs_change(r["user"], request)})
    _set_session_cookie(resp, r["token"], request)
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    accounts.logout(request.cookies.get(accounts.COOKIE))
    resp = JSONResponse({"ok": True})
    _clear_session_cookie(resp, request)
    return resp


@app.get("/api/auth/me")
def auth_me(request: Request):
    """当前登录的账号（没登录由中间件返回 401）。没开登录（本机预览 / 测试）时按管理员处理。"""
    u = getattr(request.state, "user", None)
    if u is None:
        return {"auth": False, "user": {"id": settings.ADMIN_ID, "username": "root", "role": "admin", "status": "active", "must_change": False, "default_password": False, "notify_to": ""}}
    return {"auth": True, "user": u, "must_change": accounts.needs_change(u, request), "default_password": bool(u.get("default_password"))}


@app.post("/api/auth/password")
def auth_password(request: Request, body: dict = Body(...)):
    """改自己的密码（要输入旧密码）。管理员看不到任何人的密码，只能给别人设「临时密码」，对方登录后必须改掉。"""
    u = getattr(request.state, "user", None)
    if u is None:
        raise HTTPException(400, "当前没有开启登录")
    accounts.change_password(u["id"], body.get("old"), body.get("new"))
    return {"ok": True}


@app.get("/api/me/notify")
def me_notify_get(request: Request):
    u = getattr(request.state, "user", None) or {"id": settings.ADMIN_ID, "role": "admin", "notify_to": ""}
    return {"notify_to": u.get("notify_to") or "", "admin": u["role"] == "admin"}


@app.put("/api/me/notify")
def me_notify_put(request: Request, body: dict = Body(...)):
    """普通账号设自己的提醒收件邮箱（发件服务器用管理员在「设置 → 邮件提醒」里配的）。管理员的收件邮箱在那一页设。"""
    u = getattr(request.state, "user", None)
    if u is None or u["role"] == "admin":
        raise HTTPException(400, "管理员的提醒邮箱在「设置 → 邮件提醒」里设置")
    return {"notify_to": accounts.set_notify_to(u["id"], body.get("notify_to"))}


@app.get("/api/accounts")
def accounts_list():
    return {"users": accounts.list_users(), "log": accounts.login_log(100)}


@app.post("/api/accounts")
def accounts_create(body: dict = Body(...)):
    return {"user": accounts.create_user(body.get("username"), body.get("password"), body.get("notify_to") or "", body.get("expires_at"))}


@app.put("/api/accounts/{uid}")
def accounts_update(uid: int, body: dict = Body(...)):
    """改用户名（含管理员自己）、暂停 / 恢复、设有效期（expires_at = 日期或 null 永久；extend_days = 续期天数）。"""
    if "username" in body:
        accounts.rename_user(uid, body["username"])
    if "status" in body:
        accounts.set_status(uid, body["status"])
    if "extend_days" in body:
        accounts.set_expiry(uid, extend_days=body["extend_days"])
    elif "expires_at" in body:
        accounts.set_expiry(uid, expires_at=body["expires_at"])
    return {"user": accounts.get_user(uid)}


@app.put("/api/accounts/{uid}/password")
def accounts_set_password(uid: int, body: dict = Body(...)):
    accounts.set_password(uid, body.get("password"))
    return {"ok": True}


@app.delete("/api/accounts/{uid}")
def accounts_delete(uid: int):
    """删除账号并删除它的全部数据（不可恢复）。只想让对方暂时登录不了，用「暂停」。"""
    return {"ok": True, **accounts.delete_user(uid)}


@app.get("/api/ping")
def ping(request: Request):
    """探活。没登录的人只给「在不在、什么版本、要不要登录」；数据源配置、进程号、启动时间等登录后才给。"""
    pub = {"ok": True, "version": app.version, "build": BUILD_ID, "disk_build": _build_id(), "auth_required": accounts.auth_required()}
    if accounts.auth_required() and accounts.authenticate(request.cookies.get(accounts.COOKIE))[0] is None:
        return pub
    return {**pub, "pid": os.getpid(), "started": STARTED_AT, "datasource": settings.cfg()["datasource"], "demo": {"CN": markets.is_demo("CN"), "US": markets.is_demo("US")}}


@app.post("/api/restart")
def restart_backend(request: Request, body: dict = Body(default={})):
    """后端自己重启（代码 / 配置更新后不用再去任务管理器结束 Python）。有任务在跑时默认拒绝（409 + 清单），带 force 才强行重启。
    只有管理员能调用（中间件检查）；没开登录（本机预览 / 测试）时只允许本机调用。重启靠新进程接班：见 server/restart.py。"""
    host = request.client.host if request.client else ""
    if not accounts.auth_required() and host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(403, "没有开启登录时，只允许在本机重启后端")
    b = restart.blockers(manager.state, _bt_jobs)
    if b and not body.get("force"):
        return JSONResponse({"ok": False, "blocked": b, "message": "有任务正在运行：" + "；".join(b) + "。重启会中断它们。"}, status_code=409)
    info = restart.schedule()
    return {"ok": True, "pid": info["pid"], "message": "后端正在重启，约 5~15 秒后自动回来"}


def _local_only(request: Request) -> None:
    """会改本机文件 / 重启软件的接口：只有管理员能调用（中间件检查）；没开登录（本机预览 / 测试）时只允许本机调用。"""
    host = request.client.host if request.client else ""
    if not accounts.auth_required() and host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(403, "没有开启登录时，只允许在本机升级")


@app.get("/api/upgrade/check")
def upgrade_check():
    """检查更新：联网 fetch 一次，返回当前版本、有哪些新提交、能不能自动升级（server/upgrade.py）。"""
    return upgrade.check()


@app.get("/api/upgrade/status")
def upgrade_status():
    """升级进度（进度环轮询它）。"""
    return upgrade.status()


@app.post("/api/upgrade/start")
def upgrade_start(request: Request, body: dict = Body(default={})):
    """开始升级：下载 → （依赖变了就装依赖）→ 快进合并 → 自动重启后端。有任务在跑时默认拒绝（409 + 清单，和重启一样），带 force 才继续。"""
    _local_only(request)
    b = restart.blockers(manager.state, _bt_jobs)
    if b and not body.get("force"):
        return JSONResponse({"ok": False, "blocked": b, "message": "有任务正在运行：" + "；".join(b) + "。升级完成后会重启后端，会中断它们。"}, status_code=409)
    return upgrade.start()


@app.get("/api/about")
def about():
    """关于：名称、版本、作者与联系方式、版权、免责声明、数据来源、第三方组件（「设置 → 关于」和导航栏 Logo 弹窗用）。"""
    import sys
    from datetime import datetime as _dt
    return {"name": APP_NAME, "version": __version__, "build": BUILD_ID,
            "build_time": _dt.fromtimestamp(int(BUILD_ID)).strftime("%Y-%m-%d %H:%M") if BUILD_ID.isdigit() else None,
            "author": AUTHOR, "email": EMAIL, "copyright": COPYRIGHT, "license": LICENSE,
            "license_note": "可以免费使用、修改、分发（包括商用），只需保留版权声明和许可全文；软件按「现状」提供，作者不承担任何担保与责任。"
                            "第三方组件保留各自的许可；运行时获取的行情数据不在此许可内，受各数据源的使用条款约束。",
            "disclaimer": ["本软件是个人研究工具，给出的都是规则计算结果，不构成任何投资建议",
                           "所有规则都来自历史回测，历史表现不代表未来",
                           "软件不接券商、不会替你下单，所有买卖由你自己决定和完成"],
            "data_sources": [
                {"name": "BaoStock", "use": "A 股日线、复权因子、交易日历、股票名单、行业、季频财务与财报披露日"},
                {"name": "腾讯行情（网页接口）", "use": "A 股每日收盘批量报价（盘后增量主路径）、全市场快照（入库粗筛）"},
                {"name": "东方财富（网页接口）", "use": "A 股全市场快照（备用）、融资融券 / 龙虎榜 / 北向资金等资金数据；港股恒生指数 / 国企指数 / 恒生科技的指数日线"},
                {"name": "蛋卷基金（指数估值，网页接口）", "use": "A 股宽基、港股三大指数、美股标普500 / 纳斯达克100 的指数估值（成分股整体市盈率、市净率、股息率及近 10 年历史）"},
                {"name": "东方财富数据中心（中美国债收益率）", "use": "中国 / 美国 10 年期国债收益率（日频），用来算股债利差"},
                {"name": "巨潮资讯", "use": "A 股公告"},
                {"name": "Yahoo Finance（yfinance）", "use": "美股日线、指数（标普500、纳斯达克100 等）、行业、财报日期、新闻；港股个股日线"},
                {"name": "Nasdaq Trader", "use": "美股股票名单"},
                {"name": "SEC EDGAR", "use": "美股公告与内部人交易"}],
            "third_party": [
                {"name": "TradingView Lightweight Charts™ v4.2.3", "license": "Apache-2.0", "note": "K 线与走势图；许可文件 vendor/LICENSE-lightweight-charts.txt"},
                {"name": "FastAPI / Uvicorn", "license": "MIT / BSD-3-Clause", "note": "本地后端"},
                {"name": "pandas / NumPy", "license": "BSD-3-Clause", "note": "数据计算"},
                {"name": "PyYAML", "license": "MIT", "note": "配置文件"},
                {"name": "pypinyin", "license": "MIT", "note": "股票搜索支持拼音首字母"},
                {"name": "yfinance", "license": "Apache-2.0", "note": "美股数据接口"},
                {"name": "baostock", "license": "见其官网", "note": "A 股数据接口"}],
            "python": sys.version.split()[0], "data_dir": str(settings.data_dir())}


# ---- 搜索 / 行情 --------------------------------------------------------------

@app.get("/api/search")
def search(q: str = Query(""), market: str = "CN", limit: int = 20):
    market = _need_cn(market)
    q = q.strip()
    if not q:
        return _wrap(market, items=[])
    with db.market_db(market) as c:
        rows = pinyin_search.search(c, market, q, limit)
        ind = {r["symbol"]: r["industry"] for r in db.rows(c.execute("SELECT symbol,industry FROM industry_map"))}
    for r in rows:
        r["industry"] = ind.get(r["symbol"])
        r["code"] = r["symbol"].split(".")[-1]
    return _wrap(market, items=rows, pinyin=pinyin_search.available())


def _quotes(c, symbols: list[str]) -> dict:
    out = {}
    for s in symbols:
        rr = c.execute("SELECT date,open,high,low,close,volume,amount,trade_status,is_temp FROM daily_bar WHERE symbol=? "
                       "ORDER BY date DESC LIMIT 2", (s,)).fetchall()
        if not rr:
            continue
        cur = dict(rr[0])
        prev = rr[1]["close"] if len(rr) > 1 else None
        cur["prev_close"] = prev
        cur["change"] = (cur["close"] - prev) if prev else None
        cur["change_pct"] = (cur["close"] / prev - 1) if prev else None
        out[s] = cur
    return out


@app.get("/api/quote")
def quote(symbols: str, market: str = "CN"):
    """盘后日线快照（最新一根日线与涨跌）。盘中实时刷新为可选项（第一阶段盘后批处理为主，见 1.1）。"""
    market = _need_cn(market)
    syms = [s for s in symbols.split(",") if s]
    with db.market_db(market) as c:
        return _wrap(market, quotes=_quotes(c, syms))


def _single_features(conn, symbol: str, start: str | None = None):
    market = settings.current_market()
    panel = load_panel(conn, start, None, symbols=[symbol], only_l1=False, float32=False, market=market)
    if symbol not in panel.symbols:
        return None, None
    bench = scanner.load_bench(conn, settings.cfg()["regime"]["benchmark"], "9999-12-31")
    return panel, feats.compute_features(panel, None, bench, None)


@app.get("/api/kline")
def kline(symbol: str, market: str = "CN", period: str = "D", adj: str = "qfq", limit: int = 750,
          overlays: str = "ma,macd,rsi"):
    """K 线 + 叠加物：均线、MACD / RSI、本次观察清单的触发价与止损位、持仓成本与止损线、信号与买卖点、财报日。"""
    market = _scan_ok(market)
    with db.market_db(market) as c:
        panel, feat = _single_features(c, symbol)
        if panel is None:
            raise HTTPException(404, f"{symbol} 无行情数据")
        sec = c.execute("SELECT * FROM securities WHERE symbol=?", (symbol,)).fetchone()
        ind = c.execute("SELECT industry FROM industry_map WHERE symbol=?", (symbol,)).fetchone()
        src = panel.adj if adj == "qfq" else panel.raw
        d = pd.DataFrame({k: src[k][symbol] for k in ("open", "high", "low", "close")})
        d["volume"] = panel.volume[symbol]
        d["amount"] = panel.amount[symbol]
        d = d.dropna(subset=["close"])
        daily = d[["high", "low", "close"]].copy()                    # 价格位置永远按日线算（周线图上也一样）
        F = {k: feat.f[k][symbol].reindex(d.index) for k in ("ma5", "ma10", "ma20", "ma50", "ma200", "macd_dif", "macd_dea",
                                                           "macd_hist", "rsi14", "atr14", "vol_ratio", "atr_pct", "rps_20", "ret_20")
             if k in feat.f}
        if period.upper() == "W":                                  # 周线：按自然周聚合，指标在周线收盘价上重新计算
            wk = pd.PeriodIndex(pd.to_datetime(d.index), freq="W").astype(str)
            wd = d.groupby(wk).agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "amount": "sum"})
            wd.index = d.index.to_series().groupby(wk).last().reindex(wd.index).values
            F = {f"ma{n}": wd["close"].rolling(n, min_periods=n).mean() for n in (5, 10, 20, 50, 200)}
            e12, e26 = wd["close"].ewm(span=12, adjust=False).mean(), wd["close"].ewm(span=26, adjust=False).mean()
            F["macd_dif"] = e12 - e26
            F["macd_dea"] = F["macd_dif"].ewm(span=9, adjust=False).mean()
            F["macd_hist"] = (F["macd_dif"] - F["macd_dea"]) * 2
            F["rsi14"] = feats.rsi(wd[["close"]], 14)["close"]
            d = wd
        bb_mid = d["close"].rolling(20, min_periods=20).mean()
        bb_sd = d["close"].rolling(20, min_periods=20).std(ddof=0)
        bb_up, bb_lo = bb_mid + 2 * bb_sd, bb_mid - 2 * bb_sd
        d = d.tail(limit)

        def series(s):
            s = s.reindex(d.index)
            return [{"time": t, "value": None if v != v else round(float(v), 4)} for t, v in zip(d.index, s.values) if v == v]

        box10 = None
        if period.upper() == "D" and len(daily) >= 12:
            prev10 = daily.iloc[-11:-1]
            bhi, blo = float(prev10["high"].max()), float(prev10["low"].min())
            if blo > 0 and bhi >= blo:
                box10 = {"hi": round(bhi, 3), "lo": round(blo, 3), "width_pct": round((bhi - blo) / blo, 4),
                         "from": prev10.index[0], "to": prev10.index[-1]}

        out = {"symbol": symbol, "name": sec["name"] if sec else symbol, "industry": ind["industry"] if ind else None,
               "board": sec["board"] if sec else None, "period": period.upper(), "adj": adj,
               "bars": [{"time": t, "open": round(r.open, 3), "high": round(r.high, 3), "low": round(r.low, 3),
                         "close": round(r.close, 3), "volume": None if r.volume != r.volume else float(r.volume),
                         "amount": None if r.amount != r.amount else float(r.amount)} for t, r in zip(d.index, d.itertuples())],
               "bb": {"up": series(bb_up), "lo": series(bb_lo)}, "box10": box10}
        ov = set(overlays.split(","))
        if "ma" in ov:
            out["ma"] = {k: series(F[k]) for k in ("ma5", "ma10", "ma20", "ma50", "ma200") if k in F}
        if "macd" in ov and "macd_dif" in F:
            out["macd"] = {"dif": series(F["macd_dif"]), "dea": series(F["macd_dea"]), "hist": series(F["macd_hist"])}
        if "rsi" in ov and "rsi14" in F:
            out["rsi"] = series(F["rsi14"])
        out["rs"] = daily_view.rel_strength(d["close"], feat.m.get("bench_close"), 10 if period.upper() == "W" else 20)       # 相对大盘的强弱线（看盘辅助，没回测过）
        out["bench_name"] = daily_view.BENCH_NAME.get(settings.cfg()["regime"]["benchmark"], settings.cfg()["regime"]["benchmark"])
        out["position"] = daily_view.price_position(daily)
        # 关键指标卡（来自第三章标准化字段）
        last = d.index[-1]
        lastd = panel.dates[-1]
        def lf(k):
            v = feat.f[k][symbol].iloc[-1] if k in feat.f else None
            return None if v is None or v != v else round(float(v), 4)
        out["indicators"] = {k: lf(k) for k in ("rsi14", "macd_dif", "macd_dea", "macd_hist", "vol_ratio", "atr_pct", "ret_5",
                                                 "ret_10", "ret_20", "ret_60", "close_ma20", "close_ma50", "close_ma200",
                                                 "dist_52w_high", "close_pos", "rs_20", "hv20", "trend_r2")}
        out["asof_bar"] = lastd
        # 叠加物
        lv = {}
        run = c.execute("SELECT run_id, scan_date FROM scan_runs WHERE market=? AND official=1 ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT 1", (market,)).fetchone()
        if run:
            r = c.execute("SELECT * FROM scan_results WHERE run_id=? AND symbol=?", (run["run_id"], symbol)).fetchone()
            if r:
                lv["scan"] = {"run_id": run["run_id"], "scan_date": run["scan_date"], "setup": r["setup"], "score": r["score"],
                              "trigger_price": r["trigger_price"], "stop_price": r["stop_price"], "shares": r["shares"],
                              "risk_amount": r["risk_amount"], "reasons": json.loads(r["reasons"] or "[]"),
                              **{k: v for k, v in json.loads(r["extra"] or "{}").items() if k in ("entry_ref", "close", "board", "adv20", "name")}}
                _attach_plan(lv["scan"], market)                # 点开股票时展开「明天怎么操作」
        sig = db.rows(c.execute("SELECT r.scan_date, s.setup FROM scan_results s JOIN scan_runs r ON r.run_id=s.run_id "
                                "WHERE s.symbol=? AND r.official=1 ORDER BY r.scan_date", (symbol,)))
        out["signals"] = sig
        out["earnings"] = [r[0] for r in c.execute("SELECT event_time FROM events WHERE symbol=? AND event_type='EARNINGS' ORDER BY event_time", (symbol,))]
        out["levels"] = lv
    with db.portfolio_db() as p:
        pos = p.execute("SELECT * FROM positions WHERE market=? AND symbol=? AND status='open'", (market, symbol)).fetchone()
        if pos:
            out["levels"]["position"] = {"avg_cost": pos["avg_cost"], "current_stop": pos["current_stop"], "qty": pos["qty"],
                                         "open_date": pos["open_date"]}
        out["trades"] = db.rows(p.execute("SELECT date, side, price, qty, exit_reason FROM trades WHERE market=? AND symbol=? ORDER BY date", (market, symbol)))
    return _wrap(market, **out)


@app.get("/api/indicators")
def indicators(symbol: str, names: str = "ma20,rsi14,macd_dif", market: str = "CN", limit: int = 500):
    market = _need_cn(market)
    with db.market_db(market) as c:
        panel, feat = _single_features(c, symbol)
    if panel is None:
        raise HTTPException(404, f"{symbol} 无行情数据")
    res = {}
    for n in names.split(","):
        if n in feat.f:
            s = feat.f[n][symbol].dropna().tail(limit)
            res[n] = [{"time": t, "value": round(float(v), 4)} for t, v in zip(s.index, s.values)]
    return _wrap(market, symbol=symbol, series=res, available=sorted(feat.f))


# ---- 条件筛选（漏斗之外的手动补充）----------------------------------------------

log = logging.getLogger("stock-app")
_ctx_cache = scanner._shared                 # 与盘后选股共用同一个缓存槽（全市场面板 + 特征约 1~2 GB，整个进程只放一份）
_ctx_lock = scanner._shared_lock


def _scan_ctx(market: str):
    return scanner.shared_context(market)


@app.post("/api/analysis")
def analysis(body: dict = Body(default={}), market: str = "CN"):
    """综合分析 / 条件筛选：按第三章指标与短线高频维度自定义组合筛选（当前交易池 L2），作为漏斗之外的手动补充。"""
    market = _need_cn(market)
    ctx, day = _scan_ctx(market)
    if not ctx:
        raise HTTPException(409, "尚无行情数据")
    F, l2 = ctx["feat"].f, ctx["l2"]
    last = ctx["panel"].dates[-1]
    row = lambda k: F[k].loc[last]  # noqa: E731
    m = l2.loc[last].copy()
    cond = body.get("conditions", {})

    close_s = F["close"].loc[last]
    ma5_s = F["ma5"].loc[last] if "ma5" in F else pd.Series(np.nan, index=close_s.index)
    ma20_s = F["ma20"].loc[last] if "ma20" in F else pd.Series(np.nan, index=close_s.index)
    bias_ma5 = (close_s / ma5_s.replace(0, np.nan) - 1.0)
    bias_ma20 = (close_s / ma20_s.replace(0, np.nan) - 1.0)
    turnover_s = ctx["panel"].turnover.loc[last] if hasattr(ctx["panel"], "turnover") else pd.Series(np.nan, index=close_s.index)
    box_hi_s = F["box_hi10"].loc[last] if "box_hi10" in F else pd.Series(np.nan, index=close_s.index)
    box_gap = (box_hi_s - close_s) / close_s.replace(0, np.nan)
    # 近 5 日出现过强阳（单日涨幅 >= 7%），不含当日
    ret1_df = F["ret_1"]
    had_yang_5d = (ret1_df >= 0.07).rolling(5, min_periods=1).max().shift(1).loc[last].fillna(0) > 0
    ind_of = ctx["industry"]
    ind_snap = scanner._industry_snapshot(ctx["feat"], l2, ind_of, last)

    def need(name, fn):
        nonlocal m
        if name in cond and cond[name] not in (None, "", False):
            m &= fn(cond[name]).fillna(False)

    need("min_rps20", lambda v: row("rps_20") >= float(v))
    need("min_rps60", lambda v: row("rps_60") >= float(v))
    need("min_vol_ratio", lambda v: row("vol_ratio") >= float(v))
    need("max_vol_ratio", lambda v: row("vol_ratio") <= float(v))
    need("max_atr_pct", lambda v: row("atr_pct") <= float(v) / 100)
    need("min_ret20", lambda v: row("ret_20") >= float(v) / 100)
    need("min_ret1", lambda v: row("ret_1") >= float(v) / 100)
    need("max_ret1", lambda v: row("ret_1") <= float(v) / 100)
    need("min_ret5", lambda v: row("ret_5") >= float(v) / 100)
    need("max_ret5", lambda v: row("ret_5") <= float(v) / 100)
    need("min_turnover", lambda v: turnover_s >= float(v))
    need("max_turnover", lambda v: turnover_s <= float(v))
    need("min_bias_ma5", lambda v: bias_ma5 >= float(v) / 100)
    need("max_bias_ma5", lambda v: bias_ma5 <= float(v) / 100)
    need("max_bias_ma20", lambda v: bias_ma20 <= float(v) / 100)
    need("max_rsi14", lambda v: row("rsi14") <= float(v))
    need("max_dist_52w_high", lambda v: row("dist_52w_high") <= float(v) / 100)
    need("above_ma20", lambda v: row("close_ma20") > 1)
    need("above_ma50", lambda v: row("close_ma50") > 1)
    need("above_ma200", lambda v: row("close_ma200") > 1)
    need("ma20_gt_ma50", lambda v: row("ma20_ma50") > 1)
    need("breakout20", lambda v: close_s > F["hh20"].loc[last])
    need("near_box10", lambda v: (close_s <= box_hi_s) & (box_gap >= 0.0) & (box_gap <= 0.025))
    need("had_big_yang_5d", lambda v: had_yang_5d)
    need("min_amount_wan", lambda v: row("amt_ma20") >= float(v) * 1e4)
    if cond.get("industry") and len(ind_of):
        want_ind = str(cond["industry"]).strip()
        m &= (ind_of.reindex(m.index) == want_ind).fillna(False)

    sort = body.get("sort", "lowrisk")
    asc = False
    if sort == "lowrisk":                                   # 低换手 + 低波动（与候选排序同一口径）
        key = setups.score_frame(ctx["feat"], method="lowrisk").loc[last]
    elif sort == "box_gap":                                 # 距 10 日箱顶由近到远（蓄势突破优先）
        key = box_gap.where(box_gap >= 0)
        asc = True
    elif sort == "bias_ma5":
        key = bias_ma5.abs()
        asc = True
    else:
        key = row(sort if sort in F else "rps_20")
    syms = key[m].sort_values(ascending=asc, na_position="last").head(int(body.get("limit", 200))).index
    items = []
    for s in syms:
        ind_name = ind_of.get(s) if len(ind_of) else None
        isn = ind_snap.get(ind_name) or {}
        items.append({"symbol": s, "name": ctx["names"].get(s, s), "industry": ind_name,
                      "close": float(ctx["panel"].raw["close"].loc[last, s]),
                      "ret_1": scanner._f(row("ret_1")[s]),
                      "ret_5": scanner._f(row("ret_5")[s]) if "ret_5" in F else None,
                      "ret_20": scanner._f(row("ret_20")[s]), "rps_20": scanner._f(row("rps_20")[s]),
                      "rps_60": scanner._f(row("rps_60")[s]), "vol_ratio": scanner._f(row("vol_ratio")[s]),
                      "atr_pct": scanner._f(row("atr_pct")[s]), "turnover": scanner._f(turnover_s.get(s)),
                      "bias_ma5": scanner._f(bias_ma5.get(s)), "box_gap": scanner._f(box_gap.get(s)),
                      "ind_ret_5": isn.get("r5"), "dist_52w_high": scanner._f(row("dist_52w_high")[s]),
                      "rsi14": scanner._f(row("rsi14")[s])})
    ind_list = sorted(ind_snap.keys()) if ind_snap else []
    return _wrap(market, date=last, total=int(m.sum()), universe=int(l2.loc[last].sum()), items=items, industries=ind_list)


@app.get("/api/analysis")
def analysis_get(market: str = "CN"):
    return analysis({}, market)


# ---- 选股 ---------------------------------------------------------------------

BENCH_NAMES = {"sh.000300": "沪深300", "SPY": "标普500（SPY）", "HK.HSI": "恒生指数"}


def regime_reason(reg: dict, market: str) -> dict:
    """个股开仓闸门的一句话原因（按当前市场的规则与基准）：正常 = 基准在 50 日线上方且宽度达标；
    防守 = 基准跌破 200 日线且宽度很低；其余为谨慎。"""
    rc = settings.cfg()["regime"]
    bench = BENCH_NAMES.get(rc["benchmark"], rc["benchmark"])
    d = (reg or {}).get("detail") or {}
    out = {"market_name": {"CN": "A股", "HK": "港股"}.get(market, "美股"), "benchmark_name": bench}
    if d.get("bench_close") is None or d.get("bench_ma50") is None or d.get("breadth_ma50") is None:
        return {**out, "reason": f"{bench} 数据缺失，按谨慎处理"}
    c, m50, m200, br = d["bench_close"], d["bench_ma50"], d.get("bench_ma200"), d["breadth_ma50"]
    above50, above200 = c > m50, (m200 is None or c > m200)
    lo, hi = float(rc["breadth_defensive"]), float(rc["breadth_normal"])
    trend = f"{bench} {'在 50 日线上方' if above50 else '跌破 50 日线'}" + ("" if above200 else "、也在 200 日线下方")
    state = (reg or {}).get("state")
    if state == "NORMAL":
        why = f"{trend}，宽度 {br:.0%}（≥ {hi:.0%}）"
    elif state == "DEFENSIVE":
        why = f"{trend}，宽度只有 {br:.0%}（< {lo:.0%}）"
    elif state == "CAUTION":
        if not above50 and br < hi:
            why = f"{trend}，宽度 {br:.0%}（不到 {hi:.0%}）"
        elif not above50:
            why = f"{trend}（宽度 {br:.0%} 达标，但指数不在 50 日线上方）"
        elif br < hi:
            why = f"{bench} 在 50 日线上方，但宽度只有 {br:.0%}（不到 {hi:.0%}）"
        else:
            why = f"{trend}，宽度 {br:.0%}；波动率指数偏高"
    else:
        why = f"{trend}，宽度 {br:.0%}"
    return {**out, "reason": why}


def _run_row(c, run_id: str) -> dict | None:
    r = c.execute("SELECT * FROM scan_runs WHERE run_id=?", (run_id,)).fetchone()
    if not r:
        return None
    r = dict(r)
    gate = json.loads(r.get("gate_detail") or "{}")
    reg = json.loads(r.get("regime_detail") or "{}")
    try:
        entry_mode = json.loads(r.get("config") or "{}").get("execution", {}).get("entry_mode")
    except ValueError:
        entry_mode = None
    return {"entry_mode": entry_mode or settings.cfg()["execution"]["entry_mode"], "run_id": r["run_id"], "market": r["market"], "scan_date": r["scan_date"], "data_asof": r["data_asof"],
            "config_hash": r["config_hash"], "official": bool(r["official"]), "started_at": r["started_at"], "finished_at": r["finished_at"],
            "gate": {"status": r["data_gate_status"], "checks": gate.get("checks", []), "reasons": gate.get("reasons", [])},
            "regime": {**(reg or {"state": r["regime"]}), **regime_reason(reg or {"state": r["regime"]}, r["market"])},
            "summary": json.loads(r.get("summary") or "{}"),
            "valid_until": mc.next_trading_day(c, r["scan_date"]), "is_stale": scanner._is_stale(c, r["market"], r["scan_date"])}


def _attach_plan(cd: dict, market: str, acct: dict | None = None) -> dict:
    """明天的操作计算（按「当前」账户资金；录入资金晚于扫描时也能用）：买多少股、止损 / 止盈价、各种开盘价下怎么做。"""
    acct = acct if acct is not None else portfolio.get_account(market)
    ref = cd.get("entry_ref") or cd.get("close")
    cd["op"] = None
    if acct.get("equity"):
        cd["op"] = selection.operation_plan(ref, cd.get("stop_price"), cd.get("board"), acct["equity"],
                                            acct.get("risk_per_trade") or settings.cfg()["portfolio"]["risk_per_trade"],
                                            cd.get("adv20"), settings.cfg()["execution"].get("max_adv_pct"))
        if cd["op"] and cd.get("shares") is None:
            cd["shares"], cd["risk_amount"] = cd["op"]["planned_shares"], cd["op"]["planned_loss"]
    tp_pct = settings.cfg()["exits"].get("take_profit_pct") or 0
    cd["take_profit_pct"], cd["take_profit"] = tp_pct, (round(ref * (1 + tp_pct), 2) if tp_pct and ref else None)
    cd["open_plan"] = selection.open_plan(ref, cd.get("stop_price"), cd.get("board"), cd["op"], market)
    cd["account"] = {k: acct.get(k) for k in ("equity", "risk_per_trade")}
    if market == "HK":                                          # 港股每手股数因股票而异：查到的（板块 hk400）给出每手股数和一手约多少钱，没查到的是 None
        from . import hk_scan
        cd["lot"] = hk_scan.lot_of(cd.get("board"))
        cd["lot_cost"] = round(cd["lot"] * ref, 2) if cd["lot"] and ref else None
        cd["take_profit_pct"], cd["take_profit"] = 0, None         # 止盈比例是 A 股回测里的参考位；港股没有回测，不给
    return cd


@app.get("/api/scan")
def scan_get(market: str = "CN", date: str | None = None, run_id: str | None = None, preview: bool = False):
    """读取已存档的观察清单（不重算）。闸门 INCOMPLETE 时不展示清单，仅给原因；preview=1 时即时计算「仅供参考」版本。"""
    market = _scan_ok(market)
    with db.market_db(market) as c:
        if run_id:
            rid = run_id
        else:
            q = "SELECT run_id FROM scan_runs WHERE market=?" + (" AND scan_date=?" if date else "") + \
                " ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT 1"
            row = c.execute(q, (market, date) if date else (market,)).fetchone()
            rid = row["run_id"] if row else None
        if not rid:
            return _wrap(market, run=None, candidates=[], message="尚无扫描记录。请先初始化数据，并运行盘后任务或点击「立即扫描」。")
        run = _run_row(c, rid)
        cands = []
        if run["official"]:
            for r in c.execute("SELECT * FROM scan_results WHERE run_id=? ORDER BY score DESC", (rid,)):
                ex = json.loads(r["extra"] or "{}")
                cands.append({"symbol": r["symbol"], "setup": r["setup"], "score": r["score"], "reasons": json.loads(r["reasons"] or "[]"),
                              "trigger_price": r["trigger_price"], "stop_price": r["stop_price"], "risk_amount": r["risk_amount"],
                              "shares": r["shares"], **ex})
            outc = {r["symbol"]: dict(r) for r in c.execute("SELECT * FROM scan_outcomes WHERE run_id=?", (rid,))}
            for cd in cands:
                cd["outcome"] = outc.get(cd["symbol"])
        held = {r["symbol"] for r in portfolio.list_positions(market)}
        wl = {r["symbol"] for r in _watch_rows(market)}
        acct = portfolio.get_account(market)
        for cd in cands:
            cd["held"], cd["watched"] = cd["symbol"] in held, cd["symbol"] in wl
            _attach_plan(cd, market, acct)
        # 为临界蓄势池补齐自选/持仓状态与条件单建议股数（按 trigger_price 与紧止损计算）
        rpt = (acct.get("risk_per_trade") if acct else None) or settings.cfg()["portfolio"]["risk_per_trade"]
        eq_val = acct.get("equity") if acct else None
        max_adv = settings.cfg()["execution"].get("max_adv_pct")
        for pb in (run.get("summary") or {}).get("pre_breakout") or []:
            pb["held"], pb["watched"] = pb["symbol"] in held, pb["symbol"] in wl
            if eq_val and pb.get("trigger_price") and pb.get("stop_price") and pb["trigger_price"] > pb["stop_price"]:
                sz = execution.size_by_risk(eq_val, rpt, pb["trigger_price"], pb["stop_price"], pb.get("board"), pb.get("adv20"), max_adv)
                pb["shares"], pb["risk_amount"] = sz["shares"], sz["risk_amount"]
            else:
                pb["shares"], pb["risk_amount"] = None, None
    if not run["official"] and preview:
        res = scanner.run_scan(market, scan_date=run["scan_date"], persist=False)
        return _wrap(market, run={**run, "preview_only": True}, candidates=res.get("candidates", []), preview=True)
    return _wrap(market, run=run, candidates=cands, account=portfolio.get_account(market),
                 message=None if run["official"] else "数据完整性闸门未通过：不生成观察清单。可选择「仅供参考」查看。")


@app.post("/api/scan/run")
def scan_run(market: str = "CN", date: str | None = None):
    market = _scan_ok(market)
    if market == "HK":                                        # 港股：先校准交易日历、选出最新数据日、给候选查每手股数（server/hk_scan.py）
        from . import hk_scan
        res = hk_scan.run(scan_date=date)
    else:
        res = scanner.run_scan(market, scan_date=date)
    if res.get("error"):
        raise HTTPException(409, res["message"])
    if res.get("official") and market != "HK":
        portfolio.health(market, res["scan_date"])
    return _wrap(market, run={k: v for k, v in res.items() if k != "candidates"}, candidates=res["candidates"])


@app.get("/api/scan/history")
def scan_history(market: str = "CN", limit: int = 60):
    """历史扫描回看：按日期查看当时存档的清单（scan_results）及其后续收益（T+1/3/5/10/20），评估选股器命中率。"""
    market = _scan_ok(market)
    with db.market_db(market) as c:
        runs = db.rows(c.execute("SELECT run_id, scan_date, data_gate_status, regime, n_candidates, official FROM scan_runs "
                                 "WHERE market=? ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT ?", (market, limit)))
        for r in runs:
            o = c.execute("SELECT COUNT(*) n, AVG(ret_1d) a1, AVG(ret_3d) a3, AVG(ret_5d) a5, AVG(ret_10d) a10, AVG(ret_20d) a20, "
                          "AVG(ret_5d>0) w5, AVG(ret_20d>0) w20 FROM scan_outcomes WHERE run_id=? AND filled=1", (r["run_id"],)).fetchone()
            r["outcome"] = dict(o)
        agg = c.execute("SELECT COUNT(*) n, AVG(o.ret_1d) a1, AVG(o.ret_3d) a3, AVG(o.ret_5d) a5, AVG(o.ret_10d) a10, AVG(o.ret_20d) a20, "
                        "AVG(o.ret_5d>0) w5, AVG(o.ret_20d>0) w20, AVG(o.mae) mae, AVG(o.mfe) mfe FROM scan_outcomes o "
                        "JOIN scan_runs r ON r.run_id=o.run_id WHERE r.market=? AND o.filled=1", (market,)).fetchone()
        w = lambda col: f"AVG(CASE WHEN {col} IS NULL THEN NULL ELSE {col}>0 END)"  # noqa: E731
        pk = db.rows(c.execute("SELECT date, COUNT(*) n, SUM(filled=1) n_filled, AVG(b20) b20, AVG(vix) vix, AVG(ret_1d) a1, AVG(ret_3d) a3, AVG(ret_5d) a5, "
                               f"AVG(ret_10d) a10, AVG(ret_20d) a20, {w('ret_5d')} w5, {w('ret_20d')} w20 FROM panic_picks "
                               "GROUP BY date ORDER BY date DESC"))
        pk_all = dict(c.execute("SELECT COUNT(*) n, AVG(ret_1d) a1, AVG(ret_3d) a3, AVG(ret_5d) a5, AVG(ret_10d) a10, AVG(ret_20d) a20, "
                                f"{w('ret_5d')} w5, {w('ret_20d')} w20, COUNT(ret_5d) n5, COUNT(ret_20d) n20 FROM panic_picks WHERE filled=1").fetchone())
        for k, col in (("d5", "a5"), ("d20", "a20")):             # 按「恐慌日」算：当天整体平均涨幅为正的日子占比（同一天的股票同涨同跌，只数不是独立样本）
            vals = [x[col] for x in pk if x[col] is not None]
            pk_all[k] = {"days": len(vals), "win": (sum(v > 0 for v in vals) / len(vals)) if vals else None}
        pk_all.update(scanner.panic_segments(c, pk))              # 按「行情段」算：段才是独立样本
        pk_etf = scanner.panic_etf_forward(c, market, [x["date"] for x in pk])      # 同一批恐慌日之后，直接买宽基指数 / ETF 的真实结果
    return _wrap(market, runs=runs, overall=dict(agg), panic=pk, panic_overall=pk_all, panic_etf=pk_etf, note="scan_outcomes 是真实发生的前向收益，是回测之外最无偏的证据（5.4）。")


@app.get("/api/scoreboard")
def scoreboard_get(market: str = "CN"):
    """实盘成绩单：软件存档的信号（观察清单 / 恐慌日名单 / 恐慌日买 ETF / 宽基 ETF 规则）之后的真实结果，对比不用信号时。"""
    from . import scoreboard
    market = _need_cn(market)                                  # 以前没校验：market=HK 会 500
    return _wrap(market, **scoreboard.build(market))


@app.post("/api/scan/outcomes")
def scan_outcomes(market: str = "CN"):
    market = _need_cn(market)
    return _wrap(market, **scanner.backfill_outcomes(market))


# ---- 股票池 / 数据任务 --------------------------------------------------------

_bars_count: dict = {}


def _count_bars(c, market: str) -> int:
    """daily_bar 总行数（设置页展示用）：COUNT(*) 要扫整张表（A 股库 2000 万行约 6 秒），缓存 10 分钟。"""
    import time
    hit = _bars_count.get(market)
    if hit and time.monotonic() - hit[0] < 600:
        return hit[1]
    n = c.execute("SELECT COUNT(*) FROM daily_bar").fetchone()[0]
    _bars_count[market] = (time.monotonic(), n)
    return n


@app.get("/api/universe")
def universe_get(market: str = "CN", level: str = "", limit: int = 300):
    market = _need_cn(market)
    with db.market_db(market) as c:
        l1 = json.loads(db.get_meta(c, "l1_stats", "{}") or "{}")
        n_sec = c.execute("SELECT COUNT(*) FROM securities").fetchone()[0]
        n_l1 = c.execute("SELECT COUNT(*) FROM securities WHERE in_l1=1").fetchone()[0]
        n_del = c.execute("SELECT COUNT(*) FROM securities WHERE status='delisted'").fetchone()[0]
        n_bars = _count_bars(c, market)
        out = {"securities": n_sec, "l1": n_l1, "delisted_kept": n_del, "bars": n_bars, "l1_stats": l1, "l2": None,
               "l2_exclusions": None, "thresholds": markets.universe_cfg(market)}
        asof = db.get_meta(c, "data_asof")
        last_run = c.execute("SELECT scan_date, summary FROM scan_runs WHERE market=? AND official=1 ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT 1", (market,)).fetchone() if asof else None
        if last_run and last_run["scan_date"] == asof and level.upper() not in ("L1", "L2"):
            sm = json.loads(last_run["summary"] or "{}")                # 今天的交易池数量 / 各条件剔除数，最近一次正式扫描已经算好存下了：不要为了显示这两个数去构建全市场面板（约 20 秒、2 GB）
            if sm.get("universe_l2") is not None:
                out["l2"], out["l2_exclusions"] = sm["universe_l2"], sm.get("l2_exclusions")
        if n_bars and asof and out["l2"] is None:
            ctx, _ = _scan_ctx(market)
            l2 = ctx["l2"]
            last = ctx["panel"].dates[-1]
            out["l2"] = int(l2.loc[last].sum())
            out["l2_exclusions"] = universe.l2_exclusion_stats(ctx["cond"])
            if level.upper() in ("L1", "L2"):
                names = ctx["names"]
                if level.upper() == "L2":
                    syms = list(l2.columns[l2.loc[last].to_numpy()])[:limit]
                else:
                    syms = [r[0] for r in c.execute("SELECT symbol FROM securities WHERE in_l1=1 LIMIT ?", (limit,))]
                out["items"] = [{"symbol": s, "name": names.get(s, s)} for s in syms]
    return _wrap(market, **out)


_gate_cache: dict = {}


@app.get("/api/jobs")
def jobs_get(market: str = "CN"):
    market = _need_cn(market)
    with db.market_db(market) as c:
        last_run = c.execute("SELECT run_id, scan_date, data_gate_status, gate_detail, regime, finished_at FROM scan_runs "
                             "WHERE market=? ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT 1", (market,)).fetchone()
        logs = db.rows(c.execute("SELECT ts, job, status, detail FROM job_log ORDER BY id DESC LIMIT 15"))
        gate = None
        asof = db.get_meta(c, "data_asof")
        if asof:
            import time
            hit = _gate_cache.get((market, asof))
            if hit and time.monotonic() - hit[0] < 30:
                gate = hit[1]
            else:
                g = quality.check_gate(c, market, asof)
                gate = {k: g[k] for k in ("status", "day", "checks", "reasons")}
                _gate_cache[(market, asof)] = (time.monotonic(), gate)
        info = {"data_asof": asof, "calendar_source": db.get_meta(c, "calendar_source"),
                "last_closed_trading_day": mc.last_closed_trading_day(c, market) if mc.trading_days(c) else None,
                "industry_map_asof": db.get_meta(c, "industry_map_asof"),
                "has_data": bool(c.execute("SELECT 1 FROM daily_bar LIMIT 1").fetchone()),
                "init_sample": (lambda d: {"n": d["n"], "count": len(d["symbols"]), "at": d.get("at")} if d else None)(json.loads(db.get_meta(c, "init_sample") or "null")),
                "init_sample_default": int(settings.cfg().get("init", {}).get("sample_size", 0) or 0),
                "data_ready_observed": ingest.ready_stats(c, market), "industry_history": ingest.industry_history_stats(c)}
    if market == "US":
        from . import us_index
        info["index_members"] = us_index.status()
    res = _wrap(market, job=manager.snapshot(), gate=gate, last_run=dict(last_run) if last_run else None,
                logs=logs, backup=backup.backup_status(), throttle=throttle.all_status(), **info)
    if not settings.is_admin():                        # 普通账号只需要「有没有数据 / 数据到哪天」：备份目录、任务日志、限流状态是管理员的事
        for k in ("logs", "backup", "throttle"):
            res.pop(k, None)
    return res


@app.get("/api/datasources/probe")
def datasources_probe(market: str = "CN"):
    """A 股数据源体检：BaoStock / 腾讯 / 东方财富各取几天日线，看哪个能连上、要多久（初始化失败时用来排查网络）。"""
    market = _market(market)
    if market != "CN" or markets.is_demo(market):
        return _wrap(market, status="unsupported", results=[])
    from .datasource_cn_alt import CnMultiSource, SOURCE_NAMES
    src = CnMultiSource()
    try:
        res = src.probe()
    finally:
        src.close()
    for r in res:
        r["label"] = SOURCE_NAMES.get(r["source"], r["source"])
    return _wrap(market, status="ok", results=res, usable=[r["label"] for r in res if r["ok"]])


@app.get("/api/data/health")
def data_health_get(market: str = "CN"):
    """数据健康面板：一个结论 + 逐条发现（新鲜度、当日覆盖与缺失名单、闸门明细、各数据源近 7 天成功率、更新任务、备份、磁盘、后端内存）。只读。"""
    market = _need_cn(market)
    res = data_health.build(market, jobs_state=manager.state, scheduler_on=manager._timer is not None)
    return _wrap(market, **{k: v for k, v in res.items() if k != "market"})


@app.post("/api/jobs/{task}")
def jobs_start(task: str, market: str = "CN", body: dict = Body(default={})):
    market = _need_cn(market)
    if task == "stop":
        manager.stop()
        return {"ok": True}
    if task not in ("init", "daily", "catch_up", "backup"):
        raise HTTPException(404, "未知任务")
    kw = {}
    if task == "init":
        kw = {"limit": body.get("limit"), "sample": body.get("sample"), "resample": bool(body.get("resample"))}
        if body.get("remember") and body.get("sample") is not None:          # 记住这次的选择（下次默认沿用）
            settings.save_user_config({"init": {"sample_size": int(body["sample"] or 0)}})
    return manager.start(task, market=market, **kw)


# ---- 自选 / 持仓 / 账户 / 交易 ----------------------------------------------------

def _watch_rows(market: str) -> list[dict]:
    with db.portfolio_db() as p:
        return db.rows(p.execute("SELECT * FROM watchlist WHERE market=? ORDER BY added_at DESC", (market,)))


@app.get("/api/watchlist")
def watchlist_get(market: str = "CN"):
    market = _need_cn(market)
    rows = _watch_rows(market)
    with db.market_db(market) as c:
        q = _quotes(c, [r["symbol"] for r in rows])
        names = {r["symbol"]: r["name"] for r in db.rows(c.execute("SELECT symbol,name FROM securities"))}
        ind = {r["symbol"]: r["industry"] for r in db.rows(c.execute("SELECT symbol,industry FROM industry_map"))}
    for r in rows:
        r.update(name=names.get(r["symbol"], r["symbol"]), industry=ind.get(r["symbol"]), quote=q.get(r["symbol"]))
    return _wrap(market, items=rows)


@app.put("/api/watchlist")
def watchlist_put(body: dict = Body(...), market: str = "CN"):
    """body: {add:[{symbol,note}], remove:[symbol], note:{symbol:note}} 或 {items:[...]}（整体替换）。"""
    market = _need_cn(market)
    now = date.today().isoformat()
    with db.portfolio_db() as p:
        if "items" in body:
            p.execute("DELETE FROM watchlist WHERE market=?", (market,))
            for it in body["items"]:
                p.execute("INSERT OR REPLACE INTO watchlist(market,symbol,added_at,note) VALUES(?,?,?,?)",
                          (market, it["symbol"], it.get("added_at") or now, it.get("note")))
        for it in body.get("add", []):
            it = {"symbol": it} if isinstance(it, str) else it
            p.execute("INSERT OR IGNORE INTO watchlist(market,symbol,added_at,note) VALUES(?,?,?,?)", (market, it["symbol"], now, it.get("note")))
        for s in body.get("remove", []):
            p.execute("DELETE FROM watchlist WHERE market=? AND symbol=?", (market, s))
        for s, n in (body.get("note") or {}).items():
            p.execute("UPDATE watchlist SET note=? WHERE market=? AND symbol=?", (n, market, s))
    return watchlist_get(market)


def _kline_list(market: str) -> dict:
    with db.portfolio_db() as p:
        rows = db.rows(p.execute("SELECT symbol, added_at FROM kline_list WHERE market=? ORDER BY added_at DESC, rowid DESC", (market,)))
    with db.market_db(market) as c:
        q = _quotes(c, [r["symbol"] for r in rows])
        names = {r["symbol"]: r["name"] for r in db.rows(c.execute("SELECT symbol,name FROM securities"))}
    for r in rows:
        r.update(name=names.get(r["symbol"], r["symbol"]), code=r["symbol"].split(".")[-1], quote=q.get(r["symbol"]))
    return _wrap(market, items=rows)


@app.get("/api/kline/list")
def kline_list_get(market: str = "CN"):
    """「K线」页左栏的「我的股票」名单：和自选股分开存，只用来方便切换看图，不参与选股。"""
    return _kline_list(_need_cn(market))


@app.put("/api/kline/list")
def kline_list_put(body: dict = Body(...), market: str = "CN"):
    """body: {add:[symbol], remove:[symbol]}；只收已入库的股票代码。"""
    market = _need_cn(market)
    now = datetime.now().isoformat(timespec="seconds")
    with db.market_db(market) as c:
        known = {r[0] for r in c.execute("SELECT symbol FROM securities WHERE sec_type='stock'")}
    with db.portfolio_db() as p:
        for s in body.get("add", []):
            if s in known:
                p.execute("INSERT OR IGNORE INTO kline_list(market,symbol,added_at) VALUES(?,?,?)", (market, s, now))
        for s in body.get("remove", []):
            p.execute("DELETE FROM kline_list WHERE market=? AND symbol=?", (market, s))
    return _kline_list(market)


@app.get("/api/account")
def account_get(market: str = "CN"):
    market = _scan_ok(market)
    return _wrap(market, account=portfolio.get_account(market))


@app.put("/api/account")
def account_put(body: dict = Body(...), market: str = "CN"):
    market = _scan_ok(market)
    return _wrap(market, account=portfolio.set_account(market, body.get("equity"), body.get("cash"), body.get("risk_per_trade")))


@app.get("/api/positions")
def positions_get(market: str = "CN", status: str = "open"):
    market = _need_cn(market)
    return _wrap(market, items=portfolio.list_positions(market, None if status == "all" else status), account=portfolio.get_account(market))


@app.post("/api/positions")
def positions_post(body: dict = Body(...), market: str = "CN"):
    market = _need_cn(market)
    try:
        return _wrap(market, item=portfolio.upsert_position(market, body))
    except (KeyError, ValueError) as e:
        raise HTTPException(400, f"持仓参数错误：{e}")


@app.put("/api/positions/{pid}")
def positions_put(pid: int, body: dict = Body(...), market: str = "CN"):
    market = _need_cn(market)
    return _wrap(market, item=portfolio.upsert_position(market, {**body, "id": pid}))


@app.delete("/api/positions/{pid}")
def positions_delete(pid: int, market: str = "CN"):
    portfolio.delete_position(_need_cn(market), pid)
    return {"ok": True}


@app.get("/api/portfolio/risk")
def portfolio_risk(market: str = "CN"):
    """持仓放在一起的风险总览：行业集中度、同涨同跌、大盘跌 10% 的估算、按现在持仓重放过去一年（只用日线，不改任何规则）。"""
    market = _need_cn(market)
    return _wrap(market, **{k: v for k, v in risk_view.build(market).items() if k != "market"})


@app.get("/api/portfolio/health")
def portfolio_health(market: str = "CN", date: str | None = None):
    market = _need_cn(market)
    res = portfolio.health(market, date, save=date is None)
    if res.get("error"):
        raise HTTPException(409, "尚无行情数据")
    return res


@app.get("/api/portfolio/equity")
def portfolio_equity_get(market: str = "CN"):
    """实盘净值曲线（剔除出入金的 TWR 曲线 + 同期基准对比）。"""
    market = _scan_ok(market)
    return _wrap(market, **{k: v for k, v in portfolio.equity_curve(market).items() if k != "market"})


@app.post("/api/portfolio/equity")
def portfolio_equity_post(body: dict = Body(...), market: str = "CN"):
    """记录某日账户总净值与当日净出入金（+转入 / -转出）。"""
    market = _scan_ok(market)
    try:
        item = portfolio.record_equity_snapshot(
            market, body.get("date") or date.today().isoformat(),
            body["equity"], body.get("cash_flow", 0.0), body.get("note"))
    except (KeyError, ValueError, TypeError) as e:
        raise HTTPException(400, f"净值记录参数错误：{e}")
    return _wrap(market, item=item)


@app.delete("/api/portfolio/equity/{day}")
def portfolio_equity_delete(day: str, market: str = "CN"):
    market = _scan_ok(market)
    portfolio.delete_equity_snapshot(market, day)
    return {"ok": True}


@app.get("/api/portfolio/summary")
def portfolio_summary(fx_usd: float = 7.20, fx_hkd: float = 0.92):
    """跨市场（A股 / 美股 / 港股）资产总览：按参考汇率折算为人民币。"""
    return portfolio.cross_market_summary(fx_usd, fx_hkd)


@app.get("/api/trades")
def trades_get(market: str = "CN", start: str | None = None, end: str | None = None):
    market = _need_cn(market)
    return _wrap(market, items=portfolio.list_trades(market, start, end), exit_reasons=list(portfolio.EXIT_REASONS))


@app.post("/api/trades")
def trades_post(body: dict = Body(...), market: str = "CN"):
    """录入一笔交易；body 可为单笔，或 {rows:[...]}（CSV 批量导入，前端 parse.js 解析后提交）。"""
    market = _need_cn(market)
    rows = body.get("rows") or [body]
    done, errors = [], []
    for i, r in enumerate(rows):
        try:
            done.append(portfolio.record_trade(market, r))
        except (KeyError, ValueError) as e:
            errors.append({"row": i + 1, "error": str(e)})
    if errors and not done:
        raise HTTPException(400, errors[0]["error"] if len(rows) == 1 else errors)
    return _wrap(market, items=done, errors=errors)


@app.delete("/api/trades/{trade_id}")
def trades_delete(trade_id: int, market: str = "CN"):
    portfolio.delete_trade(_need_cn(market), trade_id)
    return {"ok": True}


@app.get("/api/journal/stats")
def journal_stats(market: str = "CN", group_by: str = "setup,regime"):
    market = _need_cn(market)
    return _wrap(market, **portfolio.journal_stats(market, group_by))


# ---- 预警（4.6）：价格 / 涨跌幅预警。形态为页面内提醒，**仅在页面打开时生效**（邮件 / 手机推送为后续项）----

ALERT_KINDS = {"price_above": "收盘价 ≥", "price_below": "收盘价 ≤", "pct_above": "涨幅 ≥ (%)", "pct_below": "跌幅 ≤ (%)"}


def _alert_hit(rule: str, q: dict | None) -> bool:
    if not q:
        return False
    kind, _, val = rule.partition(":")
    try:
        v = float(val)
    except ValueError:
        return False
    if kind == "price_above":
        return q["close"] >= v
    if kind == "price_below":
        return q["close"] <= v
    pct = (q.get("change_pct") or 0) * 100
    return pct >= v if kind == "pct_above" else pct <= v if kind == "pct_below" else False


@app.get("/api/alerts")
def alerts_get(market: str = "CN", symbol: str | None = None):
    market = _need_cn(market)
    with db.portfolio_db() as p:
        q = "SELECT * FROM alerts WHERE market=?" + (" AND symbol=?" if symbol else "")
        rows = db.rows(p.execute(q, (market, symbol) if symbol else (market,)))
    with db.market_db(market) as c:
        quotes = _quotes(c, sorted({r["symbol"] for r in rows}))
        names = {r["symbol"]: r["name"] for r in db.rows(c.execute("SELECT symbol,name FROM securities"))}
    for r in rows:
        r["name"] = names.get(r["symbol"], r["symbol"])
        r["quote"] = quotes.get(r["symbol"])
        r["triggered"] = bool(r["active"]) and _alert_hit(r["rule"], r["quote"])
    return _wrap(market, items=rows, kinds=ALERT_KINDS,
                 note="预警仅在页面打开时生效；基于盘后日线数据，不是盘中实时价。")


@app.post("/api/alerts")
def alerts_post(body: dict = Body(...), market: str = "CN"):
    market = _need_cn(market)
    kind, val = body.get("kind"), body.get("value")
    if kind not in ALERT_KINDS or val in (None, ""):
        raise HTTPException(400, "预警类型 / 数值无效")
    with db.portfolio_db() as p:
        cur = p.execute("INSERT INTO alerts(market,symbol,rule,active) VALUES(?,?,?,1)", (market, body["symbol"], f"{kind}:{float(val)}"))
    return {"ok": True, "id": cur.lastrowid}


@app.delete("/api/alerts/{aid}")
def alerts_delete(aid: int, market: str = "CN"):
    with db.portfolio_db() as p:
        p.execute("DELETE FROM alerts WHERE id=? AND market=?", (aid, _need_cn(market)))
    return {"ok": True}


@app.get("/api/export")
def export(market: str = "CN"):
    return portfolio.export_all(_need_cn(market))


# ---- 事件 / 资讯（M6）-------------------------------------------------------------

def _scope_symbols(conn, market: str, scope: str | None) -> list[str] | None:
    """scope: held 持仓 | watch 自选 | candidates 最新观察清单 | None 全部。"""
    if not scope or scope == "all":
        return None
    syms: list[str] = []
    if scope == "held":
        syms = [r["symbol"] for r in portfolio.list_positions(market)]
    elif scope == "watch":
        syms = [r["symbol"] for r in _watch_rows(market)]
    elif scope == "candidates":
        run = conn.execute("SELECT run_id FROM scan_runs WHERE market=? AND official=1 ORDER BY scan_date DESC, finished_at DESC, rowid DESC LIMIT 1", (market,)).fetchone()
        if run:
            syms = [r[0] for r in conn.execute("SELECT symbol FROM scan_results WHERE run_id=?", (run[0],))]
    return syms


def _forward_returns(conn, symbol: str, day: str) -> dict:
    """事件之后 1 / 3 / 5 个交易日的收盘收益（基准 = 事件当日或之后第一个交易日的收盘；3.18：研究消息发生后的价格表现）。"""
    rows = conn.execute("SELECT date, close, adj_factor FROM daily_bar WHERE symbol=? AND date>=? ORDER BY date LIMIT 6", (symbol, day)).fetchall()
    if len(rows) < 2:
        return {}
    base = rows[0]["close"] * rows[0]["adj_factor"]
    out = {}
    for k in (1, 3, 5):
        if len(rows) > k:
            out[f"ret_{k}d"] = rows[k]["close"] * rows[k]["adj_factor"] / base - 1
    return out


@app.get("/api/events")
def events(market: str = "CN", symbol: str | None = None, type: str | None = None, scope: str | None = None,
           days: int = 90, limit: int = 200, min_level: int | None = None, with_returns: bool = True):
    """统一事件流（3.21）：公告 / 新闻 / Insider / 财报日历。可信度等级 1 官方 > 2 结构化 > 3 媒体（3.22）；
    每条带 event_time / publish_time / ingested_at（3.23）。事件之后的 1/3/5 日收益用于评估消息是否真有交易价值（3.18）。"""
    market = _need_cn(market)
    since = (date.today() - timedelta(days=days)).isoformat()
    with db.market_db(market) as c:
        syms = [symbol] if symbol else _scope_symbols(c, market, scope)
        q = "SELECT e.*, s.name FROM event_stream e LEFT JOIN securities s ON s.symbol=e.symbol WHERE e.event_time>=?"
        a: list = [since]
        if syms is not None:
            if not syms:
                return _wrap(market, items=[], types=ev_mod.TYPE_LABEL)
            q += " AND e.symbol IN (%s)" % ",".join("?" * len(syms))
            a += syms
        if type:
            q += " AND e.event_type=?"
            a.append(type)
        if min_level:
            q += " AND e.level<=?"
            a.append(min_level)
        rows = db.rows(c.execute(q + " ORDER BY e.event_time DESC, e.publish_time DESC LIMIT ?", a + [limit]))
        # 财报日历（events 表）并入同一事件流
        if not type or type == "EARNINGS":
            qq = "SELECT e.*, s.name FROM events e LEFT JOIN securities s ON s.symbol=e.symbol WHERE e.event_type='EARNINGS' AND e.event_time>=?"
            aa: list = [since]
            if syms:
                qq += " AND e.symbol IN (%s)" % ",".join("?" * len(syms))
                aa += syms
            for r in db.rows(c.execute(qq + " ORDER BY e.event_time DESC LIMIT ?", aa + [limit])):
                rows.append({"uid": f"cal-{r['event_id']}", "symbol": r["symbol"], "name": r["name"], "market": market, "event_time": r["event_time"],
                             "publish_time": r["publish_time"], "ingested_at": r["ingested_at"], "event_type": "EARNINGS", "source": r["source"],
                             "level": 2, "title": r["title"] or "财报披露", "summary": "", "url": None, "sentiment": None, "calendar": True})
        rows.sort(key=lambda r: (r["event_time"] or "", r.get("publish_time") or ""), reverse=True)
        rows = rows[:limit]
        if with_returns:
            for r in rows[:120]:
                if r["event_time"] <= date.today().isoformat():
                    r.update(_forward_returns(c, r["symbol"], r["event_time"]))
    return _wrap(market, items=rows, types=ev_mod.TYPE_LABEL,
                 note="公告 / SEC 为官方原始信息（等级 1）；Yahoo 新闻为媒体（等级 3）。事件只对候选与持仓按需拉取并缓存 6 小时。")


@app.get("/api/events/stats")
def events_stats(market: str = "CN", scope: str | None = None, days: int = 365, min_n: int = 30):
    """事件研究（3.18）：按事件类型 / 情绪方向统计事件之后 1 / 3 / 5 个交易日的平均收益与上涨占比。
    重点不是「新闻 = 利好」，而是历史上类似事件发生后价格真实怎么走；样本不足（< min_n）明确标注，不下结论。"""
    market = _need_cn(market)
    since = (date.today() - timedelta(days=days)).isoformat()
    today = date.today().isoformat()
    with db.market_db(market) as c:
        syms = _scope_symbols(c, market, scope)
        q = "SELECT symbol, event_time, event_type, level, sentiment FROM event_stream WHERE event_time>=? AND event_time<=?"
        a: list = [since, today]
        if syms is not None:
            if not syms:
                return _wrap(market, groups=[], n_events=0, min_n=min_n)
            q += " AND symbol IN (%s)" % ",".join("?" * len(syms))
            a += syms
        rows = db.rows(c.execute(q + " LIMIT 5000", a))
        buckets: dict = {}
        for r in rows:
            fr = _forward_returns(c, r["symbol"], r["event_time"])
            if not fr:
                continue
            tone = "利好倾向" if (r["sentiment"] or 0) > 0 else "利空倾向" if (r["sentiment"] or 0) < 0 else "中性 / 未判定"
            for key in ((r["event_type"], "全部"), (r["event_type"], tone)):
                b = buckets.setdefault(key, {"event_type": key[0], "tone": key[1], "n": 0, "r1": [], "r3": [], "r5": []})
                b["n"] += 1
                for k, lst in (("ret_1d", "r1"), ("ret_3d", "r3"), ("ret_5d", "r5")):
                    if k in fr:
                        b[lst].append(fr[k])
    out = []
    for b in buckets.values():
        row = {"event_type": b["event_type"], "tone": b["tone"], "n": b["n"], "enough": b["n"] >= min_n}
        for k, lst in (("1d", "r1"), ("3d", "r3"), ("5d", "r5")):
            v = b[lst]
            row[f"mean_{k}"] = float(np.mean(v)) if v else None
            row[f"up_{k}"] = float(np.mean([x > 0 for x in v])) if v else None
        out.append(row)
    out.sort(key=lambda r: (r["event_type"], r["tone"] != "全部", r["tone"]))
    return _wrap(market, groups=out, n_events=len(rows), min_n=min_n,
                 note="基准 = 事件当日收盘；A 股 / 美股只统计已入库（候选 + 持仓按需拉取）的事件，样本通常很少，请勿据此下结论。")


@app.post("/api/events/refresh")
def events_refresh(body: dict = Body(default={}), market: str = "CN"):
    """按需拉取事件：symbols 指定，或 scope = held / watch / candidates。force=true 忽略缓存。"""
    market = _need_cn(market)
    cap = int(settings.cfg().get("events", {}).get("max_symbols_per_run", 40))
    with db.market_db(market) as c:
        syms = body.get("symbols") or _scope_symbols(c, market, body.get("scope") or "held") or []
        syms = syms[:cap]
        if not syms:
            return _wrap(market, requested=0, ok=0, failed=0, new_events=0, cached=0)
        src = get_source(market)
        try:
            res = ingest.ensure_events(c, ev_mod.get_provider(market, src), syms, market, force=bool(body.get("force")))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"事件源不可用：{e}")
        finally:
            if hasattr(src, "close"):
                src.close()
    return _wrap(market, **res)


# ---- 行情总览（M6 行情页）-----------------------------------------------------------

INDEX_NAMES = {"sh.000016": "上证50", "sh.000300": "沪深300", "sh.000001": "上证指数", "sz.399001": "深证成指", "sz.399006": "创业板指", "sh.000905": "中证500",
               "sh.000852": "中证1000", "SPY": "SPY (S&P 500)", "QQQ": "QQQ (Nasdaq 100)", "IWM": "IWM (小盘)", "DIA": "DIA (道指)",
               "^GSPC": "S&P 500", "^IXIC": "Nasdaq 综合", "^VIX": "VIX 恐慌指数",
               "XLK": "XLK 科技", "XLF": "XLF 金融", "XLV": "XLV 医疗", "XLY": "XLY 可选消费", "XLP": "XLP 必需消费", "XLE": "XLE 能源", "XLI": "XLI 工业",
               "XLU": "XLU 公用事业", "XLB": "XLB 材料", "XLRE": "XLRE 房地产", "XLC": "XLC 通信"}


@app.get("/api/market/overview")
def market_overview(market: str = "CN", movers: int = 12):
    """全市场行情总览（盘后）：指数、市场宽度与环境状态、行业 / 板块涨跌（库内个股合成，3.14）、涨跌幅 / 放量 / 强势排行（交易池 L2 内）。"""
    market = _need_cn(market)
    asof = _asof(market)
    key = [market, asof, movers, settings.config_hash(scanner.config_snapshot())] if asof else None
    hit = _overview_cache.get((market, movers))
    if key and hit and hit[0] == key:                                  # 同一个数据日、同一套参数：直接用上次算好的（算一次要构建全市场面板，约 10~20 秒；A 股 / 美股来回切换时共用缓存槽会被顶掉）
        return _wrap(market, **hit[1])
    if key:
        disk = _overview_disk(market, movers)
        if disk and disk.get("key") == key:
            _overview_cache[(market, movers)] = (key, disk["out"])
            return _wrap(market, **disk["out"])
    ctx, day = _scan_ctx(market)
    if not ctx:
        raise HTTPException(409, "尚无行情数据")
    out = _overview_build(ctx, market, movers)
    if key and out.get("date") == asof:
        _overview_cache[(market, movers)] = (key, out)
        _overview_disk(market, movers, {"key": key, "out": out})
    return _wrap(market, **out)


_overview_cache: dict = {}


def _overview_disk(market: str, movers: int, save: dict | None = None):
    """行情总览结果的磁盘缓存（data/cache/market_overview_<市场>_<条数>.json）：重启后第一次打开行情页也不用重新构建全市场面板。读 / 写失败都当没有。"""
    f = settings.data_dir() / "cache" / f"market_overview_{market}_{movers}.json"
    try:
        if save is not None:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(save, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
            return None
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except (OSError, ValueError):
        return None


def _overview_build(ctx, market: str, movers: int) -> dict:
    F, l2, panel = ctx["feat"].f, ctx["l2"], ctx["panel"]
    last = panel.dates[-1]
    out: dict = {"date": last}
    with db.market_db(market) as c:
        idx = []
        for sym in markets.gate_benchmarks(market) + markets.aux_indices(market):
            r = c.execute("SELECT date, close FROM index_bar WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 260", (sym, last)).fetchall()
            if len(r) < 2:
                continue
            cl = [x["close"] for x in r]
            ma50 = sum(cl[:50]) / 50 if len(cl) >= 50 else None
            ma200 = sum(cl[:200]) / 200 if len(cl) >= 200 else None
            idx.append({"symbol": sym, "name": INDEX_NAMES.get(sym, sym), "date": r[0]["date"], "close": cl[0], "chg_1d": cl[0] / cl[1] - 1,
                        "ret_5d": cl[0] / cl[5] - 1 if len(cl) > 5 else None, "ret_20d": cl[0] / cl[20] - 1 if len(cl) > 20 else None,
                        "above_ma50": None if ma50 is None else cl[0] > ma50, "above_ma200": None if ma200 is None else cl[0] > ma200})
    out["indices"] = [i for i in idx if i["symbol"] in markets.gate_benchmarks(market)]
    out["sector_etfs"] = [i for i in idx if i["symbol"] in settings.cfg()["gate"].get("sector_etfs_us", [])] if market == "US" else []
    mem = l2.loc[last]
    r1 = F["ret_1"].loc[last][mem]
    m = ctx["feat"].m
    g = lambda k: None if k not in m or m[k].loc[last] != m[k].loc[last] else float(m[k].loc[last])  # noqa: E731
    out["breadth"] = {"pool": int(mem.sum()), "up": int((r1 > 0).sum()), "down": int((r1 < 0).sum()), "flat": int((r1 == 0).sum()), "adv_ratio": g("adv_ratio"),
                      "above_ma20": g("breadth_ma20"), "above_ma50": g("breadth_ma50"), "above_ma200": g("breadth_ma200"), "new_highs": g("new_high_cnt"),
                      "vix": g("vix"), "regime": str(ctx["feat"].regime.loc[last]) if ctx["feat"].regime is not None else None}
    ind = ctx["industry"].reindex(panel.symbols)
    df = pd.DataFrame({"industry": ind, "r1": F["ret_1"].loc[last], "r5": F["ret_5"].loc[last], "r20": F["ret_20"].loc[last], "m": mem}).dropna(subset=["industry"])
    df = df[df["m"]]
    grp = df.groupby("industry").agg(n=("r1", "size"), ret_1d=("r1", "mean"), ret_5d=("r5", "mean"), ret_20d=("r20", "mean"), up=("r1", lambda x: float((x > 0).mean())))
    out["industries"] = [{"industry": k, **{c: (None if v != v else v) for c, v in row.items()}} for k, row in grp.sort_values("ret_20d", ascending=False).iterrows() if row["n"] >= 3]

    def top(series, ascending=False, k=movers, extra=()):
        s = series[mem].dropna().sort_values(ascending=ascending).head(k)
        rows = []
        for sym, v in s.items():
            rows.append({"symbol": sym, "name": ctx["names"].get(sym, sym), "value": float(v), "close": float(panel.raw["close"].loc[last, sym]),
                         "ret_1d": float(F["ret_1"].loc[last, sym]), "vol_ratio": None if F["vol_ratio"].loc[last, sym] != F["vol_ratio"].loc[last, sym] else float(F["vol_ratio"].loc[last, sym]),
                         "industry": ind.get(sym) if ind.get(sym) == ind.get(sym) else None})
        return rows

    row = lambda k: F[k].loc[last]  # noqa: E731
    out["movers"] = {"gainers": top(row("ret_1")), "losers": top(row("ret_1"), True), "volume": top(row("vol_ratio")), "strong": top(row("rps_20"))}
    return out


@app.get("/api/storage")
def storage_get():
    """数据目录各部分大小与用途（设置页「存储空间」）。"""
    return backup.storage_report()


@app.post("/api/storage/clean")
def storage_clean(body: dict = Body(...)):
    """用户在设置页确认后执行：删除演示数据 / 旧备份，或压缩全量备份。核心数据不在可清理范围内。"""
    try:
        return backup.storage_clean(str(body.get("key", "")))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/market/view")
def market_view_get(market: str = "CN"):
    """市场温度（全A站上 20 日线比例 + 历史证据）+ 宽基指数 / ETF 的规则买入位、止损位、规则仓位与回测。"""
    from . import market_view
    market = _need_cn(market)
    d = dict(market_view.build(market))
    acct = portfolio.get_account(market)
    from .factor_portfolio import allocation
    al = allocation()
    etf_pct = al["etf"]
    if d.get("status") == "ok" and acct.get("equity") and etf_pct and d.get("indices"):
        per_index = acct["equity"] * etf_pct / len(d["indices"])
        rule = d["rule"]
        d["allocation"] = {"equity": acct["equity"], "etf_pct": etf_pct, "etf_amount": round(acct["equity"] * etf_pct, 2),
                           "factor_pct": al["factor"], "factor_amount": round(acct["equity"] * al["factor"], 2),
                           "factor_n": settings.cfg()["factor_portfolio"]["n"], "swing_pct": al["swing"],
                           "stock_amount": round(acct["equity"] * al["swing"], 2), "per_index": round(per_index, 2),
                           "trend_amount": round(per_index * rule["trend"]["weight"], 2), "washout_amount": round(per_index * rule["washout"]["weight"], 2),
                           "stock_max_positions": settings.cfg()["portfolio"]["max_positions"],
                           "stock_risk_per_trade": acct.get("risk_per_trade") or settings.cfg()["portfolio"]["risk_per_trade"]}
        d["indices"] = [{**i, "hold_amount": round(per_index * i["position"], 2)} for i in d["indices"]]
    if d.get("status") == "ok":                                         # 宽基指数估值与分批建仓参考（只读库里已有的，过期在后台刷新；没有就不显示；美股只有标普500 / 纳指100）
        from . import valuation
        v = valuation.for_view(market)
        if v:
            d["indices"] = [{**i, "valuation": v["items"].get(i["symbol"])} for i in d["indices"]]
            d["valuation"] = {"refreshed_at": v["refreshed_at"], "stale": v["stale"], "bond": v.get("bond"), "rule": {"enter_gap": valuation.vcfg().get("enter_gap", 0.10), **valuation.plan_for(None)}, "note": valuation.NOTE}
    return _wrap(market, **d)


@app.get("/api/market/combo")
def market_combo(market: str = "CN"):
    """行情页顶部合成图：指数日 K 线（A 股创业板指 / 美股纳斯达克100）+ 市场温度 + 恐慌指数（A 股 QVIX / 美股 VIX），按交易日对齐。"""
    from . import combo
    market = _market(market)
    return _wrap(market, **combo.build(market))


@app.get("/api/index/list")
def index_list(market: str = "CN"):
    """「K线」页左栏顶部固定的「大盘指数」名单（轻量：只查有没有日线，不算筹码分布）。"""
    from . import kline
    market = _market(market)
    return _wrap(market, indices=kline.indices_available(market))


@app.get("/api/index/kline")
def kline_page(market: str = "CN", index: str | None = None):
    """「K线」页：指数日 K 线 + 均线 + 成交额；A 股指数（上证50 / 沪深300 / 创业板指）带筹码分布（估算），美股（标普500 / 纳斯达克100）不带。"""
    from . import kline
    market = _market(market)
    return _wrap(market, **kline.build(market, index))


@app.get("/api/flow/sectors")
def flow_sectors(market: str = "CN", day: str | None = None, window: int = 1, level: str = "industry"):
    """资金流向（估算，不是主力资金）：某一日 / 近 5 / 20 天累计，各板块的估算净流入、净流入强度、成交额占比变化。"""
    from . import sector_flow
    market = _market(market)
    return _wrap(market, **sector_flow.build(market, day, window, level))


@app.get("/api/flow/stocks")
def flow_stocks(market: str = "CN", day: str = "", window: int = 1, key: str = "", level: str = "industry"):
    """某个板块里估算净流入最多 / 流出最多的股票。"""
    from . import sector_flow
    market = _market(market)
    if not day or not key:
        raise HTTPException(400, "需要 day 和 key")
    return _wrap(market, **sector_flow.stocks(market, day, window, key, level))


@app.get("/api/market/mainline")
def market_mainline(market: str = "CN", day: str | None = None, level: str = "industry", strict: bool = True):
    """熊转牛右侧主线雷达：基于本机 9 年实测的行业中期结构强度、低拥挤度、缩量回踩与持续强势周数，并附带排雷严选的各行业前 5 右侧领涨龙头。"""
    from . import mainline
    market = _market(market)
    return _wrap(market, **mainline.build(market, day, level, strict=strict))


@app.get("/api/market/qvix")
def market_qvix(market: str = "CN"):
    """A 股恐慌指数（期权隐含波动率 QVIX：沪深300ETF、创业板ETF 期权）：水平、分区、历史分位、近一年走势与历史统计。"""
    from . import qvix
    market = _market(market)
    if market != "CN":
        return _wrap(market, status="unsupported", message="美股的恐慌指数是 VIX。")
    return _wrap(market, **qvix.build())


@app.get("/api/market/valuation")
def market_valuation(market: str = "CN"):
    """宽基指数估值（成分股整体市盈率）：当前值、近 10 年最低 / 最高 / 分位、距最低的幅度，以及分批建仓的参考（A 股 5 个宽基；美股标普500 / 纳斯达克100；港股恒生指数 / 国企指数 / 恒生科技）。"""
    from . import valuation
    market = _hk_ok(market)
    return _wrap(market, **valuation.build(market))


@app.get("/api/hk/overview")
def hk_overview():
    """港股：恒生指数 / 国企指数 / 恒生科技 的价格、均线位置、近 300 日走势（+ 估值摘要）。第一次没有数据时后台联网取。"""
    from . import hk
    return _wrap("HK", **hk.build())


@app.get("/api/hk/status")
def hk_status():
    """港股数据状态（设置 → 数据更新）：每个指数的日线范围、估值更新时间、最近一次刷新结果、自动更新开关。"""
    from . import hk
    return _wrap("HK", **hk.status())


@app.post("/api/hk/refresh")
def hk_refresh():
    """手动更新港股：三个指数的日线 + 估值（联网，几秒钟）。"""
    from . import hk
    if hk._bg["running"]:
        return {"ok": False, "message": "港股正在更新中，请稍等几秒。"}
    with db.market_db("HK") as c:
        info = hk.refresh_all(c, "manual")
    return {"ok": info["ok"], "message": "港股已更新。" if info["ok"] else "港股更新没有全部成功：" + "；".join(info["errors"][:3]), "info": info}


@app.get("/api/hk/stocks/status")
def hk_stocks_status():
    """港股个股行情库：名单 / 日线数量、日线截至哪天、名单更新时间、最近一次任务结果、正在跑的任务进度。"""
    from . import hk_stocks
    return _wrap("HK", **hk_stocks.status())


@app.post("/api/hk/stocks/job")
def hk_stocks_job(body: dict = Body(default={})):
    """开始港股个股行情库任务：kind = init（取名单 + 10 年日线，可中断续跑）| update（每日增量）。"""
    from . import hk_stocks
    try:
        return hk_stocks.start_job(str(body.get("kind", "update")))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/hk/stocks/stop")
def hk_stocks_stop():
    from . import hk_stocks
    return {"job": hk_stocks.stop_job()}


@app.get("/api/hk/stocks/search")
def hk_stocks_search(q: str = ""):
    """港股搜索（代码 / 名称 / 拼音首字母）；不输入时给成交额最高的几只。"""
    from . import hk_stocks
    with db.market_db("HK") as c:
        return _wrap("HK", items=hk_stocks.search(c, q))


@app.get("/api/hk/stocks/kline")
def hk_stocks_kline(symbol: str):
    """港股个股 K 线（前复权）+ 均线 + 摘要。"""
    from . import hk_stocks
    with db.market_db("HK") as c:
        return _wrap("HK", **hk_stocks.kline(c, symbol))


@app.get("/api/hk/stocks/lot")
def hk_stocks_lot(symbol: str):
    """每手股数（按需联网查一次，慢，约几秒；查到后缓存）。"""
    from . import hk_stocks
    with db.market_db("HK") as c:
        return hk_stocks.lot_size(c, symbol)


@app.get("/api/market/key_ma")
def market_key_ma(market: str = "CN"):
    """关键均线（按市场：A股 = 创业板指；美股 = 标普500 / 纳斯达克100）：20 / 60 / 120 / 200 / 250 日均线位置、明天的触发价、
    按回测证据给出的操作建议。"""
    from . import key_ma
    market = _market(market)
    return _wrap(market, **key_ma.build(market=market))


@app.get("/api/market/vix")
def market_vix(market: str = "US"):
    """VIX 恐慌指数（只在美股提供）：水平、分区、历史分位、期限结构、近一年走势与历史统计。"""
    from . import vix
    market = _market(market)
    if market != "US":
        return _wrap(market, status="unsupported", message="VIX 是美股的恐慌指数，A 股没有对应的指标。")
    return _wrap(market, **vix.build())


@app.get("/api/keystats")
def keystats_one(symbol: str, market: str = "US", force: bool = False):
    """美股关键统计（Yahoo Key Statistics）：Forward P/E 及其历史、利润率、营收与盈利增速、自由现金流等，24 小时缓存。"""
    from . import keystats
    market = _market(market)
    if market != "US":
        return _wrap(market, status="unsupported", message="关键统计只提供美股（A 股的基本面见「基本面」卡片）。")
    src = get_source("US")
    try:
        with db.market_db("US") as c:
            return _wrap(market, status="ok", **keystats.get_one(c, symbol, src, force))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"关键统计数据源不可用：{type(e).__name__}: {str(e)[:160]}")
    finally:
        if hasattr(src, "close"):
            src.close()


@app.get("/api/keystats/batch")
def keystats_batch(symbols: str, market: str = "US"):
    """持仓 / 自选的「基本面」表：缓存里有的立即返回，缺的在后台逐只补齐（页面轮询 pending 直到清空）。"""
    from . import keystats
    market = _market(market)
    syms = [s for s in symbols.split(",") if s][:60]
    if market != "US":
        return _wrap(market, status="unsupported", rows={}, pending=[], failed={}, message="关键统计只提供美股。")
    with db.market_db(market) as c:
        return _wrap(market, status="ok", **keystats.get_many(c, syms))


@app.get("/api/factor/plan")
def factor_plan(market: str = "CN", summary: bool = True):
    """低风险组合：今天的目标名单、与「组合」持仓比较后的卖 / 买、调仓日历、资金分配；summary=1 时附回测证据（后台缓存）。"""
    from . import factor_portfolio as fpm
    market = _need_cn(market)
    if market != "CN":
        return _wrap(market, status="unsupported", message="低风险组合只在 A 股做过验证（美股没有做同样的检验），暂不提供。")
    ctx, day = _scan_ctx(market)
    if not ctx:
        return _wrap(market, status="no_data", message="尚无行情数据：请先初始化数据。")
    acct = portfolio.get_account(market)
    with db.market_db(market) as c:
        plan = fpm.live_plan(c, ctx, acct, portfolio.list_positions(market), market)
    if summary:
        plan["backtest"] = fpm.get_summary(market, day, plan["allocation"]["sleeve"])
    return _wrap(market, **plan)


# ---- 基本面摘要（3.15）----------------------------------------------------------------

@app.get("/api/financials")
def financials(symbol: str, market: str = "CN", force: bool = False):
    """公司基本面摘要，7 天缓存。A 股带公告日（点时可用）；美股无披露时间，仅展示。"""
    from . import fundamentals
    market = _need_cn(market)
    src = get_source(market)
    try:
        with db.market_db(market) as c:
            return _wrap(market, **fundamentals.get_financials(c, market, symbol, src, force))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"基本面数据源不可用：{type(e).__name__}: {str(e)[:120]}")
    finally:
        if hasattr(src, "close"):
            src.close()


# ---- 资金与情绪数据（3.20）---------------------------------------------------------------

@app.get("/api/flows")
def flows(symbol: str, market: str = "CN", force: bool = False):
    """A 股：融资融券 / 龙虎榜 / 北向持股；美股：做空数据 / 期权 Put-Call / 机构持股。原始披露数据，12 小时缓存，只用于展示。"""
    from . import flows as fl
    market = _need_cn(market)
    src = get_source(market) if market == "US" else None
    try:
        with db.market_db(market) as c:
            return {**_wrap(market), **fl.get_flows(c, market, symbol, src, force)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"资金数据源不可用：{type(e).__name__}: {str(e)[:120]}")


# ---- 盘中低频刷新（可选；美股）---------------------------------------------------------

_live_cache: dict = {}


@app.get("/api/quote/live")
def quote_live(symbols: str, market: str = "CN"):
    """盘中低频报价（可选，≥60 秒缓存，仅页面打开时由前端轮询）。A 股：东财 push2；美股：yfinance。"""
    market = _need_cn(market)
    syms = [x for x in symbols.split(",") if x][:40]
    import time as _t
    now = _t.time()
    key = lambda x: (market, x)  # noqa: E731
    need = [x for x in syms if key(x) not in _live_cache or now - _live_cache[key(x)][0] > 60]
    if need and not markets.is_demo(market):
        try:
            if market == "CN":
                from .datasource_cn import live_quotes
                got = live_quotes(need)
            else:
                from .datasource_us import to_yahoo
                import yfinance as yf
                th = throttle.get("yfinance")
                got = {}
                for sy in need:
                    fi = th.call(lambda sy=sy: yf.Ticker(to_yahoo(sy)).fast_info, retries=1)
                    got[sy] = {"price": float(fi["last_price"]), "prev_close": float(fi["previous_close"])}
            for k, v in got.items():
                _live_cache[key(k)] = (now, v)
        except Exception as e:  # noqa: BLE001
            return {"supported": True, "error": str(e)[:200], "quotes": {k: _live_cache[key(k)][1] for k in syms if key(k) in _live_cache}}
    elif need:                                                # 演示数据源：用最近收盘价模拟「盘中价」（微小随机波动）
        import random
        with db.market_db(market) as c:
            for x in need:
                q = _quotes(c, [x]).get(x)
                if q:
                    _live_cache[key(x)] = (now, {"price": q["close"] * (1 + random.uniform(-0.004, 0.004)), "prev_close": q["close"]})
    out = {}
    for k in syms:
        if key(k) in _live_cache:
            v = _live_cache[key(k)][1]
            out[k] = {**v, "change": v["price"] - v["prev_close"], "change_pct": v["price"] / v["prev_close"] - 1, "as_of": _live_cache[key(k)][0]}
    return {"supported": True, "quotes": out, "min_interval_s": 60, "demo": markets.is_demo(market)}


# ---- 回测 ---------------------------------------------------------------------

_bt_jobs: dict[str, dict] = {}


@app.post("/api/backtest")
def backtest_post(body: dict = Body(...), market: str = "CN"):
    """kind: strategy | single_factor | event_study | ablation | param_grid。后台线程运行，GET /api/backtest/job/{id} 轮询。"""
    market = _need_cn(market)
    kind = body.get("kind", "strategy")
    jid = uuid.uuid4().hex[:10]
    _bt_jobs[jid] = {"status": "running", "kind": kind}

    def work():
        try:
            res = backtest.run_job(market, kind, body.get("params", {}))
            _bt_jobs[jid] = {"status": "done", "kind": kind, "run_id": res.get("run_id"), "result": res}
        except Exception as e:  # noqa: BLE001
            import traceback
            _bt_jobs[jid] = {"status": "error", "kind": kind, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1200:]}
        finally:
            memtrim.trim()                                    # 回测要把多年全市场数据读进内存，跑完把释放掉的还给系统

    threading.Thread(target=work, daemon=True).start()
    return {"job_id": jid, "status": "running"}


@app.get("/api/backtest/job/{jid}")
def backtest_job(jid: str):
    j = _bt_jobs.get(jid)
    if not j:
        raise HTTPException(404, "任务不存在")
    return j


@app.post("/api/backtest/blend")
def backtest_blend(body: dict = Body(default={}), market: str = "CN"):
    """组合配置沙盒：把宽基 ETF 规则 / 低风险组合 / 美股 200 日线 / 现金按比例合成，秒级测算联合表现与相关性矩阵。"""
    from . import blend
    market = _need_cn(market)
    return blend.run_blend(
        market=market,
        weights=body.get("weights"),
        rebalance=str(body.get("rebalance") or "monthly"),
        oos_start=str(body.get("oos_start") or "2023-01-01"),
        cash_yield=float(body.get("cash_yield", 0.015) or 0.0),
    )


@app.get("/api/backtest/runs")
def backtest_runs(market: str = "CN", limit: int = 30):
    market = _need_cn(market)
    with db.market_db(market) as c:
        rows = db.rows(c.execute("SELECT run_id, kind, strategy_id, config_hash, data_asof, metrics, trial_count, code_version, created_at "
                                 "FROM backtest_runs WHERE market=? ORDER BY created_at DESC LIMIT ?", (market, limit)))
    for r in rows:
        r["metrics"] = json.loads(r["metrics"] or "{}")
    return _wrap(market, items=rows)


@app.get("/api/backtest/run/{run_id}")
def backtest_run_get(run_id: str, market: str = "CN"):
    market = _need_cn(market)
    with db.market_db(market) as c:
        r = c.execute("SELECT * FROM backtest_runs WHERE run_id=?", (run_id,)).fetchone()
    if not r:
        raise HTTPException(404, "回测记录不存在")
    return {**json.loads(r["result"]), "run_id": r["run_id"], "trial_count": r["trial_count"], "config_hash": r["config_hash"],
            "code_version": r["code_version"], "created_at": r["created_at"]}


# ---- 设置 / 备份 --------------------------------------------------------------

@app.get("/api/settings")
def settings_get():
    c = settings.cfg()
    return {k: c.get(k) for k in ("universe", "gate", "features", "regime", "funnel", "setups", "execution", "exits", "portfolio",
                                  "costs", "limit_rules", "backup", "jobs", "history_years", "datasource", "throttle", "validation", "allocation", "factor_portfolio")} | \
           {"server": {"host": c["server"]["host"], "port": c["server"]["port"]},
            "editable": list(settings.USER_EDITABLE)}


@app.get("/api/notify")
def notify_get():
    """邮件提醒设置（不返回授权码，只说有没有）。默认没设置 = 不发送。"""
    from . import notify
    return notify.public_config()


@app.put("/api/notify")
def notify_put(body: dict = Body(...)):
    from . import notify
    try:
        return notify.save_config(body)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/notify/test")
def notify_test(body: dict = Body(default={})):
    """用已保存的设置发送测试提醒。channel: email（默认）| webhook。"""
    from . import notify
    ch = str((body or {}).get("channel") or "email").lower()
    if ch == "webhook":
        msg_body = "\n".join(["这是一条测试推送：看到它说明 Webhook 设置是对的。", "",
                              "之后恐慌日、ETF 规则信号、需要处理的持仓出现时，会按设置推送到这个通道。",
                              "（测试消息不构成任何投资建议。）"])
        ok, msg = notify.send_webhook("【顺势】测试推送", msg_body)
        return {"ok": ok, "message": msg}
    msg_body = "\n".join(["这是一封测试邮件：看到它说明邮件提醒的设置是对的。", "",
                          "之后恐慌日、ETF 规则信号、需要处理的持仓出现时，会按设置发到这个邮箱。",
                          "（这封测试邮件不构成任何投资建议。）"])
    ok, msg = notify.send_mail("【顺势】测试邮件", msg_body)
    return {"ok": ok, "message": msg}


@app.get("/api/notify/preset")
def notify_preset(email: str = ""):
    from . import notify
    return notify.preset_for(email) or {}


@app.put("/api/settings")
def settings_put(body: dict = Body(...)):
    try:
        settings.save_user_config(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return settings_get()


@app.get("/api/l1_bias")
def l1_bias_report(market: str = "CN"):
    from . import l1_bias
    market = _need_cn(market)
    return _wrap(market, report=l1_bias.last_report(market),
                 hint="运行：python -m server.cli l1-bias --sample 100（需要全量数据；实验在数据库副本上进行）")


@app.get("/api/backups")
def backups_get():
    return backup.backup_status()


# ---- 静态文件 -----------------------------------------------------------------

@app.get("/")
@app.get("/index.html")                       # sw.js 的离线缓存清单里有它；以前 404，导致 cache.addAll 整批失败、什么都没预缓存
def index():
    return FileResponse(ROOT / "index.html")


for _name in ("css", "js", "vendor", "icons"):
    if (ROOT / _name).exists():
        app.mount(f"/{_name}", StaticFiles(directory=ROOT / _name), name=_name)


@app.get("/sw.js")
def sw():
    return FileResponse(ROOT / "sw.js", media_type="application/javascript")


@app.get("/manifest.json")
def manifest():
    return FileResponse(ROOT / "manifest.json", media_type="application/manifest+json")


@app.get("/icon.svg")
def icon():
    return FileResponse(ROOT / "icon.svg", media_type="image/svg+xml")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(ROOT / "favicon.svg", media_type="image/svg+xml")


@app.get("/LICENSE")
def license_file():
    """开源许可全文（「关于」里的链接）。"""
    return FileResponse(ROOT / "LICENSE", media_type="text/plain; charset=utf-8")


@app.get("/splash.html")
def splash():
    """启动画面（平时由「启动股票.vbs」当本地文件直接打开；这里也提供一份，便于在浏览器里预览）。"""
    return FileResponse(ROOT / "splash.html")


def _startup():
    if settings.cfg()["jobs"].get("scan_on_startup", True):
        manager.schedule()
    if settings.cfg()["jobs"].get("prewarm", True):
        threading.Thread(target=_prewarm, name="prewarm", daemon=True).start()


def _analyze_all():
    """后台给三个市场的行情库做一次查询统计（见 db.analyze_if_stale）：两周一次，几秒到十几秒。"""
    for m in ("CN", "US", "HK"):
        try:
            if db.analyze_if_stale(m):
                log.info("analyzed %s db", m)
        except Exception:  # noqa: BLE001 - 失败只是少了一点优化
            log.exception("analyze %s failed", m)


def _prewarm(_tries: int = 0):
    """启动后在后台预热：市场温度 / 指数择时与全市场面板（首次约 40 秒）。这样打开页面时不必等待，也不会被并发请求重复构建。"""
    from . import market_view
    if _tries == 0:
        _analyze_all()
    warmed = False
    for m in ("CN", "US"):
        try:
            with db.market_db(m) as c:
                if not c.execute("SELECT 1 FROM daily_bar LIMIT 1").fetchone():
                    continue
                market_view.ensure_breadth(c, m)
            market_view.build(m)
            if not warmed or scanner.ctx_slots() >= 2:       # 内存够放两份（A 股、美股各一份）就都预热；只放一份的机器只预热首页默认市场
                with settings.market_ctx(m):
                    _scan_ctx(m)
                warmed = True
            r = scanner.rescan_if_config_changed(m)       # 参数变了（如升级后默认形态改变）：当天清单按新参数重扫
            if r:
                log.info("rescanned %s %s with current config: %s candidates", m, r.get("scan_date"), len(r.get("candidates", [])))
            if m == "CN":                                  # 低风险组合的回测证据：数据日 / 参数变了才在后台重算（约 1~2 分钟）
                from . import factor_portfolio as fpm
                fpm.refresh_summary(m, background=True)
                from . import key_ma                       # 关键均线：顺便把美股指数拉到缓存（两次请求）
                key_ma.build(market="US")
        except sqlite3.OperationalError as e:
            if "locked" in str(e) and _tries < 3:                 # 同时有长事务在写库（例如启动补跑正在写日线）：等 1 分钟再试
                log.info("prewarm %s: database locked, retry in 60s", m)
                threading.Timer(60, lambda: _prewarm(_tries + 1)).start()
                return
            log.exception("prewarm %s failed", m)
        except Exception:  # noqa: BLE001 - 预热失败不影响服务，按需时再算
            log.exception("prewarm %s failed", m)
    try:                                                   # 港股观察清单：参数变了（升级后）也按新参数重扫当天的那份
        from . import hk_stocks
        with settings.market_ctx("HK"), db.market_db("HK") as c:
            ready = hk_stocks.library_ready(c)
        if ready and scanner.rescan_if_config_changed("HK"):
            log.info("rescanned HK with current config")
    except Exception:  # noqa: BLE001
        log.exception("prewarm HK failed")


def _is_ours(port: int) -> bool:
    """这个端口上跑的是不是本软件（已经在运行就不再启动第二个）。"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8"))
        return bool(d.get("ok")) and "build" in d
    except Exception:  # noqa: BLE001
        return False


def _reuse_addr_for_probe() -> bool:
    """探测端口时要不要设 SO_REUSEADDR：Linux 上要（否则旧进程刚退出、端口上还有几十秒的 TIME_WAIT 时，探测会误判「被占用」）；
    Windows 上不能设（它的 SO_REUSEADDR 允许和正在监听的程序重复绑定，探测就测不出「被占用」了）。"""
    return os.name != "nt"


def pick_port(host: str, preferred: int, fallbacks: list[int]) -> int:
    """选一个能用的端口：先 preferred（8000），不行再依次试 fallbacks。
    8000 用不了的常见原因：Windows 的 Hyper-V / WSL 把它划进了「保留端口范围」（WinError 10013），或被别的程序占用。
    由 systemd 等守护程序管着时（STOCKAPP_SUPERVISED=1）不换端口：反向代理（Caddy）只认 preferred，悄悄换成别的端口等于网站打不开；
    端口暂时用不了就报错退出，由守护程序过几秒再拉起一次。"""
    import socket
    from . import restart
    if restart.supervised():
        fallbacks = []
    bind_host = "0.0.0.0" if host in ("0.0.0.0", "::") else host
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    for p in [preferred, *fallbacks]:
        if _is_ours(p):
            raise SystemExit(f"本软件已经在运行：直接打开 http://127.0.0.1:{p}/ 即可（不再启动第二个）")
        with socket.socket(family, socket.SOCK_STREAM) as so:
            if _reuse_addr_for_probe():
                so.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                so.bind((bind_host, p))
            except OSError as e:
                why = ("Windows 把它划进了保留端口范围（Hyper-V / WSL）" if getattr(e, "winerror", None) == 10013
                       else "可能被别的程序占用")
                print(f"端口 {p} 不能用：{why}（{e}），改试下一个。", flush=True)
                continue
        return p
    raise SystemExit(f"端口 {[preferred, *fallbacks]} 都不能用：请在 config.yaml 的 server.fallback_ports 里换几个端口，"
                     "或按使用手册「安装时的常见问题」解除 Windows 的端口保留。")


def main():
    import uvicorn

    s = settings.cfg()["server"]
    host = s["host"]
    if os.environ.get("STOCK_AUTH") == "off" and host not in accounts.LOCAL_HOSTS:
        print("注意：STOCK_AUTH=off 只在后端监听本机（127.0.0.1）时有效；现在监听的是 " + host + "，登录照常要求。", flush=True)
    if accounts.auth_required():
        accounts.list_users()                          # 第一次启动时在这里建好管理员账号（root，默认密码 123456，见 README「账号与登录」）
    kw = {}
    cert, key = s.get("ssl_certfile"), s.get("ssl_keyfile")
    if cert and key:                       # 本地 HTTPS：手机经局域网访问时才能安装 PWA / 注册 Service Worker（1.6）
        from pathlib import Path
        for f in (cert, key):
            if not Path(f).exists():
                raise SystemExit(f"找不到证书文件：{f}（可用 python tools/make_cert.py 生成自签名证书，见 docs/使用手册.md）")
        kw = {"ssl_certfile": cert, "ssl_keyfile": key}
    if os.environ.get(restart.ENV_FLAG):               # 「重启后端」拉起的接班进程：先等旧进程退出、端口空出来
        mine = [int(os.environ["PORT"])] if os.environ.get("PORT") else [int(s["port"]), *[int(x) for x in (s.get("fallback_ports") or [])]]
        restart.wait_previous_instance(mine, _is_ours)
    if os.environ.get("PORT"):                         # 明确指定了端口（测试 / 预览）：照用，不自动换
        port = int(os.environ["PORT"])
    else:
        port = pick_port(host, int(s["port"]), [int(x) for x in (s.get("fallback_ports") or [])])
        if port != int(s["port"]):
            print(f"注意：端口 {s['port']} 不能用，本次改用 {port}：浏览器打开 http://127.0.0.1:{port}/"
                  "（双击「顺势」会自动找到；手机访问时地址里的端口也要换成它）。", flush=True)
    try:
        (settings.data_dir() / "port.txt").write_text(str(port), encoding="utf-8")   # 当前端口，排查问题时看
    except OSError:
        pass
    if kw:
        print(f"HTTPS 已启用：https://{host if host not in ('0.0.0.0', '::') else '<本机 IP>'}:{port}/")
    uvicorn.run(app, host=host, port=port, log_level="info",
                access_log=bool(s.get("access_log", False)), **kw)      # 不逐条记录页面请求（轮询会让日志无限变大）


if __name__ == "__main__":
    main()
