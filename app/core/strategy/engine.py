# -*- coding: utf-8 -*-
"""策略信号引擎：表单配置 → 目标持仓。

和回测的关系
------------
**共用同一套口径，不是各写一遍**：
* 可交易掩码 → `evaluate.tradable_mask`（与回测同一处常量）
* 因子求值   → `expression.evaluate`
* 选股排序   → 与 `backtest.run_backtest` 的选股逻辑一致（因子加权 → 掩码 → top_n）

为什么必须共用：如果策略引擎自己写一遍选股，回测和实盘的结论就会对不上，
而且这种偏差**永远不会报错**，只会让回测数字变成幻觉。

防未来函数
----------
`as_of_bar` 之前的数据才用于算信号；
下单价格另取（默认用最近可得收盘价，纸面演练近似开盘价）。
引擎**不做"用今天的收盘价算今天的信号再按今天的价格成交"**这种偷看。

板块权限
--------
用户没有创业板/科创板权限时，回测赚的钱实盘拿不到 —— 所以这里**两道闸**：
① 选股层 `universe.boards` 过滤；② 下单前 `buyable()` 再查一次。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .. import dataset as dataset_mod
from .. import evaluate, expression
from ..evaluate import (DEFAULT_MIN_AMOUNT, DEFAULT_MIN_LIST_DAYS,
                        DEFAULT_MIN_PRICE, tradable_mask)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 板块
# ---------------------------------------------------------------------------
BOARD_LABELS = {
    "main": "主板（沪 600/601/603/605 · 深 000/001/002/003）",
    "gem": "创业板（300/301）",
    "star": "科创板（688/689）",
    "bj": "北交所（8xx/4xx/920）",
}


def board_of(code: str) -> str:
    """判断板块。认不出来归 `other`，不猜成主板 —— 猜错就是越权交易。"""
    num = str(code).split(".")[0].strip()
    if not num.isdigit():
        return "other"
    if num.startswith(("600", "601", "603", "605")):
        return "main"
    if num.startswith(("000", "001", "002", "003")):
        return "main"
    if num.startswith(("300", "301")):
        return "gem"
    if num.startswith(("688", "689")):
        return "star"
    if num.startswith(("8", "4")) or num.startswith("920"):
        return "bj"
    return "other"


def board_mask(codes: list[str], allowed: list[str]) -> list[bool]:
    allowed_set = {b for b in (allowed or []) if b}
    if not allowed_set or "all" in allowed_set:
        return [True] * len(codes)
    return [board_of(c) in allowed_set for c in codes]


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
DEFAULT_CONFIG: dict[str, Any] = {
    "universe": {
        "boards": ["main"],
        "min_price": DEFAULT_MIN_PRICE,
        "min_amount": DEFAULT_MIN_AMOUNT,
        "min_list_days": DEFAULT_MIN_LIST_DAYS,
        "exclude_st": True,
        "max_codes": 0,          # 0 = 不限；填数字则只取流动性前 N 只，控制算力
    },
    "factors": [],
    "select": {"top_n": 10, "weight_mode": "equal"},
    "rebalance": {"every_days": 5, "at": "09:35"},
    "risk": {
        "max_position_pct": 0.1,
        "stop_loss": 0.08,
        "take_profit": 0.0,
        "trailing_stop": 0.0,
        "daily_loss_limit": 0.03,
        "cash_buffer": 0.02,
    },
    "capital_limit": 100_000.0,
    "allow_sell": True,
}

WEIGHT_MODES = {
    "equal": "等权",
    "score": "按分数（因子值归一化）",
    "inv_vol": "逆波动（低波动票权重更高）",
}


def merge_config(cfg: dict | None) -> dict:
    """把用户配置叠到默认上（浅合并每层，缺的字段用默认，不报错）。"""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()}
    for k, v in (cfg or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------
@dataclass
class Target:
    code: str
    weight: float
    score: float = 0.0

    def to_dict(self) -> dict:
        return {"code": self.code, "weight": round(self.weight, 6),
                "score": round(self.score, 6)}


@dataclass
class SignalResult:
    as_of: str
    targets: list[Target] = field(default_factory=list)
    candidates: int = 0
    excluded_board: int = 0
    excluded_mask: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "as_of": self.as_of,
            "targets": [t.to_dict() for t in self.targets],
            "candidates": self.candidates,
            "excluded_board": self.excluded_board,
            "excluded_mask": self.excluded_mask,
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# 信号计算
# ---------------------------------------------------------------------------
def _factor_scores(panel, factors: list[dict], idx: int) -> tuple[pd.Series, list[str]]:
    """在 idx 这一行上，把多个因子加权成一个得分。

    Returns:
        (score Series, 警告列表)
    """
    notes: list[str] = []
    total_w = 0.0
    acc: pd.Series | None = None
    for f in factors or []:
        expr = str(f.get("expression") or "").strip()
        if not expr:
            continue
        try:
            mat = expression.evaluate(panel, expr)
        except Exception as exc:  # noqa: BLE001 —— 单个因子坏掉不该拖垮整轮
            notes.append(f"因子「{f.get('name') or expr[:20]}」求值失败：{exc}")
            continue
        row = mat.iloc[idx]
        direction = str(f.get("direction") or "high").lower()
        # 横截面 z-score，让不同量纲的因子能相加
        mu, sd = row.mean(), row.std(ddof=0)
        if not np.isfinite(sd) or sd == 0:
            notes.append(f"因子「{f.get('name') or expr[:20]}」截面无差异，已跳过")
            continue
        z = (row - mu) / sd
        if direction == "low":
            z = -z
        w = float(f.get("weight") or 1.0)
        acc = z * w if acc is None else acc.add(z * w, fill_value=0.0)
        total_w += abs(w)

    if acc is None:
        return pd.Series(dtype="float64"), notes
    if total_w > 0:
        acc = acc / total_w
    return acc.dropna(), notes


def _inv_vol_weights(panel, codes: list[str], idx: int) -> dict[str, float]:
    """逆波动权重：用最近 60 个交易日的收益率标准差。"""
    w = 60
    lo = max(0, idx - w + 1)
    sub = panel.close.iloc[lo:idx + 1][codes]
    ret = sub.pct_change().iloc[1:]
    vol = ret.std(ddof=0)
    vol = vol.replace(0, np.nan)
    inv = 1.0 / vol
    inv = inv.replace([np.inf, -np.inf], np.nan).dropna()
    if inv.empty:
        return {c: 1.0 / max(1, len(codes)) for c in codes}
    s = inv.sum()
    return {c: float(inv.get(c, 0.0) / s) for c in codes}


def compute_signal(panel, cfg: dict, as_of_idx: int | None = None) -> SignalResult:
    """算出某一天的目标持仓。

    Args:
        panel: 行情面板
        cfg: 策略配置（会自动 merge 默认值）
        as_of_idx: 用面板第几行作为「今天」。None = 最后一行。

    Returns:
        SignalResult
    """
    c = merge_config(cfg)
    n = len(panel.close.index)
    if n == 0:
        return SignalResult(as_of="", notes=["面板为空"])
    idx = n - 1 if as_of_idx is None else max(0, min(int(as_of_idx), n - 1))
    as_of = str(panel.close.index[idx])[:10]

    u = c["universe"]
    mask = tradable_mask(panel, min_price=float(u["min_price"]),
                         min_amount=float(u["min_amount"]),
                         min_list_days=int(u["min_list_days"]))
    valid_codes = [str(x) for x in mask.columns[mask.iloc[idx].fillna(False).to_numpy()]]
    excluded_mask = int(mask.shape[1] - len(valid_codes))

    # 板块过滤（闸①）
    allow_boards = u.get("boards") or ["main"]
    bm = board_mask(valid_codes, allow_boards)
    kept = [code for code, ok in zip(valid_codes, bm) if ok]
    excluded_board = len(valid_codes) - len(kept)

    notes: list[str] = []
    if not kept:
        return SignalResult(as_of=as_of, excluded_board=excluded_board,
                            excluded_mask=excluded_mask,
                            notes=["可用标的为 0：请放宽可交易条件或板块范围"])

    # 流动性预筛，控制算力（对全市场 5000 只逐个求因子会很慢）
    max_codes = int(u.get("max_codes") or 0)
    if max_codes and len(kept) > max_codes:
        amt = panel.amount.iloc[idx][kept].sort_values(ascending=False)
        kept = list(amt.head(max_codes).index)
        notes.append(f"按成交额取前 {max_codes} 只参与打分")

    score, fnotes = _factor_scores(panel, c["factors"], idx)
    notes.extend(fnotes)
    if score.empty:
        return SignalResult(as_of=as_of, candidates=len(kept),
                            excluded_board=excluded_board,
                            excluded_mask=excluded_mask,
                            notes=notes + ["所有因子都不可用，无法排序"])

    score = score[score.index.isin(kept)].sort_values(ascending=False)
    if score.empty:
        return SignalResult(as_of=as_of, candidates=len(kept),
                            excluded_board=excluded_board,
                            excluded_mask=excluded_mask,
                            notes=notes + ["掩码与因子覆盖没有交集"])

    sel = c["select"]
    top_n = max(1, int(sel.get("top_n") or 10))
    picks = list(score.head(top_n).index)
    mode = str(sel.get("weight_mode") or "equal")

    if mode == "inv_vol":
        w = _inv_vol_weights(panel, picks, idx)
    elif mode == "score":
        s = score.head(top_n)
        # 平移成正数再归一，避免负分导致权重为负（做空在 A 股个人户不可用）
        s = s - s.min() + 1e-9
        tot = float(s.sum())
        w = {code: float(v / tot) for code, v in s.items()} if tot > 0 else {}
    else:
        w = {code: 1.0 / len(picks) for code in picks}

    targets = [Target(code=code, weight=float(w.get(code, 0.0)),
                      score=float(score.get(code, 0.0))) for code in picks]
    targets = [t for t in targets if t.weight > 0]
    tot = sum(t.weight for t in targets)
    if tot > 0:      # 归一，确保权重和 = 1
        for t in targets:
            t.weight = t.weight / tot

    return SignalResult(as_of=as_of, targets=targets, candidates=len(kept),
                        excluded_board=excluded_board, excluded_mask=excluded_mask,
                        notes=notes)


# ---------------------------------------------------------------------------
# 目标 → 委托
# ---------------------------------------------------------------------------
@dataclass
class PlannedOrder:
    code: str
    side: str
    qty: int
    price: float
    target_weight: float
    current_qty: float
    reason: str

    def to_dict(self) -> dict:
        return {"code": self.code, "side": self.side, "qty": self.qty,
                "price": round(self.price, 4),
                "target_weight": round(self.target_weight, 6),
                "current_qty": self.current_qty, "reason": self.reason}


def plan_orders(panel, targets: list[Target], positions: list[dict],
                nav: float, cfg: dict, as_of_idx: int | None = None,
                prices: dict[str, float] | None = None) -> tuple[list[PlannedOrder], list[str]]:
    """目标持仓 → 差额委托清单。

    只做差额调整（超配减、不足加），**不整体平掉再买** —— 那样会凭空多付一轮成本。

    Args:
        targets: 目标持仓
        positions: 当前持仓（[{"code","qty","avail_qty"}, ...]）
        nav: 总权益（仓位分配的分母）
        prices: 可选，指定每只票的成交参考价；缺省用面板最近收盘价

    Returns:
        (委托清单, 警告列表)
    """
    c = merge_config(cfg)
    notes: list[str] = []
    n = len(panel.close.index)
    idx = n - 1 if as_of_idx is None else max(0, min(int(as_of_idx), n - 1))

    if prices is None:
        prices = {}
        last = panel.close.iloc[idx]
        for t in targets:
            if t.code in last.index and pd.notna(last[t.code]):
                prices[t.code] = float(last[t.code])
        for p in positions:
            code = p["code"]
            if code not in prices and code in last.index and pd.notna(last[code]):
                prices[code] = float(last[code])

    risk = c["risk"]
    cap = float(risk.get("max_position_pct") or 0.1)
    budget = nav * (1.0 - float(risk.get("cash_buffer") or 0.0))
    capital_limit = float(c.get("capital_limit") or 0)
    if capital_limit > 0:
        budget = min(budget, capital_limit)

    cur = {p["code"]: float(p["qty"]) for p in positions}
    avail = {p["code"]: float(p.get("avail_qty", p["qty"])) for p in positions}

    # ------------------------------------------------------------------
    # 0) 先「定稿」目标持仓，买卖两侧共用它
    # ------------------------------------------------------------------
    # ★ 这一步必须在卖出之前完成。曾经把剔除买不起标的的逻辑只放在买入段，
    #   导致卖出按 25% 的原始权重减仓、买入按 33% 的归一权重加仓 ——
    #   同一轮里先卖后买，凭空多付一轮成本，而且净值会被磨损掉。
    final: list[Target] = []
    dropped: list[str] = []
    for t in targets:
        px = prices.get(t.code, 0.0)
        held = cur.get(t.code, 0) > 0
        if px <= 0:
            if held:
                # 有持仓但没价格：保留目标（下面因无价跳过），绝不因为"没价"就清仓
                final.append(Target(code=t.code, weight=t.weight, score=t.score))
            else:
                notes.append(f"{t.code} 无可用价格，已从目标中剔除")
                dropped.append(t.code)
            continue
        if held:
            # 已持有的不动权重：不能因为"一手太贵"就把已有仓位判成不该持有
            final.append(Target(code=t.code, weight=t.weight, score=t.score))
            continue
        budget_t = min(t.weight * budget, nav * cap)
        if budget_t < px * 100:
            notes.append(f"{t.code} 一手需 {px * 100:,.0f} 元 > 可用 {budget_t:,.0f} 元，已剔除")
            dropped.append(t.code)
            continue
        final.append(Target(code=t.code, weight=t.weight, score=t.score))

    if dropped and final:
        # 被剔除标的的权重按比例分给剩下的，否则这部分钱会闲置成现金，
        # 实际仓位显著低于配置（小资金账户尤其明显）。
        tot_w = sum(t.weight for t in final)
        if tot_w > 0:
            final = [Target(code=t.code, weight=t.weight / tot_w, score=t.score)
                     for t in final]
        notes.append(f"{len(dropped)} 只标的买不起一手，权重已重新分配")

    tgt = {t.code: t for t in final}
    orders: list[PlannedOrder] = []

    # ------------------------------------------------------------------
    # 1) 卖出：不在定稿目标里的清仓 + 超配的减仓
    # ------------------------------------------------------------------
    for code, qty in cur.items():
        if qty <= 0:
            continue
        px = prices.get(code, 0.0)
        if px <= 0:
            notes.append(f"{code} 无可用价格，跳过卖出（避免按 0 元报单）")
            continue
        if code in tgt:
            want = min(tgt[code].weight * budget, nav * cap)
        else:
            want = 0.0
        want_qty = int(want / px // 100 * 100)
        delta = int(qty) - want_qty
        if delta <= 0:
            continue
        sellable = int(min(delta, avail.get(code, qty)))
        if sellable < 1:
            continue
        orders.append(PlannedOrder(code=code, side="sell", qty=sellable, price=px,
                                   target_weight=tgt[code].weight if code in tgt else 0.0,
                                   current_qty=qty,
                                   reason="调出目标" if code not in tgt else "减仓至目标权重"))

    # ------------------------------------------------------------------
    # 2) 买入：定稿目标里缺的部分
    # ------------------------------------------------------------------
    # 按权重从大到小买；同权重时**价格高的先买** —— 贵的买不起就是真买不起，
    # 便宜的可以吃剩余现金；反过来会让最后几笔因资金不足被拒。
    buy_list = sorted(final, key=lambda x: (-x.weight, -prices.get(x.code, 0.0)))
    for t in buy_list:
        px = prices.get(t.code, 0.0)
        if px <= 0:
            continue
        want = min(t.weight * budget, nav * cap)
        want_qty = int(want / px // 100 * 100)
        have = int(cur.get(t.code, 0))
        delta = want_qty - have
        if delta < 100:
            continue
        orders.append(PlannedOrder(code=t.code, side="buy", qty=delta, price=px,
                                   target_weight=t.weight, current_qty=have,
                                   reason="建仓" if have == 0 else "加仓至目标权重"))

    if not orders:
        notes.append("已与目标一致，无需调仓")
    return orders, notes


def estimate_turnover(orders: list[PlannedOrder], nav: float) -> float:
    """预估换手率（按成交额 / 净值）。前端用来提示"这轮会不会太频繁"。"""
    if nav <= 0 or not orders:
        return 0.0
    amount = sum(o.qty * o.price for o in orders)
    return round(amount / nav, 4)


def load_panel_for(ds_id: str, cfg: dict) -> Any:
    """按策略配置加载面板（带预热窗口）。"""
    c = merge_config(cfg)
    warm = int(c["universe"].get("min_list_days") or 60) + 40
    start = c.get("start")
    end = c.get("end")
    panel = dataset_mod.load_panel(ds_id, start, end)
    # 面板已按区间裁好；这里只保证够算因子
    if len(panel.close.index) < max(20, warm // 2):
        raise ValueError(f"数据不足：只有 {len(panel.close.index)} 个交易日，"
                         f"至少需要 {max(20, warm // 2)} 个")
    return panel
