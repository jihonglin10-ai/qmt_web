# -*- coding: utf-8 -*-
"""PIT（Point-in-Time）财务数据：按「公告日」对齐，杜绝未来函数。

为什么需要这一层
================
财报有个很容易被忽略的时间差：**报告期**（如 2023-12-31 的年报）和
**公告日**（如 2024-04-25 才披露）相差近四个月。

如果用报告期当"可用日"，就等于在 2024 年 1 月就知道了 4 月才公布的净利润 ——
这是量化里最经典、也最难自查的未来函数：回测曲线会非常漂亮，实盘一分钱赚不到。

本模块的铁律
------------
1. **只用 `avail_date <= T` 的记录**（`avail_date` = 公告日，缺失时退回法定截止日）。
2. 同一天有多个报告期可用时，取**报告期最新**的那条（而不是公告日最新）。
3. 缺失值不填 0，保留 NaN —— 让下游自己决定是剔除还是跳过。
   把"没披露"当"净利润 0"会造出大量假的"业绩暴跌"信号。

数据来源
--------
东方财富 `RPT_LICO_FN_CPD`（业绩报表），自带 `NOTICE_DATE` 公告日，
是本模块能拿到的最接近真实披露时点的公开字段。

已知限制（写在明处，不藏着）
----------------------------
* 公告日是**首次披露**日；后续更正/追溯调整无法还原（公开源没这个历史）。
* 退市股不会出现在当期列表里 → 历史横截面仍有轻微生存者偏差。
* 部分老数据 `NOTICE_DATE` 为空 → 退回法定截止日，会比真实披露**晚**几天，
  这个方向是保守的（宁可晚知道，不可早知道）。
"""
from __future__ import annotations

import json
import logging
import threading
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import settings
from . import datasource

log = logging.getLogger(__name__)

# 东财业绩报表
_REPORT_NAME = "RPT_LICO_FN_CPD"
_BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"

# 法定披露截止日（保守回退用）。A 股规则：
#   一季报 4/30、年报 4/30、半年报 8/31、三季报 10/31
_STATUTORY = {3: (4, 30), 6: (8, 31), 9: (10, 31), 12: (4, 30)}

_COLS = [
    "code", "report_date", "notice_date", "avail_date",
    "eps", "bps", "roe", "revenue", "net_profit",
    "rev_yoy", "np_yoy", "ocf_ps", "gross_margin",
]

_CACHE_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
def _pit_dir() -> Path:
    d = Path(settings.DATA_DIR) / "pit"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _store_path() -> Path:
    return _pit_dir() / "reports.parquet"


# ---------------------------------------------------------------------------
# 日期工具
# ---------------------------------------------------------------------------
def _to_date(v) -> date | None:
    """把各种时间写法归一成 date。解析不了就返回 None（不猜）。"""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    if not s or s in ("-", "None", "nan"):
        return None
    # 东财常见 '2024-04-25 00:00:00' / '2024-04-25' / 毫秒时间戳
    s = s.split(" ")[0].split("T")[0]
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    if s.isdigit() and len(s) >= 10:
        try:
            return datetime.fromtimestamp(int(s[:10])).date()
        except (ValueError, OSError):
            return None
    return None


def statutory_avail(report_date: date) -> date:
    """报告期 → 法定披露截止日（+1 天，确保"截止日当天收盘后才知道"）。

    仅用于 `NOTICE_DATE` 缺失时的保守回退。
    """
    mm = report_date.month
    yy = report_date.year
    m, d = _STATUTORY.get(mm, (12, 31))
    # 年报是次年 4 月披露
    if mm == 12:
        yy += 1
    try:
        return date(yy, m, d) + timedelta(days=1)
    except ValueError:
        return report_date + timedelta(days=120)


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------
def _fetch_page(period: str, page: int, size: int = 500,
                timeout: float = 25.0) -> dict:
    """拉一个报告期的一页数据。period 形如 '2024-12-31'。"""
    flt = f"(REPORTDATE='{period}')"
    url = (_BASE + "?reportName=" + _REPORT_NAME + "&columns=ALL"
           "&filter=" + urllib.parse.quote(flt) +
           f"&pageNumber={page}&pageSize={size}"
           "&sortColumns=SECURITY_CODE&sortTypes=1")
    raw = datasource._http_get(url, timeout=timeout,
                              referer="https://data.eastmoney.com/")
    try:
        js = json.loads(raw.decode("utf-8", "ignore"))
    except json.JSONDecodeError as exc:
        raise datasource.SourceError(f"业绩报表返回非 JSON: {exc}") from exc
    if not js.get("success", True) and js.get("code") not in (0, 9201):
        raise datasource.SourceError(f"业绩报表返回错误: {js.get('message')}")
    return js.get("result") or {}


