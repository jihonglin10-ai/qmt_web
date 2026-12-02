# -*- coding: utf-8 -*-
"""游客模式的账号生命周期。

设计取舍
========
「不登录就能体验全部功能」有两条路：

  A. 所有人共用一个 demo 账号
     → 一行代码就能开，但**致命缺陷**：A 能看到 B 建的数据集、A 删掉的东西
       B 也跟着没了。多用户隔离等于自动作废，只能再开一套"这是公共空间"的
       特例分支，把代码搞乱。

  B. 每个游客发一个一次性临时账号（本实现）
     → 天然隔离：隔离逻辑一行都不用改（43 条路由照旧按 user_id 走）。
       代价是每人要占一份演示数据，所以必须配三个阀门：
         · GUEST_MAX         并发上限，超了让新人先注册
         · GUEST_TTL_HOURS   存活时限
         · GUEST_MAX_DATASETS 单账号可建数据集数

清理由一个**后台线程**按分钟扫，不依赖请求触发 —— 平台半年没人来访问时
也要把昨天的游客数据收掉，否则磁盘只会一直涨。

★ 游客账号永远无法登录：密码哈希是用随机串现算的，原文当即丢弃。
  游客要留存成果，只能注册正式账号后重做（或由管理员迁移）。
"""
from __future__ import annotations

import logging
import threading

from ..config import settings
from . import auth as auth_mod
from . import dataset as dataset_mod
from . import db

log = logging.getLogger("quantpulse")

# 清理线程的间隔（秒）。1 分钟足够：TTL 是小时级的，不需要秒级精度。
_SWEEP_INTERVAL = 60
_sweep_thread: threading.Thread | None = None
_sweep_stop = threading.Event()


class GuestLimitError(RuntimeError):
    """游客名额已满。路由层转成 429。"""


# ============================================================================
# 创建
# ============================================================================
def create_guest(seed_from: str | None = None) -> dict:
    """开一个游客账号，返回 user dict（含签 token 所需的字段）。

    Args:
        seed_from: 用于复制演示数据的数据集 id（需属于 system 账号）。
                   传 None 或数据集不存在 → 只给空账号 + 内置因子。

    Raises:
        GuestLimitError: 同时在线游客数已达上限
    """
    if not settings.ALLOW_GUEST:
        raise GuestLimitError("本实例未开放游客模式")

    # 先清理过期账号，避免"名额被昨天的僵尸账号占着"
    try:
        sweep_once()
    except Exception as exc:                      # noqa: BLE001
        log.warning("游客清理失败（继续创建）：%s", exc)

    if db.count_guests() >= settings.GUEST_MAX:
        raise GuestLimitError(
            f"游客名额已满（{settings.GUEST_MAX} 个）。"
            f"请注册正式账号，或稍后再试")

    uid = db.new_id("u_")
    uname = auth_mod.guest_username()
    # 用户名撞车的概率极低（31^10），但真撞了要给个明确错误而不是 500
    if db.get_user_by_name(uname):
        uname = auth_mod.guest_username() + "x"
    db.create_user(uid, uname, auth_mod.guest_pass_hash(),
                   email="", role=auth_mod.GUEST_ROLE)
    db.touch_login(uid)

    user = db.get_user(uid) or {}

    # 内置因子：游客要能立刻做因子检验，不能面对空库
    try:
        from ..api.routes import _seed_builtin_factors
        _seed_builtin_factors(uid)
    except Exception as exc:                      # noqa: BLE001
        log.warning("游客种子因子失败：%s", exc)

    # 演示数据：复制一份给他（各自一份，互不干扰）
    seed_id = seed_from if seed_from is not None else settings.GUEST_SEED_DATASET
    if seed_id:
        _try_clone_seed(seed_id, uid)

    return user


