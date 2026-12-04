# -*- coding: utf-8 -*-
"""分钟线与分笔数据：本地 iQuant 1 分钟 DAT + 腾讯分时/分笔。

三个数据粒度，用途不同
----------------------
| 粒度 | 来源 | 能干什么 |
|---|---|---|
| 日线 | `datadir/<SH|SZ>/86400/` | 长期回测（十几年） |
| **1 分钟** | `datadir/<SH|SZ>/60/` | 分钟级回测、执行时点对比、日内风控 |
| **分笔** | 腾讯 `appn=detail` | 3 秒级快照、真实成交方向（主动买/卖） |

★★ 本机分钟数据的真实深度（必须知道，否则会做出错误预期）
-----------------------------------------------------------
实测 2026-12-04：
    个股（000001/600519/600000/601318）→ **约 1194 根 ≈ 5 个交易日**
    指数（000300）                     → 20077 根 ≈ 84 个交易日

也就是说 iQuant 默认只保留个股最近几天的 1 分钟数据（指数保留更久）。
想做几个月的分钟级回测，**必须先在 iQuant「操作 → 数据管理 → 补充数据」
里下载分钟线**，否则历史窗口就只有几天。

本模块的 `minute_meta()` 会把真实窗口报出来，前端照实显示 ——
不能让用户以为"选了分钟级"就自动有多年数据。

## 本地 1 分钟 DAT 格式

与日线同构：72 字节文件头 + N×64 字节记录。
    记录 = [ts(int32)][O][H][L][C][0][vol][-1]  + 附加 32B（含成交额 int64 低32在前）
    **价格是 int32 × 1000**；volume 单位 = 手。
    与日线的唯一区别是 **ts 精确到分钟**（日线是当天零点）。

★ 这里踩过坑：直接把 60 目录喂给日线解析器 `read_dat()`，它用
  `_bj_date()` 只取日期，同一天的 240 根被反复覆盖，960 根最后只剩 4 条，
  而且 open==high==low==close（只剩收盘那根）。所以必须单独实现，
  **保留完整时间戳**，不能复用按天去重的逻辑。
"""
from __future__ import annotations

import json
import logging
import re
import struct
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import settings
from . import datasource, safe_fs
from .dat_reader import BJ, INT32_U, _amt, _scale_for

log = logging.getLogger(__name__)

#: 周期目录名 → 中文
PERIODS = {"1m": "60", "1d": "86400"}

_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 60.0        # 分钟数据 60 秒缓存（够用，且不会读到半天前的）

_TAPE_CACHE: dict[str, tuple[float, dict]] = {}
_TAPE_TTL = 2.0          # 3 秒快照：后端缓存 2 秒，避免多标签页把对方打爆


# ===========================================================================
# 代码 / 路径
# ===========================================================================
def market_of(code: str) -> str:
    """`600519.SH` / `sh600519` / `000001` → SH / SZ / BJ。"""
    c = str(code).strip().upper()
    m = re.match(r"^(\d{6})\.(SH|SZ|BJ)$", c)
    if m:
        return m.group(2)
    m = re.match(r"^(SH|SZ|BJ)(\d{6})$", c)
    if m:
        return m.group(1)
    num = re.sub(r"\D", "", c)[:6]
    if not num:
        return "SH"
    if num[0] == "6":
        return "SH"
    if num[0] in "03":
        return "SZ"
    if num[0] in "48" or num.startswith("920"):
        return "BJ"
    return "SH"


def bare_code(code: str) -> str:
    return re.sub(r"\D", "", str(code))[:6]


def minute_path(code: str) -> Path | None:
    mk = market_of(code)
    p = Path(settings.IQUANT_DATADIR) / mk / PERIODS["1m"] / f"{bare_code(code)}.DAT"
    return p if p.exists() else None


# ===========================================================================
# 本地 1 分钟 DAT
# ===========================================================================
def _read_minute_dat(path: Path) -> pd.DataFrame:
    """解析 1 分钟 DAT，保留完整时间戳。"""
    try:
        raw = safe_fs.read_bytes(path)
    except (safe_fs.DatadirDisabled, OSError) as exc:
        # 分钟数据没有"导入数据集"这条退路，读不到就返回空表，
        # 由 minute_meta() 把原因报给前端，而不是让整个请求 500。
        log.info("分钟数据不可读 %s：%s", path, exc)
        return pd.DataFrame()
    if len(raw) < 136:
        return pd.DataFrame()
    scale = _scale_for(path)
    rows = []
    n = (len(raw) - 72) // 64
    for i in range(n):
        off = 72 + i * 64
        try:
            ts, o, h, l, c, _z, vol, _m = struct.unpack_from("<8i", raw, off)
            a_lo, a_hi, _oi = struct.unpack_from("<3i", raw, off + 32)
        except struct.error:
            break
        if ts < 8e8 or ts > 2.5e9:      # 明显不是有效时间戳
            continue
        rows.append((
            datetime.fromtimestamp(ts, BJ),
            o / scale, h / scale, l / scale, c / scale,
            float(vol), float(_amt(a_lo, a_hi)),
        ))
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["dt", "open", "high", "low", "close",
                                     "volume", "amount"])
    df = df[df["close"] > 0]
    # 同一时间戳只保留最后一条（增量写入时可能重复）
    df = df.drop_duplicates("dt", keep="last").set_index("dt").sort_index()
    return df


