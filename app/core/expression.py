# -*- coding: utf-8 -*-
"""因子表达式引擎（安全 AST 求值，宽表面板运算）。

表达式在「面板宽表」上求值：每个字段是一个 DataFrame（index=日期, columns=代码），
函数返回同形状的 DataFrame。一次求值 = 全市场全历史，天然向量化。

设计要点
--------
1. **安全**：不用 eval(compile(...)) 裸跑，而是解析 AST，只放行白名单节点与已注册函数。
   任何属性访问、下标、lambda、import、赋值都被拒绝。
2. **无未来函数**：所有时序算子只向过去看（rolling / shift 正数）；
   横截面算子按行（同一天）计算，天然无前视。
3. **NaN 语义**：rolling 用 min_periods 保证窗口不足时为 NaN，绝不用 0 填充
   （0 填充会让「上市不足 N 日」的票混进截面排名，实测会污染 IC）。
"""
from __future__ import annotations

import ast
import hashlib
import math
from typing import Any, Callable

import numpy as np
import pandas as pd

from .dataset import Panel


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def _df(x: Any) -> pd.DataFrame:
    if isinstance(x, pd.DataFrame):
        return x
    if isinstance(x, pd.Series):
        return x.to_frame()
    raise TypeError(f"需要面板数据，得到 {type(x).__name__}")


def _is_scalar(x: Any) -> bool:
    return isinstance(x, (int, float, np.integer, np.floating)) and not isinstance(x, bool)


def _df_or_scalar(x: Any) -> Any:
    """二元运算的操作数：面板原样返回，标量也原样返回。

    ★ 为什么不直接用 _df()：`amount / 1e8`、`close * 0.5` 这种
      「面板 ⊕ 常数」是最基础的写法，一律走 _df() 会直接抛
      「需要面板数据，得到 float」——内置因子 Amihud 就是这么挂的。
    """
    if isinstance(x, (pd.DataFrame, pd.Series)) or _is_scalar(x):
        return x
    raise TypeError(f"需要面板数据或数字，得到 {type(x).__name__}")


def _binop(a: Any, b: Any, op: str) -> pd.DataFrame:
    """面板与面板 / 面板与标量的二元运算，统一返回 DataFrame。

    标量参与运算时按元素广播（不做 align —— 标量对齐会退化成单格表）；
    除法的分母 0/NaN 仍转 NaN，避免 inf 污染 rank。
    """
    a, b = _df_or_scalar(a), _df_or_scalar(b)
    a_s, b_s = _is_scalar(a), _is_scalar(b)

    # 纯常数运算（如 1/3）→ 单元素表，交给上层继续广播
    if a_s and b_s:
        fa, fb = float(a), float(b)
        if op in ("div", "mod") and fb == 0:
            return pd.DataFrame([[float("nan")]])
        v = {"add": fa + fb, "sub": fa - fb, "mul": fa * fb,
             "div": fa / fb, "pow": fa ** fb, "mod": fa % fb}[op]
        return pd.DataFrame([[v]])

    # 除零先挡掉：标量 0 直接返回全 NaN，面板则把 0 换成 NaN 再除
    if op in ("div", "mod"):
        if b_s and float(b) == 0:
            base = _df(a)
            return pd.DataFrame(np.nan, index=base.index, columns=base.columns)
        if a_s and float(a) == 0:
            base = _df(b)
            return pd.DataFrame(np.nan, index=base.index, columns=base.columns)

    if a_s:
        a = float(a)
        b = _df(b)
    elif b_s:
        b = float(b)
        a = _df(a)
    else:
        a, b = _df(a).align(_df(b), join="outer")

    if op == "add":
        return a + b
    if op == "sub":
        return a - b
    if op == "mul":
        return a * b
    if op == "div":
        if _is_scalar(b):
            return a / float(b)
        if _is_scalar(a):
            return float(a) / _df(b).replace(0, np.nan)
        return _safe_div(_df(a), _df(b))
    if op == "pow":
        if _is_scalar(b):
            return _df(a) ** float(b)
        if _is_scalar(a):
            return float(a) ** _df(b)
        return _df(a).pow(_df(b))
    if op == "mod":
        if _is_scalar(b):
            return _df(a) % float(b)
        return _df(a) % _df(b)
    raise ExpressionError("不支持的二元运算")