def _try_clone_seed(seed_ds_id: str, guest_uid: str) -> None:
    """把 system 名下的演示数据集复制给游客。失败不阻断登录。"""
    try:
        # 演示数据挂在 system 账号下；这里显式用它做归属校验
        sys_user = db.get_user_by_name("system")
        owner = (sys_user or {}).get("id")
        if not owner:
            log.info("没有 system 账号，跳过游客演示数据")
            return
        if not db.get_dataset(seed_ds_id, owner):
            log.info("演示数据集 %s 不存在或不属于 system，跳过", seed_ds_id)
            return
        new_id = dataset_mod.clone_dataset(seed_ds_id, owner, guest_uid)
        log.info("游客 %s 已获得演示数据集 %s", guest_uid, new_id)
    except Exception as exc:                      # noqa: BLE001
        log.warning("游客演示数据复制失败（不影响登录）：%s", exc)


# ============================================================================
# 清理
# ============================================================================
def sweep_once() -> int:
    """删掉所有超过 TTL 的游客账号及其数据，返回删除个数。"""
    expired = db.list_expired_guests(settings.GUEST_TTL_HOURS)
    n = 0
    for u in expired:
        try:
            purge_user(u["id"])
            n += 1
        except Exception as exc:                  # noqa: BLE001
            log.warning("清理游客 %s 失败：%s", u.get("username"), exc)
    if n:
        log.info("已清理 %d 个过期游客账号", n)
    return n


def purge_user(uid: str) -> None:
    """删一个账号的全部痕迹：磁盘目录 + 数据库行。

    ★ 顺序：先删磁盘（要目录信息），再删库。
      反过来就先丢了 datasets 行，磁盘目录变成没人认领的孤儿，
      只能靠人工扫 storage/data 才知道占了多大。

    ★ 为什么删完还要「补扫」一次：
      `clone_dataset` 是 copytree，复制小数据集几百毫秒、大的要几秒。
      若在复制途中这个账号被清理（并发开通撞上 TTL 扫描，或脚本清理），
      走到这里 trees 已经先被删掉、但 copytree 随后才把目录落盘 ——
      于是留下一个「库无记录、盘有目录」的孤儿（实测真出现过）。
      所以删完再按已知路径无条件补删一遍，把窗口收窄到可忽略。
    """
    paths = [d["id"] for d in db.list_datasets(uid)]
    for ds_id in paths:
        try:
            dataset_mod.delete_dataset(ds_id, uid)
        except KeyError:
            pass                                  # 已经不在了，继续
    # delete_dataset 已删了 datasets 行，这里清其余表 + users
    db.delete_user_cascade(uid)

    # 补扫：上面删过的目录再无条件清一遍（幂等，目录不存在就是空操作）
    import shutil
    for ds_id in paths:
        try:
            shutil.rmtree(dataset_mod._ds_dir(ds_id), ignore_errors=True)
        except ValueError:
            continue


def purge_all_guests() -> int:
    """把当前所有游客清空（运维手动用）。"""
    n = 0
    for u in db.list_users(limit=1000):
        if auth_mod.is_guest(u):
            try:
                purge_user(u["id"])
                n += 1
            except Exception as exc:              # noqa: BLE001
                log.warning("清理游客 %s 失败：%s", u.get("username"), exc)
    return n


# ============================================================================
# 后台线程
# ============================================================================
def _sweep_loop() -> None:
    while not _sweep_stop.wait(_SWEEP_INTERVAL):
        try:
            sweep_once()
        except Exception as exc:                  # noqa: BLE001
            # 线程绝不能因为一次异常就退出，否则过期数据会一直堆着
            log.warning("游客清理线程异常：%s", exc)


def start_sweeper() -> None:
    """启动后台清理线程（幂等）。"""
    global _sweep_thread
    if _sweep_thread and _sweep_thread.is_alive():
        return
    _sweep_stop.clear()
    _sweep_thread = threading.Thread(target=_sweep_loop,
                                     name="qp-guest-sweeper", daemon=True)
    _sweep_thread.start()
    log.info("游客清理线程已启动（TTL %d 小时，上限 %d 个，每 %d 秒扫一次）",
             settings.GUEST_TTL_HOURS, settings.GUEST_MAX, _SWEEP_INTERVAL)


def stop_sweeper() -> None:
    _sweep_stop.set()