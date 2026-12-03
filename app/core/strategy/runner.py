# -*- coding: utf-8 -*-
"""策略运行器：把信号、风控、下单串成一次完整调仓。

一次 `run_once` 的固定顺序（顺序本身就是安全设计）
---------------------------------------------------
    ① 读策略 + 通道 → ② 判断是否该跑（幂等/周期）
    → ③ 载入面板 → ④ 算信号得目标持仓
    → ⑤ **先落状态**（记录"今天已算过" + 目标）
    → ⑥ 读账户/持仓 → ⑦ 差额算单 → ⑧ 过风控闸
    → ⑨ 逐笔下单（HALT 在循环内复查）→ ⑩ 记流水 + 净值点

为什么 ⑤ 在 ⑥ 之前
-------------------
调仓是逐票下单的长过程，进程随时可能被重启打断。
如果等全部下完才写状态，重启后会「以为今天没跑过」→ **再下一整轮**。
先写状态：最坏情况是"后半程没买完"，由下一轮差额对账补上；
绝不会多买一整轮。这是实盘踩过的坑（平台每天自动重启）。

为什么 HALT 要在下单循环内复查
-----------------------------
一轮 10 只票可能持续几十秒。只在循环外查一次，用户中途按急停也停不下来。
"""
from __future__ import annotations

import logging
import threading
import time as time_mod
from datetime import datetime, timedelta

from .. import broker as broker_mod
from .. import db
from . import engine, guard

log = logging.getLogger(__name__)

#: 调度线程扫描间隔（秒）。策略按天调仓，30 秒粒度足够且不浪费。
SCAN_INTERVAL = 30

_loop_thread: threading.Thread | None = None
_stop = threading.Event()
_run_lock = threading.Lock()      # 同一时刻只允许一轮调仓，避免两个线程重复下单


# ---------------------------------------------------------------------------
# 周期判断
# ---------------------------------------------------------------------------
def _trading_days_between(panel, d1: str, d2: str) -> int:
    """面板里 d1 与 d2 之间隔了几个交易日。取不到返回一个很大的数（视为要跑）。"""
    try:
        idx = [str(x)[:10] for x in panel.close.index]
    except Exception:  # noqa: BLE001
        return 999
    if d1 not in idx or d2 not in idx:
        return 999
    return abs(idx.index(d2) - idx.index(d1))


def is_due(state: dict, panel, cfg: dict) -> tuple[bool, str]:
    """判断今天该不该调仓。

    规则：
    * 从没跑过 → 跑
    * 上次跑的就是当前 bar → 不跑（幂等，防同一天重复）
    * 距上次已满 `every_days` 个交易日 → 跑
    """
    c = engine.merge_config(cfg)
    every = max(1, int(c["rebalance"].get("every_days") or 5))
    cur_bar = str(panel.close.index[-1])[:10]
    last = str(state.get("last_run_bar") or "")[:10]

    if not last:
        return True, "首次运行"
    if last == cur_bar:
        return False, f"今日（{cur_bar}）已调仓，跳过"
    gap = _trading_days_between(panel, last, cur_bar)
    if gap >= every:
        return True, f"距上次已 {gap} 个交易日（周期 {every}）"
    return False, f"距上次仅 {gap} 个交易日，未到周期 {every}"


# ---------------------------------------------------------------------------
# 主体
# ---------------------------------------------------------------------------
def run_once(strategy_id: str, user_id: str, *, force: bool = False,
             dry_run: str | None = None, submit: bool = True) -> dict:
    """执行一次完整调仓。

    Args:
        strategy_id: 策略 ID
        user_id: 归属账号（所有查询都带，隔离靠这条）
        force: 忽略周期与幂等判断，强制跑（前端"立即运行"用）
        dry_run: "on"/"off"/None；None = 用通道自身配置
        submit: False = 只算不下单（= 信号预览）

    Returns:
        结果字典：signal / orders / guard / account / notes
    """
    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "上一轮调仓还没结束，已跳过本次"}
    try:
        return _run_once_inner(strategy_id, user_id, force=force,
                               dry_run=dry_run, submit=submit)
    finally:
        _run_lock.release()


