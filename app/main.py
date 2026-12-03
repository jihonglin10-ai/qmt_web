# -*- coding: utf-8 -*-
"""QuantPulse — 普惠大众的本地量化研究台（FastAPI 入口）。

启动：
    cd quantpulse
    python -m uvicorn app.main:app --host 127.0.0.1 --port 8899 --reload
或：
    python run.py
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import tasks
from .api.routes import router
from .api.routes_live import router as live_router
from .config import settings
from .core import db
from .core import guest as guest_mod
from .core.strategy import runner as strategy_runner

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("quantpulse")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    h = db.db_health()
    if not h.get("ok"):
        # MySQL 连不上就直接崩，绝不静默降级到 SQLite —— 用户以为在用 MySQL
        # 结果数据写进了 sqlite 文件，是最难排查的一类事故。
        raise RuntimeError(
            f"数据库不可用：{h.get('error')}\n"
            f"  后端：{settings.mysql_dsn}\n"
            f"  检查项：① 服务是否启动；② 用户名/密码（QP_MYSQL_USER / "
            f"QP_MYSQL_PASSWORD）；③ 该账号是否有权限建库建表。\n"
            f"  想先用零依赖模式跑起来：设 QP_DB_BACKEND=sqlite")
    stale = db.recover_stale_tasks()
    if stale:
        log.warning("恢复：%d 个中断任务已标记失败", stale)
    log.info("%s v%s 就绪 | DB=%s (%d 用户) | 数据目录 %s",
             settings.APP_NAME, settings.VERSION, h.get("backend"),
             h.get("n_users") or 0, settings.IQUANT_DATADIR)
    log.info("注册开关：%s | token 有效期 %d 小时",
             "开放" if settings.ALLOW_REGISTER else "关闭",
             settings.TOKEN_TTL_HOURS)
    if settings.ALLOW_GUEST:
        # 游客模式：每个游客一个一次性账号，到期由后台线程连同数据一起清掉。
        # 线程是 daemon，进程退出即结束，不必显式 join。
        guest_mod.start_sweeper()
        log.info("游客模式：开放 | 上限 %d 个 | 保留 %d 小时 | 单次拉取 ≤ %d 只",
                 settings.GUEST_MAX, settings.GUEST_TTL_HOURS,
                 settings.GUEST_MAX_SYMBOLS)
        if settings.GUEST_SEED_DATASET:
            log.info("游客演示数据模板：ds=%s", settings.GUEST_SEED_DATASET)
        else:
            log.info("游客演示数据模板：未设置（游客登录后只有内置因子）"
                     " → 设 QP_GUEST_SEED_DATASET=ds_xxx 可送一份演示数据")
    # 策略调度：只跑 status='running' 的策略。线程是 daemon，
    # 且每轮都走完整幂等判断，同一天不会被重复调仓。
    if settings.ENABLE_SCHEDULER:
        strategy_runner.start_scheduler()
        log.info("策略调度：已启动")
    else:
        log.info("策略调度：已关闭（QP_ENABLE_SCHEDULER=0）")
    yield
    strategy_runner.stop_scheduler()
    guest_mod.stop_sweeper()
    tasks.shutdown()
    db.close_pool()
    log.info("已停止")


app = FastAPI(title=settings.APP_NAME, version=settings.VERSION,
              lifespan=lifespan, docs_url="/api/docs", redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)
app.include_router(live_router)


@app.exception_handler(Exception)
async def _unhandled(request, exc):  # noqa: ANN001
    log.exception("未处理异常：%s", exc)
    return JSONResponse(status_code=500,
                        content={"detail": f"{type(exc).__name__}: {exc}"})


# 静态资源
app.mount("/static", StaticFiles(directory=str(settings.STATIC_DIR)), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(settings.STATIC_DIR / "index.html")


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    return FileResponse(settings.STATIC_DIR / "favicon.svg",
                        media_type="image/svg+xml")