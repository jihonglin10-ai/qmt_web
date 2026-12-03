# -*- coding: utf-8 -*-
"""分钟级回测：把执行时点与日内风控放到分钟粒度。

## 为什么做「分钟级」而不是「分钟频因子」

把因子搬到分钟频是另一件事（需要分钟面板、分钟 IC、更高的噪声），
**本模块不做**。它回答的是另一个更实际的问题：

> 同样的选股，如果买入不在开盘、卖出不在收盘，
> 而是在盘中某个时点、跌破某个阈值就立刻走，结果会差多少？

## ★ A 股 T+1 是本模块最重要的约束

「当天买入、当天跌破止损就卖出」在 A 股是**不合规的**（T+1）。
所以这里的规则是：

* **T 日**按 `entry_time`（默认 09:35）买入 → 当天**不可卖**，只能持有过夜；
* **T+1 及以后**，逐分钟检查止损/止盈/移动止盈，触发即在**当分钟**卖出；
* 调仓日的卖出也在 `entry_time` 执行，与买入同一时点。

这条约束会显著改变结果 —— 如果写成 T+0，5 天样本能刷出很漂亮的数字，
但那笔钱实盘根本赚不到。宁可数字难看，也不要造一个不可能的曲线。

## 数据前提

依赖 `intraday.build_minute_panel()` 的分钟数据。本机个股通常只有
**最近约 5 个交易日**的 1 分钟线，所以输出里的 `window` 会如实报出
样本天数，并在 `notes` 里提醒"样本不足，不能当成策略有效性结论"。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .backtest import BacktestConfig, build_score
from .evaluate import tradable_mask

log = logging.getLogger(__name__)

TRADING_MINUTES = 240


@dataclass
class MinuteCfg:
    """分钟级回测参数。刻意只留必要项，避免参数空间过大导致过拟合。"""
    capital: float = 100_000.0
    top_n: int = 4
    rebalance_every: int = 5
    entry_time: str = "09:35"      # 调仓执行时点（买入与同日卖出都用它）
    stop_loss: float = 0.0         # 相对成本，0 = 关闭
    take_profit: float = 0.0
    trailing_stop: float = 0.0     # 相对最高价回撤
    fee_bps: float = 2.5
    stamp_bps: float = 5.0
    slip_bps: float = 5.0
    min_price: float = 1.0
    min_amount: float = 1e7
    min_list_days: int = 60

    # 从日线 BacktestConfig 转过来，保证选股口径一致
    @classmethod
    def from_bt(cls, cfg: BacktestConfig, **over) -> "MinuteCfg":
        base = cls(
            capital=cfg.capital, top_n=cfg.top_n,
            rebalance_every=cfg.rebalance_every,
            stop_loss=cfg.stop_loss, take_profit=cfg.take_profit,
            trailing_stop=cfg.trailing_stop,
            fee_bps=cfg.fee_bps, stamp_bps=cfg.stamp_bps, slip_bps=cfg.slip_bps,
            min_price=cfg.min_price, min_amount=cfg.min_amount,
            min_list_days=cfg.min_list_days,
        )
        for k, v in over.items():
            if hasattr(base, k) and v is not None:
                setattr(base, k, v)
        return base


def _fee(amount: float, side: str, cfg: MinuteCfg) -> float:
    if amount <= 0:
        return 0.0
    commission = max(amount * cfg.fee_bps / 1e4, 5.0)
    stamp = amount * cfg.stamp_bps / 1e4 if side == "sell" else 0.0
    return commission + stamp


def _align_minutes(minutes: dict[str, pd.DataFrame]) -> tuple[list, dict[str, pd.Series]]:
    """把所有标的的分钟序列对齐到统一时间轴（各自 ffill）。

    停牌/无成交的标的会沿用上一分钟价，而不是留 NaN ——
    留 NaN 会让"当天没成交"变成"价格缺失"，误导风控判断。
    """
    idx = sorted({t for df in minutes.values() for t in df.index})
    aligned: dict[str, pd.Series] = {}
    for code, df in minutes.items():
        s = df["close"].reindex(idx)
        s = s.ffill()
        aligned[code] = s
    return idx, aligned


def run(daily, minutes: dict[str, pd.DataFrame], factors: list[pd.DataFrame],
        cfg: MinuteCfg) -> dict:
    """跑一次分钟级回测。

    Args:
        daily: 日线面板（用来算信号与可交易掩码，与日线回测同口径）
        minutes: {code: DataFrame(index=datetime, ohlcv)}
        factors: 因子矩阵列表（日频），与 `backtest.build_score` 共用
        cfg: 分钟回测参数

    Returns:
        结果字典：metrics / nav / trades / window / notes
    """
    if not minutes:
        raise ValueError("没有分钟数据可用")

    # ---- 1. 信号：复用日线回测算分，保证 top_n 选出来的是同一批票 ----
    bt_cfg = BacktestConfig(
        capital=cfg.capital, top_n=cfg.top_n, rebalance_every=cfg.rebalance_every,
        score_weights=[1.0] * len(factors), score_directions=[1] * len(factors),
        min_price=cfg.min_price, min_amount=cfg.min_amount,
        min_list_days=cfg.min_list_days, benchmark="none",
    )
    score = build_score(daily, factors, bt_cfg)
    mask = tradable_mask(daily, min_price=cfg.min_price,
                         min_amount=cfg.min_amount,
                         min_list_days=cfg.min_list_days)
    d_dates = [str(x)[:10] for x in daily.close.index]
    d_codes = [str(c) for c in daily.close.columns]
    code_pos = {c: i for i, c in enumerate(d_codes)}

    minutes = {c: df for c, df in minutes.items() if c in code_pos}
    if not minutes:
        raise ValueError("分钟数据里的标的与日线面板没有交集")

    times, px = _align_minutes(minutes)
    if len(times) < 20:
        raise ValueError(f"分钟时间点太少（{len(times)} 个），无法回测")

    # ---- 2. 逐分钟推进 ----
    #
    # ★ 这里有个容易写错的地方（改过一版）：风控必须是「每一个分钟点」都查，
    #   不能只在 entry_time 之后查。否则把 entry_time 设成 14:00，
    #   上午 09:30 的跳空低开就完全不会被止损看到 —— 曲线会凭空好看。
    cash = float(cfg.capital)
    holdings: dict[str, dict] = {}
    trades: list[dict] = []
    nav_daily: list[dict] = []
    day_count = 0
    last_day = None
    entry_hm = cfg.entry_time
    slip = cfg.slip_bps / 1e4

    # 每个自然日的最后一个分钟点 → 日终估值用
    day_last: dict = {}
    for t in times:
        day_last[t.date()] = t

    # 信号新鲜度：日线最后一根 vs 分钟窗口首日。
    # ★ 本机常见情况：日线数据到 2024，分钟数据只有最近几天（2026），
    #   这时每次调仓都会退化成"用日线最后一天的信号反复下单"。
    #   必须把"信号落后多少天"报出来，否则用户会拿一个语义错位的结果当真。
    stale_max = 0

    def _mark(t) -> float:
        """按时间点 t 估值持仓市值。"""
        mv = 0.0
        for code, pos in holdings.items():
            v = px[code].get(t)
            if v is not None and np.isfinite(v):
                mv += pos["shares"] * float(v)
        return mv

    def _sell(code: str, t, price: float, reason: str) -> None:
        nonlocal cash
        pos = holdings.get(code)
        if not pos or pos["shares"] <= 0:
            return
        fill = price * (1 - slip)
        amount = pos["shares"] * fill
        fee = _fee(amount, "sell", cfg)
        cash += amount - fee
        trades.append({
            "dt": t.strftime("%Y-%m-%d %H:%M"), "code": code, "side": "sell",
            "shares": int(pos["shares"]), "price": round(fill, 3),
            "amount": round(amount, 2), "fee": round(fee, 2),
            "reason": reason,
            "hold_min": int((t - pos["buy_dt"]).total_seconds() // 60),
            # ★ hold_min 含隔夜（一次 2 天的持仓会显示 ~2900 分钟），
            #   看"持仓久期"要用交易日数，否则会误以为持仓了几十个小时。
            "hold_days": int(day_count - pos["buy_di"]),
            "pnl_pct": round(fill / pos["cost"] - 1, 4) if pos["cost"] > 0 else None,
        })
        holdings.pop(code, None)

    def _buy(code: str, t, fill: float, shares: float) -> None:
        nonlocal cash
        amount = shares * fill
        fee = _fee(amount, "buy", cfg)
        cash -= amount + fee
        pos = holdings.get(code)
        if pos:                              # 加仓：成本按加权平均，买入日不变
            tot = pos["shares"] + shares
            pos["cost"] = (pos["shares"] * pos["cost"] + shares * fill) / tot
            pos["shares"] = tot
        else:
            holdings[code] = {"shares": shares, "cost": fill, "buy_day": t.date(),
                              "buy_dt": t, "buy_di": day_count, "high": fill}
        trades.append({
            "dt": t.strftime("%Y-%m-%d %H:%M"), "code": code, "side": "buy",
            "shares": int(shares), "price": round(fill, 3),
            "amount": round(amount, 2), "fee": round(fee, 2),
            "reason": "建仓" if not pos else "加仓",
            "hold_min": None, "pnl_pct": None,
        })

    for t in times:
        day = t.date()
        hm = t.strftime("%H:%M")
        if day != last_day:
            last_day = day
            day_count += 1

        # ---- 2a. 逐分钟风控：只对「T 日之前买入」的持仓生效（A 股 T+1）----
        for code in list(holdings):
            pos = holdings[code]
            if pos["buy_day"] >= day:
                continue                      # 当天买入，不可卖
            cur = px[code].get(t)
            if cur is None or not np.isfinite(cur) or cur <= 0:
                continue
            pos["high"] = max(pos["high"], float(cur))
            ret = float(cur) / pos["cost"] - 1 if pos["cost"] > 0 else 0.0
            if cfg.stop_loss > 0 and ret <= -cfg.stop_loss:
                _sell(code, t, float(cur), f"止损 {ret:.2%}")
                continue
            if cfg.take_profit > 0 and ret >= cfg.take_profit:
                _sell(code, t, float(cur), f"止盈 {ret:.2%}")
                continue
            if cfg.trailing_stop > 0 and pos["high"] > 0:
                dd = float(cur) / pos["high"] - 1
                if dd <= -cfg.trailing_stop:
                    _sell(code, t, float(cur), f"移动止盈回撤 {dd:.2%}")

        # ---- 2b. 调仓：只在 entry_time 这个分钟点 ----
        # ★ `day_count % N == 1` 是错的：N=1（每日调仓）时 `x % 1` 恒为 0，
        #   条件永远不成立 → 一笔都不成交，回测静默变成"空跑"。
        #   正确写法是把第 1 天对齐到起点：`(day_count - 1) % N == 0`。
        if hm == entry_hm and (day_count - 1) % max(1, cfg.rebalance_every) == 0:
            # 用「T-1 及之前」的日线信号：找最后一个 < 今天的日线索引
            dkey = day.strftime("%Y-%m-%d")
            prev = [i for i, d in enumerate(d_dates) if d < dkey]
            ti = prev[-1] if prev else None
            picks: list[str] = []
            if ti is not None:
                try:
                    gap_days = (day - pd.Timestamp(d_dates[ti]).date()).days
                    stale_max = max(stale_max, int(gap_days))
                except (ValueError, TypeError):
                    pass
                srow = score[ti]
                ok = mask.iloc[ti].fillna(False).to_numpy()
                cand = [(d_codes[j], float(srow[j])) for j in range(len(d_codes))
                        if j < len(srow) and np.isfinite(srow[j]) and ok[j]
                        and d_codes[j] in minutes]
                cand.sort(key=lambda x: -x[1])
                picks = [c for c, _ in cand[:max(1, cfg.top_n)]]

            # 先卖：不在新目标里的（当日买入的不可卖，跳过）
            for code in list(holdings):
                if code in picks:
                    continue
                if holdings[code]["buy_day"] >= day:
                    continue
                cur = px[code].get(t)
                if cur and np.isfinite(cur) and cur > 0:
                    _sell(code, t, float(cur), "调出目标")

            # 再买：按等权目标值补齐差额
            #
            # ★ 不能用「cash / top_n」平分 —— 已持有的票不需要再买，
            #   那样会把钱剩在账上（实际仓位远低于配置），
            #   而且加仓/新开仓会被区别对待。这里统一按「目标市值 - 现有市值」补。
            n = len(picks)
            if n > 0:
                nav_now = cash + _mark(t)
                target = nav_now / n
                for code in picks:
                    cur = px[code].get(t)
                    if cur is None or not np.isfinite(cur) or cur <= 0:
                        continue
                    cur = float(cur)
                    held = holdings[code]["shares"] * cur if code in holdings else 0.0
                    gap = target - held
                    if gap <= 0:
                        continue
                    fill = cur * (1 + slip)
                    lots = int(min(gap, cash) / (fill * 100))
                    if lots < 1:
                        continue
                    shares = float(lots * 100)
                    if shares * fill + _fee(shares * fill, "buy", cfg) > cash:
                        continue
                    _buy(code, t, fill, shares)

        # ---- 2c. 日终净值：每个交易日都记一笔（不能只在调仓日记）----
        if day_last.get(day) == t:
            mv = _mark(t)
            nav_daily.append({"date": day.strftime("%Y-%m-%d"),
                              "nav": round(cash + mv, 2), "cash": round(cash, 2),
                              "mv": round(mv, 2), "n_hold": len(holdings)})

    # ---- 3. 收尾：按最后一分钟估值 ----
    final_t = times[-1]
    final_nav = cash + _mark(final_t)

    # ★ 必须补一个「初始资金」锚点：否则 nav_s 从**首次调仓日收盘**起算，
    #   metrics.total_return 会漏掉第一段的盈亏，和 total_return 字段对不上。
    first_day = times[0].date()
    nav_rows = ([{"date": (first_day - pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                  "nav": float(cfg.capital)}] + nav_daily)
    nav_s = pd.Series([r["nav"] for r in nav_rows])
    stats = _metrics(nav_s, trades, cfg, len(nav_daily))

    days = int(len({t.date() for t in times}))
    notes = [
        f"样本仅 {days} 个交易日、{len(times)} 个分钟点 —— "
        f"这个长度不足以判断策略好坏，只能看执行细节与风控触发是否合理。",
        "遵循 A 股 T+1：当日买入不可卖，止损/止盈从次日起逐分钟检查。",
    ]
    if days < 20:
        notes.append("样本天数过少，任何收益率数字都不具统计意义（只作流程验证）。")
    if stale_max > 5:
        notes.append(
            f"⚠ 信号落后 {stale_max} 天：日线数据最后一天与分钟窗口不重叠，"
            f"每次调仓都在复用同一批旧信号。这个结果只能验流程，不能验策略。"
        )

    return {
        "metrics": stats,
        "nav": nav_daily,
        "trades": trades[-400:],
        "n_trades": len(trades),
        "window": {
            "days": days, "bars": len(times),
            "start": times[0].strftime("%Y-%m-%d %H:%M"),
            "end": times[-1].strftime("%Y-%m-%d %H:%M"),
            "codes": len(minutes),
            "entry_time": cfg.entry_time,
        },
        "final_nav": round(final_nav, 2),
        "total_return": round(final_nav / cfg.capital - 1.0, 6),
        "config": cfg.__dict__,
        "notes": notes,
    }


def _metrics(nav: pd.Series, trades: list[dict], cfg: MinuteCfg,
             n_days: int) -> dict:
    """指标口径与日线回测保持一致（几何年化、同费用模型）。

    ★ 但**年化没有意义**：样本只有几天，把 3 天收益年化会得到荒谬的数字。
      所以 `annual_return` 只在 ≥ 60 个交易日时才给，否则返回 None，
      前端显示"—"。这是刻意的，防止有人拿 5 天的年化去讲故事。
    """
    if len(nav) < 2:
        return {"days": n_days, "total_return": 0.0, "annual_return": None}
    total = float(nav.iloc[-1] / nav.iloc[0] - 1)
    ret = nav.pct_change().dropna()
    dd = nav / nav.cummax() - 1.0
    vol = float(ret.std(ddof=1) * math.sqrt(244)) if len(ret) > 1 else 0.0
    sells = [t for t in trades if t["side"] == "sell"]
    wins = [t for t in sells if (t.get("pnl_pct") or 0) > 0]

    annual = None
    if n_days >= 60:
        years = n_days / 244.0
        annual = float((1 + total) ** (1 / years) - 1) if years > 0 else None

    return {
        "days": n_days,
        "total_return": round(total, 4),
        "annual_return": round(annual, 4) if annual is not None else None,
        "max_drawdown": round(float(dd.min()), 4),
        "volatility": round(vol, 4),
        "sharpe": None,                     # 样本太短，夏普无意义
        "n_trades": len(trades),
        "n_sells": len(sells),
        "win_rate": round(len(wins) / len(sells), 4) if sells else None,
        "avg_pnl_pct": round(float(np.mean([t["pnl_pct"] for t in sells
                                            if t.get("pnl_pct") is not None])), 4)
        if sells else None,
        "avg_hold_min": round(float(np.mean([t["hold_min"] for t in sells
                                             if t.get("hold_min") is not None])), 1)
        if sells else None,
        "avg_hold_days": round(float(np.mean([t["hold_days"] for t in sells
                                              if t.get("hold_days") is not None])), 2)
        if sells else None,
    }