def _run_once_inner(sid: str, uid: str, *, force: bool,
                    dry_run: str | None, submit: bool) -> dict:
    st = db.get_strategy(sid, uid)
    if not st:
        raise KeyError(f"策略不存在或不属于当前账号：{sid}")
    cfg = st.get("config") or {}

    if not st.get("dataset_id"):
        return {"ok": False, "error": "策略未绑定数据集"}
    if not st.get("broker_id"):
        return {"ok": False, "error": "策略未绑定下单通道"}

    # -- 1. 通道 ------------------------------------------------------------
    try:
        adapter = broker_mod.load_for_user(st["broker_id"], uid)
    except KeyError as exc:
        return {"ok": False, "error": str(exc)}
    if dry_run is not None:
        adapter.cfg["dry_run"] = (str(dry_run).lower() in ("on", "1", "true", "yes"))

    # -- 2. 面板 + 幂等 -----------------------------------------------------
    try:
        panel = engine.load_panel_for(st["dataset_id"], cfg)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"加载数据失败：{exc}"}

    state = db.get_state(sid, uid)
    if not force:
        due, why = is_due(state, panel, cfg)
        if not due:
            return {"ok": True, "skipped": True, "message": why}

    # 熔断冷却期
    halt_until = str(state.get("halt_until") or "")
    if halt_until and halt_until > db.now_iso() and not force:
        return {"ok": True, "skipped": True,
                "message": f"熔断冷却中（至 {halt_until}）"}

    db.journal(uid, sid, "run_start",
               {"dry_run": adapter.dry_run, "mode": adapter.mode(),
                "force": force, "broker": adapter.kind})

    # -- 3. 信号 ------------------------------------------------------------
    sig = engine.compute_signal(panel, cfg)
    db.journal(uid, sid, "signal",
               {"as_of": sig.as_of, "n_targets": len(sig.targets),
                "candidates": sig.candidates, "notes": sig.notes})

    # -- 4. 先落状态（★ 顺序不能改）------------------------------------------
    db.save_state(sid, uid, last_run_bar=sig.as_of,
                  target=[t.to_dict() for t in sig.targets],
                  note=f"candidates={sig.candidates}")

    # -- 5. 账户与持仓 -------------------------------------------------------
    acct = adapter.account()
    holds = [p.to_dict() for p in adapter.positions()]
    nav = acct.nav if acct.nav > 0 else acct.cash
    peak = max(float(state.get("peak_nav") or 0), nav)
    if peak > 0 and peak != state.get("peak_nav"):
        db.save_state(sid, uid, peak_nav=peak)

    # -- 6. 算单 ------------------------------------------------------------
    orders, notes = engine.plan_orders(panel, sig.targets, holds, nav, cfg,
                                       prices=None)

    # -- 7. 风控 ------------------------------------------------------------
    risk_cfg = engine.merge_config(cfg)
    allow_boards = risk_cfg["universe"].get("boards") or ["main"]
    circuit, why = guard.circuit_breaker(nav, peak, cfg)
    g = guard.check_orders(
        orders, nav=nav, cash=acct.cash, cfg=cfg,
        allow_boards=allow_boards if risk_cfg.get("allow_sell") is not None else None,
        halted=circuit, halt_reason=why,
        check_session=False,     # 网站可随时"预览"；真下单时由通道/执行器卡时段
    )
    if circuit:
        db.save_state(sid, uid,
                      halt_until=(datetime.now() + timedelta(minutes=30))
                      .strftime("%Y-%m-%d %H:%M:%S"),
                      note=why)
        db.journal(uid, sid, "circuit_break", {"reason": why, "nav": nav, "peak": peak},
                   level="warn")

    result = {
        "ok": True,
        "signal": sig.to_dict(),
        "orders_planned": [o.to_dict() for o in orders],
        "guard": g.to_dict(),
        "account": acct.to_dict(),
        "nav": round(nav, 2),
        "turnover": engine.estimate_turnover(orders, nav),
        "notes": notes + sig.notes,
        "dry_run": adapter.dry_run,
        "mode": adapter.mode(),
        "broker_kind": adapter.kind,
        "submitted": [],
    }

    if not submit:
        result["message"] = "仅预览，未下单"
        return result

    # -- 8. 逐笔下 单（HALT 在循环内复查）-----------------------------------
    submitted = []
    for o in g.allowed:
        if _halted(adapter):
            db.journal(uid, sid, "halt_abort",
                       {"remaining": len(g.allowed) - len(submitted)}, level="warn")
            result["notes"].append("检测到急停，本轮剩余委托已放弃")
            break
        oid = db.new_id("od_")
        db.create_order(oid, uid, sid, st["broker_id"], o.code, o.side,
                        float(o.qty), float(o.price), status="new",
                        reason=o.reason)
        req = broker_mod.OrderRequest(code=o.code, side=o.side, qty=o.qty,
                                      price=o.price, remark=o.reason)
        try:
            res = adapter.submit(req)
        except Exception as exc:  # noqa: BLE001 —— 单笔异常不能中断整轮
            res = broker_mod.OrderResult(ok=False, status="rejected",
                                         message=f"{type(exc).__name__}: {exc}")
        db.update_order(oid, uid, status=res.status, filled=res.filled,
                        avg_price=res.avg_price, fee=res.fee,
                        broker_oid=res.broker_oid, reason=res.message)
        db.journal(uid, sid, "order_" + ("ok" if res.ok else "fail"),
                   {"code": o.code, "side": o.side, "qty": o.qty,
                    "price": o.price, "msg": res.message},
                   level="info" if res.ok else "warn")
        submitted.append({"order_id": oid, "code": o.code, "side": o.side,
                          "qty": o.qty, "ok": res.ok, "status": res.status,
                          "message": res.message})

    # -- 9. 净值点 ----------------------------------------------------------
    acct2 = adapter.account()
    db.append_equity(uid, sid, acct2.nav, acct2.cash, acct2.market_value)
    db.save_state(sid, uid, bump_run=True,
                  peak_nav=max(float(state.get("peak_nav") or 0), acct2.nav))

    result["submitted"] = submitted
    result["account_after"] = acct2.to_dict()
    result["message"] = (f"计划 {len(orders)} 笔，放行 {len(g.allowed)} 笔，"
                         f"实际提交 {sum(1 for s in submitted if s['ok'])} 笔")
    db.journal(uid, sid, "run_done", {"message": result["message"],
                                      "mode": adapter.mode()})
    return result


