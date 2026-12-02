# -*- coding: utf-8 -*-
"""回测参数敏感度对比（进程内直调，不走 HTTP）。

目的：
  1. 确认回测引擎行为合理（无未来函数、成本方向正确）；
  2. 量化「换手 → 成本 → 收益」的侵蚀关系；
  3. 对比全样本 vs 近 10 年 —— 80 只标的横跨 29 年，早期可选池极小，
     全样本结论会被「1998 年只有 20 只能选」这种结构性缺陷污染。

用法：python scripts/bt_sensitivity.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from app.core import backtest as bt, dataset, expression  # noqa: E402
from app.core.evaluate import (DEFAULT_MIN_AMOUNT, DEFAULT_MIN_LIST_DAYS,
                               DEFAULT_MIN_PRICE)  # noqa: E402

DS = "ds_d7c3ae4757b4"

FACTORS = [
    ("20日反转", "-DELTA(close,20)/DELAY(close,20)", 0.5, 1),
    ("低波动",   "-TS_STD(returns,60)",              0.3, 1),
    ("RSI超卖",  "-RSI(close,14)",                   0.2, 1),
]

_PANEL_CACHE: dict = {}


def _panel(start=None, end=None):
    key = (start, end)
    if key not in _PANEL_CACHE:
        _PANEL_CACHE[key] = dataset.load_panel(DS, start=start, end=end)
    p = _PANEL_CACHE[key]
    return p, [expression.evaluate(p, e) for _, e, _, _ in FACTORS]


def run(label: str, start=None, end=None, quiet=False, **kw) -> dict:
    panel, mats = _panel(start, end)
    cfg = bt.BacktestConfig(
        capital=100_000,
        top_n=kw.pop("top_n", 10),
        rebalance_every=kw.pop("rebalance_every", 5),
        max_hold_days=kw.pop("max_hold_days", 0),
        weight_mode=kw.pop("weight_mode", "equal"),
        score_exprs=[e for _, e, _, _ in FACTORS],
        score_weights=[w for _, _, w, _ in FACTORS],
        score_directions=[d for _, _, _, d in FACTORS],
        fee_bps=kw.pop("fee_bps", 2.5),
        stamp_bps=kw.pop("stamp_bps", 5.0),
        slip_bps=kw.pop("slip_bps", 5.0),
        min_amount=kw.pop("min_amount", DEFAULT_MIN_AMOUNT),
        min_price=kw.pop("min_price", DEFAULT_MIN_PRICE),
        min_list_days=kw.pop("min_list_days", DEFAULT_MIN_LIST_DAYS),
        **kw,
    )
    r = bt.run_backtest(panel, mats, cfg)
    m = r["metrics"]
    if not quiet:
        print(f"{label:<26}{m['annual_return']:>9.2%}{m['max_drawdown']:>9.2%}"
              f"{m['sharpe']:>8.2f}{m['turnover_x']:>8.1f}{m['n_trades']:>7d}"
              f"{m['final_nav']:>12,.0f}")
    return m


def header(title: str) -> None:
    print()
    print("=" * 84)
    print(title)
    print("=" * 84)
    print(f"{'方案':<24}{'年化':>10}{'最大回撤':>10}{'夏普':>8}"
          f"{'年换手':>8}{'交易数':>7}{'期末净值':>13}")
    print("-" * 84)


def main() -> None:
    # ---------- A. 全样本（29 年）----------
    header("A. 全样本 1997-2026（80 只标的横跨 29 年，早期可选池极小，仅供引擎自检）")
    for rv in (5, 10, 20, 60):
        run(f"{rv}日调仓", rebalance_every=rv)
    print()
    run("20日 零成本(成本敏感度)", rebalance_every=20,
        fee_bps=0.0, stamp_bps=0.0, slip_bps=0.0)
    run("20日 双倍成本", rebalance_every=20,
        fee_bps=5.0, stamp_bps=10.0, slip_bps=10.0)

    # ---------- B. 近 10 年 ----------
    header("B. 近 10 年 2016-2026（标的池已接近全市场，结论更有参考价值）")
    for rv in (5, 10, 20, 60):
        run(f"{rv}日调仓", start="2016-01-01", rebalance_every=rv)
    print()
    run("20日 零成本(成本敏感度)", start="2016-01-01", rebalance_every=20,
        fee_bps=0.0, stamp_bps=0.0, slip_bps=0.0)
    run("20日 止损8%", start="2016-01-01", rebalance_every=20, stop_loss=0.08)
    run("20日 移动止盈10%", start="2016-01-01", rebalance_every=20,
        trailing_stop=0.10)
    run("20日 top5", start="2016-01-01", rebalance_every=20, top_n=5)
    run("20日 top20", start="2016-01-01", rebalance_every=20, top_n=20)
    run("20日 单票上限10%", start="2016-01-01", rebalance_every=20,
        max_position_pct=0.10)
    run("20日 逆波动加权", start="2016-01-01", rebalance_every=20,
        weight_mode="vol")
    run("20日 按分数加权", start="2016-01-01", rebalance_every=20,
        weight_mode="score")

    # ---------- C. 近 5 年 ----------
    header("C. 近 5 年 2021-2026")
    for rv in (5, 20, 60):
        run(f"{rv}日调仓", start="2021-01-01", rebalance_every=rv)
    print("-" * 84)


if __name__ == "__main__":
    main()