def _num(v) -> float:
    try:
        f = float(v)
        return f if np.isfinite(f) else np.nan
    except (TypeError, ValueError):
        return np.nan


def fetch_period(period: str, max_pages: int = 30) -> pd.DataFrame:
    """抓一个报告期的全市场业绩报表。

    Args:
        period: 报告期，`YYYY-MM-DD`（如 2024-12-31 / 2024-06-30）
        max_pages: 翻页上限，防接口异常时无限循环

    Returns:
        DataFrame，列见 `_COLS`（不含 avail_date，由调用方补）
    """
    rows: list[dict] = []
    page = 1
    total_pages = 1
    while page <= min(total_pages, max_pages):
        res = _fetch_page(period, page)
        if page == 1:
            total_pages = int(res.get("pages") or 1)
        items = res.get("data") or []
        if not items:
            break
        for it in items:
            code = it.get("SECURITY_CODE") or it.get("SECUCODE", "").split(".")[0]
            if not code:
                continue
            try:
                full = datasource.normalize_code(code)
            except ValueError:
                continue
            rd = _to_date(it.get("REPORTDATE")) or _to_date(period)
            nd = _to_date(it.get("NOTICE_DATE"))
            rows.append({
                "code": full,
                "report_date": rd,
                "notice_date": nd,
                # ★ 关键：公告日缺失就退回法定截止日，且必须是"晚"的方向
                "avail_date": nd or (statutory_avail(rd) if rd else None),
                "eps": _num(it.get("BASIC_EPS")),
                "bps": _num(it.get("BPS")),
                "roe": _num(it.get("WEIGHTAVG_ROE")),
                "revenue": _num(it.get("TOTAL_OPERATE_INCOME")),
                "net_profit": _num(it.get("PARENT_NETPROFIT")),
                "rev_yoy": _num(it.get("YSTZ")),
                "np_yoy": _num(it.get("SJLTZ")),
                "ocf_ps": _num(it.get("MGJYXJJE")),
                "gross_margin": _num(it.get("XSMLL")),
            })
        page += 1
    df = pd.DataFrame(rows, columns=_COLS)
    if not df.empty:
        df = df.dropna(subset=["report_date", "avail_date"])
    log.info("PIT 抓取 %s: %d 行", period, len(df))
    return df


def sync(periods: list[str] | None = None) -> dict:
    """抓取并合并到本地 parquet（增量，按 (code, report_date) 去重）。

    Args:
        periods: 报告期列表；None 时自动取最近 5 年 × 4 个季度

    Returns:
        {"periods": n, "rows": 总行数, "added": 新增行数}
    """
    if periods is None:
        today = date.today()
        periods = []
        for y in range(today.year - 4, today.year + 1):
            for md in ("03-31", "06-30", "09-30", "12-31"):
                p = f"{y}-{md}"
                # 只抓"理论上已过披露期"的报告期，否则抓到一堆空表
                if statutory_avail(date.fromisoformat(p)) <= today:
                    periods.append(p)
        periods = periods[-20:]

    frames = []
    for p in periods:
        try:
            df = fetch_period(p)
            if not df.empty:
                frames.append(df)
        except Exception as exc:  # noqa: BLE001 —— 单个报告期失败不该毁掉整批
            log.warning("PIT 抓取 %s 失败: %s", p, exc)

    new = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=_COLS)
    with _CACHE_LOCK:
        old = load()
        before = len(old)
        merged = pd.concat([old, new], ignore_index=True) if not old.empty else new
        if not merged.empty:
            merged["code"] = merged["code"].astype(str)
            merged = (merged
                      .sort_values(["code", "report_date", "avail_date"])
                      .drop_duplicates(["code", "report_date"], keep="last")
                      .reset_index(drop=True))
            merged.to_parquet(_store_path(), index=False)
    return {"periods": len(periods), "rows": len(merged), "added": len(merged) - before}


def load() -> pd.DataFrame:
    """读本地 PIT 库。没有就返回空表（不抛错，让上层能优雅降级）。"""
    p = _store_path()
    if not p.exists():
        return pd.DataFrame(columns=_COLS)
    try:
        df = pd.read_parquet(p)
    except Exception as exc:  # noqa: BLE001 —— 文件损坏不能拖垮整个服务
        log.warning("PIT 库读取失败（将视为空）: %s", exc)
        return pd.DataFrame(columns=_COLS)
    for col in ("report_date", "notice_date", "avail_date"):
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce").dt.date
    return df


