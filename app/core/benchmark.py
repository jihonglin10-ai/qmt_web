# -*- coding: utf-8 -*-
"""基准指数与归因：把「赚的是 alpha 还是 beta」这件事算清楚。

为什么必须有这一层
------------------
一个策略年化 30%，听起来很好。但如果同期沪深300 涨了 35%，那这个策略
**跑输了指数，而且承担了更高的风险** —— 它只是在做多 beta，还做亏了。

没有基准，所有收益率数字都无法解释。所以本模块做三件事：

1. **拿基准**：本地 datadir 的指数 DAT（优先）→ 在线源兜底
2. **算归因**：beta 拆出市场暴露，剩下的才是 alpha；并给 alpha 的 t 值
3. **分段对照**：逐年 / 逐月 / 逐日 的「策略 vs 基准 vs 超额」

关键指标口径
------------
* `beta = cov(r_p, r_b) / var(r_b)` —— 市场每涨 1%，策略平均涨多少
* `alpha` = OLS 截距（日频），年化 = 日 alpha × 244
  **必须看 t 值**：alpha 2% 但 t=0.3 等于没有，那是噪声
* `IR = mean(r_p - r_b) / std(r_p - r_b) × √244` —— 超额收益的稳定性
* `TE = std(r_p - r_b) × √244` —— 跟踪误差，衡量「偏离基准多少」
* 上行/下行捕获 —— 涨的时候吃到多少、跌的时候挨了多少
  理想形态是「上行 ≥100%、下行 <100%」，这比单看 Sharpe 更能说明策略性格

★ 无风险利率一律取 0，与 `backtest._metrics` 的 Sharpe 口径保持一致。
  如果哪天要改成 2%，**必须两处一起改**，否则 Sharpe 与 alpha 会互相矛盾。
"""
from __future__ import annotations

import logging
import math
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import settings
from . import dat_reader

log = logging.getLogger(__name__)

TRADING_DAYS = 244

#: 基准清单：(代码, 名称, datadir 子目录, 在线源代码)
#: 只放本机能取到的宽基指数，避免选择了却拿不到数据。
BENCHMARKS: list[dict] = [
    {"code": "000300.SH", "name": "沪深300", "market": "SH", "online": "sh000300"},
    {"code": "000905.SH", "name": "中证500", "market": "SH", "online": "sh000905"},
    {"code": "000852.SH", "name": "中证1000", "market": "SH", "online": "sh000852"},
    {"code": "000001.SH", "name": "上证指数", "market": "SH", "online": "sh000001"},
    {"code": "399006.SZ", "name": "创业板指", "market": "SZ", "online": "sz399006"},
]

DEFAULT_BENCHMARK = "000300.SH"

_BY_CODE = {b["code"]: b for b in BENCHMARKS}

_CACHE: dict[str, pd.Series] = {}


def list_benchmarks() -> list[dict]:
    """给前端下拉框用。带 `available` 标记，选不到数据的直接标灰。"""
    out = []
    for b in BENCHMARKS:
        p = _dat_path(b)
        out.append({**b, "available": bool(p and p.exists())})
    return out


def _dat_path(b: dict) -> Path | None:
    try:
        base = Path(settings.IQUANT_DATADIR)
    except Exception:  # noqa: BLE001
        return None
    if not base.is_dir():
        return None
    return base / b["market"] / "86400" / f"{b['code'].split('.')[0]}.DAT"


def _from_datadir(code: str) -> pd.Series | None:
    b = _BY_CODE.get(code)
    if not b:
        return None
    p = _dat_path(b)
    if not p or not p.exists():
        return None
    try:
        df, _ = dat_reader.read_dat(p, code)
    except Exception as exc:  # noqa: BLE001 —— 单个指数读失败不该打断回测
        log.warning("读取基准 %s 失败: %s", code, exc)
        return None
    if df is None or df.empty or "close" not in df.columns:
        return None
    # read_dat 返回的是 RangeIndex，日期在 `date` 列（YYYY-MM-DD 字符串）
    if "date" not in df.columns:
        return None
    s = pd.Series(df["close"].to_numpy(dtype="float64"),
                  index=[str(x)[:10] for x in df["date"]])
    return s[s > 0]


