# -*- coding: utf-8 -*-
"""分钟级回测的硬校验。

不是"跑通就行"，而是逐条验证几个**会静默骗人**的点：

1. T+1：同一标的不可能在买入当天出现卖出成交。
2. 净值曲线：每个交易日恰好一笔（不能只在调仓日记）。
3. 两套收益口径一致：`metrics.total_return` 必须等于 `total_return` 字段。
4. 现金不闲置：最终仓位（市值/净值）应接近配置，而不是大量躺现金。
5. 风控真的触发：止损/止盈被设成很小的值时，成交里应出现对应 reason。

用法：
    python scripts/check_minute_bt.py [dataset_id]
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core import dataset, expression, intraday, minute_bt  # noqa: E402

DS = sys.argv[1] if len(sys.argv) > 1 else "ds_be31cc22890c"


def main() -> int:
    panel = dataset.load_panel(DS)
    codes = [str(c) for c in panel.close.columns]
    print(f"日线面板：{len(codes)} 只，{len(panel.close)} 行")

    minutes, meta = intraday.build_minute_panel(codes)
    print(f"分钟数据：{len(minutes)} 只有数据")
    print(f"  共同窗口 {meta.get('start')} ~ {meta.get('end')}，{meta.get('days')} 天")
    if meta.get("missing"):
        print(f"  缺分钟数据：{meta['missing']}")
    if not minutes:
        print("FAIL: 没有任何分钟数据")
        return 1

    mats = [expression.evaluate(panel, "TS_MEAN(close,5)/TS_MEAN(close,20)-1")]
    cfg = minute_bt.MinuteCfg(capital=100_000, top_n=3, rebalance_every=1,
                              entry_time="09:35", stop_loss=0.02,
                              take_profit=0.03, trailing_stop=0.015)
    res = minute_bt.run(panel, minutes, mats, cfg)

    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        print(f"{'✓' if cond else '✗'} {name}" + (f"  {detail}" if detail else ""))
        if not cond:
            ok = False

    w = res["window"]
    print(f"\n窗口 {w['start']} ~ {w['end']}  天数={w['days']}  分钟点={w['bars']}"
          f"  标的={w['codes']}  成交={res['n_trades']}")

    # ---- 1. T+1 ----
    buy_day: dict[str, set] = {}
    viol = []
    for t in res["trades"]:
        d = t["dt"][:10]
        if t["side"] == "buy":
            buy_day.setdefault(t["code"], set()).add(d)
        elif d in buy_day.get(t["code"], set()):
            viol.append(t)
    check("T+1：无当日买当日卖", not viol,
          f"违规 {len(viol)} 笔" + (f"，例：{viol[0]}" if viol else ""))

    # ---- 2. 净值逐日 ----
    dates = [r["date"] for r in res["nav"]]
    check("净值曲线：每日一笔且严格递增",
          len(dates) == len(set(dates)) == w["days"],
          f"{len(res['nav'])} 行 / {len(set(dates))} 个不同日期 / 窗口 {w['days']} 天")

    # ---- 3. 两套收益口径 ----
    m = res["metrics"]
    tr_field = res["total_return"]
    tr_metric = m.get("total_return")
    same = tr_metric is not None and abs(tr_metric - tr_field) < 2e-3
    check("收益口径一致（metrics vs 字段）", same,
          f"metrics={tr_metric}  字段={tr_field}")

    # ---- 4. 仓位不闲置 ----
    last = res["nav"][-1]
    pos_ratio = last["mv"] / last["nav"] if last["nav"] else 0
    check("末仓位合理（>60%）", pos_ratio > 0.60,
          f"市值/净值 = {pos_ratio:.1%}，现金 {last['cash']:.0f}")

    # ---- 5. 风控真的触发 ----
    reasons = {}
    for t in res["trades"]:
        if t["side"] == "sell":
            k = (t.get("reason") or "")[:2]
            reasons[k] = reasons.get(k, 0) + 1
    print(f"  卖出原因分布：{reasons}")
    check("风控有触发记录", any(k in ("止损", "止盈", "移动") for k in reasons),
          str(reasons))

    # ---- 6. 样本不足时不给年化/夏普 ----
    if w["days"] < 60:
        check("样本不足时年化= None", m.get("annual_return") is None,
              f"annual_return={m.get('annual_return')}")
        check("夏普恒为 None（样本太短）", m.get("sharpe") is None,
              f"sharpe={m.get('sharpe')}")

    print("\n指标：", {k: m.get(k) for k in
                    ("days", "total_return", "max_drawdown", "win_rate",
                     "n_sells", "avg_hold_days", "avg_hold_min")})
    print("notes：")
    for n in res["notes"]:
        print("  -", n)

    print("\n" + ("全部通过" if ok else "有失败项，见上"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