def _halted(adapter) -> bool:
    """通道级急停检查（目前只有 QMT 桥有 HALT 文件）。"""
    hp = getattr(adapter, "halt_path", None)
    try:
        return bool(hp and hp.exists())
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 预览（不下单）
# ---------------------------------------------------------------------------
def preview(strategy_id: str, user_id: str, as_of_idx: int | None = None) -> dict:
    """信号预览：算出目标持仓与委托清单，**不写库、不下单**。

    前端"看看今天会买什么"用这个。刻意不落状态 ——
    预览不该影响幂等判断，否则点一下预览就等于"今天跑过了"。
    """
    st = db.get_strategy(strategy_id, user_id)
    if not st:
        raise KeyError(f"策略不存在：{strategy_id}")
    cfg = st.get("config") or {}
    panel = engine.load_panel_for(st["dataset_id"], cfg)
    sig = engine.compute_signal(panel, cfg, as_of_idx=as_of_idx)

    holds: list[dict] = []
    nav = float(engine.merge_config(cfg).get("capital_limit") or 100_000)
    cash = nav
    acct_src = "配置资金"
    if st.get("broker_id"):
        try:
            ad = broker_mod.load_for_user(st["broker_id"], user_id)
            a = ad.account()
            holds = [p.to_dict() for p in ad.positions()]
            if a.nav > 0 or a.cash > 0:
                nav, cash = (a.nav or a.cash), a.cash
                acct_src = "通道实时"
        except (KeyError, ValueError) as exc:
            log.info("预览时读通道失败（不影响预览）: %s", exc)

    orders, notes = engine.plan_orders(panel, sig.targets, holds, nav, cfg,
                                       as_of_idx=as_of_idx)
    rc = engine.merge_config(cfg)
    g = guard.check_orders(orders, nav=nav, cash=cash, cfg=cfg,
                           allow_boards=rc["universe"].get("boards") or ["main"],
                           check_session=False)

    return {
        "signal": sig.to_dict(),
        "orders": [o.to_dict() for o in orders],
        "guard": g.to_dict(),
        "account": {"nav": round(nav, 2), "cash": round(cash, 2),
                    "source": acct_src, "positions": len(holds)},
        "turnover": engine.estimate_turnover(orders, nav),
        "notes": notes + sig.notes,
        "risk": guard.risk_summary(nav, nav, cfg),
    }


# ---------------------------------------------------------------------------
# 调度线程
# ---------------------------------------------------------------------------
def _loop() -> None:
    log.info("策略调度线程已启动（每 %ss 扫描一次）", SCAN_INTERVAL)
    while not _stop.is_set():
        try:
            rows = db.list_running_strategies()
            for st in rows:
                sid = st["id"]
                try:
                    # 用 force=False 走完整幂等判断，避免同日重复调仓
                    r = run_once(sid, st["user_id"], force=False, submit=True)
                    if r.get("skipped"):
                        continue
                    if not r.get("ok"):
                        log.warning("策略 %s 运行失败: %s", sid, r.get("error"))
                except Exception as exc:  # noqa: BLE001 —— 单个策略失败不能停掉整个调度
                    log.exception("策略 %s 异常: %s", sid, exc)
                    db.journal(st["user_id"], sid, "run_error",
                               {"error": f"{type(exc).__name__}: {exc}"}, level="error")
        except Exception as exc:  # noqa: BLE001
            log.exception("调度扫描异常: %s", exc)
        _stop.wait(SCAN_INTERVAL)


def start_scheduler() -> None:
    global _loop_thread
    if _loop_thread and _loop_thread.is_alive():
        return
    _stop.clear()
    _loop_thread = threading.Thread(target=_loop, name="qp-strategy", daemon=True)
    _loop_thread.start()


def stop_scheduler() -> None:
    _stop.set()
    if _loop_thread:
        _loop_thread.join(timeout=3)