def _from_online(code: str) -> pd.Series | None:
    b = _BY_CODE.get(code)
    if not b:
        return None
    try:
        from . import datasource
        df = datasource.fetch_kline(b["online"], adjust="none")
    except Exception as exc:  # noqa: BLE001
        log.info("在线取基准 %s 失败: %s", code, exc)
        return None
    if df is None or df.empty or "close" not in df.columns:
        return None
    s = pd.Series(df["close"].to_numpy(dtype="float64"),
                  index=[str(x)[:10] for x in df["date"]])
    return s[s > 0]


def load_series(code: str = DEFAULT_BENCHMARK) -> pd.Series | None:
    """取基准收盘价序列（index=YYYY-MM-DD）。

    本地优先：datadir 的指数 DAT 与回测用的是同一份数据源、同一复权口径
    （指数无复权问题），不会出现「基准和策略价格来自两个世界」。
    """
    if code in _CACHE:
        return _CACHE[code]
    # ★ 不能用 `a or b`：Series 的真值判断会抛 "truth value is ambiguous"
    s = _from_datadir(code)
    if s is None or s.empty:
        s = _from_online(code)
    if s is not None and not s.empty:
        s = s[~s.index.duplicated(keep="last")].sort_index()
        _CACHE[code] = s
    return s


# ---------------------------------------------------------------------------
# 归因计算
# ---------------------------------------------------------------------------
def _daily_returns(nav: pd.Series) -> pd.Series:
    s = nav.copy()
    s.index = [str(x)[:10] for x in s.index]
    return s.sort_index().pct_change().dropna()


def _ols_alpha(rp: np.ndarray, rb: np.ndarray, lags: int = 5) -> tuple[float, float, float]:
    """日频 OLS: rp = alpha + beta * rb + e，返回 (alpha, beta, alpha_t)。

    alpha 的 t 值用 **Newey-West 修正**：组合与基准的残差存在自相关
    （尤其是有停牌/涨跌停时），普通 OLS 标准误会低估，把噪声当成显著。
    这里按 lags 阶做 Bartlett 核的 HAC 估计。
    """
    n = len(rp)
    if n < 30:
        return 0.0, 0.0, 0.0
    x = np.column_stack([np.ones(n), rb])
    xtx_inv = np.linalg.pinv(x.T @ x)
    coef = xtx_inv @ (x.T @ rp)
    alpha, beta = float(coef[0]), float(coef[1])
    resid = rp - x @ coef

    # HAC（Newey-West）
    u = resid[:, None] * x                       # n×2
    S = u.T @ u
    for lag in range(1, min(lags, n - 1) + 1):
        w = 1.0 - lag / (lags + 1.0)             # Bartlett
        gamma = u[lag:].T @ u[:-lag]
        S += w * (gamma + gamma.T)
    cov = xtx_inv @ S @ xtx_inv
    se_alpha = math.sqrt(max(cov[0, 0], 1e-18))
    return alpha, beta, (alpha / se_alpha if se_alpha > 0 else 0.0)


def _capture(rp: np.ndarray, rb: np.ndarray) -> tuple[float, float]:
    up = rb > 0
    dn = rb < 0
    up_c = float(rp[up].mean() / rb[up].mean()) if up.any() and abs(rb[up].mean()) > 1e-12 else 0.0
    dn_c = float(rp[dn].mean() / rb[dn].mean()) if dn.any() and abs(rb[dn].mean()) > 1e-12 else 0.0
    return up_c, dn_c


