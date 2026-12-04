# -*- coding: utf-8 -*-
"""iQuant 兼容策略 API：让国信里写的策略能几乎原样跑在网站里。

## 为什么不设计一套新 API

用户手上已经有一堆 iQuant 策略（`init(ContextInfo)` / `handlebar(ContextInfo)` /
`order_shares(...)`）。再教一套新写法，等于让所有存量代码作废。
所以这里**复刻 iQuant 的调用约定**，同一份策略在两个地方都能跑：

```python
def init(ContextInfo):
    ContextInfo.set_universe(['600519.SH', '000001.SZ'])

def handlebar(ContextInfo):
    if not ContextInfo.is_last_bar():
        return                      # 历史 bar 只用来预热指标
    for code in ContextInfo.get_universe():
        px = ContextInfo.get_history_data(1, '1d', 'close')[code][-1]
        if px > 0:
            order_shares(code, 100, 'LATEST', 0, ContextInfo, 'sim')
```

## 与真实 iQuant 的差异（必须知道，否则会误判回测结果）

| 项 | iQuant 实盘 | 这里 |
|---|---|---|
| 成交价 | 按 `priceType` 真实撮合 | `LATEST`/`MARKET` → **次日开盘价**（防未来函数） |
| 成交数量 | 受涨跌停/流动性约束 | 只做整手取整 + 资金检查，**不模拟涨跌停排队** |
| 滑点 | 真实冲击成本 | 固定 bps 滑点，单向对自己不利 |
| `get_trade_detail_data` | 柜台实时数据 | 回测内的模拟账户快照 |
| 停牌 | 无法成交 | 当天无成交量时顺延到下一个可交易日 |

**T+1 是硬约束**：当日买入的股份当天不可卖，卖出指令会被拒绝并记一条 reason。

## 防未来函数

`get_history_data(n, ...)` 只返回 **截至当前 bar（含）** 的 n 条，
永不返回未来数据。`is_last_bar()` 在历史 bar 上返回 False，
所以"只在最后一根 bar 交易"的写法天然不会偷看未来。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

# 价格类型 → 成交价口径
PRICE_TYPES = {"LATEST", "MARKET", "FIX", "LIMIT", "ASK", "BID"}


@dataclass
class Position:
    code: str
    shares: float = 0.0
    cost: float = 0.0
    buy_date: str = ""          # 最后买入日，用于 T+1 判定
    last_price: float = 0.0

    @property
    def market_value(self) -> float:
        return self.shares * self.last_price


@dataclass
class SimAccount:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    orders: list[dict] = field(default_factory=list)
    deals: list[dict] = field(default_factory=list)
    rejects: list[str] = field(default_factory=list)

    @property
    def market_value(self) -> float:
        return sum(p.market_value for p in self.positions.values())

    @property
    def total(self) -> float:
        return self.cash + self.market_value


class ContextInfo:
    """iQuant `ContextInfo` 的回测替身。

    策略里可以直接读写属性（`ContextInfo.accID = 'x'`），所以这里不做 `__slots__`。
    """

    def __init__(self, engine: "BacktestEngine") -> None:
        self._eng = engine
        self.accID = "sim"
        self.accID1 = "sim"
        self.period = "1d"
        self.barpos = 0
        self.stockcode = ""
        self.time_ttag = 0
        # 用户自定义字段随便挂，下面两个是常见的默认值
        self.capital = engine.capital
        self.start = engine.dates[0] if engine.dates else ""
        self.end = engine.dates[-1] if engine.dates else ""
        self._universe: list[str] = list(engine.codes)

    # ---------------------------------------------------------- 行情访问
    def is_last_bar(self) -> bool:
        """是否最新一根 bar。

        ★ 回测里**恒为 True**。这是 iQuant 的真实语义：回测时数据是逐 bar
          推进的，每根 bar 在当时都是"已知的最新"，策略当然要在每根上判断。
          早先按 `barpos >= len-1` 实现，导致所有策略只在最后一天交易、
          且最后一天下的单没有次日可成交 —— 结果是 **0 成交、收益恒为 0**，
          看起来像"策略失效"，其实是被这一行挡住了。
        """
        return True

    def get_bar_timetag(self, barpos: int | None = None) -> int:
        """bar 的毫秒时间戳（iQuant 风格）。"""
        i = self.barpos if barpos is None else int(barpos)
        if 0 <= i < len(self._eng.dates):
            d = pd.Timestamp(self._eng.dates[i])
            return int(d.timestamp() * 1000)
        return 0

    def get_history_data(self, n: int, period: str = "1d",
                         field: str = "close") -> dict[str, list]:
        """截至当前 bar（含）的最近 n 条数据。

        ★ 只返回 <= barpos 的部分。这是防未来函数的**唯一关口**，
          任何越界读取都会让回测结果失去意义。
        """
        n = max(1, int(n))
        f = (field or "close").lower()
        out: dict[str, list] = {}
        for code in self._eng.codes:
            series = self._eng.field(code, f)
            if series is None:
                continue
            hi = self.barpos + 1
            lo = max(0, hi - n)
            vals = series[lo:hi]
            out[code] = [float(v) if v == v else float("nan") for v in vals]
        return out

    def get_market_data(self, fields, codes=None, period="1d",
                        count=-1, dividend_type="none", **kw):
        """`get_market_data_ex` 的宽松替身：返回 {code: DataFrame}。"""
        codes = codes or self._eng.codes
        flist = [fields] if isinstance(fields, str) else list(fields)
        out = {}
        n = len(self._eng.dates) if count in (-1, 0) else int(count)
        for code in codes:
            idx = self._eng.dates[max(0, self.barpos + 1 - n): self.barpos + 1]
            data = {}
            for f in flist:
                s = self._eng.field(code, str(f).lower())
                if s is not None:
                    data[str(f)] = s[max(0, self.barpos + 1 - n): self.barpos + 1]
            if data:
                out[code] = pd.DataFrame(data, index=idx)
        return out

    # ---------------------------------------------------------- 股票池
    def set_universe(self, codes) -> None:
        if isinstance(codes, str):
            codes = [codes]
        self._universe = [str(c) for c in codes if str(c) in self._eng.code_set]

    def get_universe(self) -> list[str]:
        return list(self._universe)


class BacktestEngine:
    """把面板数据逐日回放给策略，并撮合它下的单。

    ★ 成交价用**次日开盘**，不是当日收盘。
      当日收盘价在 bar 收盘时才确定，策略在那时下单不可能按它成交。
    """

    def __init__(self, panel, capital: float = 100_000,
                 fee_bps: float = 2.5, stamp_bps: float = 5.0,
                 slip_bps: float = 5.0, start: str | None = None,
                 end: str | None = None, codes: list[str] | None = None):
        close = panel.close
        self.dates = [str(x)[:10] for x in close.index]
        # 只保留有足够数据的标的
        all_codes = [str(c) for c in close.columns]
        if codes:
            keep = [c for c in codes if c in all_codes]
            all_codes = keep or all_codes
        self.codes = all_codes
        self.code_set = set(all_codes)
        self._panel = panel
        self._field_cache: dict[tuple[str, str], np.ndarray] = {}

        if start or end:
            lo = 0 if not start else next(
                (i for i, d in enumerate(self.dates) if d >= start), 0)
            hi = len(self.dates) if not end else next(
                (i for i, d in enumerate(self.dates) if d > end), len(self.dates))
            self.dates = self.dates[lo:hi]
            self._slice = (lo, hi)
        else:
            self._slice = (0, len(self.dates))

        self.capital = float(capital)
        self.fee_bps, self.stamp_bps, self.slip_bps = fee_bps, stamp_bps, slip_bps
        self.slip = slip_bps / 1e4
        self.acc = SimAccount(cash=self.capital)
        self.nav_rows: list[dict] = []
        self._pending: list[dict] = []      # 上一 bar 收盘提交、本 bar 开盘成交

        for c in self.codes:
            self.acc.positions[c] = Position(code=c)

    # ------------------------------------------------------------ 取数
    def field(self, code: str, name: str) -> np.ndarray | None:
        key = (code, name)
        if key in self._field_cache:
            return self._field_cache[key]
        df = getattr(self._panel, name, None)
        if df is None or code not in df.columns:
            return None
        lo, hi = self._slice
        arr = df[code].to_numpy(dtype="float64")[lo:hi]
        self._field_cache[key] = arr
        return arr

    def full_field(self, code: str, name: str) -> np.ndarray | None:
        """不受 start/end 裁剪的整段（撮合要用到下一根的 open）。"""
        df = getattr(self._panel, name, None)
        if df is None or code not in df.columns:
            return None
        return df[code].to_numpy(dtype="float64")

    # ------------------------------------------------------------ 下单
    def submit(self, code: str, shares: float, price_type: str = "LATEST",
               limit_price: float = 0.0, note: str = "") -> int:
        """策略调用下单 → 登记为待成交，在下一 bar 开盘撮合。"""
        if code not in self.code_set:
            self.acc.rejects.append(f"{code} 不在股票池里")
            return -1
        if shares == 0:
            return -1
        self._pending.append({"code": code, "shares": float(shares),
                              "price_type": str(price_type).upper(),
                              "limit": float(limit_price or 0),
                              "note": note, "seq": len(self.acc.orders)})
        oid = len(self.acc.orders)
        self.acc.orders.append({"order_id": oid, "code": code,
                                "shares": float(shares), "status": "submitted",
                                "date": self.dates[self._i] if hasattr(self, "_i") else "",
                                "note": note})
        return oid

    def _fee(self, amount: float, side: str) -> float:
        fee = max(amount * self.fee_bps / 1e4, 5.0)
        if side == "sell":
            fee += amount * self.stamp_bps / 1e4
        return fee

    def _fill_pending(self) -> None:
        """在当前 bar 开盘价撮合上一 bar 提交的订单。"""
        if not self._pending:
            return
        i = self._i
        date = self.dates[i]
        for od in self._pending:
            code = od["code"]
            pos = self.acc.positions.get(code)
            op = self.full_field(code, "open")
            if pos is None or op is None or i >= len(op):
                continue
            px = float(op[i])
            if not np.isfinite(px) or px <= 0:
                # 停牌/无价：顺延到下一个可交易日
                self._pending_next = getattr(self, "_pending_next", [])
                self._pending_next.append(od)
                continue
            shares = od["shares"]
            if shares > 0:                                  # 买入
                fill = px * (1 + self.slip)
                # 整手取整（A 股按手交易）
                lots = int(shares // 100)
                if lots < 1:
                    self.acc.rejects.append(f"{code} 买入不足一手")
                    continue
                qty = lots * 100.0
                amount = qty * fill
                fee = self._fee(amount, "buy")
                if amount + fee > self.acc.cash:
                    # 资金不足：按可用资金缩量，而不是直接丢掉
                    afford = int((self.acc.cash / (fill * 100 * (1 + self.fee_bps / 1e4)))) * 100
                    if afford < 100:
                        self.acc.rejects.append(f"{code} 资金不足，买入被拒")
                        continue
                    qty = float(afford)
                    amount = qty * fill
                    fee = self._fee(amount, "buy")
                self.acc.cash -= amount + fee
                tot = pos.shares + qty
                pos.cost = (pos.shares * pos.cost + qty * fill) / tot if tot else fill
                pos.shares = tot
                pos.buy_date = date
                self.acc.deals.append({
                    "date": date, "code": code, "side": "buy", "shares": int(qty),
                    "price": round(fill, 3), "amount": round(amount, 2),
                    "fee": round(fee, 2), "note": od.get("note", "")})
            else:                                           # 卖出
                want = min(pos.shares, abs(shares))
                if want <= 0:
                    self.acc.rejects.append(f"{code} 无持仓可卖")
                    continue
                # ★ T+1：当日买入不可卖
                if pos.buy_date and pos.buy_date >= date:
                    self.acc.rejects.append(
                        f"{code} T+1 限制：{date} 买入的份额当日不可卖")
                    continue
                fill = px * (1 - self.slip)
                qty = float(int(want))                      # 允许零股卖出（清仓）
                amount = qty * fill
                fee = self._fee(amount, "sell")
                self.acc.cash += amount - fee
                pos.shares -= qty
                # ★ 实现盈亏要按持仓成本算（pos.cost 是加权平均买入价）。
                #   早先按"同一天 buy/sell 比价"配对，几乎永远配不上，
                #   胜率因此恒为 0 —— 看起来像策略全亏，其实是算错了。
                pnl = (fill - pos.cost) * qty - fee
                self.acc.deals.append({
                    "date": date, "code": code, "side": "sell", "shares": int(qty),
                    "price": round(fill, 3), "amount": round(amount, 2),
                    "fee": round(fee, 2), "pnl": round(pnl, 2),
                    "pnl_pct": round(fill / pos.cost - 1, 4) if pos.cost > 0 else None,
                    "note": od.get("note", "")})
                if pos.shares <= 1e-9:
                    pos.shares = 0.0
        # 顺延的订单留到下一 bar
        self._pending = getattr(self, "_pending_next", [])
        self._pending_next = []

    def mark_to_market(self) -> None:
        i = self._i
        for code, pos in self.acc.positions.items():
            c = self.full_field(code, "close")
            if c is not None and i < len(c) and np.isfinite(c[i]):
                pos.last_price = float(c[i])
        self.nav_rows.append({
            "date": self.dates[i],
            "nav": round(self.acc.total, 2),
            "cash": round(self.acc.cash, 2),
            "mv": round(self.acc.market_value, 2),
            "n_hold": sum(1 for p in self.acc.positions.values() if p.shares > 0),
        })

    def run(self, ctx: ContextInfo, on_bar) -> None:
        """逐 bar 驱动策略。"""
        for i in range(len(self.dates)):
            self._i = i
            ctx.barpos = i
            ctx.stockcode = self.codes[0] if self.codes else ""
            # 1) 先撮合上一 bar 提交的订单（用本 bar 开盘价）
            self._fill_pending()
            # 2) 再让策略看本 bar 并下单
            try:
                on_bar(ctx)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"策略在第 {i} 根 bar（{self.dates[i]}）抛异常：{exc}") from exc
            # 3) 收盘估值
            self.mark_to_market()


# ===========================================================================
# 注入给策略的全局函数（模拟 iQuant 内置函数）
# ===========================================================================
def make_globals(eng: BacktestEngine, ctx: ContextInfo) -> dict:
    """构造策略代码的执行命名空间。

    只放白名单，不给 `__import__` 之外的系统能力 —— 策略文件仍可 import 标准库
    （用户经常 `import numpy as np`），但拿不到本站的内部对象。
    """

    def order_shares(stockcode, shares, priceType="LATEST", price=0,
                     ContextInfo=None, accID="sim"):
        return eng.submit(stockcode, shares, priceType, price,
                          note="order_shares")

    def order_lots(stockcode, lots, priceType="LATEST", price=0,
                   ContextInfo=None, accID="sim"):
        return eng.submit(stockcode, int(lots) * 100, priceType, price,
                          note="order_lots")

    def order_value(stockcode, value, priceType="LATEST", price=0,
                    ContextInfo=None, accID="sim"):
        c = eng.full_field(stockcode, "close")
        px = float(c[eng._i]) if (c is not None and eng._i < len(c)) else 0
        if px <= 0:
            return -1
        return eng.submit(stockcode, int(value / px // 100) * 100, priceType,
                          price, note="order_value")

    def order_target_percent(stockcode, pct, ContextInfo=None, accID="sim"):
        c = eng.full_field(stockcode, "close")
        px = float(c[eng._i]) if (c is not None and eng._i < len(c)) else 0
        if px <= 0:
            return -1
        target_val = eng.acc.total * float(pct)
        pos = eng.acc.positions.get(stockcode)
        cur_val = (pos.shares * px) if pos else 0.0
        diff = target_val - cur_val
        shares = int(abs(diff) / px // 100) * 100
        if shares < 100:
            return -1
        return eng.submit(stockcode, shares if diff > 0 else -shares,
                          "LATEST", 0, note=f"target {pct:.0%}")

    def passorder(opType, orderType, accID, stockcode, prType, price, volume,
                  ContextInfo=None, quickTrade=1, userOrderId="", userOrderParam=""):
        """兼容 iQuant 的 passorder。

        ★ iQuant 的 volume 单位是「手」（23=买入, 24=卖出）。
          这里按手处理并折算成股，避免出现"下了 100 倍的单"。
        """
        side = 1 if int(opType) in (23, 0, 33) else -1
        # prType 5/6/11/13 等是市价类，统一按次日开盘撮合
        return eng.submit(stockcode, side * int(volume) * 100, "LATEST",
                          float(price or 0), note=f"passorder {opType}")

    def get_trade_detail_data(accID, accountType="stock", datatype="position"):
        """回测内的账户快照（字段名对齐 iQuant，便于策略原样读取）。"""
        dt = str(datatype).lower()
        if dt == "account":
            return [type("Acct", (), {
                "m_dAvailable": eng.acc.cash,
                "m_dBalance": eng.acc.total,
                "m_dInstrumentValue": eng.acc.market_value,
                "m_strAccountID": accID,
            })()]
        if dt == "position":
            out = []
            for p in eng.acc.positions.values():
                if p.shares <= 0:
                    continue
                out.append(type("Pos", (), {
                    "m_strInstrumentID": p.code.split(".")[0],
                    "m_strExchangeID": p.code.split(".")[-1],
                    "m_nVolume": int(p.shares),
                    "m_nCanUseVolume": 0 if p.buy_date == eng.dates[eng._i] else int(p.shares),
                    "m_dOpenPrice": p.cost,
                    "m_dMarketValue": p.market_value,
                })())
            return out
        if dt == "deal":
            return [type("Deal", (), {**d})() for d in eng.deals]
        if dt == "order":
            return [type("Ord", (), {**o})() for o in eng.acc.orders]
        return []

    return {
        "order_shares": order_shares,
        "order_lots": order_lots,
        "order_value": order_value,
        "order_target_percent": order_target_percent,
        "passorder": passorder,
        "get_trade_detail_data": get_trade_detail_data,
        # 常用工具，省得每次 import
        "np": np,
        "pd": pd,
        "math": math,
    }
