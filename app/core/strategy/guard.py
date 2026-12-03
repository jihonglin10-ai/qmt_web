# -*- coding: utf-8 -*-
"""策略风控闸门。

分层原则
--------
风控属于**策略层**，不属于下单层。理由：
* 回测也要用同一套风控，否则回测与实盘又不是一回事；
* 下单层只该知道"怎么把单送出去"，不该知道"这笔单合不合策略语义"。

七道闸（按顺序拦，越靠前越便宜）
--------------------------------
1. **急停**：HALT 文件 / 熔断冷却期内 → 一律不下单
2. **交易时段**：非 09:30-11:30 / 13:00-15:00 → 不下单（回测跳过此闸）
3. **日内亏损熔断**：当日回撤超过 `daily_loss_limit` → 停止买入并触发冷却
4. **板块权限**：无权限的板块禁止买入（回测赚的钱实盘拿不到，所以两道闸）
5. **单票权重上限**：`max_position_pct`
6. **单笔金额上限**：防手滑（比如把 1000 股打成 100000 股）
7. **现金校验**：买入总额不得超过可用资金 × (1 - buffer)

★ 闸门只拦"买入"的项（3/4/6/7），卖出永远放行 ——
  卖不出去比卖便宜更危险，尤其是止损的时候。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time

from .engine import board_of

log = logging.getLogger(__name__)

#: A 股连续竞价时段（不含集合竞价）
SESSIONS = [(time(9, 30), time(11, 30)), (time(13, 0), time(15, 0))]

DEFAULT_MAX_ORDER_NOTIONAL = 200_000.0     # 单笔金额上限（元），防手滑
DEFAULT_COOLDOWN_MIN = 30                  # 熔断冷却分钟数


@dataclass
class GuardResult:
    allowed: list = field(default_factory=list)
    blocked: list[dict] = field(default_factory=list)
    halted: bool = False
    reason: str = ""

    def to_dict(self) -> dict:
        return {"allowed": [o.to_dict() if hasattr(o, "to_dict") else o
                            for o in self.allowed],
                "blocked": self.blocked, "halted": self.halted,
                "reason": self.reason}


def in_session(now: datetime | None = None) -> bool:
    """是否在连续竞价时段。周末直接 False（节假日不判，靠数据可用性兜底）。"""
    t = (now or datetime.now())
    if t.weekday() >= 5:
        return False
    cur = t.time()
    return any(a <= cur <= b for a, b in SESSIONS)


def session_hint(now: datetime | None = None) -> str:
    t = (now or datetime.now())
    if t.weekday() >= 5:
        return "周末休市"
    cur = t.time()
    if cur < time(9, 30):
        return "未开盘（09:30 开始）"
    if time(11, 30) < cur < time(13, 0):
        return "午间休市（13:00 恢复）"
    if cur > time(15, 0):
        return "已收盘（15:00 结束）"
    return "交易时段"


def check_orders(orders: list, *, nav: float, cash: float,
                 cfg: dict, allow_boards: list[str] | None = None,
                 halted: bool = False, halt_reason: str = "",
                 check_session: bool = True,
                 now: datetime | None = None) -> GuardResult:
    """逐笔过闸。

    Args:
        orders: `engine.PlannedOrder` 列表
        nav: 总权益
        cash: 可用资金
        cfg: 策略配置（读 risk / execution）
        allow_boards: 允许买入的板块；None = 不限
        halted: 外部急停状态（HALT 文件 / 熔断冷却）
        check_session: 是否检查交易时段（回测/预览时传 False）

    Returns:
        GuardResult：allowed 放行清单，blocked 拦截明细（含原因）
    """
    risk = (cfg or {}).get("risk") or {}
    res = GuardResult()

    if halted:
        res.halted = True
        res.reason = halt_reason or "急停中"
        res.blocked = [{"code": o.code, "side": o.side, "qty": o.qty,
                        "reason": res.reason} for o in orders]
        return res

    if check_session and not in_session(now):
        res.halted = True
        res.reason = f"非交易时段（{session_hint(now)}）"
        res.blocked = [{"code": o.code, "side": o.side, "qty": o.qty,
                        "reason": res.reason} for o in orders]
        return res

    cap = float(risk.get("max_position_pct") or 1.0)
    buffer = float(risk.get("cash_buffer") or 0.0)
    max_notional = float((cfg or {}).get("execution", {}).get(
        "max_order_notional") or DEFAULT_MAX_ORDER_NOTIONAL)
    allow = {b for b in (allow_boards or []) if b}

    spend = 0.0
    for o in orders:
        amount = float(o.qty) * float(o.price)

        if o.side == "buy":
            # 闸4：板块权限
            brd = board_of(o.code)
            if allow and "all" not in allow and brd not in allow:
                res.blocked.append({"code": o.code, "side": o.side, "qty": o.qty,
                                    "reason": f"无 {brd} 板块交易权限"})
                continue
            # 闸5：单票权重
            if nav > 0 and (amount / nav) > cap + 1e-9:
                res.blocked.append({
                    "code": o.code, "side": o.side, "qty": o.qty,
                    "reason": f"单票权重 {amount / nav:.1%} 超过上限 {cap:.0%}"})
                continue
            # 闸6：单笔金额
            if max_notional > 0 and amount > max_notional + 1e-6:
                res.blocked.append({
                    "code": o.code, "side": o.side, "qty": o.qty,
                    "reason": f"单笔金额 {amount:,.0f} 超过上限 {max_notional:,.0f}"})
                continue
            # 闸7：现金（累计，不是逐笔）
            if spend + amount > cash * (1 - buffer) + 1e-6:
                res.blocked.append({
                    "code": o.code, "side": o.side, "qty": o.qty,
                    "reason": (f"现金不足：本轮累计需 {spend + amount:,.0f} 元，"
                               f"可用 {cash * (1 - buffer):,.0f} 元")})
                continue
            spend += amount

        res.allowed.append(o)

    return res


def circuit_breaker(nav: float, peak_nav: float, cfg: dict) -> tuple[bool, str]:
    """日内/累计亏损熔断判断。

    用**当日净值相对峰值**的回撤，而不是"当日涨跌" —— 因为策略可能空仓几天，
    日内涨跌会失真，而峰值回撤反映的是真实账户损伤。

    Returns:
        (是否熔断, 说明)
    """
    limit = float(((cfg or {}).get("risk") or {}).get("daily_loss_limit") or 0)
    if limit <= 0 or peak_nav <= 0 or nav <= 0:
        return False, ""
    dd = 1.0 - nav / peak_nav
    if dd >= limit:
        return True, f"回撤 {dd:.2%} 触及熔断线 {limit:.2%}"
    return False, ""


def risk_summary(nav: float, peak_nav: float, cfg: dict) -> dict:
    """给前端展示的风控状态。"""
    limit = float(((cfg or {}).get("risk") or {}).get("daily_loss_limit") or 0)
    dd = (1.0 - nav / peak_nav) if (peak_nav > 0 and nav > 0) else 0.0
    return {
        "nav": round(nav, 2),
        "peak_nav": round(peak_nav, 2),
        "drawdown": round(dd, 4),
        "limit": limit,
        "headroom": round(max(0.0, limit - dd), 4),
        "session": session_hint(),
        "in_session": in_session(),
        "circuit": dd >= limit > 0,
    }