def attribution(nav: pd.Series, bench: pd.Series) -> dict:
    """策略 vs 基准的归因。基准对齐不上时返回 `{"ok": False, "reason": ...}`。"""
    rp_all = _daily_returns(nav)
    if rp_all.empty:
        return {"ok": False, "reason": "净值序列为空"}
    rb_all = bench.pct_change().dropna()

    idx = rp_all.index.intersection(rb_all.index)
    if len(idx) < 30:
        return {"ok": False,
                "reason": f"与基准重叠交易日只有 {len(idx)} 天，不足以做归因（需 ≥30）"}
    rp = rp_all.loc[idx].to_numpy()
    rb = rb_all.loc[idx].to_numpy()

    alpha_d, beta, alpha_t = _ols_alpha(rp, rb)
    ex = rp - rb

    # ★ 年化必须用**几何**口径（复利），与 backtest._metrics 的 annual_return 对齐。
    #   用算术 `(1+mean)^244-1` 在高波动序列上会显著高于实际复利，
    #   同一份结果里出现两个"年化"，用户一定对不上账。
    def _geo(rs: np.ndarray) -> float:
        if len(rs) == 0:
            return 0.0
        growth = float(np.prod(1.0 + rs))
        if growth <= 0:
            return -1.0
        return growth ** (TRADING_DAYS / len(rs)) - 1.0

    ann_p = _geo(rp)
    ann_b = _geo(rb)
    vol_p = float(rp.std(ddof=1) * math.sqrt(TRADING_DAYS))
    vol_b = float(rb.std(ddof=1) * math.sqrt(TRADING_DAYS))
    te = float(ex.std(ddof=1) * math.sqrt(TRADING_DAYS))
    ir = float(ex.mean() / ex.std(ddof=1) * math.sqrt(TRADING_DAYS)) if ex.std(ddof=1) > 0 else 0.0
    corr = float(np.corrcoef(rp, rb)[0, 1]) if len(rp) > 2 else 0.0
    up_c, dn_c = _capture(rp, rb)

    # 复利口径的超额（更贴近真实体验：两个净值曲线终点的差）
    nav_s = nav.copy()
    nav_s.index = [str(x)[:10] for x in nav_s.index]
    nb = bench.loc[[i for i in idx]]
    # 把基准归一到与策略同起点
    base0 = nav_s.loc[idx[0]]
    bench_norm = nb / nb.iloc[0] * base0

    total_p = float(nav_s.loc[idx[-1]] / base0 - 1)
    total_b = float(nb.iloc[-1] / nb.iloc[0] - 1)

    # 判定：alpha 是否显著
    if abs(alpha_t) >= 2.0:
        verdict = "alpha 显著" if alpha_d > 0 else "显著负 alpha（跑输）"
        vlevel = "good" if alpha_d > 0 else "bad"
    elif abs(alpha_t) >= 1.0:
        verdict = "alpha 边际（证据不足，别当定论）"
        vlevel = "warn"
    else:
        verdict = "无显著 alpha —— 收益基本可由 beta 解释"
        vlevel = "flat"

    return {
        "ok": True,
        "code": "",
        "name": "",
        "n_days": int(len(idx)),
        "start": idx[0],
        "end": idx[-1],
        "alpha_daily": round(alpha_d, 6),
        "alpha_annual": round(alpha_d * TRADING_DAYS, 4),
        "alpha_t": round(alpha_t, 2),
        "beta": round(beta, 3),
        "ann_return": round(ann_p, 4),
        "bench_ann_return": round(ann_b, 4),
        "excess_annual": round(ann_p - ann_b, 4),
        "total_return": round(total_p, 4),
        "bench_total_return": round(total_b, 4),
        "excess_total": round(total_p - total_b, 4),
        "volatility": round(vol_p, 4),
        "bench_volatility": round(vol_b, 4),
        "tracking_error": round(te, 4),
        "info_ratio": round(ir, 3),
        "corr": round(corr, 3),
        "up_capture": round(up_c, 3),
        "down_capture": round(dn_c, 3),
        "verdict": verdict,
        "verdict_level": vlevel,
        # 画图用：归一后的两条曲线（策略起点 = 1）
        "curve": _norm_curve(nav_s, nb, idx),
    }