def load_minute_bars(code: str, limit: int | None = None) -> pd.DataFrame:
    """本地 1 分钟 K 线。取不到返回空表（不抛错）。

    Returns:
        DataFrame(index=DatetimeIndex, columns=open/high/low/close/volume/amount)
    """
    p = minute_path(code)
    if not p:
        return pd.DataFrame()
    key = str(p)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < _CACHE_TTL:
            df = hit[1]
            return df.tail(limit) if limit else df
    try:
        df = _read_minute_dat(p)
    except Exception as exc:  # noqa: BLE001
        log.warning("解析分钟数据失败 %s: %s", p, exc)
        return pd.DataFrame()
    with _CACHE_LOCK:
        _CACHE[key] = (now, df)
    return df.tail(limit) if limit else df


def minute_meta(code: str) -> dict:
    """分钟数据的真实窗口 —— 前端必须照实显示，不能让人误以为有多年数据。"""
    # ★ 开关关掉时必须单独说明。否则会沿用"未下载"的文案，
    #   用户跑去 iQuant 补数据，补完还是看不到 —— 白折腾一遍。
    if not safe_fs.enabled():
        safe_fs.count_blocked()
        return {"code": code, "bars": 0, "days": 0, "start": "", "end": "",
                "available": False, "blocked": True,
                "hint": "已禁止网站直读 iQuant datadir（数据体检页可改回「允许」）。"
                        "分钟线目前只能来自本地目录，因此暂不可用；"
                        "日线回测不受影响（读的是已导入的数据集副本）。"}

    df = load_minute_bars(code)
    if df.empty:
        return {"code": code, "bars": 0, "days": 0, "start": "", "end": "",
                "available": False, "blocked": False,
                "hint": "本机没有该标的的 1 分钟数据（iQuant 未下载或未导入）"}
    days = int(pd.Series(df.index.date).nunique())
    return {
        "code": code, "bars": int(len(df)), "days": days,
        "start": df.index[0].strftime("%Y-%m-%d %H:%M"),
        "end": df.index[-1].strftime("%Y-%m-%d %H:%M"),
        "available": True,
        "hint": ("分钟数据仅覆盖最近 %d 个交易日；要回测更长区间，"
                 "请先在 iQuant「操作 → 数据管理 → 补充数据」下载分钟线" % days)
        if days < 30 else "",
    }


def scan_minute_codes(market: str = "SH", limit: int = 200) -> list[str]:
    """扫描有 1 分钟数据的标的（用于前端选择池子）。"""
    d = Path(settings.IQUANT_DATADIR) / market.upper() / PERIODS["1m"]
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.DAT"))[:limit]:
        n = p.stem
        if len(n) == 6 and n.isdigit():
            out.append(f"{n}.{market.upper()}")
    return out


# ===========================================================================
# 在线：分时（当日 / 5 日）
# ===========================================================================
def _tx_symbol(code: str) -> str:
    mk = market_of(code)
    return f"{mk.lower()}{bare_code(code)}"


def fetch_fenshi(code: str, days: int = 1) -> pd.DataFrame:
    """腾讯分时（1 分钟粒度）。

    Args:
        days: 1 = 当日；5 = 最近 5 个交易日

    Returns:
        DataFrame(index=datetime, columns=price, volume, amount)
        其中 volume/amount 是**当日累计值**（接口原样返回），已额外算出增量列。
    """
    sym = _tx_symbol(code)
    if days <= 1:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
        raw = datasource._http_get(url, timeout=12, referer="https://gu.qq.com/")
        js = json.loads(raw.decode("utf-8", "ignore"))
        node = ((js.get("data") or {}).get(sym) or {}).get("data") or {}
        lines = node.get("data") or []
        date_str = str(node.get("date") or "")
        rows = _parse_fenshi_lines(lines, date_str)
        return pd.DataFrame(rows, columns=["dt", "price", "cum_volume", "cum_amount"]
                            ).set_index("dt") if rows else pd.DataFrame()

    url = f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={sym}"
    raw = datasource._http_get(url, timeout=15, referer="https://gu.qq.com/")
    js = json.loads(raw.decode("utf-8", "ignore"))
    node = ((js.get("data") or {}).get(sym) or {}).get("data") or []
    all_rows = []
    for day in (node if isinstance(node, list) else []):
        all_rows.extend(_parse_fenshi_lines(day.get("data") or [],
                                            str(day.get("date") or "")))
    if not all_rows:
        return pd.DataFrame()
    df = pd.DataFrame(all_rows, columns=["dt", "price", "cum_volume", "cum_amount"])
    return df.drop_duplicates("dt", keep="last").set_index("dt").sort_index()


