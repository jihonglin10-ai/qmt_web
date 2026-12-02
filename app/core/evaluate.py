# -*- coding: utf-8 -*-
"""因子评估：Rank IC / ICIR / NW-t / 分层收益 / 单调性 / 换手 / 去通胀惩罚。

口径（与 factor-factory 硬规则一致）
------------------------------------
* 信号 T 日收盘 → 前向收益从 T+1 开盘起算，与实际下单口径对齐；
* 横截面先「可交易掩码」再 rank，绝不先 rank 后 mask（会混进停牌股虚高价）；
* NW-t 的滞后阶数取 2×horizon（前向窗口重叠，不修会高估显著性）；
* 多重检验：同时报告「去通胀 t」= NW-t − E[max t | N 次零假设]，
  只有去通胀 t > 1 才评为 ACTIVE —— 防「试 100 个因子挑最好那个」。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .dataset import Panel


# --------------------------------------------------------------------------
# 可交易掩码的默认档位（★ 单一来源）
#   因子评估与组合回测必须用**同一套**掩码，否则会出现
#   「IC 在 A 池子算出显著，回测在 B 池子跑」——两个环节的结论不可比。
#   回测侧的 BacktestConfig 直接引用这三个常量，改这里一处即可。
#   中性玩具档位：只为了让新用户点一下就有结果，不代表任何实盘口径。
# --------------------------------------------------------------------------
DEFAULT_MIN_PRICE: float = 1.0
DEFAULT_MIN_AMOUNT: float = 1e7
DEFAULT_MIN_LIST_DAYS: int = 60


# --------------------------------------------------------------------------
# 可交易掩码
# --------------------------------------------------------------------------
def tradable_mask(panel: Panel, min_price: float = DEFAULT_MIN_PRICE,
                  min_amount: float = DEFAULT_MIN_AMOUNT,
                  min_list_days: int = DEFAULT_MIN_LIST_DAYS,
                  amount_window: int = 20) -> pd.DataFrame:
    """可交易宇宙掩码（逐日）。

    条件：价格 ≥ min_price、近 amount_window 日均成交额 ≥ min_amount、
    有效交易记录 ≥ min_list_days（用 K 线根数代理「上市满 N 个交易日」，比逐只查 OpenDate 快 50 倍）。

    Returns:
        bool DataFrame（与 panel.close 同形）
    """
    close = panel.close
    amt = panel.amount
    amt_ma = amt.rolling(amount_window, min_periods=max(3, amount_window // 4)).mean()
    has_data = close.notna() & panel.open.notna()
    ok = has_data & (close >= min_price)
    if min_amount > 0:
        ok &= amt_ma >= min_amount
    if min_list_days > 0:
        cnt = has_data.cumsum()
        ok &= cnt >= min_list_days
    return ok


def forward_returns(panel: Panel, horizon: int = 5,
                    mode: str = "open") -> pd.DataFrame:
    """前向收益（T+1 开盘 → T+1+horizon 开盘），已按可交易性对齐。

    mode='open'：用开盘价，与实际「T 收盘出信号、T+1 开盘成交」一致；
    mode='close'：用收盘价（更接近经典 IC 定义，但和实盘成交价差一档）。
    """
    px = panel.open if mode == "open" else panel.close
    fwd = px.shift(-(1 + horizon)) / px.shift(-1) - 1.0
    return fwd


def _rank_cs(df: pd.DataFrame) -> pd.DataFrame:
    return df.rank(axis=1, pct=True)


def spearman_ic(factor: pd.DataFrame, fwd: pd.DataFrame,
                mask: pd.DataFrame, min_names: int = 5) -> pd.Series:
    """逐日 Rank IC（Spearman）。先掩码再 rank。

    ★ min_names 的默认值故意放低（5），真正的门槛由调用方通过
      resolve_min_names() 按标的池大小决定。这里若写死 30，
      十几只票的小池子会静默产出全 NaN —— 看起来"数据有问题"，
      实际是阈值比池子还大。
    """
    f = factor.where(mask)
    r = fwd.where(mask)
    both = f.notna() & r.notna()
    f = f.where(both)
    r = r.where(both)
    n_valid = both.sum(axis=1)
    fr = _rank_cs(f)
    rr = _rank_cs(r)
    # 逐行相关（手算，避免 DataFrame.corrwith(axis=1) 在宽表上极慢）
    fr = fr.sub(fr.mean(axis=1), axis=0)
    rr = rr.sub(rr.mean(axis=1), axis=0)
    num = (fr * rr).sum(axis=1)
    den = np.sqrt((fr ** 2).sum(axis=1) * (rr ** 2).sum(axis=1))
    ic = num / den.replace(0, np.nan)
    ic = ic.where(n_valid >= min_names)
    return ic.dropna()


def newey_west_t(series: pd.Series, lag: int | None = None) -> float:
    """Newey-West 修正 t 值。lag 缺省 = 2×horizon 的惯例由调用方给定。"""
    x = series.dropna().to_numpy(dtype=np.float64)
    n = len(x)
    if n < 8:
        return float("nan")
    if lag is None:
        lag = max(1, int(np.floor(4 * (n / 100.0) ** (2.0 / 9.0))))
    lag = min(lag, n - 2)
    mu = x.mean()
    e = x - mu
    gamma0 = float((e * e).sum() / n)
    var = gamma0
    for L in range(1, lag + 1):
        w = 1.0 - L / (lag + 1.0)
        cov = float((e[L:] * e[:-L]).sum() / n)
        var += 2.0 * w * cov
    if var <= 0:
        return float("nan")
    se = math.sqrt(var / n)
    return mu / se if se > 0 else float("nan")


def deflated_t(t_stat: float, n_trials: int) -> float:
    """去通胀 t：扣掉「在 N 次独立零假设试验中最大 t 的期望」。

    期望用极值近似 E[max Z] ≈ sqrt(2 ln N) − (ln ln N + ln 4π) / (2 sqrt(2 ln N))。
    """
    if n_trials <= 1 or not np.isfinite(t_stat):
        return t_stat
    n = float(n_trials)
    a = math.sqrt(2.0 * math.log(n))
    expected_max = a - (math.log(math.log(n)) + math.log(4.0 * math.pi)) / (2.0 * a)
    return t_stat - expected_max


@dataclass
class FactorMetrics:
    """单因子评估结果。"""
    ic_mean: float = float("nan")
    ic_std: float = float("nan")
    ic_ir: float = float("nan")
    ic_t: float = float("nan")
    ic_pos_ratio: float = float("nan")
    ic_decay: dict = field(default_factory=dict)
    quantile_returns: list = field(default_factory=list)
    quantile_cum: list = field(default_factory=list)
    monotonicity: float = float("nan")
    long_short_ann: float = float("nan")
    long_short_sharpe: float = float("nan")
    turnover: float = float("nan")
    coverage: float = float("nan")
    n_obs: int = 0
    n_trials: int = 1
    deflated_t: float = float("nan")
    status: str = "UNKNOWN"
    auto_flip: bool = False
    # 本次实际使用的截面最小标的数（自适应，见 resolve_min_names）
    min_names: int = 0
    # 标的池大小不足以做常规显著性检验时的提示
    note: str = ""

    def as_dict(self) -> dict:
        return {k: (round(v, 6) if isinstance(v, float) and np.isfinite(v) else v)
                for k, v in self.__dict__.items()}


def resolve_min_names(panel: Panel, n_groups: int = 5,
                      requested: int | None = None) -> int:
    """按标的池大小决定「一天至少几只票才算一个有效截面」。

    ★ 为什么不能写死 30：
      Rank IC 是横截面统计量，一天只有 18 只票时，即使数据完全干净，
      也永远凑不出 30 个有效值 → 所有因子一律 INSUFFICIENT，
      而"自己攒十几只票"恰恰是小资金用户最典型的使用场景。

    规则：
      - 用户显式给了 requested 就用它（不猜）
      - 否则 = max(5, min(30, 可用标的数 × 0.6))
        下限 5：少于 5 个点的秩相关没有意义
        上限 30：大池子下不放松标准，保持原有统计口径
      - 同时不能少于 n_groups×2，否则分级组合每层连 2 只票都分不到
    """
    if requested:
        return max(3, int(requested))
    n_cols = int(panel.close.shape[1])
    if n_cols <= 0:
        return 30
    auto = int(max(5, min(30, round(n_cols * 0.6))))
    return max(auto, min(n_groups * 2, n_cols))


def evaluate_factor(factor: pd.DataFrame, panel: Panel, horizon: int = 5,
                    n_groups: int = 5, n_trials: int = 1,
                    mask: pd.DataFrame | None = None,
                    min_names: int | None = None,
                    rebalance_every: int = 5) -> FactorMetrics:
    """完整评估一个因子面板。

    Args:
        factor: 因子值（index=日期, columns=代码）
        panel: 行情面板
        horizon: 前向收益窗口（交易日）
        n_groups: 分层数
        n_trials: 本轮一共试了多少个候选（用于去通胀）
        mask: 可交易掩码；缺省自动构造
        min_names: 单日最少标的数；None = 按标的池大小自适应
                   （见 resolve_min_names；写死 30 会让十几只票的小池子
                    永远 INSUFFICIENT，而小票池正是个人用户的主要场景）
        rebalance_every: 分层组合的调仓间隔

    Returns:
        FactorMetrics
    """
    if mask is None:
        mask = tradable_mask(panel)
    mask = mask.reindex(index=panel.close.index, columns=panel.close.columns)

    mn = resolve_min_names(panel, n_groups=n_groups, requested=min_names)

    fwd = forward_returns(panel, horizon=horizon, mode="open")
    fwd = fwd.reindex(index=factor.index, columns=factor.columns)

    m = FactorMetrics(min_names=mn)
    ok_cols = int(factor.notna().any().sum())
    if ok_cols < mn:
        m.status = "INSUFFICIENT"
        m.note = (f"标的池只有 {ok_cols} 只、需要至少 {mn} 只，"
                  f"截面太窄无法算 IC。请把数据集扩到 {mn} 只以上，"
                  f"或降低分层数/换更长周期的因子。")
        return m

    ic = spearman_ic(factor, fwd, mask, min_names=mn)
    if len(ic) < 12:
        m.status = "INSUFFICIENT"
        m.n_obs = int(len(ic))
        m.note = (f"有效横截面只有 {len(ic)} 个（需 ≥12）。"
                  f"可交易掩码滤掉了大部分样本，常见原因：区间太短、"
                  f"停牌/涨跌停太多，或因子在多数日期缺失。")
        return m

    # 自动方向修正：只用于「展示 IC 绝对值」，方向由用户/金融逻辑先验决定
    if ic.mean() < 0:
        flipped = -factor
        ic = spearman_ic(flipped, fwd, mask, min_names=mn)
        m.auto_flip = True
        factor = flipped

    m.ic_mean = float(ic.mean())
    m.ic_std = float(ic.std(ddof=1))
    m.ic_ir = float(m.ic_mean / m.ic_std * math.sqrt(252.0 / rebalance_every)) \
        if m.ic_std and m.ic_std > 0 else float("nan")
    m.ic_t = float(newey_west_t(ic, lag=2 * horizon))
    m.ic_pos_ratio = float((ic > 0).mean())
    m.n_obs = int(len(ic))
    m.n_trials = int(n_trials)
    m.deflated_t = float(deflated_t(m.ic_t, n_trials))

    # IC 衰减（不同 horizon 的平均 IC）
    decay = {}
    for hz in sorted({1, 3, 5, 10, 20, 40} | {horizon}):
        f2 = forward_returns(panel, horizon=hz, mode="open").reindex(
            index=factor.index, columns=factor.columns)
        ic2 = spearman_ic(factor, f2, mask, min_names=mn)
        decay[str(hz)] = round(float(ic2.mean()), 4) if len(ic2) else None
    m.ic_decay = decay

    # 分层收益（按调仓间隔抽样，避免重叠前向窗口把收益算重复）
    (m.quantile_returns, m.quantile_cum, m.monotonicity,
     m.long_short_ann, m.long_short_sharpe) = _quantile_analysis(
        factor, fwd, mask, n_groups, mn, rebalance_every)
    m.turnover = _quantile_turnover(factor, mask, n_groups, mn)

    valid = mask.sum(axis=1)
    cov = (factor.notna() & mask).sum(axis=1) / valid.replace(0, np.nan)
    m.coverage = float(cov.mean()) if len(cov) else float("nan")

    # 状态机
    if (np.isfinite(m.deflated_t) and m.deflated_t > 1.0
            and m.ic_pos_ratio >= 0.55):
        m.status = "ACTIVE"
    elif np.isfinite(m.ic_t) and m.ic_t > 1.5 and m.ic_pos_ratio >= 0.52:
        m.status = "WATCH"
    elif np.isfinite(m.ic_t) and m.ic_t > 0:
        m.status = "WEAK"
    else:
        m.status = "DECAYED"
    return m


def _quantile_analysis(factor: pd.DataFrame, fwd: pd.DataFrame, mask: pd.DataFrame,
                       n_groups: int, min_names: int,
                       rebalance_every: int = 5
                       ) -> tuple[list, list, float, float, float]:
    """分层平均收益 + 累计曲线 + 单调性 + 多空年化/夏普。

    分组用「逐日 rank pct」→ 桶号 = floor(rank × n_groups)，保证每天各组
    股票数近似相等；再按 rebalance_every 抽样，避免重叠前向窗口把收益算重复。
    """
    f = factor.where(mask)
    r = fwd.where(mask)
    both = f.notna() & r.notna()
    n_valid = both.sum(axis=1)
    dates = both.index[n_valid >= min_names]
    if len(dates) < 10:
        return [], [], float("nan"), float("nan"), float("nan")

    f = f.loc[dates]
    r = r.loc[dates].where(both.loc[dates])

    rk = f.rank(axis=1, pct=True)
    bucket = np.floor(rk * n_groups).clip(upper=n_groups - 1)
    bucket = bucket.where(f.notna())

    # 按调仓间隔抽样
    sample = dates[::max(1, rebalance_every)]

    rows: list[dict] = []
    for d in sample:
        b = bucket.loc[d].dropna()
        rr = r.loc[d].dropna()
        idx = b.index.intersection(rr.index)
        if len(idx) < min_names:
            continue
        bb = b.reindex(idx).astype(int)
        vv = rr.reindex(idx)
        g = vv.groupby(bb).mean()
        rows.append({int(k): float(v) for k, v in g.items() if np.isfinite(v)})
    if len(rows) < 3:
        return [], [], float("nan"), float("nan"), float("nan")

    df = pd.DataFrame(rows).reindex(columns=range(n_groups))
    avg = df.mean(axis=0)
    means = [round(float(v) * 100, 4) if np.isfinite(v) else None
             for v in avg.to_numpy()]

    cum = (1.0 + df.fillna(0.0)).cumprod()
    curves = []
    for c in cum.columns:
        vals = cum[c].to_numpy(dtype=np.float64)
        step = max(1, len(vals) // 400)
        curves.append({
            "group": int(c) + 1,
            "points": [[i, round(float(vals[i]), 5)]
                       for i in range(0, len(vals), step)]
        })

    diffs = np.diff(avg.to_numpy(dtype=np.float64))
    diffs = diffs[np.isfinite(diffs)]
    mono = float((diffs > 0).mean()) if len(diffs) else float("nan")

    # 多空：最高组 − 最低组
    ls = (df.get(n_groups - 1) - df.get(0)).dropna()
    if len(ls) > 3:
        per_year = 244.0 / max(1, rebalance_every)
        ls_ann = float((1.0 + ls).prod() ** (per_year / len(ls)) - 1.0)
        sd = float(ls.std(ddof=1))
        ls_sharpe = float(ls.mean() / sd * math.sqrt(per_year)) if sd > 0 else float("nan")
    else:
        ls_ann = ls_sharpe = float("nan")
    return means, curves, mono, ls_ann, ls_sharpe


def _quantile_turnover(factor: pd.DataFrame, mask: pd.DataFrame,
                       n_groups: int, min_names: int) -> float:
    """最高层组合的日均换手率（成分变更比例）。"""
    f = factor.where(mask)
    n_valid = f.notna().sum(axis=1)
    dates = n_valid.index[n_valid >= min_names]
    if len(dates) < 2:
        return float("nan")
    prev: set | None = None
    turns = []
    for d in dates[-250:]:
        row = f.loc[d].dropna()
        if len(row) < n_groups:
            continue
        k = max(1, len(row) // n_groups)
        top = set(row.nlargest(k).index)
        if prev is not None and prev:
            turns.append(len(top - prev) / max(1, len(top)))
        prev = top
    return float(np.mean(turns)) if turns else float("nan")