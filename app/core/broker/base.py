# -*- coding: utf-8 -*-
"""下单通道抽象层。

设计原则
========
1. **策略层永远不 import 具体券商实现**，只认 `BrokerAdapter` 这五个方法。
   换券商 = 加一个文件，不动策略代码。
2. **所有金额/股数用 float，但落库前按整股取整**：A 股最小交易单位是股，
   传小数股到柜台会被拒，而"部分成功"最难对账。
3. **不在这一层做风控**。风控在 `strategy.guard`，这里只负责"把单子送出去"。
   混在一起会导致：回测复用不了风控、下单层又要知道策略语义，两头都乱。

三个实现
--------
| kind | 用途 | 真实下单 |
|---|---|---|
| `paper` | 纸面撮合，本地记账 | 否（模拟成交） |
| `qmt_bridge` | 写 signals.json 给本机 iQuant 执行器 | 是（需平台运行执行器） |
| `http` | POST 到用户自己的下单服务 | 是（需对方实现） |

★ 安全默认：`paper` 的 `dry_run` 默认 True，`qmt_bridge` 默认也是 DRY_RUN。
   要真下单必须显式把 `mode` 改成 `LIVE` 并在前端二次确认 ——
   "默认不碰钱"是这个模块最重要的设计决定。
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class Account:
    """账户快照。

    ★ `cash` 是**可用资金**，`nav` 是**总权益**，两者不能混用：
      - 判"下得起几手"用 cash；
      - 算仓位比例/熔断用 nav。
      混用会导致超买（账上 3 万现金却按 10 万净值下买单）。
    """
    cash: float = 0.0
    nav: float = 0.0
    market_value: float = 0.0
    frozen: float = 0.0
    currency: str = "CNY"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Position:
    code: str
    qty: float
    avail_qty: float = 0.0
    cost: float = 0.0
    last_price: float = 0.0
    market_value: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class OrderRequest:
    """一笔委托请求。`qty` 单位是**股**（不是手）。"""
    code: str
    side: str                      # buy | sell
    qty: float
    price: float = 0.0             # 0 = 让对方按最新价/市价处理
    remark: str = ""

    def normalized(self) -> "OrderRequest":
        side = (self.side or "").strip().lower()
        if side not in ("buy", "sell"):
            raise ValueError(f"side 只能是 buy/sell，收到 {self.side!r}")
        qty = abs(float(self.qty))
        if qty < 1:
            raise ValueError(f"委托数量必须 ≥ 1 股，收到 {self.qty}")
        return OrderRequest(code=str(self.code).strip(), side=side,
                            qty=float(int(qty)), price=float(self.price or 0.0),
                            remark=str(self.remark or "")[:120])


@dataclass
class OrderResult:
    ok: bool
    status: str = "submitted"      # submitted|filled|rejected
    broker_oid: str = ""
    filled: float = 0.0
    avg_price: float = 0.0
    fee: float = 0.0
    message: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 抽象基类
# ---------------------------------------------------------------------------
class BrokerAdapter(ABC):
    """下单通道必须实现的五件事。"""

    kind: str = "base"

    def __init__(self, cfg: dict[str, Any], user_id: str, broker_id: str) -> None:
        self.cfg = dict(cfg or {})
        self.user_id = user_id
        self.broker_id = broker_id

    # -- 生命周期 -----------------------------------------------------------
    @abstractmethod
    def test(self) -> dict:
        """连通性自检。

        Returns:
            {"ok": bool, "message": str, ...附加信息}
            实现里**不要抛异常**：自检失败是正常返回，不是程序错误。
        """

    @abstractmethod
    def account(self) -> Account:
        """账户快照。取不到时返回全 0 的 Account，不要抛。"""

    @abstractmethod
    def positions(self) -> list[Position]:
        """当前持仓。"""

    # -- 交易 ---------------------------------------------------------------
    @abstractmethod
    def submit(self, req: OrderRequest) -> OrderResult:
        """提交委托。失败用 `OrderResult(ok=False, message=...)` 返回。"""

    def cancel(self, broker_oid: str) -> bool:
        """撤单。默认不支持。"""
        return False

    # -- 便捷 ---------------------------------------------------------------
    @property
    def dry_run(self) -> bool:
        """是否空跑。默认 True —— 新通道默认不碰钱。"""
        return bool(self.cfg.get("dry_run", True))

    def mode(self) -> str:
        return "DRY_RUN" if self.dry_run else "LIVE"


# ---------------------------------------------------------------------------
# 费用模型（paper 与"预估手续费"共用）
# ---------------------------------------------------------------------------
DEFAULT_FEE_BPS = 2.5       # 佣金 万 2.5
DEFAULT_STAMP_BPS = 5.0     # 印花税 千 0.5（仅卖出）
DEFAULT_SLIP_BPS = 5.0      # 滑点 千 0.5
MIN_COMMISSION = 5.0        # 券商最低佣金 5 元（实测约 5 元/笔）
LOT = 100                   # A 股一手 = 100 股


def calc_fee(amount: float, side: str, fee_bps: float = DEFAULT_FEE_BPS,
             stamp_bps: float = DEFAULT_STAMP_BPS,
             min_commission: float = MIN_COMMISSION) -> float:
    """单边费用。买入只有佣金，卖出多一道印花税。"""
    if amount <= 0:
        return 0.0
    commission = max(amount * fee_bps / 1e4, min_commission if amount > 0 else 0.0)
    stamp = amount * stamp_bps / 1e4 if side == "sell" else 0.0
    return round(commission + stamp, 2)


def round_lots(qty: float, lot: int = LOT, mode: str = "down") -> int:
    """按整手取整。卖出允许零股（清仓时必须能卖干净）。"""
    q = int(abs(qty))
    if mode == "down":
        return (q // lot) * lot
    return q


def now_ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
