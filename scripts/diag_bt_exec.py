# -*- coding: utf-8 -*-
"""回测执行层校验：用与 run_backtest 完全相同的打分/选股逻辑，
只做「选 top10 → 持有 20 日」的纸面组合，与回测净值逐期对照。

若两者差异大 → 执行层（下单/资金/记账）有 bug；
若两者接近 → 差异来自 MAD 打分口径，属正常。

用法：python scripts/diag_bt_exec.py [start]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from app.core import backtest as bt, dataset, evaluate, expression  # noqa: E402

DS = "ds_d7c3ae4757b4"
START = sys.argv[1] if len(sys.argv) > 1 else None

EXPRS = [("-DELTA(close,20)/DELAY(close,20)", 0.5),
         ("-TS_STD(returns,60)", 0.3),
         ("-RSI(close,14)", 0.2)]


def build_score(panel):
    """完全复用 bt 的 MAD z-score 合成分数口径。"""
    num = np.zeros(panel.close.shape)
    den = np.zeros(panel.close.shape)
    for expr, w in EXPRS:
        f = expression.evaluate(panel, expr)
        fa = f.reindex(index=panel.close.index, columns=panel.close.columns)
        z = bt._cs_zscore(fa.to_numpy(dtype=np.float64))
        valid = np.isfinite(z)
        num += np.where(valid, z * w, 0.0)     # direction 已内嵌表达式符号
        den += np.where(valid, abs(w), 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(den > 0, num / den, np.nan)


def main() -> None:
    panel = dataset.load_panel(DS, start=START)
    dates = list(panel.close.index)
    codes = list(panel.close.columns)
    close = panel.close.to_numpy(dtype=np.float64)
    open_ = panel.open.to_numpy(dtype=np.float64)
    score = build_score(panel)
    mask = evaluate.tradable_mask(panel).to_numpy()

    print(f"区间 {dates[0]} → {dates[-1]}  {len(dates)} 交易日 / {len(codes)} 只")
    print(f"可交易掩码覆盖 {mask.mean():.1%}")

    # ---------- 纸面组合：每 20 日选 top10，持有到下个调仓日 ----------
    rv = 20
    paper = [1.0]
    picks_log = []
    for t in range(0, len(dates) - rv - 1, rv):
        s = score[t]
        m = mask[t]
        valid = np.where(m & np.isfinite(s))[0]
        if len(valid) < 10:
            paper.append(paper[-1])
            continue
        top = valid[np.argsort(-s[valid])[:10]]
        o0 = open_[t + 1, top]
        o1 = open_[t + 1 + rv, top] if t + 1 + rv < len(dates) else open_[-1, top]
        ok = (o0 > 0) & (o1 > 0)
        ret = float(np.mean(o1[ok] / o0[ok] - 1.0)) if ok.any() else 0.0
        paper.append(paper[-1] * (1 + ret))
        picks_log.append((dates[t], [codes[i] for i in top], ret))

    paper = np.array(paper)
    yrs = (len(paper) - 1) * rv / 244.0
    paper_ann = paper[-1] ** (1 / yrs) - 1 if yrs > 0 else 0.0
    print(f"\n纸面组合（零成本）: 期末倍数 {paper[-1]:.3f}  年化 {paper_ann:+.2%}  "
          f"期数 {len(picks_log)}")

    # ---------- 真实回测（零成本）----------
    mats = [expression.evaluate(panel, e) for e, _ in EXPRS]
    cfg = bt.BacktestConfig(
        capital=100_000, top_n=10, rebalance_every=rv, max_hold_days=0,
        weight_mode="equal",
        score_exprs=[e for e, _ in EXPRS],
        score_weights=[w for _, w in EXPRS],
        score_directions=[1, 1, 1],
        fee_bps=0.0, stamp_bps=0.0, slip_bps=0.0,
        min_amount=evaluate.DEFAULT_MIN_AMOUNT,
        min_price=evaluate.DEFAULT_MIN_PRICE,
        min_list_days=evaluate.DEFAULT_MIN_LIST_DAYS,
    )
    res = bt.run_backtest(panel, mats, cfg)
    m = res["metrics"]
    print(f"真实回测（零成本）: 期末净值 {m['final_nav']:,.0f}  "
          f"年化 {m['annual_return']:+.2%}  回撤 {m['max_drawdown']:+.2%}  "
          f"交易 {m['n_trades']}")

    # ---------- 逐期对照 ----------
    nav = dict(res["nav"])
    nav_s = [(d, v) for d, v in nav.items()]
    print("\n前 8 个调仓期对照（纸面期收益 vs 回测同区间净值变化）:")
    print(f"{'调仓日':<12}{'回测期末净值':>14}{'区间收益':>11}{'纸面收益':>11}{'差':>9}")
    for i in range(min(8, len(picks_log))):
        d0 = picks_log[i][0]
        d1 = picks_log[i + 1][0] if i + 1 < len(picks_log) else dates[-1]
        try:
            v0 = nav[d0]
            v1 = nav.get(d1)
            if v1 is None:
                continue
            bt_ret = v1 / v0 - 1
            print(f"{d0:<12}{v1:>14,.0f}{bt_ret:>11.2%}"
                  f"{picks_log[i][2]:>11.2%}{bt_ret - picks_log[i][2]:>9.2%}")
        except KeyError:
            continue


if __name__ == "__main__":
    main()