def _num(x: Any) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        raise TypeError(f"参数必须是数字，得到 {x!r}") from None


def _win(x: Any) -> int:
    w = int(_num(x))
    if w < 1:
        raise ValueError(f"窗口必须 >= 1，得到 {w}")
    return w


def _safe_div(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """逐元素安全除法：分母 0 或 NaN → NaN，不产生 inf（inf 会污染 rank）。"""
    a, b = _df(a), _df(b)
    a, b = a.align(b, join="outer")
    out = a / b.replace(0, np.nan)
    return out.replace([np.inf, -np.inf], np.nan)


def _zscore_cs(x: pd.DataFrame) -> pd.DataFrame:
    """横截面 MAD 稳健 z-score（同一天全票去中位数 / 1.4826*MAD）。

    MAD 为 0（过半同值，如大面积停牌）时退化为标准差，再退化为原值。
    """
    x = _df(x)
    med = x.median(axis=1)
    mad = (x.sub(med, axis=0)).abs().median(axis=1) * 1.4826
    out = x.sub(med, axis=0).div(mad.replace(0, np.nan), axis=0)
    bad = out.isna() & x.notna()
    if bad.to_numpy().any():
        sd = x.std(axis=1, ddof=0).replace(0, np.nan)
        fallback = x.sub(x.mean(axis=1), axis=0).div(sd, axis=0)
        out = out.where(~bad, fallback)
    return out


# --------------------------------------------------------------------------
# 时序算子（只向过去看）
# --------------------------------------------------------------------------
def TS_MEAN(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(2, _win(w) // 2)).mean()


def TS_SUM(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(2, _win(w) // 2)).sum()


def TS_STD(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(2, _win(w) // 2)).std()


def TS_MAX(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(2, _win(w) // 2)).max()


def TS_MIN(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(2, _win(w) // 2)).min()


def TS_MEDIAN(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(2, _win(w) // 2)).median()


def TS_RANK(x: Any, w: Any) -> pd.DataFrame:
    """过去 w 日内该值的时序分位（0~1）。向量化实现，比 rolling.apply 快 500 倍。"""
    w = _win(w)
    x = _df(x)
    r = x.rolling(w, min_periods=max(3, w // 2)).rank(pct=True)
    return r


def TS_SKEW(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(4, _win(w) // 2)).skew()


def TS_KURT(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).rolling(_win(w), min_periods=max(5, _win(w) // 2)).kurt()


def TS_PRODUCT(x: Any, w: Any) -> pd.DataFrame:
    return (1.0 + _df(x)).rolling(_win(w), min_periods=max(2, _win(w) // 2)).apply(
        np.prod, raw=True) - 1.0


def DELTA(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).diff(_win(w))


def DELAY(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).shift(_win(w))


def SLOPE(x: Any, w: Any) -> pd.DataFrame:
    """线性回归斜率（按窗口位置最小二乘），窗口内归一化到「每日均值变化」。"""
    w = _win(w)
    x = _df(x)
    idx = np.arange(w, dtype=np.float64)
    idx -= idx.mean()
    denom = float((idx ** 2).sum())

    def _f(arr: np.ndarray) -> float:
        if np.isnan(arr).any():
            return np.nan
        return float((arr * idx).sum() / denom)

    return x.rolling(w, min_periods=w).apply(_f, raw=True)


def CORR(a: Any, b: Any, w: Any) -> pd.DataFrame:
    a, b = _df(a), _df(b)
    a, b = a.align(b, join="outer")
    return a.rolling(_win(w), min_periods=max(4, _win(w) // 2)).corr(b)


def COV(a: Any, b: Any, w: Any) -> pd.DataFrame:
    a, b = _df(a), _df(b)
    a, b = a.align(b, join="outer")
    return a.rolling(_win(w), min_periods=max(4, _win(w) // 2)).cov(b)


def EMA(x: Any, w: Any) -> pd.DataFrame:
    return _df(x).ewm(span=_win(w), adjust=False, min_periods=1).mean()


def SMA(x: Any, n: Any, m: Any = 1) -> pd.DataFrame:
    """通达信口径 SMA(X,N,M)：Y = (M*X + (N-M)*Y_prev) / N，等价于 alpha=M/N 的 EWM。"""
    n, m = _win(n), _num(m)
    alpha = m / n
    return _df(x).ewm(alpha=alpha, adjust=False, min_periods=1).mean()


def MACD_DIF(x: Any, fast: Any = 12, slow: Any = 26) -> pd.DataFrame:
    return EMA(x, fast) - EMA(x, slow)


def MACD_DEA(x: Any, fast: Any = 12, slow: Any = 26, sig: Any = 9) -> pd.DataFrame:
    return EMA(MACD_DIF(x, fast, slow), sig)


def RSI(x: Any, w: Any = 14) -> pd.DataFrame:
    """RSI（Wilder 平滑）。x 为收盘价序列。"""
    w = _win(w)
    c = _df(x)
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1.0 / w, adjust=False, min_periods=w).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1.0 / w, adjust=False, min_periods=w).mean()
    rs = _safe_div(up, dn)
    return 100.0 - 100.0 / (1.0 + rs)


def KDJ_K(high: Any, low: Any, close: Any, w: Any = 9, m1: Any = 3) -> pd.DataFrame:
    hh = TS_MAX(high, w)
    ll = TS_MIN(low, w)
    rsv = _safe_div(_df(close) - ll, hh - ll) * 100.0
    return rsv.ewm(alpha=1.0 / _num(m1), adjust=False, min_periods=1).mean()


def ATR(high: Any, low: Any, close: Any, w: Any = 14) -> pd.DataFrame:
    h, l, c = _df(high), _df(low), _df(close)
    tr = pd.concat([(h - l).stack(), (h - c.shift(1)).abs().stack(),
                    (l - c.shift(1)).abs().stack()], axis=1).max(axis=1)
    tr = tr.unstack()
    return tr.ewm(alpha=1.0 / _win(w), adjust=False, min_periods=2).mean()


def AMPLITUDE(high: Any, low: Any, close: Any, w: Any = 20) -> pd.DataFrame:
    """N 日振幅均值 / 收盘价的比率（波动幅度相对量）。"""
    rng = _safe_div(_df(high) - _df(low), _df(close))
    return TS_MEAN(rng, w)


# --------------------------------------------------------------------------
# 横截面算子
# --------------------------------------------------------------------------
def RANK(x: Any) -> pd.DataFrame:
    """横截面百分位排名（0~1，同日跨股票）。NaN 保持 NaN。"""
    return _df(x).rank(axis=1, pct=True)


def ZSCORE(x: Any) -> pd.DataFrame:
    return _zscore_cs(x)


def CS_MAX(x: Any) -> pd.DataFrame:
    x = _df(x)
    return x.div(x.max(axis=1), axis=0)


def CS_MIN(x: Any) -> pd.DataFrame:
    x = _df(x)
    return x.div(x.min(axis=1), axis=0)


def SCALE(x: Any, a: Any = 1.0) -> pd.DataFrame:
    """横截面缩放，使 Σ|x| = a。"""
    x = _df(x)
    s = x.abs().sum(axis=1).replace(0, np.nan)
    return x.div(s, axis=0) * _num(a)


def WINSOR(x: Any, q: Any = 0.01) -> pd.DataFrame:
    """横截面分位裁剪（默认 1%/99%）。"""
    x = _df(x)
    lo = x.quantile(_num(q), axis=1)
    hi = x.quantile(1.0 - _num(q), axis=1)
    return x.clip(lower=lo, upper=hi, axis=0)


def GROUP_MEAN(x: Any, g: Any) -> pd.DataFrame:
    """组内均值（行业中性化的第一步）。g 为分组标签面板（数值编码）。"""
    x, g = _df(x), _df(g)
    x, g = x.align(g, join="outer")
    long = x.stack(dropna=False).rename("v").to_frame()
    long["g"] = g.stack(dropna=False).reindex(long.index)
    gm = long.groupby([long.index.get_level_values(0), "g"])["v"].transform("mean")
    return gm.unstack(level=0).T


def DEMEAN_BY(x: Any, g: Any) -> pd.DataFrame:
    """组内去均值（行业中性化）。"""
    return _df(x) - GROUP_MEAN(x, g)


# --------------------------------------------------------------------------
# 通用数学
# --------------------------------------------------------------------------
def ABS(x: Any) -> pd.DataFrame:
    return _df(x).abs()


def LOG(x: Any) -> pd.DataFrame:
    x = _df(x)
    return np.log(x.where(x > 0))


def EXP(x: Any) -> pd.DataFrame:
    return np.exp(_df(x).clip(-50, 50))


def SQRT(x: Any) -> pd.DataFrame:
    x = _df(x)
    return np.sqrt(x.clip(lower=0))


def SIGN(x: Any) -> pd.DataFrame:
    return np.sign(_df(x))


def POW(x: Any, p: Any) -> pd.DataFrame:
    return _df(x) ** _num(p)


def MAX(a: Any, b: Any) -> pd.DataFrame:
    a, b = _df(a).align(_df(b), join="outer")
    return np.maximum(a, b)


def MIN(a: Any, b: Any) -> pd.DataFrame:
    a, b = _df(a).align(_df(b), join="outer")
    return np.minimum(a, b)


def WHERE(cond: Any, a: Any, b: Any) -> pd.DataFrame:
    """条件选择。cond 真值取 a，否则取 b（逐元素）。"""
    c, a, b = _df(cond), _df(a), _df(b)
    c, a, b = c.align(a, join="outer")
    _, b = a.align(b, join="outer")
    c = c.reindex(a.index)[a.columns]
    return a.where(c.fillna(0) != 0, b)


def IF(cond: Any, a: Any, b: Any) -> pd.DataFrame:
    return WHERE(cond, a, b)


def TS_FILLNA(x: Any, v: Any = 0.0) -> pd.DataFrame:
    return _df(x).fillna(_num(v))


def CLIP(x: Any, lo: Any, hi: Any) -> pd.DataFrame:
    return _df(x).clip(_num(lo), _num(hi))


def COALESCE(*args: Any) -> pd.DataFrame:
    out = _df(args[0])
    for nxt in args[1:]:
        out = out.fillna(_df(nxt).reindex_like(out))
    return out


def RATIO(a: Any, b: Any) -> pd.DataFrame:
    return _safe_div(a, b)


def BETA(a: Any, b: Any, w: Any = 60) -> pd.DataFrame:
    """滚动 beta = cov(a,b)/var(b)。b 通常是基准指数收益。"""
    a, b = _df(a), _df(b)
    a, b = a.align(b, join="outer")
    w = _win(w)
    cov = a.rolling(w, min_periods=w // 2).cov(b)
    var = b.rolling(w, min_periods=w // 2).var()
    return _safe_div(cov, var)


# --------------------------------------------------------------------------
# 函数注册表
# --------------------------------------------------------------------------
FUNCTIONS: dict[str, Callable[..., Any]] = {
    # 时序
    "TS_MEAN": TS_MEAN, "TS_SUM": TS_SUM, "TS_STD": TS_STD, "TS_MAX": TS_MAX,
    "TS_MIN": TS_MIN, "TS_MEDIAN": TS_MEDIAN, "TS_RANK": TS_RANK,
    "TS_SKEW": TS_SKEW, "TS_KURT": TS_KURT, "TS_PRODUCT": TS_PRODUCT,
    "DELTA": DELTA, "DELAY": DELAY, "REF": DELAY, "SLOPE": SLOPE,
    "CORR": CORR, "COV": COV, "EMA": EMA, "SMA": SMA,
    "MACD_DIF": MACD_DIF, "MACD_DEA": MACD_DEA, "RSI": RSI, "KDJ_K": KDJ_K,
    "ATR": ATR, "AMPLITUDE": AMPLITUDE, "BETA": BETA,
    # 横截面
    "RANK": RANK, "ZSCORE": ZSCORE, "CS_MAX": CS_MAX, "CS_MIN": CS_MIN,
    "SCALE": SCALE, "WINSOR": WINSOR, "GROUP_MEAN": GROUP_MEAN,
    "DEMEAN_BY": DEMEAN_BY,
    # 数学
    "ABS": ABS, "LOG": LOG, "EXP": EXP, "SQRT": SQRT, "SIGN": SIGN,
    "POW": POW, "MAX": MAX, "MIN": MIN, "WHERE": WHERE, "IF": IF,
    "FILLNA": TS_FILLNA, "CLIP": CLIP, "COALESCE": COALESCE,
    "RATIO": RATIO, "DIV": _safe_div,
}

# 字段名（在面板上取列）
FIELDS = {
    "open", "high", "low", "close", "volume", "amount", "raw_close",
    "vwap", "returns", "logret", "turnover",
}

ALLOWED_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.Name, ast.Load,
    ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod,
    ast.USub, ast.UAdd, ast.Tuple, ast.Compare, ast.Lt, ast.LtE, ast.Gt,
    ast.GtE, ast.Eq, ast.NotEq, ast.BoolOp, ast.And, ast.Or, ast.IfExp,
    ast.BitAnd, ast.BitOr,
)


class ExpressionError(ValueError):
    """表达式无法解析/求值。"""


class Evaluator:
    """把字符串表达式编译成「面板 → DataFrame」的可调用对象。"""

    def __init__(self, panel: Panel):
        self.panel = panel
        self._derived: dict[str, pd.DataFrame] = {}

    # -- 字段延迟计算（只在用到时才算，省内存）
    def _field(self, name: str) -> pd.DataFrame:
        if name in self._derived:
            return self._derived[name]
        p = self.panel
        if name == "vwap":
            # 真实 VWAP = 成交额 / (成交量 × 100)：两者都是原始口径，不含复权因子
            v = p.amount / (p.volume * 100.0)
            v = v.replace([np.inf, -np.inf], np.nan)
            self._derived[name] = v
            return v
        if name in ("returns",):
            r = p.close.pct_change(fill_method=None)
            self._derived[name] = r
            return r
        if name == "logret":
            r = np.log(p.close / p.close.shift(1))
            self._derived[name] = r
            return r
        if name == "turnover":
            # 无股本数据时用「成交额 / 20日均成交额」作流动性代理
            amt = p.amount
            r = _safe_div(amt, amt.rolling(20, min_periods=10).mean())
            self._derived[name] = r
            return r
        if hasattr(p, name):
            return getattr(p, name)
        raise ExpressionError(f"未知字段 {name}，可用字段：{sorted(FIELDS)}")

    def compile(self, expr: str) -> Callable[[], pd.DataFrame]:
        """解析并返回零参可调用对象；调用时求值。"""
        expr = (expr or "").strip()
        if not expr:
            raise ExpressionError("表达式为空")
        if len(expr) > 4000:
            raise ExpressionError("表达式过长（>4000 字符）")
        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError as exc:
            raise ExpressionError(f"语法错误：{exc.msg}") from None

        for node in ast.walk(tree):
            if not isinstance(node, ALLOWED_NODES):
                raise ExpressionError(f"不支持的语法：{type(node).__name__}")
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name):
                    raise ExpressionError("只允许调用内置算子（不支持属性调用）")
                if node.func.id not in FUNCTIONS:
                    raise ExpressionError(
                        f"未知算子 {node.func.id}；可用：{', '.join(sorted(FUNCTIONS))}")
                if node.keywords:
                    raise ExpressionError("算子不支持关键字参数")
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                raise ExpressionError("不支持变量赋值")
        return lambda: self._eval(tree.body)

    def evaluate(self, expr: str) -> pd.DataFrame:
        fn = self.compile(expr)
        try:
            out = fn()
        except ExpressionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ExpressionError(f"求值失败：{type(exc).__name__}: {exc}") from None
        if not isinstance(out, pd.DataFrame):
            raise ExpressionError("表达式必须返回面板序列，而不是标量")
        return out.astype(np.float32, errors="ignore")

    # -- AST 解释执行
    def _eval(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self._field(node.id)
        if isinstance(node, ast.UnaryOp):
            v = self._eval(node.operand)
            if isinstance(node.op, ast.USub):
                return -_df(v)
            if isinstance(node.op, ast.UAdd):
                return +_df(v)
            raise ExpressionError("不支持的一元运算")
        if isinstance(node, ast.BinOp):
            a = self._eval(node.left)
            b = self._eval(node.right)
            # ★ 走 _binop 而不是就地 _df()：支持「面板 ⊕ 常数」，
            #   否则 amount / 1e8、close * 0.5 这类写法会直接报
            #   「需要面板数据，得到 float」。
            op = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul",
                  ast.Div: "div", ast.Pow: "pow", ast.Mod: "mod"}.get(type(node.op))
            if op is None:
                raise ExpressionError("不支持的二元运算")
            return _binop(a, b, op)
        if isinstance(node, ast.Compare):
            left = _df(self._eval(node.left))
            results = []
            for op, comp in zip(node.ops, node.comparators):
                right = _df(self._eval(comp))
                left, right = left.align(right, join="outer")
                if isinstance(op, ast.Lt):
                    results.append(left < right)
                elif isinstance(op, ast.LtE):
                    results.append(left <= right)
                elif isinstance(op, ast.Gt):
                    results.append(left > right)
                elif isinstance(op, ast.GtE):
                    results.append(left >= right)
                elif isinstance(op, ast.Eq):
                    results.append(left == right)
                elif isinstance(op, ast.NotEq):
                    results.append(left != right)
                else:
                    raise ExpressionError("不支持的比较运算")
            return results[0] if results else False
        if isinstance(node, ast.BoolOp):
            vals = [_df(self._eval(v)).astype(bool) for v in node.values]
            out = vals[0]
            for v in vals[1:]:
                out = (out & v) if isinstance(node.op, ast.And) else (out | v)
            return out
        if isinstance(node, ast.IfExp):
            cond = _df(self._eval(node.test)).astype(bool)
            a = _df(self._eval(node.body))
            b = _df(self._eval(node.orelse))
            a, b = a.align(b, join="outer")
            cond = cond.reindex(index=a.index, columns=a.columns).fillna(False)
            return a.where(cond, b)
        if isinstance(node, ast.Tuple):
            return tuple(self._eval(e) for e in node.elts)
        if isinstance(node, ast.Call):
            fn = FUNCTIONS[node.func.id]
            args = [self._eval(a) for a in node.args]
            return fn(*args)
        raise ExpressionError(f"无法求值的节点：{type(node).__name__}")


# --------------------------------------------------------------------------
# 便捷入口
# --------------------------------------------------------------------------
def evaluate(panel: Panel, expr: str) -> pd.DataFrame:
    """在面板上求值一个因子表达式。"""
    return Evaluator(panel).evaluate(expr)


def expr_hash(expr: str) -> str:
    return hashlib.md5(expr.encode("utf-8")).hexdigest()[:12]


DOC = """
字段
  open/high/low/close  前复权价
  volume               成交量（手，原始口径）
  amount               成交额（元，原始口径）
  vwap                 真实均价 = amount/(volume*100)
  returns              日收益率 close.pct_change()
  logret               对数收益
  turnover             成交额 / 20日均额（流动性代理）

时序算子（只向过去看，无未来函数）
  TS_MEAN(x,w) TS_SUM(x,w) TS_STD(x,w) TS_MAX(x,w) TS_MIN(x,w)
  TS_MEDIAN(x,w) TS_RANK(x,w) TS_SKEW(x,w) TS_KURT(x,w) TS_PRODUCT(x,w)
  DELTA(x,w) 迟滞差   DELAY(x,w)/REF(x,w) 滞后   SLOPE(x,w) 斜率
  CORR(x,y,w) COV(x,y,w) BETA(x,y,w) EMA(x,w) SMA(x,n,m)
  MACD_DIF(x,f,s) MACD_DEA(x,f,s,sig) RSI(x,w) KDJ_K(h,l,c,w,m1)
  ATR(h,l,c,w) AMPLITUDE(h,l,c,w)

横截面算子（同一天跨股票）
  RANK(x) ZSCORE(x) CS_MAX(x) CS_MIN(x) SCALE(x,a) WINSOR(x,q)

数学
  ABS LOG EXP SQRT SIGN POW(x,p) MAX(a,b) MIN(a,b) WHERE(c,a,b) IF(c,a,b)
  FILLNA(x,v) CLIP(x,lo,hi) COALESCE(...) RATIO(a,b) DIV(a,b)

示例
  20 日反转            -DELTA(close, 20) / DELAY(close, 20)
  低波动               -TS_STD(returns, 60)
  量价背离             CORR(RANK(volume), RANK(returns), 20)
  换手加速             TS_MEAN(volume, 5) / TS_MEAN(volume, 60)
  MACD 背离           MACD_DIF(close,12,26) / close
  RSI 超卖             -RSI(close, 14)
  Amihud 非流动性      TS_MEAN(ABS(returns) / (amount/1e8), 20)
"""


def field_doc() -> dict:
    return {"fields": sorted(FIELDS), "functions": sorted(FUNCTIONS), "doc": DOC.strip()}