def stats() -> dict:
    """库状态：行数、覆盖标的数、可用日期区间。前端用来提示"要不要先同步"。"""
    df = load()
    if df.empty:
        return {"rows": 0, "codes": 0, "start": "", "end": "", "periods": 0}
    return {
        "rows": int(len(df)),
        "codes": int(df["code"].nunique()),
        "periods": int(df["report_date"].nunique()),
        "start": str(min(df["avail_date"])),
        "end": str(max(df["avail_date"])),
    }


# ---------------------------------------------------------------------------
# PIT 取数（核心）
# ---------------------------------------------------------------------------
def as_of(field: str, dates, codes) -> pd.DataFrame:
    """构造「每个交易日能看到的最近一期财务值」面板。

    这是本模块唯一的对外取数入口，也是防未来函数的**唯一落点**：
    对每个日期 T，只用 `avail_date <= T` 的记录，取其中 report_date 最大者。

    Args:
        field: `_COLS` 里的字段名（eps / bps / roe / net_profit / ...）
        dates: 交易日序列（可被 pd.to_datetime 解析的任意形式）
        codes: 标的代码列表（内部会归一化成 `600000.SH`）

    Returns:
        DataFrame(index=日期, columns=代码)，值为该日可用的最近一期数值；
        当日无可用数据则为 NaN（**不填充**，避免造出假信号）。

    Raises:
        ValueError: field 不在支持列表内
    """
    if field not in _COLS:
        raise ValueError(f"不支持的字段 {field!r}，可选: {_COLS}")

    df = load()
    idx = pd.to_datetime(pd.Index(dates))
    cols = [str(c) for c in codes]
    if df.empty or len(idx) == 0 or not cols:
        return pd.DataFrame(np.nan, index=idx, columns=cols)

    norm = []
    for c in cols:
        try:
            norm.append(datasource.normalize_code(c))
        except ValueError:
            norm.append(str(c))
    sub = df[df["code"].isin(set(norm))][["code", "report_date", "avail_date", field]]
    if sub.empty:
        return pd.DataFrame(np.nan, index=idx, columns=cols)

    # ★ 只保留「公告日不晚于该日」的记录 —— 这一行就是防未来函数的全部
    wide = pd.DataFrame(np.nan, index=idx, columns=cols)
    for code in set(norm):
        g = sub[sub["code"] == code].sort_values(["avail_date", "report_date"])
        if g.empty:
            continue
        av = pd.to_datetime(pd.Series(list(g["avail_date"]), index=g.index))
        rd = pd.to_datetime(pd.Series(list(g["report_date"]), index=g.index))
        vals = g[field].to_numpy(dtype="float64")
        # 对每个查询日：取 avail<=T 的记录里 report_date 最大的那条
        for i, t in enumerate(idx):
            ok = av <= t
            if not ok.any():
                continue
            cand = rd[ok]
            j = cand.idxmax()
            pos = g.index.get_loc(j)
            wide.iat[i, cols.index(code)] = vals[pos]
    return wide


def latest_snapshot(as_of_date: str | date | None = None,
                    codes: list[str] | None = None) -> list[dict]:
    """某一天的基本面快照（给前端展示 / AI 分析用）。"""
    df = load()
    if df.empty:
        return []
    t = _to_date(as_of_date) or date.today()
    cur = df[pd.to_datetime(df["avail_date"]) <= pd.Timestamp(t)]
    if codes:
        norm = set()
        for c in codes:
            try:
                norm.add(datasource.normalize_code(c))
            except ValueError:
                norm.add(str(c))
        cur = cur[cur["code"].isin(norm)]
    if cur.empty:
        return []
    # 每只票取报告期最新的一条
    cur = (cur.sort_values(["code", "report_date"])
              .groupby("code", as_index=False).last())
    out = []
    for _, r in cur.iterrows():
        out.append({
            "code": r["code"],
            "report_date": str(r["report_date"]),
            "avail_date": str(r["avail_date"]),
            "eps": None if pd.isna(r["eps"]) else round(float(r["eps"]), 4),
            "bps": None if pd.isna(r["bps"]) else round(float(r["bps"]), 4),
            "roe": None if pd.isna(r["roe"]) else round(float(r["roe"]), 4),
            "revenue": None if pd.isna(r["revenue"]) else float(r["revenue"]),
            "net_profit": None if pd.isna(r["net_profit"]) else float(r["net_profit"]),
            "rev_yoy": None if pd.isna(r["rev_yoy"]) else round(float(r["rev_yoy"]), 4),
            "np_yoy": None if pd.isna(r["np_yoy"]) else round(float(r["np_yoy"]), 4),
        })
    return out
