# -*- coding: utf-8 -*-
"""后台任务执行器（线程池 + SQLite 状态）。

为什么不用 Celery/Redis：单机部署，零运维。任务全是 CPU 密集的 pandas 运算，
用线程池即可（pandas 内部释放 GIL 的 numpy 段占大头），而且能直接共享内存里
已加载的面板缓存 —— 换成多进程反而要反复反序列化 450MB 面板。
"""
from __future__ import annotations

import logging
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .core import db

log = logging.getLogger(__name__)

_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="qp-task")
_history: list[dict] = []


def submit(user_id: str, kind: str, payload: dict,
           fn: Callable[[str, dict], Any], name: str = "") -> str:
    """提交任务并立即返回 task_id。

    Args:
        user_id: 任务归属者。任务表按 user_id 隔离，查任务时必须带上，
                 否则 A 用户能轮询到 B 用户的回测结果。
        kind: 任务类型（import / factor / backtest / ai）
        payload: 入参
        fn: 实际执行函数，签名 fn(task_id, payload) -> dict

    Returns:
        task_id
    """
    task_id = db.new_id("task_")
    db.create_task(task_id, user_id, kind, payload)

    def _run() -> None:
        db.update_task(task_id, status="running", progress=0.01, message="启动中…")
        try:
            result = fn(task_id, payload) or {}
            db.update_task(task_id, status="done", progress=1.0,
                           message=result.get("message", "完成"), result=result)
        except Exception as exc:  # noqa: BLE001
            tb = traceback.format_exc(limit=8)
            # ★ 「归属账号不存在」不是 bug，是竞态的正常结果：
            #   导入是异步的，任务跑到一半账号可能已被清理（游客到期 / 手动删号）。
            #   这时 upsert 的归属校验会拒绝写库 —— 行为正确，但原始 KeyError
            #   打到日志里像崩溃。翻译成一句人话，别让人半夜去查。
            msg = str(exc)
            if isinstance(exc, KeyError) and "归属账号" in msg:
                msg = "归属账号已被清理，任务放弃（数据未落库）"
                log.info("task %s 取消：%s", task_id, msg)
                db.update_task(task_id, status="failed", message=msg,
                               result={"error": msg, "cancelled": True})
                return
            log.error("task %s failed: %s\n%s", task_id, exc, tb)
            db.update_task(task_id, status="failed", message=f"{type(exc).__name__}: {exc}",
                           result={"error": str(exc), "traceback": tb[-1500:]})

    _POOL.submit(_run)
    return task_id


def progress_fn(task_id: str) -> Callable[[float, str], None]:
    def _cb(frac: float, msg: str) -> None:
        db.update_task(task_id, progress=max(0.0, min(1.0, frac)), message=msg)
    return _cb


def shutdown() -> None:
    _POOL.shutdown(wait=False, cancel_futures=True)