def _parse_fenshi_lines(lines: list, date_str: str) -> list[tuple]:
    """`["0930 3657.99 3744124 6233609466.50", ...]` → [(dt, price, cumvol, cumamt)]"""
    base = None
    if len(date_str) == 8 and date_str.isdigit():
        try:
            base = datetime(int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8]))
        except ValueError:
            base = None
    if base is None:
        base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    out = []
    for ln in lines:
        f = str(ln).split()
        if len(f) < 2:
            continue
        hm = f[0]
        if len(hm) < 4:
            continue
        try:
            hh, mm = int(hm[:2]), int(hm[2:4])
            price = float(f[1])
            vol = float(f[2]) if len(f) > 2 else 0.0
            amt = float(f[3]) if len(f) > 3 else 0.0
        except (ValueError, IndexError):
            continue
        if price <= 0:
            continue
        try:
            dt = base.replace(hour=hh, minute=mm)
        except ValueError:
            continue
        out.append((dt, price, vol, amt))
    return out


# ===========================================================================
# 在线：分笔（逐笔成交）
# ===========================================================================
def fetch_ticks(code: str, page: int = 0) -> list[dict]:
    """腾讯分笔成交。

    原始格式：
        v_detail_data_sh600519=[0,"0/09:25:00/1477.02/0.02/163/24075426/B|1/..."]

    字段：序号 / 时间 / 成交价 / 涨跌 / 手数 / 金额 / 方向
        方向 B = 主动买（外盘）、S = 主动卖（内盘）、M = 中性

    Returns:
        [{seq, time, price, chg, lots, amount, side}]
    """
    sym = _tx_symbol(code)
    url = (f"https://stock.gtimg.cn/data/index.php?appn=detail&action=data"
           f"&c={sym}&p={int(page)}")
    raw = datasource._http_get(url, timeout=12, referer="https://gu.qq.com/")
    txt = raw.decode("gbk", "ignore")
    m = re.search(r'=\[(.*)\]\s*;?\s*$', txt.strip(), re.S)
    if not m:
        return []
    body = m.group(1)
    # 第一个元素是状态码（0=正常），后面是字符串块
    chunks = re.findall(r'"([^"]*)"', body)
    out: list[dict] = []
    for ch in chunks:
        for item in ch.split("|"):
            f = item.split("/")
            if len(f) < 7:
                continue
            try:
                out.append({
                    "seq": int(f[0]),
                    "time": f[1],
                    "price": float(f[2]),
                    "chg": float(f[3]),
                    "lots": float(f[4]),
                    "amount": float(f[5]),
                    "side": f[6],
                })
            except (ValueError, IndexError):
                continue
    return out


def tick_page_count(code: str) -> tuple[str, int]:
    """当日分笔的总页数。返回 (交易日, 页数)。

    腾讯 `action=count` 返回的是**每页的时间区间**：
        v_detail_time_sh600519=[20261203,"09:25:00~09:33:27|09:33:30~09:37:00|..."]

    ★ 已踩过的坑：一开始直接取 `p=0`，拿到的是**早盘第一页**（09:25~09:33），
      收盘后看"最新成交"却显示上午 9 点半，白白误导人。
      正确做法是先问页数，再从**末页**往回取。
    """
    sym = _tx_symbol(code)
    url = (f"https://stock.gtimg.cn/data/index.php?appn=detail&action=count"
           f"&c={sym}")
    raw = datasource._http_get(url, timeout=12, referer="https://gu.qq.com/")
    txt = raw.decode("gbk", "ignore")
    m = re.search(r"=\[(.*)\]", txt, re.S)
    if not m:
        return "", 0
    body = m.group(1)
    segs = re.findall(r'"([^"]*)"', body)
    date_s = ""
    d = re.match(r"\s*(\d{8})", body)
    if d:
        date_s = d.group(1)
    n = len(segs[0].split("|")) if segs and segs[0] else 0
    return date_s, n


