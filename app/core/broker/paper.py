# -*- coding: utf-8 -*-
"""纸面撮合通道（paper）：本地记账，不碰真钱。

用途
----
1. **策略上线前的最后一道演练**：逻辑、仓位、风控都跑真的，只有成交是假的。
2. **给没有券商量化权限的用户一个可用闭环** —— 这是"普惠"定位的关键：
   不是每个人都有 iQuant，但每个人都能先用纸面账户把策略跑明白。

撮合规则（刻意保守）
--------------------
* 买入按 `price × (1 + 滑点)` 成交，卖出按 `price × (1 − 滑点)`。
  **滑点永远对自己不利** —— 宁可低估收益，也不要在纸面账户上造出虚假的漂亮曲线。
* 按整手（100 股）撮合；卖出允许零股（必须能清干净）。
* 现金不足直接拒单，**不允许透支**（真实柜台也是这样，提前暴露问题）。
* 费用：佣金万 2.5（最低 5 元）+ 卖出印花税千 0.5。

状态存储
--------
现金与冻结额存 `storage/broker/<broker_id>.json`（多进程不安全，本项目单进程），
持仓存数据库 `positions` 表。这样重启后账能对上，不需要用户重新初始化。

★ 为什么不把现金也放数据库：纸面账户需要"每次下单后立刻读到最新现金"，
  走数据库要多一次 commit 往返；而这个状态又是**可重建**的（清空即重置），
  用一个小 JSON 更简单。持仓必须入库，因为前端要展示、风控要读。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from ...config import settings
from .. import db
from .base import (BrokerAdapter, Account, OrderRequest, OrderResult, Position,
                   calc_fee, now_ts, round_lots)

log = logging.getLogger(__name__)

_LOCK = threading.RLock()


def _state_path(broker_id: str) -> Path:
    d = Path(settings.STORAGE_DIR) / "broker"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{broker_id}.json"


def _load_state(broker_id: str, capital: float) -> dict:
    p = _state_path(broker_id)
    if p.exists():
        try:
            with p.open("r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st, dict) and "cash" in st:
                return st
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("纸面账户状态损坏，将重建: %s", exc)
    return {"cash": float(capital), "frozen": 0.0, "created": now_ts(),
            "init_capital": float(capital)}


def _save_state(broker_id: str, st: dict) -> None:
    p = _state_path(broker_id)
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    tmp.replace(p)          # 原子替换，避免写一半断电留下半个 JSON


class PaperBroker(BrokerAdapter):
    """本地纸面撮合。"""

    kind = "paper"

    def __init__(self, cfg: dict, user_id: str, broker_id: str) -> None:
        super().__init__(cfg, user_id, broker_id)
        self.capital = float(self.cfg.get("capital", 100_000))
        self.fee_bps = float(self.cfg.get("fee_bps", 2.5))
        self.stamp_bps = float(self.cfg.get("stamp_bps", 5.0))
        self.slip_bps = float(self.cfg.get("slip_bps", 5.0))
        self.min_commission = float(self.cfg.get("min_commission", 5.0))

    # -- 内部 ---------------------------------------------------------------
    def _state(self) -> dict:
        return _load_state(self.broker_id, self.capital)

    def _positions_raw(self) -> list[dict]:
        return db.list_positions(self.user_id, self.broker_id)

    def _mark_value(self, rows: list[dict], prices: dict[str, float] | None = None) -> float:
        total = 0.0
        for p in rows:
            px = (prices or {}).get(p["code"]) or float(p.get("last_price") or 0)
            total += float(p["qty"]) * px
        return total

    # -- 接口 ---------------------------------------------------------------
    def test(self) -> dict:
        st = self._state()
        rows = self._positions_raw()
        return {
            "ok": True,
            "message": "纸面账户就绪（本地撮合，不涉及真实资金）",
            "mode": self.mode(),
            "cash": round(st["cash"], 2),
            "positions": len(rows),
            "init_capital": st.get("init_capital", self.capital),
        }

    def account(self) -> Account:
        st = self._state()
        rows = self._positions_raw()
        mv = self._mark_value(rows)
        cash = float(st.get("cash") or 0)
        return Account(cash=cash, nav=cash + mv, market_value=mv,
                       frozen=float(st.get("frozen") or 0))

    def positions(self) -> list[Position]:
        out = []
        for p in self._positions_raw():
            qty = float(p["qty"])
            px = float(p.get("last_price") or 0)
            out.append(Position(code=p["code"], qty=qty,
                                avail_qty=float(p.get("avail_qty") or qty),
                                cost=float(p.get("cost") or 0),
                                last_price=px, market_value=qty * px))
        return out

    def submit(self, req: OrderRequest) -> OrderResult:
        try:
            r = req.normalized()
        except ValueError as exc:
            return OrderResult(ok=False, status="rejected", message=str(exc))

        if r.price <= 0:
            return OrderResult(
                ok=False, status="rejected",
                message="纸面撮合必须提供参考价（price>0）。"
                        "策略引擎会传入 T+1 开盘价；手工下单请先填价格。")

        with _LOCK:
            st = self._state()
            rows = {p["code"]: p for p in self._positions_raw()}
            slip = self.slip_bps / 1e4

            if r.side == "buy":
                fill_px = r.price * (1 + slip)
                qty = round_lots(r.qty, mode="down")
                if qty < 1:
                    return OrderResult(ok=False, status="rejected",
                                       message="委托数量不足一手（100 股）")
                amount = qty * fill_px
                fee = calc_fee(amount, "buy", self.fee_bps, self.stamp_bps,
                               self.min_commission)
                need = amount + fee
                if need > st["cash"] + 1e-6:
                    return OrderResult(
                        ok=False, status="rejected",
                        message=(f"现金不足：需要 {need:,.2f} 元"
                                 f"（含费用 {fee:,.2f}），可用 {st['cash']:,.2f} 元"))
                st["cash"] = round(st["cash"] - need, 4)
                cur = rows.get(r.code)
                if cur:
                    old_qty = float(cur["qty"])
                    old_cost = float(cur.get("cost") or 0)
                    new_qty = old_qty + qty
                    # 成本含费用摊入，这样卖出时的盈亏是"真盈亏"
                    new_cost = ((old_qty * old_cost) + amount + fee) / new_qty
                    rows[r.code] = {**cur, "qty": new_qty, "avail_qty":
                                    float(cur.get("avail_qty") or 0) + qty,
                                    "cost": new_cost, "last_price": r.price}
                else:
                    rows[r.code] = {"code": r.code, "qty": qty, "avail_qty": qty,
                                    "cost": (amount + fee) / qty,
                                    "last_price": r.price}
            else:
                fill_px = r.price * (1 - slip)
                cur = rows.get(r.code)
                if not cur or float(cur["qty"]) <= 0:
                    return OrderResult(ok=False, status="rejected",
                                       message=f"没有 {r.code} 的持仓，无法卖出")
                have = float(cur["qty"])
                # 卖出不按整手取整：A 股允许零股卖出（尤其是清仓），
                # 强行向下取整会留下永远卖不掉的碎股。
                qty = min(int(abs(r.qty)), int(have))
                if qty < 1:
                    return OrderResult(ok=False, status="rejected",
                                       message="可卖数量不足 1 股")
                amount = qty * fill_px
                fee = calc_fee(amount, "sell", self.fee_bps, self.stamp_bps,
                               self.min_commission)
                st["cash"] = round(st["cash"] + amount - fee, 4)
                left = have - qty
                if left <= 0:
                    rows.pop(r.code, None)
                else:
                    rows[r.code] = {**cur, "qty": left,
                                    "avail_qty": max(0.0, float(cur.get("avail_qty") or 0) - qty),
                                    "last_price": r.price}

            _save_state(self.broker_id, st)
            db.replace_positions(self.user_id, self.broker_id,
                                 [{"code": v["code"], "qty": v["qty"],
                                   "avail_qty": v.get("avail_qty", v["qty"]),
                                   "cost": v.get("cost", 0),
                                   "last_price": v.get("last_price", 0),
                                   "market_value": v["qty"] * v.get("last_price", 0)}
                                  for v in rows.values()])

        return OrderResult(ok=True, status="filled",
                           broker_oid=f"paper-{int(time.time() * 1000)}",
                           filled=qty, avg_price=round(fill_px, 4), fee=fee,
                           message=f"纸面成交 {qty} 股 @ {fill_px:.3f}")

    def reset(self, capital: float | None = None) -> dict:
        """重置纸面账户（清仓 + 现金回到初始）。前端"重新开始"用。"""
        with _LOCK:
            cap = float(capital if capital is not None else self.capital)
            _save_state(self.broker_id, {"cash": cap, "frozen": 0.0,
                                         "created": now_ts(), "init_capital": cap})
            db.replace_positions(self.user_id, self.broker_id, [])
        return {"ok": True, "cash": cap}