def _norm_curve(nav: pd.Series, bench: pd.Series, idx: pd.Index) -> list[dict]:
    """策略与基准都归一化到 1，便于同图对比。最多 800 点。"""
    n0 = float(nav.loc[idx[0]])
    b0 = float(bench.loc[idx[0]])
    if n0 <= 0 or b0 <= 0:
        return []
    step = max(1, len(idx) // 800)
    out = []
    for i in range(0, len(idx), step):
        d = idx[i]
        out.append({"date": str(d)[:10],
                    "nav": round(float(nav.loc[d]) / n0 - 1, 6),
                    "bench": round(float(bench.loc[d]) / b0 - 1, 6)})
    last = idx[-1]
    if out and out[-1]["date"] != str(last)[:10]:
        out.append({"date": str(last)[:10],
                    "nav": round(float(nav.loc[last]) / n0 - 1, 6),
                    "bench": round(float(bench.loc[last]) / b0 - 1, 6)})
    return out


# ---------------------------------------------------------------------------
# 分段对照
# ---------------------------------------------------------------------------
def _period_returns(s: pd.Series, freq: str) -> pd.Series:
    """按周期（年/月）算收益，**首期也要有值**。

    ★ 直接 `resample().last().pct_change()` 会把第一期丢掉（它没有前值），
      于是 2020-01 起的回测只显示 2021/2022/2023 —— 用户会以为数据缺了。
      这里在序列最前面补一个「区间首日净值」作为基准点，
      第一期收益 = 该期末 / 首日 − 1（略保守：忽略了首日当天的涨跌，
      因为首日没有前收，本来就算不出来）。
    """
    if s is None or len(s) < 2:
        return pd.Series(dtype="float64")
    t = s.copy()
    t.index = pd.to_datetime([str(x)[:10] for x in t.index])
    t = t.sort_index()
    last = t.resample(freq).last()

    first_key = last.index[0]
    anchor = pd.Series([float(t.iloc[0])], index=[first_key - pd.Timedelta(days=1)])
    merged = pd.concat([anchor, last])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    return merged.pct_change().dropna()


def yearly_compare(nav: pd.Series, bench: pd.Series | None) -> list[dict]:
    """逐年：策略 / 基准 / 超额。基准缺失时 bench 为 None。"""
    a = _period_returns(nav, "YE")
    b = _period_returns(bench, "YE") if bench is not None else pd.Series(dtype=float)
    out = []
    for d, v in a.items():
        key = d.year
        bv = float(b.get(d, np.nan)) if len(b) else np.nan
        out.append({
            "year": str(key),
            "strategy": round(float(v), 4),
            "bench": None if not np.isfinite(bv) else round(bv, 4),
            "excess": None if not np.isfinite(bv) else round(float(v) - bv, 4),
            "win": None if not np.isfinite(bv) else bool(v > bv),
        })
    return out


def monthly_compare(nav: pd.Series, bench: pd.Series | None) -> list[dict]:
    """逐月：策略 / 基准 / 超额。前端画热力图与表格都用这个。"""
    a = _period_returns(nav, "ME")
    b = _period_returns(bench, "ME") if bench is not None else pd.Series(dtype=float)
    out = []
    for d, v in a.items():
        bv = float(b.get(d, np.nan)) if len(b) else np.nan
        out.append({
            "month": d.strftime("%Y-%m"),
            "year": str(d.year),
            "m": int(d.month),
            "strategy": round(float(v), 4),
            "bench": None if not np.isfinite(bv) else round(bv, 4),
            "excess": None if not np.isfinite(bv) else round(float(v) - bv, 4),
        })
    return out


def daily_table(nav: pd.Series, bench: pd.Series | None) -> list[dict]:
    """逐日：净值、当日收益、基准当日收益、超额、回撤。

    行数可能上千，调用方负责分页/限流；这里不做截断，
    因为「逐日都要能看到」是明确需求（截断会让人以为数据丢了）。
    """
    s = nav.copy()
    s.index = [str(x)[:10] for x in s.index]
    s = s.sort_index()
    r = s.pct_change()
    dd = s / s.cummax() - 1.0
    b = None
    if bench is not None and len(bench):
        bb = bench.copy()
        bb.index = [str(x)[:10] for x in bb.index]
        b = bb.sort_index().reindex(s.index).ffill()
    rb = b.pct_change() if b is not None else None

    out = []
    for i, (d, v) in enumerate(s.items()):
        rv = r.iloc[i]
        bv = None
        ex = None
        if rb is not None:
            x = rb.iloc[i]
            if pd.notna(x):
                bv = round(float(x), 5)
                if pd.notna(rv):
                    ex = round(float(rv) - float(x), 5)
        out.append({
            "date": d,
            "nav": round(float(v), 2),
            "ret": None if pd.isna(rv) else round(float(rv), 5),
            "bench_ret": bv,
            "excess": ex,
            "dd": round(float(dd.iloc[i]), 5),
        })
    return out


# ---------------------------------------------------------------------------
# 结论 / 诊断
# ---------------------------------------------------------------------------
def diagnose(metrics: dict, attr: dict, yearly: list[dict],
             bench_name: str = "") -> dict:
    """把一堆数字翻译成「这个策略到底行不行」的结论。

    刻意不给单一评分：单个分数会掩盖「收益高但回撤 50%」这种致命组合。
    改成一组分维度的判断，每条形如 `{level, title, text}`，
    level ∈ good / warn / bad / flat，前端按颜色分组显示。

    Args:
        metrics: `backtest._metrics` 的输出（绝对收益指标）
        attr: `attribution` 的输出
        yearly: `yearly_compare` 的输出（用来算年度胜率）
        bench_name: 基准名称，用于文案

    Returns:
        {"verdict": {...}, "items": [...]}
    """
    items: list[dict] = []

    def add(level: str, title: str, text: str) -> None:
        items.append({"level": level, "title": title, "text": text})

    if not metrics:
        return {"verdict": {"level": "flat", "text": "数据不足，无法评价"}, "items": []}

    ann = float(metrics.get("annual_return") or 0)
    mdd = float(metrics.get("max_drawdown") or 0)
    sharpe = float(metrics.get("sharpe") or 0)
    calmar = float(metrics.get("calmar") or 0)
    turn = float(metrics.get("turnover_x") or 0)

    # ---- 1. 收益来源：alpha 还是 beta ----
    if attr.get("ok"):
        beta = float(attr["beta"])
        a_ann = float(attr["alpha_annual"])
        b_ann = float(attr["bench_ann_return"])
        a_t = float(attr["alpha_t"])
        beta_part = beta * b_ann
        # ★ 不能用 beta贡献/总收益 算占比：总收益接近 0 时这个比值会炸到几百 %，
        #   显示成「约 -702% 来自 beta」这种既难看又无意义的数字。
        #   改成「beta 贡献 与 alpha 贡献 的绝对值占比」，恒在 0~1 之间，永远说得通。
        denom = abs(beta_part) + abs(a_ann)
        share_txt = (f"从贡献量级看，市场（beta）部分占 {abs(beta_part) / denom:.0%}、"
                     f"选股（alpha）部分占 {abs(a_ann) / denom:.0%}"
                     if denom > 1e-6 else "")
        if share_txt and abs(a_t) < 1.0:
            # 量级占比与统计显著性要分开说，否则读者会觉得自相矛盾
            share_txt += "（但 alpha 的量级不可信，见下条）"

        lv = attr.get("verdict_level", "flat")
        add(lv, "收益来源（alpha / beta）",
            (f"年化 {ann:+.2%}；同期 {bench_name} {b_ann:+.2%}。"
             f"beta={beta:.2f}，意味着市场每涨 1% 策略平均涨 {beta:.2f}%。"
             f"扣除市场贡献后，年化 alpha {a_ann:+.2%}（t={a_t:.2f}）。"
             + (f" {share_txt}。" if share_txt else "")
             + " " + str(attr.get("verdict", ""))))

        if abs(a_t) < 1.0:
            add("warn", "这个 alpha 不可信",
                f"t={a_t:.2f} 远低于 2，统计上与 0 无法区分。"
                f"换个区间或换一批股票，结果可能完全反过来 —— 别拿它当策略有效的证据。")
        elif abs(a_t) < 2.0:
            add("warn", "alpha 处于灰色地带",
                f"t={a_t:.2f}，有正向迹象但没过 2 的门槛。建议延长区间或做样本外验证再决定。")

        # ---- 2. 相对表现 ----
        ir = float(attr["info_ratio"])
        te = float(attr["tracking_error"])
        ex = float(attr["excess_annual"])
        lv2 = "good" if ex > 0 and ir > 0.5 else ("bad" if ex < 0 else "warn")
        add(lv2, "相对基准表现",
            f"年化超额 {ex:+.2%}，信息比率 IR={ir:.2f}，跟踪误差 {te:.2%}。"
            + (" IR>0.5 说明超额收益相对稳定。" if ir > 0.5
               else " IR 偏低说明超额主要靠少数时段，不具持续性。"))

        # ---- 3. 涨跌不对称性 ----
        up = float(attr["up_capture"])
        dn = float(attr["down_capture"])
        if up > 0 or dn > 0:
            lv3 = "good" if up > 1.0 and dn < 1.0 else (
                "bad" if up < 0.9 and dn > 0.9 else "flat")
            style = ""
            if up > 1.05 and dn < 0.95:
                style = "典型的「涨得多、跌得少」，这是最理想的形态。"
            elif up < 0.95 and dn > 0.95:
                style = "「涨得少、跌得多」，比直接买指数还差，需要重新考虑。"
            elif abs(up - dn) < 0.1:
                style = "上下行捕获接近，说明策略基本是基准的放大/缩小版，alpha 存疑。"
            add(lv3, "涨跌不对称性",
                f"上行捕获 {up:.2f}（市场涨 1% 时策略涨 {up:.2f}%），"
                f"下行捕获 {dn:.2f}。{style}")

        # ---- 4. 年度胜率 ----
        wins = [y for y in yearly if y.get("win") is not None]
        if wins:
            n_win = sum(1 for y in wins if y["win"])
            rate = n_win / len(wins)
            lv4 = "good" if rate >= 0.6 else ("bad" if rate < 0.4 else "warn")
            worst = min(wins, key=lambda y: (y["excess"] if y["excess"] is not None else 0))
            add(lv4, "跑赢基准的年度",
                f"{len(wins)} 年里有 {n_win} 年跑赢（{rate:.0%}）。"
                f"最差的一年是 {worst['year']}，"
                f"落后 {abs((worst.get('excess') or 0)):.2%}。")
    else:
        add("flat", "未做基准对比",
            attr.get("reason") or "没选基准，只能看绝对收益，无法判断赚的是 alpha 还是 beta。")

    # ---- 5. 风险 ----
    lv5 = "good" if mdd > -0.15 else ("warn" if mdd > -0.3 else "bad")
    dur = float(metrics.get("mdd_duration_pct") or 0)
    add(lv5, "回撤",
        f"最大回撤 {mdd:.2%}，有 {dur:.0%} 的时间处于 −5% 以下的回撤区。"
        + (" 回撤控制尚可。" if mdd > -0.15 else
           " 回撤偏大，实盘中很难拿住 —— 多数人在这个位置就割了。"))

    # ---- 6. 风险调整后收益 ----
    lv6 = "good" if sharpe >= 1.0 else ("warn" if sharpe >= 0.5 else "bad")
    add(lv6, "风险调整后收益",
        f"夏普 {sharpe:.2f}，Calmar {calmar:.2f}，年化波动 "
        f"{float(metrics.get('volatility') or 0):.2%}。"
        + (" 夏普 ≥1 属于可接受区间。" if sharpe >= 1.0 else
           " 夏普 <1 意味着承担的波动没换来相称的收益。"))

    # ---- 7. 交易成本 ----
    lv7 = "good" if turn < 8 else ("warn" if turn < 20 else "bad")
    add(lv7, "交易频率",
        f"年化换手约 {turn:.1f} 倍，共 {int(metrics.get('n_trades') or 0)} 笔。"
        + (" 频率合理。" if turn < 8 else
           " 换手偏高，手续费与滑点会持续侵蚀收益；"
           "可以考虑拉长调仓周期或减少持仓变动。"))

    # ---- 分段稳定性 ----
    seg = metrics.get("segment_annual") or {}
    if len(seg) >= 2:
        vals = list(seg.values())
        same = all(v > 0 for v in vals) or all(v < 0 for v in vals)
        spread = max(vals) - min(vals)
        add("good" if same and spread < 0.3 else "warn", "前后半段一致性",
            f"前半段年化 {vals[0]:+.2%}，后半段 {vals[1]:+.2%}，"
            f"差 {spread:.2%}。"
            + ("方向一致，稳定性尚可。" if same else
               "前后方向相反 —— 策略有效期可能已经过去，务必看最近一段再决定。"))

    # ---- 总结 ----
    if attr.get("ok"):
        a_t = float(attr["alpha_t"])
        ex = float(attr["excess_annual"])
        if a_t >= 2 and ex > 0:
            lv = "good"
            txt = "有统计显著的正 alpha 且跑赢基准。仍需样本外验证后再考虑上钱。"
        elif ex > 0:
            lv = "warn"
            txt = ("跑赢了基准，但 alpha 不显著 —— 可能只是风格暴露碰巧奏效，"
                   "换个市场环境未必重复。")
        else:
            lv = "bad"
            txt = "未能跑赢基准。先别优化参数，先确认因子逻辑本身站不站得住。"
    else:
        lv = "flat"
        txt = "缺少基准对比，无法判断收益来源。建议选一个基准重新回测。"

    return {"verdict": {"level": lv, "text": txt}, "items": items}



def attach(nav: pd.Series, code: str | None,
           start: str | None = None, end: str | None = None,
           metrics: dict | None = None) -> dict:
    """给回测结果装配基准、归因与评价。

    Args:
        nav: 策略净值序列（index 为日期字符串）
        code: 基准代码；None/""/ "none" 表示不对比
        start, end: 回测区间（仅用于裁基准、减少无用计算）
        metrics: `backtest._metrics` 的结果。传了才会生成「评价」条目 ——
                 这样即便没选基准，风险/频率/稳定性评价仍然可用。

    Returns:
        {
          "enabled": bool, "reason": str,
          "meta": {code, name},
          "attr": {...归因...},
          "yearly": [...], "monthly": [...], "daily": [...],
          "diagnosis": {"verdict": {...}, "items": [...]}
        }
    """
    empty = {"enabled": False, "reason": "", "meta": {}, "attr": {},
             "yearly": [], "monthly": [], "daily": []}
    if not code or str(code).lower() in ("none", "off", "无"):
        empty["reason"] = "未选择基准，只有绝对收益指标"
        empty["diagnosis"] = diagnose(metrics or {}, {}, [], "")
        return empty

    b = _BY_CODE.get(code)
    if not b:
        empty["reason"] = f"未知基准代码 {code}"
        empty["diagnosis"] = diagnose(metrics or {}, {}, [], "")
        return empty

    s = load_series(code)
    if s is None or s.empty:
        empty["reason"] = (f"取不到 {b['name']}（{code}）的历史数据："
                           f"datadir 无该指数文件，在线源也不可用")
        empty["diagnosis"] = diagnose(metrics or {}, {}, [], "")
        return empty

    if start:
        s = s[s.index >= str(start)[:10]]
    if end:
        s = s[s.index <= str(end)[:10]]
    if len(s) < 2:
        empty["reason"] = f"{b['name']} 在所选区间内没有数据"
        empty["diagnosis"] = diagnose(metrics or {}, {}, [], "")
        return empty

    attr = attribution(nav, s)
    if not attr.get("ok"):
        empty["reason"] = attr.get("reason") or "归因计算失败"
        empty["diagnosis"] = diagnose(metrics or {}, {}, [], "")
        return empty

    attr["code"] = code
    attr["name"] = b["name"]
    yearly = yearly_compare(nav, s)
    return {
        "enabled": True,
        "reason": "",
        "meta": {"code": code, "name": b["name"]},
        "attr": attr,
        "yearly": yearly,
        "monthly": monthly_compare(nav, s),
        "daily": daily_table(nav, s),
        "diagnosis": diagnose(metrics or {}, attr, yearly, b["name"]),
    }