def fetch_latest_ticks(code: str, n: int = 40) -> list[dict]:
    """最近 n 笔成交（从末页往回凑，保证拿到的是收盘前而不是早盘）。"""
    _date, pages = tick_page_count(code)
    if pages <= 0:
        return fetch_ticks(code, 0)
    out: list[dict] = []
    page = pages - 1
    while page >= 0 and len(out) < n:
        chunk = fetch_ticks(code, page)
        if not chunk:
            break
        out = chunk + out
        page -= 1
    # 按序号去重（翻页边界可能重复）并按序号升序
    seen: set[int] = set()
    uniq = []
    for t in out:
        if t["seq"] in seen:
            continue
        seen.add(t["seq"])
        uniq.append(t)
    uniq.sort(key=lambda x: x["seq"])
    return uniq[-n:] if n > 0 else uniq


def tape(code: str, n: int = 40) -> dict:
    """3 秒快照用的组合包：最新报价 + 最近 N 笔成交 + 内外盘统计。

    ★ 后端缓存 2 秒。多个标签页/多用户同时轮询时，不会把对端接口打爆；
      前端 3 秒一次，实际外部请求最多每 2 秒一次。

    ★ `now` 显式用北京时间（`BJ`），不依赖宿主机时区设置 ——
      部署到 UTC 的容器里时，`datetime.now()` 会让"快照时间"和盘面对不上 8 小时。
    """
    key = f"{code}|{n}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _TAPE_CACHE.get(key)
        if hit and now - hit[0] < _TAPE_TTL:
            return hit[1]

    out: dict = {"code": code, "ts": datetime.now(BJ).strftime("%H:%M:%S"),
                 "ticks": [], "quote": None, "error": ""}

    # ① 全天内/外盘来自报价接口（累计值），不是从分笔里数出来的
    try:
        q = datasource.fetch_quote([code])
        if q:
            out["quote"] = q[0]
            outer = float(q[0].get("outer_vol") or 0.0)
            inner = float(q[0].get("inner_vol") or 0.0)
            if outer + inner > 0:
                out["flow"] = {
                    "scope": "全天累计（报价接口）",
                    "buy_lots": outer, "sell_lots": inner,
                    "net_lots": round(outer - inner, 2),
                    "buy_ratio": round(outer / (outer + inner), 4),
                }
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"报价失败：{exc}"

    # ② 最近 n 笔成交（从末页往回取）
    try:
        ticks = fetch_latest_ticks(code, n)
        if ticks:
            out["ticks"] = ticks
            if "flow" not in out:
                # 兜底：报价没给内外盘时，只用最近这几笔算，并明确标注口径
                b = sum(t["lots"] for t in ticks if t["side"] == "B")
                s = sum(t["lots"] for t in ticks if t["side"] == "S")
                out["flow"] = {
                    "scope": f"仅最近 {len(ticks)} 笔（不含全天）",
                    "buy_lots": b, "sell_lots": s,
                    "net_lots": round(b - s, 2),
                    "buy_ratio": round(b / (b + s), 4) if (b + s) > 0 else None,
                }
            last = ticks[-1]
            out["last"] = {"time": last["time"], "price": last["price"],
                           "lots": last["lots"], "side": last["side"]}
    except Exception as exc:  # noqa: BLE001
        out["error"] = (out["error"] + "；" if out["error"] else "") + f"分笔失败：{exc}"

    with _CACHE_LOCK:
        _TAPE_CACHE[key] = (now, out)
    return out


# ===========================================================================
# 分钟面板（给回测用）
# ===========================================================================
def build_minute_panel(codes: list[str]) -> tuple[dict[str, pd.DataFrame], dict]:
    """装配分钟面板。

    Returns:
        (prices, meta)
        prices: {code: DataFrame(index=datetime, ohlcv)}
        meta: 覆盖情况（多少只有数据、共同区间、总天数）
    """
    prices: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    for c in codes:
        df = load_minute_bars(c)
        if df.empty:
            missing.append(c)
        else:
            prices[c] = df

    if not prices:
        return {}, {"codes": 0, "missing": missing, "start": "", "end": "", "days": 0}

    starts = [d.index[0] for d in prices.values()]
    ends = [d.index[-1] for d in prices.values()]
    start, end = max(starts), min(ends)          # 取交集，避免长短不一
    days = int(pd.Series([d for d in pd.date_range(start, end, freq="D")]).dt.date.nunique())
    cal = sorted({t for df in prices.values() for t in df.index if start <= t <= end})
    return prices, {
        "codes": len(prices), "missing": missing,
        "start": start.strftime("%Y-%m-%d %H:%M"),
        "end": end.strftime("%Y-%m-%d %H:%M"),
        "bars": len(cal),
        "days": int(len({t.date() for t in cal})),
    }
