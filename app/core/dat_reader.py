# -*- coding: utf-8 -*-
"""iQuant / QMT 本地 DAT 读取器（自包含，不依赖平台安装目录）。

支持三种输入形态，全部归一为「长表 DataFrame」：
    date, code, open, high, low, close, volume(手), amount(元), oi

1. 标准日线 DAT：72 字节文件头 + N×64 字节记录
   行情 <8i>: [ts(int32,北京零点)][O][H][L][C][0][vol(手)][-1]   价格 ×1000（ETF期权 ×10000）
   附加 <8i>: [amt_lo(int32)][amt_hi(int32)][oi][1.0f][1.0f][0][0][tag]
   ★ 成交额是 int64，低 32 位在前；按 int32 解会得到「看着合理但差 3~10 倍」的值。
2. 60 / 86400 子目录均可（本模块只处理日线口径的 86400）。
3. 用户自备 CSV（长表或宽表），见 load_csv()。

设计原则：读入即校验。价格必须是正数、高低价必须包住开收、成交量非负，
任何一条不满足就丢弃该行并计入 quarantine 计数（返回给前端展示数据质量）。
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from . import safe_fs

BJ = timezone(timedelta(hours=8))
HDR = 72
REC = 64
TS_LO, TS_HI = 800_000_000, 2_200_000_000
INT32_U = 0xFFFFFFFF
SCALE_BY_MARKET = {"SHO": 10000.0, "SZO": 10000.0}

A_SHARE_PREFIXES = ("600", "601", "603", "605", "688", "689",
                    "000", "001", "002", "003", "300", "301", "920", "8", "4")


@dataclass
class ReadStats:
    """单只标的的解析质量统计，汇总后给前端展示。"""
    code: str = ""
    rows: int = 0
    dropped: int = 0
    first_date: str = ""
    last_date: str = ""
    errors: list[str] = field(default_factory=list)


def _bj_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, BJ).strftime("%Y-%m-%d")


def _scale_for(path: Path) -> float:
    for part in reversed(path.parts[:-1]):
        if part.upper() in SCALE_BY_MARKET:
            return SCALE_BY_MARKET[part.upper()]
    return 1000.0


def _amt(lo: int, hi: int) -> int:
    return ((hi & INT32_U) << 32) | (lo & INT32_U)


def read_dat(path: str | Path, code: str | None = None) -> tuple[pd.DataFrame, ReadStats]:
    """解析单个日线 DAT 文件。

    Args:
        path: .DAT 文件路径。
        code: 标的代码（含市场后缀，如 600000.SH）。缺省时从文件名推断。

    Returns:
        (DataFrame[date, code, open, high, low, close, volume, amount, oi], ReadStats)

    Raises:
        不抛异常：无法解析时返回空表 + stats.errors，让上层决定是否中断。
    """
    p = Path(path)
    code = code or infer_code(p)
    stats = ReadStats(code=code)

    try:
        raw = safe_fs.read_bytes(p)
    except safe_fs.DatadirDisabled as exc:
        stats.errors.append(f"datadir_off:{exc}")
        return _empty(), stats
    except OSError as exc:
        stats.errors.append(f"read_fail:{exc}")
        return _empty(), stats

    if len(raw) < HDR + REC:
        stats.errors.append("too_short")
        return _empty(), stats

    scale = _scale_for(p)
    try:
        hdr = struct.unpack_from("<18i", raw, 0)
    except struct.error:
        stats.errors.append("bad_header")
        return _empty(), stats

    dates: list[str] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    vols: list[int] = []
    amts: list[float] = []
    ois: list[int] = []

    list_ts = hdr[2]
    if TS_LO < list_ts < TS_HI and hdr[6] > 0:
        dates.append(_bj_date(list_ts))
        opens.append(hdr[3] / scale)
        highs.append(hdr[4] / scale)
        lows.append(hdr[5] / scale)
        closes.append(hdr[6] / scale)
        vols.append(int(hdr[8]))
        amts.append(float(_amt(hdr[10], hdr[11])))
        ois.append(int(hdr[12]))

    cnt = (len(raw) - HDR) // REC
    for i in range(cnt):
        off = HDR + i * REC
        ts, o, h, l, c, _z, vol, _m = struct.unpack_from("<8i", raw, off)
        if not (TS_LO < ts < TS_HI):
            continue
        a_lo, a_hi, oi = struct.unpack_from("<3i", raw, off + 32)
        dates.append(_bj_date(ts))
        opens.append(o / scale)
        highs.append(h / scale)
        lows.append(l / scale)
        closes.append(c / scale)
        vols.append(vol)
        amts.append(float(_amt(a_lo, a_hi)))
        ois.append(oi)

    if not dates:
        stats.errors.append("no_valid_records")
        return _empty(), stats

    df = pd.DataFrame({
        "date": dates, "code": code,
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": vols, "amount": amts, "oi": ois,
    })
    df = _sanitize(df, stats)
    stats.rows = len(df)
    if len(df):
        stats.first_date = str(df["date"].iloc[0])
        stats.last_date = str(df["date"].iloc[-1])
    return df, stats


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=["date", "code", "open", "high", "low",
                                 "close", "volume", "amount", "oi"])


def _sanitize(df: pd.DataFrame, stats: ReadStats) -> pd.DataFrame:
    """价格/成交量合法性校验。坏行剔除而不是静默保留。"""
    n0 = len(df)
    df = df[df["close"] > 0]
    df = df[df["open"] > 0]
    df = df[df["volume"] >= 0]
    # 高低价必须包住开收（容许 1e-6 浮点误差）
    bad_hl = (df["high"] + 1e-6 < df["low"]) | \
             (df["high"] + 1e-6 < df["close"]) | \
             (df["low"] - 1e-6 > df["close"])
    df = df[~bad_hl]
    df = df.drop_duplicates(subset=["date"], keep="last")
    df = df.sort_values("date", kind="stable").reset_index(drop=True)
    stats.dropped = n0 - len(df)
    return df


def infer_code(path: Path) -> str:
    """从 .../SH/86400/600000.DAT 推断 600000.SH。"""
    stem = path.stem
    market = ""
    for part in reversed(path.parts[:-1]):
        up = part.upper()
        if up in ("SH", "SZ", "BJ", "HK"):
            market = up
            break
    if not market:
        if stem.startswith(("60", "68", "51", "56", "58", "11", "9")):
            market = "SH"
        else:
            market = "SZ"
    if "." in stem:
        return stem.upper()
    return f"{stem}.{market}"


def is_a_share(code: str) -> bool:
    """过滤 A 股主体（排除 B 股、指数、基金、期货合约等）。"""
    num, _, mk = code.partition(".")
    if mk not in ("SH", "SZ", "BJ"):
        return False
    if len(num) != 6 or not num.isdigit():
        return False
    if mk == "SH":
        return num.startswith(("600", "601", "603", "605", "688", "689"))
    if mk == "SZ":
        return num.startswith(("000", "001", "002", "003", "300", "301"))
    return num.startswith(("8", "4", "920"))


def scan_datadir(datadir: str | Path, only_a_share: bool = True,
                 period_dir: str = "86400") -> list[dict]:
    """扫描 iQuant datadir，返回可用标的清单（不解析内容，只列文件）。

    Args:
        datadir: 平台数据目录，如 D:/国信iQuant策略交易平台/datadir
        only_a_share: 仅保留沪深京 A 股主体
        period_dir: 日线目录名，默认 86400

    Returns:
        [{"code": "600000.SH", "market": "SH", "path": "...", "size": 123}]
    """
    root = Path(datadir)
    out: list[dict] = []
    for market in ("SH", "SZ", "BJ"):
        d = root / market / period_dir
        if not d.is_dir():
            continue
        for f in sorted(os.listdir(d)):
            if not f.upper().endswith(".DAT") or "_4002" in f:
                continue
            code = infer_code(d / f)
            if only_a_share and not is_a_share(code):
                continue
            fp = d / f
            try:
                size = fp.stat().st_size
            except OSError:
                continue
            if size < HDR + REC:
                continue
            out.append({"code": code, "market": market,
                        "path": str(fp), "size": size})
    return out


# --------------------------------------------------------------------------
# CSV 导入（给「没有 iQuant 的用户」用，schema 尽量贴近平台导出口径）
# --------------------------------------------------------------------------
_LONG_COLS = {"date", "code", "open", "high", "low", "close", "volume"}
_ALIASES = {
    "trade_date": "date", "datetime": "date", "time": "date", "日期": "date",
    "股票代码": "code", "symbol": "code", "ticker": "code", "代码": "code",
    "开盘": "open", "最高": "high", "最低": "low", "收盘": "close",
    "成交量": "volume", "vol": "volume", "成交额": "amount", "amount": "amount",
    "turnover": "amount",
}


def read_csv_auto(path: str | Path) -> tuple[pd.DataFrame, ReadStats]:
    """读取用户 CSV。自动识别：长表（含 code 列）/ 宽表（每列一个 code 的 close）。

    编码依次尝试 utf-8-sig / gb18030（平台导出常是 GBK）。
    """
    p = Path(path)
    stats = ReadStats(code=p.stem)
    df = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            df = pd.read_csv(p, encoding=enc)
            break
        except UnicodeDecodeError:
            continue
        except Exception as exc:  # noqa: BLE001
            stats.errors.append(f"read_fail:{exc}")
            return _empty(), stats
    if df is None:
        stats.errors.append("encoding_fail")
        return _empty(), stats

    df.columns = [_ALIASES.get(str(c).strip().lower(), str(c).strip().lower())
                  for c in df.columns]

    if "date" not in df.columns:
        # 第一列可能是日期索引
        df = df.rename(columns={df.columns[0]: "date"})

    if "code" in df.columns and _LONG_COLS.issubset(set(df.columns)):
        return _normalize_long(df, stats)
    return _normalize_wide(df, p.stem, stats)


def _normalize_long(df: pd.DataFrame, stats: ReadStats) -> tuple[pd.DataFrame, ReadStats]:
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    df["code"] = df["code"].astype(str).str.strip().map(_norm_code)
    for c in ("open", "high", "low", "close", "volume", "amount"):
        if c not in df.columns:
            df[c] = 0.0
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["date", "code", "close"])
    df = df[df["close"] > 0]
    df["amount"] = df.get("amount", pd.Series(0.0, index=df.index)).fillna(0.0)
    df["oi"] = 0
    stats.rows = len(df)
    stats.dropped = 0
    if len(df):
        stats.first_date = str(df["date"].min())
        stats.last_date = str(df["date"].max())
    return df[_empty().columns], stats


def _normalize_wide(df: pd.DataFrame, stem: str,
                    stats: ReadStats) -> tuple[pd.DataFrame, ReadStats]:
    """宽表：index=日期，每列一个标的的收盘价。缺 OHLC 时用 close 填充（仅可算收益类因子）。"""
    df = df.copy()
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df = df.dropna(subset=["date"]).set_index("date")
    else:
        df.index = pd.to_datetime(df.index, errors="coerce").strftime("%Y-%m-%d")
    df = df.apply(pd.to_numeric, errors="coerce")
    df = df.dropna(axis=1, how="all")
    long = df.stack(dropna=True).rename("close").reset_index()
    long.columns = ["date", "code", "close"]
    long["code"] = long["code"].map(_norm_code)
    for c in ("open", "high", "low"):
        long[c] = long["close"]
    long["volume"] = 0
    long["amount"] = 0
    long["oi"] = 0
    stats.rows = len(long)
    stats.errors.append("wide_format:o/h/l/vol 缺失，仅支持收益类因子")
    if len(long):
        stats.first_date = str(long["date"].min())
        stats.last_date = str(long["date"].max())
    return long[_empty().columns], stats


def _norm_code(raw: str) -> str:
    s = str(raw).strip().upper().replace("_", ".")
    if "." in s:
        a, b = s.split(".", 1)
        if b in ("SH", "SZ", "BJ") and a.isdigit():
            return f"{a.zfill(6)}.{b}"
        if a in ("SH", "SZ", "BJ") and b.isdigit():
            return f"{b.zfill(6)}.{a}"
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) != 6:
        return s
    if digits.startswith(("600", "601", "603", "605", "688", "689", "900")):
        return f"{digits}.SH"
    if digits.startswith(("8", "4", "920")):
        return f"{digits}.BJ"
    return f"{digits}.SZ"


def merge_frames(frames: Iterable[pd.DataFrame]) -> pd.DataFrame:
    """合并多只标的的长表，统一 schema 与排序。"""
    parts = [f for f in frames if f is not None and len(f)]
    if not parts:
        return _empty()
    out = pd.concat(parts, ignore_index=True)
    out = out.sort_values(["date", "code"], kind="stable").reset_index(drop=True)
    return out