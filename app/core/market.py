# -*- coding: utf-8 -*-
"""行情浏览：标的搜索、K 线、实时报价、市场概览。

两条取数链路
------------
* **本地**：数据集里已有的票 → 直接用面板（零延迟、无网络依赖）
* **在线**：本地没有的票 → 走 `datasource` 的免费源（东财 / 腾讯）

优先级：**先本地、再在线**。因为本地数据是用户自己导入的、口径明确；
在线源可能限流、字段含义也可能变。前端会标注这次数据来自哪一条链路。

★ 关于实时报价的诚实说明
------------------------
免费源报的是**延迟行情**（通常 15 秒~3 分钟，取决于接口），不是 Level-2 逐笔。
页面上会明确标注"延迟行情"，不假装是实时。要做真实时交易必须走券商行情。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

import numpy as np
import pandas as pd

from . import dataset as dataset_mod
from . import datasource

log = logging.getLogger(__name__)


def _all_codes_in(ds_id: str) -> list[str]:
    try:
        panel = dataset_mod.load_panel(ds_id)
        return [str(c) for c in panel.close.columns]
    except Exception as exc:  # noqa: BLE001
        log.warning("读取数据集标的失败 %s: %s", ds_id, exc)
        return []


def search(keyword: str, ds_id: str = "", limit: int = 30) -> list[dict]:
    """搜索标的。

    先按数据集里的代码/名称做前缀与包含匹配；数据集为空或没命中时，
    再试在线全市场列表（带缓存，不会每次都拉）。
    """
    kw = (keyword or "").strip().upper()
    if not kw:
        return []

    out: list[dict] = []
    seen: set[str] = set()

    codes = _all_codes_in(ds_id) if ds_id else []
    for c in codes:
        if kw in c.upper() and c not in seen:
            seen.add(c)
            out.append({"code": c, "name": "", "source": "local"})
        if len(out) >= limit:
            return out

    # 在线补（拿名称与更多标的）
    try:
        df = datasource.fetch_a_share_list()
        if df is not None and not df.empty:
            code_col = "code" if "code" in df.columns else df.columns[0]
            name_col = "name" if "name" in df.columns else (
                df.columns[1] if len(df.columns) > 1 else code_col)
            hit = df[df[code_col].astype(str).str.upper().str.contains(kw, na=False)
                     | df[name_col].astype(str).str.contains(kw, na=False)]
            for _, r in hit.head(limit).iterrows():
                c = str(r[code_col])
                if c in seen:
                    continue
                seen.add(c)
                out.append({"code": c, "name": str(r[name_col]), "source": "online"})
    except Exception as exc:  # noqa: BLE001 —— 在线失败不该让搜索整体挂掉
        log.info("在线搜索失败（降级为本地结果）: %s", exc)

    return out[:limit]


def kline(code: str, days: int = 250, ds_id: str = "", adjust: str = "qfq") -> dict:
    """取日 K。

    本地数据集里有这只票就用本地（口径与回测一致），否则走在线源。
    """
    code_n = code
    try:
        code_n = datasource.normalize_code(code)
    except ValueError:
        pass

    if ds_id:
        try:
            panel = dataset_mod.load_panel(ds_id)
            if code_n in panel.close.columns:
                n = min(int(days), len(panel.close.index))
                idx = panel.close.index[-n:]
                df = pd.DataFrame({
                    "date": [str(x)[:10] for x in idx],
                    "open": panel.open[code_n].iloc[-n:].to_numpy(),
                    "high": panel.high[code_n].iloc[-n:].to_numpy(),
                    "low": panel.low[code_n].iloc[-n:].to_numpy(),
                    "close": panel.close[code_n].iloc[-n:].to_numpy(),
                    "volume": panel.volume[code_n].iloc[-n:].to_numpy(),
                    "amount": panel.amount[code_n].iloc[-n:].to_numpy(),
                })
                df = df.dropna(subset=["close"])
                # ★ 本地数据集的 schema 决定了它是什么口径，不能按前端传的
                #   adjust 假装能切：prices 存的是**前复权**，raw_close 才是不复权。
                #   这里如实告知，避免用户以为选了"不复权"却在看前复权价。
                adjusted = _dataset_adjusted(ds_id)
                return {
                    "code": code_n, "source": "local",
                    "adjust": "qfq" if adjusted else "none",
                    "adjust_note": ("本地数据集为前复权价（导入时已处理）；"
                                    "如需不复权/后复权，请在上方切换「外部源」查询"
                                    if adjusted else "本地数据集为不复权价"),
                    "bars": _records(df),
                }
        except Exception as exc:  # noqa: BLE001
            log.warning("本地 K 线失败，转在线: %s", exc)

    try:
        df = datasource.fetch_kline(code_n, adjust=adjust)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"取 K 线失败：{exc}") from exc
    if df is None or df.empty:
        raise RuntimeError(f"没有取到 {code_n} 的 K 线数据")
    df = df.tail(int(days)).reset_index(drop=True)
    return {"code": code_n, "source": "online", "adjust": adjust,
            "bars": _records(df)}


def _dataset_adjusted(ds_id: str) -> bool:
    """数据集是否为前复权。读 meta.adjusted，缺省按 True（导入默认前复权）。

    不猜错方向很重要：若实际是不复权却报"前复权"，用户会误判除权跳空；
    反过来则会把正常的除权当数据错误。宁可读不到时明说"按默认"。
    """
    try:
        from . import db as db_mod
        row = db_mod.get_dataset(ds_id) or {}
        meta = row.get("meta")
        if isinstance(meta, str):
            meta = json.loads(meta) if meta.strip() else {}
        if isinstance(meta, dict) and "adjusted" in meta:
            return bool(meta["adjusted"])
    except Exception as exc:  # noqa: BLE001 —— 读不到不影响主流程
        log.info("读取数据集复权标记失败（按前复权处理）: %s", exc)
    return True


def _records(df: pd.DataFrame) -> list[dict]:
    """把 DataFrame 转成前端用的数组，NaN 转 None（JSON 里不能有 NaN）。"""
    out = []
    for _, r in df.iterrows():
        row = {}
        for k, v in r.items():
            if isinstance(v, (np.floating, float)):
                row[str(k)] = None if not np.isfinite(v) else round(float(v), 4)
            elif isinstance(v, (np.integer, int)):
                row[str(k)] = int(v)
            else:
                row[str(k)] = v
        out.append(row)
    return out


def quote(codes: list[str]) -> dict:
    """实时（延迟）报价。失败返回空列表而不是报错 —— 行情不该阻塞页面。"""
    if not codes:
        return {"quotes": [], "source": "", "note": "未指定代码",
                "ts": datetime.now().strftime("%H:%M:%S")}
    try:
        rows = datasource.fetch_quote(codes)
    except Exception as exc:  # noqa: BLE001
        return {"quotes": [], "source": "", "note": f"取价失败：{exc}",
                "ts": datetime.now().strftime("%H:%M:%S")}
    return {"quotes": rows, "source": "tencent/sina", "note": "延迟行情",
            "ts": datetime.now().strftime("%H:%M:%S")}


def overview(ds_id: str) -> dict:
    """市场概览（基于本地面板，不依赖网络）。

    给的是**横截面统计**：涨跌家数、成交额分布、区间表现最好的票。
    """
    panel = dataset_mod.load_panel(ds_id)
    close, amt = panel.close, panel.amount
    if close.empty:
        return {"empty": True}

    last = close.iloc[-1]
    prev = close.iloc[-2] if len(close) > 1 else last
    chg = (last / prev - 1).replace([np.inf, -np.inf], np.nan)

    up = int((chg > 0).sum())
    down = int((chg < 0).sum())
    flat = int((chg == 0).sum())

    total_amt = float(amt.iloc[-1].sum(skipna=True))
    top = chg.dropna().sort_values(ascending=False)
    movers = [{"code": str(c), "chg": round(float(v), 4)}
              for c, v in pd.concat([top.head(5), top.tail(5)]).items()]

    # 近 20 日累计
    n20 = min(20, len(close) - 1)
    ret20 = (close.iloc[-1] / close.iloc[-1 - n20] - 1) if n20 > 0 else pd.Series(dtype=float)
    ret20 = ret20.replace([np.inf, -np.inf], np.nan).dropna()

    return {
        "empty": False,
        "as_of": str(close.index[-1])[:10],
        "codes": int(close.shape[1]),
        "days": int(close.shape[0]),
        "breadth": {"up": up, "down": down, "flat": flat,
                    "ratio": round(up / max(1, up + down + flat), 4)},
        "amount": {"total": total_amt,
                   "median": float(amt.iloc[-1].median(skipna=True) or 0)},
        "movers": movers,
        "ret20": {"median": round(float(ret20.median()), 4) if len(ret20) else 0.0,
                  "best": ({"code": str(ret20.idxmax()),
                            "ret": round(float(ret20.max()), 4)}
                           if len(ret20) else {}),
                  "worst": ({"code": str(ret20.idxmin()),
                             "ret": round(float(ret20.min()), 4)}
                            if len(ret20) else {})},
        "index": [{"date": str(d)[:10], "close": round(float(v), 4)}
                  for d, v in close.mean(axis=1).tail(120).items()],
    }
