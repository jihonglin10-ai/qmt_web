# -*- coding: utf-8 -*-
"""SDK 数据源适配层：Wind / iFinD / Tushare / AKShare / Baostock / 聚宽 / xtquant。

## 和已有数据源的关系

| 模块 | 定位 |
|---|---|
| `datasource.py` | 免费 HTTP 源（东财 / 搜狐 / 新浪 / 腾讯），无需任何 Key |
| `quote_bridge.py` | 行情快照多源桥接 + 自定义 HTTP 接口 |
| **`providers/`** | **需要装包/装终端的商业 SDK**，数据质量高一档 |

三者不互相替代：免费源用于"没有账号也能跑通"，SDK 层用于"有账号就要更准的数据"。

## 设计原则：装不上也要能解释清楚

商业 SDK 的失败方式特别多——包没装、终端没开、Python 位数不对、
账号没登录、额度用完。如果只抛一个 `ImportError`，用户根本不知道该修哪一步。

所以每个适配器都必须实现 `available()`，返回 `(能不能用, 为什么不能)`，
把"卡在哪一步"翻译成人话。前端据此把不可用的选项标灰并显示原因。

## ★ Wind 的两个硬条件（最容易踩）

1. **必须装 Wind 金融终端，且终端保持登录**。`WindPy` 只是终端的客户端，
   没有终端进程时 `w.start()` 会失败。
2. **Python 位数必须与 WindPy 一致**。Wind 提供 32/64 位两套 `WindPy.pyd`，
   装错位数会报 `ImportError: DLL load failed`（看起来像"没装包"，其实是位数不对）。

代码一律用 `.SH` / `.SZ` 后缀（本项目内部约定），适配器负责转换。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Callable

import pandas as pd

log = logging.getLogger(__name__)

# 统一输出的列（与 datasource.fetch_kline 对齐，上层不用区分来源）
COLS = ["open", "high", "low", "close", "volume", "amount"]


class ProviderError(RuntimeError):
    """适配器内部失败。上层应把它转成用户能看懂的一句话。"""


@dataclass
class Avail:
    ok: bool
    reason: str = ""          # 不可用时的原因（人话）
    hint: str = ""            # 怎么修


def _norm_index(df: pd.DataFrame, vol_in_shares: bool = False) -> pd.DataFrame:
    """统一成 index=YYYY-MM-DD 字符串、列名小写、按日期升序。

    Args:
        vol_in_shares: 该源的 volume 单位是「股」时传 True，会折算成「手」。

    ★ volume 单位各家不同，这是最容易静默算错的一处：
        股  —— Wind、Baostock、iFinD、聚宽
        手  —— 东财、腾讯、Tushare、AKShare
      不归一的话，同一个换手率因子在不同数据源下能差 100 倍，
      而结果看起来完全"正常"，不会报任何错。本层统一成**手**。
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=COLS)
    df = df.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    for c in COLS:
        if c not in df.columns:
            df[c] = float("nan")
    df = df[COLS]
    df.index = [str(x)[:10].replace("/", "-") for x in df.index]
    df = df[~df.index.duplicated(keep="last")].sort_index()
    for c in COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    if vol_in_shares:
        df["volume"] = df["volume"] / 100.0
    return df


