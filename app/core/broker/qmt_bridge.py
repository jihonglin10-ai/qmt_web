# -*- coding: utf-8 -*-
"""QMT / iQuant 本地文件桥通道（qmt_bridge）。

协议：`iq-agent-bridge/1.0`（与本机 iQuant 执行器一致）

  signals.json  网站 → 平台   交易意图（seq / expires_at / mode / orders / risk）
  report.json   平台 → 网站   回报 + 账户 + 持仓 + 成交
  HALT          网站 → 平台   急停（文件存在即拒单，不强制平仓）
  journal.jsonl 平台 → 两端   只增不改的审计流水

为什么不直连 xtquant
--------------------
本机实测（2026-09-22）：`XtQuantTrader.connect()` 返回 -1、xtdata 报
`not authenticated` —— 个人 iQuant 通常只开行情/财务权限，交易权限仅机构。
唯一可用路径是「平台内策略 passorder」，所以走文件桥。

★ 三条必须遵守的坑（来自实盘事故）
-----------------------------------
1. **seq 必须与平台 `executor_state.json` 的 `last_seq` 取大值 +1**。
   只读 signals.json 里的旧 seq，会在平台已处理到更大号时**永远被判
   "seq 未递增"而静默拒单** —— 链路全通、就是不成交，极难排查。
2. **`expires_at` 必填**（默认 120 秒）。平台重启后会读到陈旧信号，
   没有过期时间就会把昨天的单子当成今天的打出去。
3. **HALT 文件存在时绝不写信号**。急停是最后一道闸，不能绕。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from .. import db
from .base import BrokerAdapter, Account, OrderRequest, OrderResult, Position

log = logging.getLogger(__name__)

PROTOCOL = "iq-agent-bridge/1.0"
DEFAULT_EXPIRE_S = 120

# 平台侧的 pr_type：14 = 市价，11 = 限价（与 ai_bridge 的调用口径一致）
PR_MARKET = 14
PR_LIMIT = 11

DEFAULT_RISK = {
    "max_notional_per_order": 20_000.0,
    "max_notional_per_day": 60_000.0,
    "max_orders_per_day": 10,
    "allow_buy": True,
    "allow_sell": True,
}


def _load(path: Path) -> dict | None:
    try:
        if not path.exists():
            return None
        with path.open("r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("桥文件读取失败 %s: %s", path, exc)
        return None


def _save(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    tmp.replace(path)          # 原子替换：平台可能同时在读，不能让它读到半个文件


class QmtBridgeBroker(BrokerAdapter):
    """写 signals.json，读 report.json。"""

    kind = "qmt_bridge"

    def __init__(self, cfg: dict, user_id: str, broker_id: str) -> None:
        super().__init__(cfg, user_id, broker_id)
        self.bridge_dir = Path(str(self.cfg.get("bridge_dir") or r"D:\iq_bridge"))
        self.account_id = str(self.cfg.get("account_id") or "")
        self.expire_s = int(self.cfg.get("expire_s") or DEFAULT_EXPIRE_S)
        risk = dict(DEFAULT_RISK)
        risk.update(self.cfg.get("risk") or {})
        self.risk = risk

    # -- 路径 ---------------------------------------------------------------
    @property
    def sig_path(self) -> Path:
        return self.bridge_dir / "signals.json"

    @property
    def rep_path(self) -> Path:
        return self.bridge_dir / "report.json"

    @property
    def halt_path(self) -> Path:
        return self.bridge_dir / "HALT"

    @property
    def state_path(self) -> Path:
        return self.bridge_dir / "executor_state.json"

    # -- 内部 ---------------------------------------------------------------
    def _next_seq(self) -> int:
        """★ 与平台 last_seq 取大值 +1，不能只看 signals.json。"""
        a = int((_load(self.sig_path) or {}).get("seq", 0) or 0)
        b = int((_load(self.state_path) or {}).get("last_seq", 0) or 0)
        return max(a, b) + 1

    def _report(self) -> dict:
        return _load(self.rep_path) or {}

    # -- 接口 ---------------------------------------------------------------
    def test(self) -> dict:
        info: dict = {
            "ok": False, "mode": self.mode(),
            "bridge_dir": str(self.bridge_dir),
            "account": self.account_id,
        }
        if not self.bridge_dir.exists():
            info["message"] = (f"桥目录不存在：{self.bridge_dir}。"
                               "请确认 iQuant 执行器已部署，或填写正确路径。")
            return info
        if self.halt_path.exists():
            info["message"] = "检测到 HALT 急停文件，执行器会拒绝所有委托。请先解除急停。"
            info["halted"] = True
            return info

        rep = self._report()
        if not rep:
            info["message"] = ("桥目录存在但读不到 report.json —— "
                               "执行器可能没运行（它每隔几秒会刷新该文件）。")
            return info

        age = None
        try:
            mtime = datetime.fromtimestamp(self.rep_path.stat().st_mtime)
            age = round((datetime.now() - mtime).total_seconds(), 1)
        except OSError:
            pass
        info.update({
            "ok": age is not None and age <= 60,
            "report_age_s": age,
            "last_seq": rep.get("last_seq"),
            "account": rep.get("account") or self.account_id,
            "positions": len(rep.get("positions") or []),
        })
        if info["ok"]:
            info["message"] = f"执行器在线（report.json {age}s 前刷新）"
        else:
            info["message"] = (f"report.json 已 {age}s 未刷新 —— 执行器可能已停止。"
                               "请检查 iQuant 里策略是否处于「模型交易 + 实盘」运行中。")
        return info

    def account(self) -> Account:
        rep = self._report()
        acc = rep.get("account_detail") or rep.get("account") or {}
        if isinstance(acc, str):        # 老版本 report 里 account 是字符串
            acc = {}
        cash = float(acc.get("available") or acc.get("cash") or 0)
        mv = float(acc.get("market_value") or 0)
        nav = float(acc.get("total") or acc.get("nav") or (cash + mv))
        frozen = float(acc.get("frozen") or 0)
        if mv == 0 and rep.get("positions"):
            mv = sum(float(p.get("total") or 0) * float(p.get("mark_price") or 0)
                     for p in rep["positions"])
            nav = nav if nav > 0 else cash + mv
        return Account(cash=cash, nav=nav, market_value=mv, frozen=frozen)

    def positions(self) -> list[Position]:
        out = []
        for p in self._report().get("positions") or []:
            qty = float(p.get("total") or 0)
            px = float(p.get("mark_price") or 0)
            out.append(Position(code=p.get("code", ""), qty=qty,
                                avail_qty=float(p.get("can_use") or 0),
                                cost=float(p.get("cost") or 0),
                                last_price=px, market_value=qty * px))
        return out

    def submit(self, req: OrderRequest) -> OrderResult:
        try:
            r = req.normalized()
        except ValueError as exc:
            return OrderResult(ok=False, status="rejected", message=str(exc))

        if self.halt_path.exists():
            return OrderResult(ok=False, status="rejected",
                               message="HALT 急停文件存在，已拒绝委托（这是安全闸，不是故障）")

        if self.dry_run:
            # 空跑也要写信号，让执行器自己按 DRY_RUN 处理并回报 ——
            # 这样能验证整条链路，而不是在网站侧假装成功。
            pass

        order = {
            "code": r.code,
            "side": "BUY" if r.side == "buy" else "SELL",
            "volume": int(r.qty),
            "pr_type": PR_LIMIT if r.price > 0 else PR_MARKET,
            "price": float(r.price) if r.price > 0 else -1.0,
            "remark": (r.remark or "quantpulse")[:100],
        }
        now = datetime.now()
        payload = {
            "protocol": PROTOCOL,
            "seq": self._next_seq(),
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "expires_at": (now + timedelta(seconds=self.expire_s)).strftime("%Y-%m-%d %H:%M:%S"),
            "mode": self.mode(),
            "account": self.account_id,
            "orders": [order],
            "risk": dict(self.risk),
            "source": "quantpulse",
        }
        try:
            _save(self.sig_path, payload)
        except OSError as exc:
            return OrderResult(ok=False, status="rejected",
                               message=f"写信号文件失败：{exc}")

        return OrderResult(
            ok=True, status="submitted",
            broker_oid=f"seq{payload['seq']}",
            filled=0.0, avg_price=0.0, fee=0.0,
            message=(f"已写入 signals.json seq={payload['seq']}"
                     f"（{payload['mode']}，{self.expire_s}s 内有效）。"
                     "成交回报请查 report.json。"))

    def clear_halt(self) -> dict:
        """解除急停。前端「解除急停」按钮调用。"""
        try:
            if self.halt_path.exists():
                os.remove(self.halt_path)
            return {"ok": True, "message": "急停已解除"}
        except OSError as exc:
            return {"ok": False, "message": f"解除急停失败：{exc}"}

    def set_halt(self, reason: str = "") -> dict:
        try:
            self.bridge_dir.mkdir(parents=True, exist_ok=True)
            self.halt_path.write_text(reason or f"halted at {now_iso()}", encoding="utf-8")
            return {"ok": True, "message": "已建立 HALT 急停文件"}
        except OSError as exc:
            return {"ok": False, "message": f"建立急停失败：{exc}"}


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
