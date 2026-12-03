# -*- coding: utf-8 -*-
"""组合回测引擎（多因子打分 → top-N 持仓 → 成本后净值）。

口径（对齐 iquant 硬规则）
--------------------------
1. **T 收盘算信号 → T+1 开盘成交**（`signal_shift=1`）。回测里绝不允许用当日收益。
2. 撮合价 = T+1 开盘价；停牌（无开盘价）的订单**顺延到下一个可交易日在开盘补**。
3. 成本：双边佣金 + 卖出印花税 + 单边滑点，全部按成交额计。
4. 记账价 = 实际成交价（用收盘价记会日频复利虚增，实测虚高过 433%）。
5. 风控（止损/止盈/到期）用 **T 日收盘价** 判断，**T+1 开盘执行**。
6. 报告：年化、MDD、Sharpe、Calmar、胜率、换手、分段年化（防把 beta 当 alpha）、
   逐年收益、月度热力图、净值/回撤曲线。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import benchmark as benchmark_mod
from .dataset import Panel
from .evaluate import (DEFAULT_MIN_AMOUNT, DEFAULT_MIN_LIST_DAYS,
                       DEFAULT_MIN_PRICE, tradable_mask)


@dataclass
class BacktestConfig:
    """回测参数。

    ★ 这里的默认值是**中性玩具档位**（宽口径、小额、不设止盈损），只为了让
      新用户点一下就有结果、能看懂每个字段在干什么。它**不是**任何人的实盘
      参数 —— 真实可用的参数应调成什么样，取决于你的池子、资金与交易成本，
      本仓库不提供、也不暗示。

      参数对结论的影响极大：`min_list_days` 一改，早期高波动新股的样本就变；
      `min_amount` 一改，可交易域直接换一批票。**回测结果必须附参数表才可读**。
    """
    capital: float = 100_000.0
    top_n: int = 10
    rebalance_every: int = 5        # 调仓间隔（交易日）
    max_hold_days: int = 0          # 0 = 不限制。★ 若设为与 rebalance_every 相同，
                                    # 每次调仓日都会先「到期强平」再「重新买入」，
                                    # 换手翻倍且收益被成本吃掉 —— 默认关闭，仅在
                                    # 明确要「定期换血」时才开启，并应 >= 2×rebalance_every。
    weight_mode: str = "equal"      # equal | score | vol
    score_exprs: list[str] = field(default_factory=list)
    score_weights: list[float] = field(default_factory=list)
    score_directions: list[int] = field(default_factory=list)
    fee_bps: float = 2.5
    stamp_bps: float = 5.0          # 仅卖出
    slip_bps: float = 5.0
    stop_loss: float = 0.0          # 0.08 = 浮亏 8% 止损；0 = 关闭（中性默认）
    take_profit: float = 0.0        # 0.20 = 浮盈 20% 止盈；0 = 关闭
    trailing_stop: float = 0.0      # 0.10 = 最高点回撤 10% 离场；0 = 关闭
    index_filter: bool = False      # 指数弱市半仓/空仓
    index_code: str = ""            # 基准代码（如 000300.SH，需数据集内含）
    index_ma: int = 60
    index_scale: float = 0.5        # 指数在 MA 之下时的仓位系数
    max_position_pct: float = 1.0   # 单票最大权重上限
    min_amount: float = DEFAULT_MIN_AMOUNT        # 成交额下限（元）
    min_price: float = DEFAULT_MIN_PRICE
    min_list_days: int = DEFAULT_MIN_LIST_DAYS    # 上市满 N 个交易日
    exclude_st: bool = True
    # 业绩基准：用来把「beta 收益」和「真 alpha」分开。
    # 留空 / "none" = 不做归因，只给绝对收益指标。
    benchmark: str = "000300.SH"


def _cost(buy_amount: float, sell_amount: float, cfg: BacktestConfig) -> float:
    fee = (buy_amount + sell_amount) * cfg.fee_bps / 1e4
    stamp = sell_amount * cfg.stamp_bps / 1e4
    slip = (buy_amount + sell_amount) * cfg.slip_bps / 1e4
    return fee + stamp + slip


def build_score(panel: Panel, factors: list[pd.DataFrame],
                cfg: BacktestConfig) -> np.ndarray:
    """多因子合成分数（截面 z-score 后加权），供日线与分钟回测共用。

    ★ 必须共用同一实现：如果分钟回测自己再写一套选股，
      两边的"top_n 是哪几只"就会悄悄不同，结论无法互相印证。

    Returns:
        ndarray，形状同 (交易日 × 标的)，NaN 表示"没有有效因子值"
    """
    close = panel.close.to_numpy(dtype=np.float64)
    num = np.zeros_like(close, dtype=np.float64)
    den = np.zeros_like(close, dtype=np.float64)
    for i, f in enumerate(factors):
        fa = f.reindex(index=panel.close.index, columns=panel.close.columns)
        z = _cs_zscore(fa.to_numpy(dtype=np.float64))
        valid = np.isfinite(z)
        w = float(cfg.score_weights[i] if i < len(cfg.score_weights) else 1.0)
        d = float(cfg.score_directions[i] if i < len(cfg.score_directions) else 1)
        num += np.where(valid, z * w * d, 0.0)
        den += np.where(valid, abs(w), 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(den > 0, num / den, np.nan)


def run_backtest(panel: Panel, factors: list[pd.DataFrame], cfg: BacktestConfig,
                 progress=None) -> dict:
    """执行组合回测。

    Args:
        panel: 行情面板（close 已前复权）
        factors: 因子面板列表（已按 direction 乘好符号）
        cfg: 参数
        progress: 回调 (0~1, 文案)

    Returns:
        结果字典：metrics / nav / drawdown / monthly / yearly / trades / holdings_log
    """
    if not factors:
        raise ValueError("至少需要一个因子")

    dates = list(panel.close.index)
    if len(dates) < 60:
        raise ValueError("数据不足 60 个交易日，无法回测")

    codes = list(panel.close.columns)
    close = panel.close.to_numpy(dtype=np.float64)
    open_ = panel.open.to_numpy(dtype=np.float64)

    # 合成分数：逐因子 z-score 后加权。
    # ★ 缺失值绝不能填 0 —— 0 是「中位分」，会让停牌/无因子票被当成中位标的选中。
    #   正确做法：只对有效值累加，用「有效权重」归一；全部缺失才留 NaN（排序时被掩码剔除）。
    score = build_score(panel, factors, cfg)

    mask = tradable_mask(panel, min_price=cfg.min_price, min_amount=cfg.min_amount,
                         min_list_days=cfg.min_list_days)
    mask_a = mask.to_numpy()

    # 指数过滤（弱市降仓）
    idx_scale = np.ones(len(dates))
    if cfg.index_filter and cfg.index_code:
        idx_col = next((i for i, c in enumerate(codes) if c == cfg.index_code), None)
        if idx_col is not None:
            ic = close[:, idx_col]
            ma = pd.Series(ic).rolling(cfg.index_ma, min_periods=cfg.index_ma // 2).mean()
            below = ic < ma.to_numpy()
            idx_scale = np.where(below, cfg.index_scale, 1.0)
            idx_scale = np.nan_to_num(idx_scale, nan=1.0)

    # 逆波动权重用的波动率矩阵，循环外只算一次（放在循环里重算会慢几十倍）
    vol_np = (_rolling_vol(panel.close, codes, 20).to_numpy(dtype=np.float64)
              if cfg.weight_mode == "vol" else None)

    cash = cfg.capital
    holdings: dict[int, dict] = {}     # col_index -> {shares, cost, peak, open_date}
    nav_list: list[float] = []
    nav_dates: list[str] = []
    trades: list[dict] = []
    holdings_log: list[dict] = []
    # 待执行订单：{col: 目标股数}，0 表示清仓。停牌则顺延到下一个可交易日。
    target_book: dict[int, float] = {}
    risk_pending: dict[int, str] = {}   # col -> 触发原因（T 收盘判定，T+1 执行）
    pending: dict[int, float] = {}      # 待执行的实际股数增量

    last_signal_row = -10**9
    hold_days: dict[int, int] = {}
    turnover_value = 0.0

    for t in range(len(dates)):
        # ---------- 1. 今日开盘：执行昨日收盘产生的委托 ----------
        o_row = open_[t]
        # 1a. 先卖（腾出现金），再买 —— 顺序不能反，否则资金不足被迫缩量
        for ci in [k for k, v in pending.items() if v < 0]:
            px = o_row[ci]
            if not (px > 0):
                continue                      # 停牌顺延
            pos = holdings.get(ci)
            if not pos:
                pending.pop(ci, None)
                continue
            want = min(-pending[ci], pos["shares"])
            if want < 1:
                pending.pop(ci, None)
                continue
            gross = want * px
            cost = _cost(0.0, gross, cfg)
            cash += gross - cost
            turnover_value += gross
            pos["shares"] -= want
            trades.append({"date": dates[t], "code": codes[ci], "side": "SELL",
                           "shares": round(want, 0), "price": round(px, 4),
                           "amount": round(gross, 2),
                           "reason": risk_pending.pop(ci, "rebalance")})
            if pos["shares"] < 1:
                holdings.pop(ci, None)
                hold_days.pop(ci, None)
                risk_pending.pop(ci, None)
            pending.pop(ci, None)

        # 1b. 再买
        for ci in [k for k, v in pending.items() if v > 0]:
            px = o_row[ci]
            if not (px > 0):
                continue                      # 停牌顺延
            want = pending[ci]                 # 单位：股
            # ★ 单位必须统一。want 是【股】，现金能买的是【手】。
            #   原写法 min(want, cash/(px*100)) 把「股」和「手」直接比大小，
            #   再 int() 当手数用 → 买到的股数是目标的 1/100 量级，
            #   资金长期闲置在现金上，回测年化被系统性压低近 10 个百分点。
            cash_lots = cash / (px * 100.0 * (1 + cfg.fee_bps / 1e4
                                              + cfg.slip_bps / 1e4))
            want_lots = int(want / 100.0)
            lots = int(min(want_lots, cash_lots))
            if lots <= 0:
                pending.pop(ci, None)
                continue
            shares = float(lots) * 100.0
            gross = shares * px
            cost = _cost(gross, 0.0, cfg)
            while gross + cost > cash and lots > 0:
                lots -= 1
                shares = float(lots) * 100.0
                gross = shares * px
                cost = _cost(gross, 0.0, cfg) if lots > 0 else 0.0
            if lots <= 0:
                pending.pop(ci, None)
                continue
            cash -= gross + cost
            turnover_value += gross
            pos = holdings.get(ci)
            if pos:
                # 加仓：成本按股数加权，peak 保留历史最高（移动止盈需要）
                total = pos["shares"] + shares
                pos["cost"] = (pos["cost"] * pos["shares"] + px * shares) / total
                pos["shares"] = total
            else:
                holdings[ci] = {"shares": shares, "cost": px, "peak": px,
                                "open_date": dates[t]}
                hold_days[ci] = 0
            trades.append({"date": dates[t], "code": codes[ci], "side": "BUY",
                           "shares": round(shares, 0), "price": round(px, 4),
                           "amount": round(gross, 2)})
            pending.pop(ci, None)

        # ---------- 2. 今日收盘：估值 + 风控判定 ----------
        c_row = close[t]
        nav = cash
        for ci, pos in holdings.items():
            px = c_row[ci]
            if not (px > 0):
                px = pos["cost"]      # 停牌按成本计，不虚增净值
            else:
                pos["peak"] = max(pos["peak"], px)
            nav += pos["shares"] * px
        nav_list.append(nav)
        nav_dates.append(dates[t])

        if progress and t % 100 == 0:
            progress(0.15 + 0.7 * t / len(dates), f"回测 {t}/{len(dates)}")

        # 风控（T 收盘判断 → T+1 开盘执行）。已排队的不要重复写入。
        for ci in list(holdings.keys()):
            hold_days[ci] = hold_days.get(ci, 0) + 1
            if ci in risk_pending:
                continue
            px = c_row[ci]
            if not (px > 0):
                continue
            pos = holdings[ci]
            ret = px / pos["cost"] - 1.0
            reason = ""
            if cfg.stop_loss > 0 and ret <= -cfg.stop_loss:
                reason = "stop_loss"
            elif cfg.take_profit > 0 and ret >= cfg.take_profit:
                reason = "take_profit"
            elif cfg.trailing_stop > 0 and pos["peak"] > 0 \
                    and px <= pos["peak"] * (1 - cfg.trailing_stop):
                reason = "trailing"
            elif cfg.max_hold_days > 0 and hold_days[ci] >= cfg.max_hold_days:
                reason = "expired"
            if reason:
                risk_pending[ci] = reason
                pending[ci] = -pos["shares"]

        # ---------- 3. 调仓信号（T 收盘算 → T+1 开盘执行）----------
        if t - last_signal_row >= cfg.rebalance_every and t < len(dates) - 2:
            last_signal_row = t
            s_row = score[t]
            m_row = mask_a[t]
            valid = np.where(m_row & np.isfinite(s_row))[0]
            if len(valid) >= cfg.top_n:
                order = valid[np.argsort(-s_row[valid])]
                targets = order[:cfg.top_n]
                if cfg.weight_mode == "score":
                    raw = np.clip(s_row[targets], 0, None)
                    wts = (raw / raw.sum() if raw.sum() > 0
                           else np.ones(len(targets)) / len(targets))
                elif cfg.weight_mode == "vol":
                    v = vol_np[t, targets]
                    inv = 1.0 / np.where((v > 0) & np.isfinite(v), v, np.nan)
                    inv = np.nan_to_num(inv, nan=0.0)
                    wts = (inv / inv.sum() if inv.sum() > 0
                           else np.ones(len(targets)) / len(targets))
                else:
                    wts = np.ones(len(targets)) / len(targets)
                if cfg.max_position_pct < 1.0:
                    # ★ 上限是「不得超过」，不是「凑满满仓」。
                    #   截断后再归一化会把上限抹平（50%*0.5→归一又变回 50%），
                    #   剩余部分就该留成现金，不再强行分配。
                    wts = np.minimum(wts, cfg.max_position_pct)

                scale = idx_scale[t]
                equity = nav_list[-1]
                tgt_set = set(int(x) for x in targets)

                # 目标股数（按 T 收盘价折算，T+1 开盘按实际价成交，允许滑点偏差）
                book: dict[int, float] = {}
                for k, ci in enumerate(targets):
                    ci = int(ci)
                    px = c_row[ci]
                    if not (px > 0):
                        px = float(o_row[ci]) or 1.0
                    amt = equity * float(wts[k]) * scale
                    book[ci] = float(int(amt / (px * 100.0))) * 100.0

                # 不在目标的清仓
                for ci, pos in list(holdings.items()):
                    if ci not in tgt_set and ci not in risk_pending:
                        pending[ci] = -pos["shares"]
                # 在目标的按差额调整（超配减仓，不足加仓；不整体平掉再买）
                for ci, want in book.items():
                    cur = holdings.get(ci)
                    cur_shares = cur["shares"] if cur else 0.0
                    diff = want - cur_shares
                    if diff >= 100:
                        pending[ci] = diff
                    elif diff <= -100:
                        pending[ci] = diff

        if t % 20 == 0:
            holdings_log.append({
                "date": dates[t],
                "nav": round(nav_list[-1], 2),
                "cash": round(cash, 2),
                "n_hold": len(holdings),
                "codes": [codes[ci] for ci in list(holdings)[:20]],
            })

    # ---------- 收尾 ----------
    final_nav = nav_list[-1] if nav_list else cfg.capital
    nav_s = pd.Series(nav_list, index=pd.Index(nav_dates, name="date"))
    avg_equity = float(nav_s.mean()) if len(nav_s) else cfg.capital
    turnover_rate = turnover_value / avg_equity if avg_equity > 0 else 0.0
    years = len(nav_s) / 244.0
    annual_turnover = turnover_rate / years if years > 0 else 0.0

    # ---------- 基准与归因 ----------
    # 放在最后算：先把策略自己的指标算完，基准取不到也不影响回测结果。
    # 取不到基准时 benchmark["enabled"]=False 且带 reason，前端会显示原因。
    metrics = _metrics(nav_s, trades, cfg, annual_turnover)
    # 区间直接取净值序列的首尾 —— 比另传 start/end 更可靠，
    # 因为面板可能已按 start/end 裁过，净值序列就是真实回测区间。
    _d0 = str(nav_s.index[0])[:10] if len(nav_s) else None
    _d1 = str(nav_s.index[-1])[:10] if len(nav_s) else None
    bench = benchmark_mod.attach(nav_s, getattr(cfg, "benchmark", None),
                                 start=_d0, end=_d1, metrics=metrics)

    return {
        "nav": [[d, round(v, 2)] for d, v in zip(nav_dates, nav_list)],
        "metrics": metrics,
        "drawdown": _drawdown_curve(nav_s),
        "monthly": _monthly_table(nav_s),
        "yearly": _yearly_table(nav_s),
        "benchmark": bench,
        "trades": trades[-400:],
        "n_trades": len(trades),
        "holdings_log": holdings_log,
        "config": cfg.__dict__,
        "final_nav": round(final_nav, 2),
        "total_return": round(final_nav / cfg.capital - 1.0, 6),
    }


def _cs_zscore(a: np.ndarray) -> np.ndarray:
    """逐行（逐日）MAD 稳健 z-score。全 NaN 行保持 NaN。"""
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            med = np.nanmedian(a, axis=1, keepdims=True)
            dev = np.abs(a - med)
            mad = np.nanmedian(dev, axis=1, keepdims=True) * 1.4826
            z = (a - med) / mad
            # MAD=0 的行退化为标准差
            bad = ~np.isfinite(z) & np.isfinite(a)
            rows = np.where(bad.any(axis=1))[0]
            if len(rows):
                sd = np.nanstd(a[rows], axis=1, keepdims=True)
                z[rows] = (a[rows] - np.nanmean(a[rows], axis=1, keepdims=True)) / sd
    return np.clip(z, -6, 6)


def _rolling_vol(close: pd.DataFrame, codes: list[str], w: int) -> pd.DataFrame:
    return close.pct_change(fill_method=None).rolling(w, min_periods=w // 2).std()


def _metrics(nav: pd.Series, trades: list[dict], cfg: BacktestConfig,
             annual_turnover: float = 0.0) -> dict:
    if len(nav) < 2:
        return {}
    ret = nav.pct_change().dropna()
    n_days = len(nav)
    years = n_days / 244.0
    total = float(nav.iloc[-1] / nav.iloc[0] - 1.0)
    ann = (1.0 + total) ** (1.0 / years) - 1.0 if years > 0.1 else total
    dd = nav / nav.cummax() - 1.0
    mdd = float(dd.min())
    vol = float(ret.std(ddof=1) * math.sqrt(244)) if len(ret) > 1 else 0.0
    sharpe = float((ret.mean() * 244) / vol) if vol > 0 else 0.0
    calmar = float(ann / abs(mdd)) if mdd < 0 else 0.0
    win = float((ret > 0).mean()) if len(ret) else 0.0
    down = ret[ret < 0]
    downside = float(down.std(ddof=1) * math.sqrt(244)) if len(down) > 1 else 0.0
    sortino = float((ret.mean() * 244) / downside) if downside > 0 else 0.0

    sells = [t for t in trades if t["side"] in ("SELL", "RISK") and t["shares"] > 0]
    buys = [t for t in trades if t["side"] == "BUY"]

    # 分段年化（防把 beta 当 alpha）
    seg = {}
    for label, lo, hi in (("first_half", 0, n_days // 2),
                          ("second_half", n_days // 2, n_days)):
        sub = nav.iloc[lo:hi]
        if len(sub) > 30:
            yrs = len(sub) / 244.0
            seg[label] = round(float((sub.iloc[-1] / sub.iloc[0]) ** (1 / yrs) - 1), 4)
    # 剔除最好的 3 个自然年后的几何年化
    yearly = _yearly_table(nav)
    vals = sorted(yearly.values(), reverse=True)
    rest = vals[3:] if len(vals) > 3 else vals
    if rest:
        geo = float(np.prod([1 + v for v in rest]) ** (1.0 / len(rest)) - 1)
    else:
        geo = float("nan")

    return {
        "total_return": round(total, 4),
        "annual_return": round(ann, 4),
        "max_drawdown": round(mdd, 4),
        "sharpe": round(sharpe, 3),
        "sortino": round(sortino, 3),
        "calmar": round(calmar, 3),
        "volatility": round(vol, 4),
        "win_rate": round(win, 4),
        "n_trades": len(trades),
        "n_buys": len(buys),
        "n_sells": len(sells),
        "turnover_x": round(annual_turnover, 2),
        "years": round(years, 2),
        "final_nav": round(float(nav.iloc[-1]), 2),
        "ex_best3_geo": round(geo, 4) if np.isfinite(geo) else None,
        "segment_annual": seg,
        "mdd_duration_pct": round(float((dd < -0.05).mean()), 4),
    }


def _drawdown_curve(nav: pd.Series) -> list:
    dd = nav / nav.cummax() - 1.0
    # 下采样到最多 600 点，减轻前端负担
    step = max(1, len(dd) // 600)
    return [[nav.index[i], round(float(dd.iloc[i]), 5)]
            for i in range(0, len(dd), step)]


def _monthly_table(nav: pd.Series) -> list:
    """月度收益表（热力图用）。

    ★ 复用 benchmark 的周期口径：首期也计入（否则回测从 1 月开始的话，
      第一个月永远看不到）。两处必须同一套实现，避免"选了基准/没选基准"
      看到不同的月份数。
    """
    r = benchmark_mod._period_returns(nav, "ME")
    return [{"month": d.strftime("%Y-%m"), "ret": round(float(v), 4)}
            for d, v in r.items()]


def _yearly_table(nav: pd.Series) -> dict:
    r = benchmark_mod._period_returns(nav, "YE")
    return {str(d.year): round(float(v), 4) for d, v in r.items()}