# ===========================================================================
# 适配器实现
# ===========================================================================
def _kline_wind(code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    """Wind：w.wsd 取日线。复权用 PriceAdj（F=前复权 / B=后复权 / 空=不复权）。"""
    from WindPy import w  # noqa: WPS433

    if not w.isconnected():
        r = w.start()
        if getattr(r, "ErrorCode", -1) != 0:
            raise ProviderError(
                f"Wind 终端未连接（ErrorCode={getattr(r, 'ErrorCode', '?')}）")
    adj = {"qfq": "PriceAdj=F", "hfq": "PriceAdj=B", "none": "PriceAdj="}[
        adjust if adjust in ("qfq", "hfq") else "none"]
    d = w.wsd(code, "open,high,low,close,volume,amt", start, end, adj)
    if d.ErrorCode != 0:
        raise ProviderError(f"Wind 返回错误 {d.ErrorCode}")
    data = {f.lower(): v for f, v in zip(d.Fields, d.Data)}
    data["amt"] = data.pop("amt", data.pop("amount", None))
    df = pd.DataFrame(data, index=[str(t)[:10] for t in d.Times])
    df = df.rename(columns={"amt": "amount"})
    return _norm_index(df, vol_in_shares=True)


def _avail_wind() -> Avail:
    try:
        from WindPy import w  # noqa: F401, WPS433
    except ImportError as exc:
        msg = str(exc)
        if "DLL load failed" in msg or "不是有效的 Win32" in msg:
            return Avail(False, "WindPy 位数与 Python 不匹配",
                         "Wind 装的是另一套位数：请装与 Python 同为 64 位的 WindPy，"
                         "或改用 32 位 Python 环境")
        return Avail(False, "未安装 WindPy", "装 Wind 金融终端后，"
                     "在终端里执行「量化接口 → 安装 Python 包」，"
                     "或用 pip install WindPy（需终端已登录）")
    try:
        if not w.isconnected():
            r = w.start()
            if getattr(r, "ErrorCode", -1) != 0:
                return Avail(False, "Wind 终端未登录/未启动",
                             "打开 Wind 金融终端并登录，保持后台运行")
    except Exception as exc:  # noqa: BLE001
        return Avail(False, f"Wind 连接失败：{exc}", "确认终端已登录")
    return Avail(True, "", "")


def _kline_ifind(code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    """同花顺 iFinD：THS_HistoryQuotes。"""
    from iFinDPy import THS_HistoryQuotes  # noqa: WPS433

    d = THS_HistoryQuotes(code, "open;high;low;close;volume;amount",
                          start, end, "Fill:Blank")
    if getattr(d, "errorcode", -1) != 0:
        raise ProviderError(f"iFinD 返回错误 {getattr(d, 'errmsg', '')}")
    df = pd.DataFrame(d.data, index=[str(x)[:10] for x in d.times],
                      columns=[c.lower() for c in d.indicators])
    return _norm_index(df, vol_in_shares=True)


def _avail_ifind() -> Avail:
    try:
        import iFinDPy  # noqa: F401, WPS433
    except ImportError:
        return Avail(False, "未安装 iFinDPy",
                     "装同花顺 iFinD 终端 → 量化接口 → 安装 Python 包")
    return Avail(True, "", "")


def _kline_tushare(code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    """Tushare Pro：pro.daily 取不复权，再用 adj_factor 自己算复权。"""
    import tushare as ts  # noqa: WPS433

    token = os.getenv("QP_TUSHARE_TOKEN", "")
    if not token:
        raise ProviderError("缺少 Tushare token（QP_TUSHARE_TOKEN）")
    pro = ts.pro_api(token)
    s, e = start.replace("-", ""), end.replace("-", "")
    raw = pro.daily(ts_code=code, start_date=s, end_date=e)
    if raw is None or raw.empty:
        raise ProviderError(f"Tushare 没有 {code} 的数据")
    raw = raw.rename(columns={"trade_date": "date", "vol": "volume"}).sort_values("date")
    raw["date"] = pd.to_datetime(raw["date"]).dt.strftime("%Y-%m-%d")

    if adjust in ("qfq", "hfq"):
        fac = pro.adj_factor(ts_code=code, start_date=s, end_date=e)
        if fac is not None and not fac.empty:
            fac["trade_date"] = pd.to_datetime(fac["trade_date"]).dt.strftime("%Y-%m-%d")
            m = raw.merge(fac[["trade_date", "adj_factor"]], left_on="date",
                          right_on="trade_date", how="left").drop(columns=["trade_date"])
            k = pd.to_numeric(m["adj_factor"], errors="coerce").fillna(method="bfill")
            base = k.iloc[-1] if adjust == "qfq" else k.iloc[0]
            ratio = (k / base) if adjust == "qfq" else (1.0 / k) * k.iloc[0]
            for c in ("open", "high", "low", "close"):
                m[c] = pd.to_numeric(m[c], errors="coerce") * ratio
            raw = m

    df = raw.set_index("date")[["open", "high", "low", "close", "volume", "amount"]]
    return _norm_index(df)


def _avail_tushare() -> Avail:
    try:
        import tushare  # noqa: F401, WPS433
    except ImportError:
        return Avail(False, "未安装 tushare", "pip install tushare")
    if not os.getenv("QP_TUSHARE_TOKEN"):
        return Avail(False, "未配置 token",
                     "在 .env 里写 QP_TUSHARE_TOKEN=你的token（tushare.pro 注册后获取）")
    return Avail(True, "", "")


def _kline_akshare(code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    """AKShare：免费爬东财，无需 Key。"""
    import akshare as ak  # noqa: WPS433

    num, mk = code.split(".")
    df = ak.stock_zh_a_hist(symbol=num, period="daily",
                            start_date=start.replace("-", ""),
                            end_date=end.replace("-", ""),
                            adjust="" if adjust == "none" else adjust)
    if df is None or df.empty:
        raise ProviderError(f"AKShare 没有 {code} 的数据")
    df = df.rename(columns={"日期": "date", "开盘": "open", "最高": "high",
                            "最低": "low", "收盘": "close", "成交量": "volume",
                            "成交额": "amount"})
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    return _norm_index(df.set_index("date"))


def _avail_akshare() -> Avail:
    try:
        import akshare  # noqa: F401, WPS433
    except ImportError:
        return Avail(False, "未安装 akshare", "pip install akshare")
    return Avail(True, "", "")


_BS_LOGGED = False


def _kline_baostock(code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    """Baostock：免费，无需注册。"""
    global _BS_LOGGED
    import contextlib
    import io as _io

    import baostock as bs  # noqa: WPS433

    num, mk = code.split(".")
    sym = f"{mk.lower()}.{num}"
    # 1=后复权 2=前复权 3=不复权
    flag = {"qfq": "2", "hfq": "1"}.get(adjust, "3")
    # ★ baostock 会把 "login success!" 直接 print 到 stdout，服务日志里会很脏；
    #   而且每次取数都重新登录既慢又浪费。这里登录一次就复用。
    if not _BS_LOGGED:
        with contextlib.redirect_stdout(_io.StringIO()):
            bs.login()
        _BS_LOGGED = True
    rs = bs.query_history_k_data_plus(
        sym, "date,open,high,low,close,volume,amount",
        start_date=start, end_date=end, frequency="d", adjustflag=flag)
    rows = []
    while rs.error_code == "0" and rs.next():
        rows.append(rs.get_row_data())
    df = pd.DataFrame(rows, columns=rs.fields)
    if df.empty:
        raise ProviderError(f"Baostock 没有 {code} 的数据")
    return _norm_index(df.set_index("date"), vol_in_shares=True)


def _avail_baostock() -> Avail:
    try:
        import baostock  # noqa: F401, WPS433
    except ImportError:
        return Avail(False, "未安装 baostock", "pip install baostock")
    return Avail(True, "", "")


def _kline_jqdata(code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    """聚宽 jqdatasdk。"""
    from jqdatasdk import get_price  # noqa: WPS433

    num, mk = code.split(".")
    jq = f"{num}.XSHG" if mk.upper() == "SH" else f"{num}.XSHE"
    df = get_price(jq, start_date=start, end_date=end, frequency="daily",
                   fields=["open", "high", "low", "close", "volume", "money"],
                   fq=adjust if adjust in ("pre", "post") else None,
                   skip_paused=False, panel=False)
    if df is None or df.empty:
        raise ProviderError(f"聚宽没有 {code} 的数据")
    df = df.rename(columns={"money": "amount"})
    if "time" in df.columns:
        df = df.set_index("time")
    df.index = [str(x)[:10] for x in df.index]
    return _norm_index(df, vol_in_shares=True)


def _avail_jqdata() -> Avail:
    try:
        import jqdatasdk  # noqa: F401, WPS433
    except ImportError:
        return Avail(False, "未安装 jqdatasdk", "pip install jqdatasdk")
    return Avail(True, "", "")


@dataclass
class Provider:
    key: str
    name: str
    kind: str                       # sdk / http
    kline: Callable[..., pd.DataFrame]
    avail: Callable[[], Avail]
    doc: str = ""
    requires: str = ""

    def status(self) -> dict:
        a = self.avail()
        return {"key": self.key, "name": self.name, "kind": self.kind,
                "ok": a.ok, "reason": a.reason, "hint": a.hint,
                "requires": self.requires, "doc": self.doc}


REGISTRY: dict[str, Provider] = {}


def _reg(p: Provider) -> None:
    REGISTRY[p.key] = p


_reg(Provider("wind", "Wind 万得", "sdk", _kline_wind, _avail_wind,
              "商业终端，需 Wind 账号；数据最全，复权口径规范", "WindPy"))
_reg(Provider("ifind", "同花顺 iFinD", "sdk", _kline_ifind, _avail_ifind,
              "商业终端，需 iFinD 账号", "iFinDPy"))
_reg(Provider("tushare", "Tushare Pro", "sdk", _kline_tushare, _avail_tushare,
              "按积分计费，需 token；日线 + 复权因子", "tushare"))
_reg(Provider("akshare", "AKShare", "sdk", _kline_akshare, _avail_akshare,
              "免费开源，无需 Key，抓东财数据", "akshare"))
_reg(Provider("baostock", "Baostock", "sdk", _kline_baostock, _avail_baostock,
              "免费，无需注册，数据到 2024 较稳定", "baostock"))
_reg(Provider("jqdata", "聚宽 JQData", "sdk", _kline_jqdata, _avail_jqdata,
              "需聚宽账号，fq 传 pre/post", "jqdatasdk"))


def list_providers() -> list[dict]:
    """全部适配器及其实时可用状态（前端据此标灰并显示原因）。"""
    out = []
    for p in REGISTRY.values():
        try:
            out.append(p.status())
        except Exception as exc:  # noqa: BLE001
            out.append({"key": p.key, "name": p.name, "kind": p.kind,
                        "ok": False, "reason": f"检测异常：{exc}",
                        "hint": "", "requires": p.requires, "doc": p.doc})
    return out


def available_keys() -> list[str]:
    return [k for k, p in REGISTRY.items() if p.avail().ok]


def load_kline(code: str, start: str, end: str, adjust: str = "none",
               provider: str = "akshare") -> pd.DataFrame:
    """按指定 SDK 取日线。不可用时抛出带修复指引的 ProviderError。"""
    p = REGISTRY.get(provider)
    if p is None:
        raise ProviderError(f"未知数据源 {provider}，可选：{sorted(REGISTRY)}")
    a = p.avail()
    if not a.ok:
        raise ProviderError(f"{p.name} 不可用：{a.reason}。{a.hint}")
    df = p.kline(code, start, end, adjust)
    if df is None or df.empty:
        raise ProviderError(f"{p.name} 没有返回 {code} 在 {start}~{end} 的数据")
    return df
