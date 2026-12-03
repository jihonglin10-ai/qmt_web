# -*- coding: utf-8 -*-
"""数据质量体检：在跑回测之前，先证明数据是可信的。

为什么必须有这一层
------------------
回测最贵的错误不是"策略不好"，而是**数据坏了却不知道**：
* 复权没做对 → 收益率凭空多出几十个百分点
* 停牌日被当成正常交易日 → 波动率被低估
* 成交额单位错（手 vs 股）→ 流动性过滤失效
* 价格跳变没清洗 → 动量/反转因子直接废掉

这些错误**不会报错**，只会让回测曲线变得很漂亮。所以每一项检查都要给出
"命中多少条、严重程度、可不可以继续用"的明确结论。

六项检查
--------
1. **OHLC 自洽**：high ≥ low、close ∈ [low, high]、价格 > 0
2. **VWAP 落区间**：`amount / (volume × 100)` 应落在 [low, high]。
   这是发现"成交额单位错/字段串位"的最有效手段（DAT 逆向时靠它抓到 int64 高低位错序）。
3. **价格跳变**：单日 |涨跌| > 21% 且无除权解释 → 疑似未复权/脏数据
4. **停牌识别**：成交量为 0 或价格缺失的交易日占比
5. **覆盖度**：每只票的有效天数 / 全区间天数；上市晚、退市早都会体现
6. **日期连续性**：重复日期、缺口
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import dataset as dataset_mod

log = logging.getLogger(__name__)

#: A 股单日涨跌幅上限（主板 10%、双创 20%、ST 5%）。用 21% 作阈值，
#: 超过它基本都是「未复权」或数据错，而不是正常波动。
JUMP_THRESHOLD = 0.21

SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}


@dataclass
class Finding:
    key: str
    title: str
    severity: str            # error | warn | info
    count: int = 0
    ratio: float = 0.0
    detail: str = ""
    samples: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"key": self.key, "title": self.title, "severity": self.severity,
                "count": self.count, "ratio": round(self.ratio, 4),
                "detail": self.detail, "samples": self.samples[:8]}


def _sample(pairs: list[tuple], n: int = 5) -> list[str]:
    """把 (日期, 标的) 元组列表转成可读字符串。"""
    return [f"{str(d)[:10]} {c}" for d, c in pairs[:n]]


def audit(ds_id: str) -> dict:
    """对数据集做一次完整体检。

    Returns:
        {
          "dataset": {...},
          "summary": {"verdict": "ok|warn|bad", "errors": n, "warns": n},
          "findings": [...],
          "coverage": {"codes": n, "days": n, "density": 0.x},
          "codes": [每只票的简要统计，按问题数排序]
        }
    """
    panel = dataset_mod.load_panel(ds_id)
    close, high, low, open_ = panel.close, panel.high, panel.low, panel.open
    vol, amt = panel.volume, panel.amount

    findings: list[Finding] = []
    dates = list(close.index)
    codes = [str(c) for c in close.columns]
    total_cells = int(close.shape[0] * close.shape[1])

    # -- 1. OHLC 自洽 ------------------------------------------------------
    bad_hi = (high < low) & high.notna() & low.notna()
    bad_close = ((close > high * 1.001) | (close < low * 0.999)) & close.notna() \
        & high.notna() & low.notna()
    bad_px = (close <= 0) & close.notna()
    n_bad = int(bad_hi.to_numpy().sum() + bad_close.to_numpy().sum()
                + bad_px.to_numpy().sum())
    idx_bad = []
    for mask in (bad_hi, bad_close, bad_px):
        st = np.argwhere(mask.to_numpy())
        idx_bad.extend([(dates[i], codes[j]) for i, j in st[:20]])
    findings.append(Finding(
        "ohlc", "OHLC 自洽性", "error" if n_bad else "info", n_bad,
        n_bad / max(1, total_cells),
        "high<low、收盘价越界、或价格 ≤ 0 —— 这些行必须剔除后才能算因子",
        _sample(idx_bad)))

    # -- 2. VWAP 落区间 ----------------------------------------------------
    # ★ 关键前提：`amount`/`volume` 是**不复权**口径，而 open/high/low/close 可能是前复权。
    #   两者不在同一坐标系，直接比会 100% 误报（实测某数据集 78% 的行被判越界，
    #   实际数据完全正常：vwap=16.803 对应 raw_close=16.870，比值 0.996）。
    #   正确做法：用当日复权因子 F = raw_close/close 把 high/low 还原到不复权口径。
    with np.errstate(divide="ignore", invalid="ignore"):
        vwap = amt / (vol * 100.0)
    ok = vol.gt(0) & amt.gt(0) & vwap.notna()

    raw = getattr(panel, "raw_close", None)
    has_raw = raw is not None and not getattr(raw, "empty", True) and raw.shape == close.shape
    if has_raw:
        with np.errstate(divide="ignore", invalid="ignore"):
            factor = (raw / close).replace([np.inf, -np.inf], np.nan)
        hi_cmp = high * factor
        lo_cmp = low * factor
        basis = "已用 raw_close 还原到不复权口径"
    else:
        hi_cmp, lo_cmp = high, low
        basis = "未找到不复权价，按同口径比较"

    out_of_range = ok & ((vwap > hi_cmp * 1.02) | (vwap < lo_cmp * 0.98))
    n_oob = int(out_of_range.to_numpy().sum())
    n_checked = int(ok.to_numpy().sum())
    ratio_oob = n_oob / max(1, n_checked)
    st = np.argwhere(out_of_range.to_numpy())
    findings.append(Finding(
        "vwap", "成交额与价格是否自洽（VWAP 区间检验）",
        "error" if ratio_oob > 0.02 else ("warn" if n_oob else "info"),
        n_oob, ratio_oob,
        (f"用 amount/(volume×100) 估出的当日均价，应落在 [最低价, 最高价] 内（留 2% 容差）。"
         f"越界说明成交额单位或字段可能串位。{basis}，已检查 {n_checked:,} 个有效格点。"),
        [f"{str(dates[i])[:10]} {codes[j]} vwap={vwap.iat[i, j]:.3f} "
         f"区间[{lo_cmp.iat[i, j]:.2f},{hi_cmp.iat[i, j]:.2f}]"
         for i, j in st[:5]] if n_oob else []))

    # -- 3. 价格跳变 -------------------------------------------------------
    ret = close.pct_change()
    jumps = ret.abs() > JUMP_THRESHOLD
    n_jump = int(jumps.to_numpy().sum())
    st = np.argwhere(jumps.to_numpy())
    findings.append(Finding(
        "jump", f"单日涨跌超过 {JUMP_THRESHOLD:.0%}",
        "warn" if n_jump else "info", n_jump,
        n_jump / max(1, total_cells),
        ("A 股有涨跌停限制，超过 21% 基本是「未复权」或数据错误。"
         "如果数据本身是不复权价，除权日就会命中这里 —— 属正常，但必须知道。"),
        [f"{str(dates[i])[:10]} {codes[j]} {ret.iat[i, j]:+.1%}" for i, j in st[:6]]))

    # -- 4. 停牌/零成交 ----------------------------------------------------
    zero_vol = (vol.fillna(0) <= 0)
    n_zero = int(zero_vol.to_numpy().sum())
    findings.append(Finding(
        "suspend", "零成交（停牌或未交易）",
        "info" if n_zero else "info", n_zero,
        n_zero / max(1, total_cells),
        ("停牌日必须从收益率计算中排除，否则会被当成「涨跌 0%」压低波动率。"
         "回测引擎已按「无开盘价则顺延」处理。"),
        _sample([(dates[i], codes[j]) for i, j in np.argwhere(zero_vol.to_numpy())[:20]])))

    # -- 5. 覆盖度 ---------------------------------------------------------
    valid = close.notna() & (close > 0)
    per_code = valid.sum(axis=0)
    n_days = len(dates)
    density = float(per_code.sum() / max(1, n_days * len(codes)))
    thin = [(codes[i], int(per_code.iloc[i])) for i in np.argsort(per_code.to_numpy())[:5]]
    findings.append(Finding(
        "coverage", "数据覆盖度", "warn" if density < 0.8 else "info",
        int((per_code < n_days * 0.8).sum()),
        1 - density,
        (f"全库平均覆盖 {density:.1%}（有效格点 / 理论格点）。"
         f"覆盖不足 80% 的标的会影响横截面 IC 的稳定性。"),
        [f"{c} 仅 {n} 天" for c, n in thin if n < n_days * 0.9]))

    # -- 6. 日期连续性 -----------------------------------------------------
    dup = int(pd.Index(dates).duplicated().sum())
    gaps = []
    if len(dates) > 1:
        # dates 可能是字符串索引（Arrow 后端），必须先转 datetime 才能 diff
        dt = pd.to_datetime(pd.Series([str(d)[:10] for d in dates]), errors="coerce")
        diffs = dt.diff().dt.days.dropna()
        # ★ 阈值必须 > 长假长度，否则春节/国庆会被误报成数据缺口。
        #   A 股最长连续休市：春节约 9-11 天、国庆约 9-10 天（含周末）→ 取 15 天。
        long_gaps = diffs[diffs > 15]
        gaps = [f"{str(dates[i])[:10]} 前有 {int(v)} 天缺口"
                for i, v in long_gaps.items()][:6]
    findings.append(Finding(
        "dates", "日期连续性", "warn" if dup else "info", dup + len(gaps),
        (dup + len(gaps)) / max(1, len(dates)),
        ("重复日期会让同一天被算两次；超过 15 天的缺口通常是数据缺失"
         "（春节/国庆长假约 9-11 天，已在阈值内）。"),
        ([f"重复日期 {d}" for d in pd.Index(dates)[pd.Index(dates).duplicated()][:3]]
         + gaps)))

    # -- 汇总 --------------------------------------------------------------
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], -f.count))
    errors = sum(1 for f in findings if f.severity == "error")
    warns = sum(1 for f in findings if f.severity == "warn")
    verdict = "bad" if errors else ("warn" if warns else "ok")

    # 逐票问题计数（前端表格用）
    per_code_rows = []
    for j, code in enumerate(codes):
        s = close.iloc[:, j]
        v = s.notna() & (s > 0)
        r = s.pct_change()
        per_code_rows.append({
            "code": code,
            "days": int(v.sum()),
            "coverage": round(float(v.sum() / max(1, n_days)), 4),
            "jumps": int((r.abs() > JUMP_THRESHOLD).sum()),
            "zero_vol": int(zero_vol.iloc[:, j].sum()),
            "first": str(s.first_valid_index())[:10] if s.first_valid_index() else "",
            "last": str(s.last_valid_index())[:10] if s.last_valid_index() else "",
        })
    per_code_rows.sort(key=lambda x: (x["jumps"], -x["coverage"]), reverse=True)

    return {
        "dataset": {"id": ds_id, "codes": len(codes), "days": n_days,
                    "start": str(dates[0])[:10] if dates else "",
                    "end": str(dates[-1])[:10] if dates else ""},
        "summary": {"verdict": verdict, "errors": errors, "warns": warns,
                    "density": round(density, 4)},
        "findings": [f.to_dict() for f in findings],
        "codes": per_code_rows[:60],
    }
