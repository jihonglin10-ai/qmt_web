# -*- coding: utf-8 -*-
"""策略层：表单化信号引擎 + 风控 + 调度器。

对外接口
--------
    engine.compute_signal(panel, cfg)      → 目标持仓
    engine.plan_orders(...)                → 差额委托清单
    guard.check_orders(...)                → 风控放行/拦截
    runner.run_once(sid, uid, ...)         → 跑一轮（含下单）
    runner.preview(sid, uid)               → 只看不算（不落库不下单）
    runner.start_scheduler() / stop_scheduler()
"""
from . import engine, guard, runner

__all__ = ["engine", "guard", "runner"]
