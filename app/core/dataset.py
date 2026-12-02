# -*- coding: utf-8 -*-
"""数据集存储：iQuant datadir / CSV → 逐标 parquet + 前复权面板（宽表）。

存储布局
--------
storage/data/<dataset_id>/
    manifest.json          # 元信息、标的清单、复权口径、质量报告
    prices/<code>.parquet  # 不复权 + 累计前复权因子 adj
    panel/                 # 按 (date_range, codes_hash) 缓存宽表
    div_events.json        # 分红事件缓存（东财接口）

★ 口径铁律（来自 factor-factory / iquant 复盘）：
  1. DAT 是【不复权】价，复权必须自己做；
  2. 前复权因子 F(t) = ∏_{e>t} f_e，f_e 由「前收 − 每股现金」/ (1 + 每股送转) 推出；
  3. 前复权价只进收益率，不进价格水平/比值的分母 —— 这里选择「面板整体前复权」并
     在因子文档里明示；VWAP 类比值改用 amount/volume 的原始口径单独构造。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

from ..config import settings
from . import dat_reader as dr
from . import db


# --------------------------------------------------------------------------
# 分红事件（前复权所需）
# --------------------------------------------------------------------------
EM_DIV_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


_DIV_CACHE_FILE = "div_events_cache.json"
_DIV_CACHE_TTL_DAYS = 14


def fetch_dividends(codes: set[str] | None = None,
                    start: str = "2005-01-01") -> dict[str, list[dict]]:
    """从东财拉分红送转事件（全市场一次拉完并本地缓存 14 天）。

    接口一次只能翻页拿全市场，逐只拉不可行；所以缓存「全市场事件表」，
    每次导入只在本地的全量表里按 codes 过滤，避免重复翻 60 页。

    Returns:
        {code: [{"ex_date": "2024-04-19", "cash": 0.024, "ratio": 0.0}, ...]}
        cash = 每股现金（税前）, ratio = 每股送转合计
    """
    full = _load_div_cache()
    if full is None:
        full = _fetch_all_dividends(start)
        if full:
            _save_div_cache(full)
    if not full:
        return {}
    if codes is None:
        return full
    return {k: v for k, v in full.items() if k in codes}


def _load_div_cache() -> dict[str, list[dict]] | None:
    p = settings.DATA_DIR / _DIV_CACHE_FILE
    if not p.exists():
        return None
    try:
        age_days = (time.time() - p.stat().st_mtime) / 86400.0
        if age_days > _DIV_CACHE_TTL_DAYS:
            return None
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_div_cache(data: dict[str, list[dict]]) -> None:
    try:
        (settings.DATA_DIR / _DIV_CACHE_FILE).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _fetch_all_dividends(start: str) -> dict[str, list[dict]]:
    """拉全市场分红事件（约 60 页 × 500 条）。"""
    out: dict[str, list[dict]] = {}
    try:
        import httpx
    except ImportError:
        return out

    page = 1
    while page <= 70:
        params = {
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,EX_DIVIDEND_DATE,"
                       "PRETAX_BONUS_RMB,BONUS_RATIO,IT_RATIO,ASSIGN_PROGRESS",
            "filter": f"(EX_DIVIDEND_DATE>='{start}')",
            "pageNumber": page, "pageSize": 500,
            "sortColumns": "EX_DIVIDEND_DATE", "sortTypes": -1,
        }
        try:
            r = httpx.get(EM_DIV_URL, params=params, timeout=25,
                          headers={"User-Agent": "Mozilla/5.0"})
            js = r.json()
        except Exception:  # noqa: BLE001  网络失败直接降级
            break
        data = (js.get("result") or {}).get("data") or []
        if not data:
            break
        for it in data:
            if it.get("ASSIGN_PROGRESS") != "实施分配":
                continue
            exd = (it.get("EX_DIVIDEND_DATE") or "")[:10]
            num = str(it.get("SECURITY_CODE") or "")
            if not exd or not num:
                continue
            secucode = it.get("SECUCODE") or ""
            code = secucode.upper() if "." in secucode else (
                f"{num}.SH" if num.startswith(("6", "9")) else f"{num}.SZ")
            cash = float(it.get("PRETAX_BONUS_RMB") or 0) / 10.0
            ratio = (float(it.get("BONUS_RATIO") or 0)
                     + float(it.get("IT_RATIO") or 0)) / 10.0
            if cash <= 0 and ratio <= 0:
                continue
            out.setdefault(code, []).append(
                {"ex_date": exd, "cash": cash, "ratio": ratio})
        total = (js.get("result") or {}).get("pages") or 1
        if page >= total:
            break
        page += 1

    for v in out.values():
        v.sort(key=lambda x: x["ex_date"])
    return out


def build_adj_factor(df: pd.DataFrame, events: list[dict]) -> np.ndarray:
    """按不复权收盘价序列推累计前复权因子（长度 = len(df)，与行对齐）。

    F(t) = ∏_{e > t} f_e，其中 f_e = (前收 − 现金) / (1 + 送转) / 前收。
    返回的 adj 使 qfq = raw * adj；最新一根的 adj = 1。
    """
    n = len(df)
    adj = np.ones(n, dtype=np.float64)
    if n == 0 or not events:
        return adj
    dates = df["date"].tolist()
    closes = df["close"].to_numpy(dtype=np.float64)
    # 除权日 → 该日在其序列中的位置
    pos = {d: i for i, d in enumerate(dates)}
    fac = np.ones(n, dtype=np.float64)
    for ev in events:
        i = pos.get(ev["ex_date"])
        if i is None or i == 0:
            continue
        prev = closes[i - 1]
        if not (prev > 0):
            continue
        ratio = ev.get("ratio", 0.0)
        cash = ev.get("cash", 0.0)
        ref = (prev - cash) / (1.0 + ratio)
        if ref <= 0:
            continue
        f = ref / prev
        if not (0.2 < f <= 1.02):     # 异常事件（配股/数据错）跳过
            continue
        fac[i] = f
    # 从后往前累乘：t 位置的 adj 乘上所有 e>t 的 f
    run = 1.0
    for i in range(n - 1, -1, -1):
        adj[i] = run
        run *= fac[i]
    return adj


# --------------------------------------------------------------------------
# 导入
# --------------------------------------------------------------------------
@dataclass
class ImportResult:
    dataset_id: str
    n_codes: int
    n_rows: int
    start: str
    end: str
    failed: list[str]
    adjusted: bool


_DS_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")


def _ds_dir(ds_id: str) -> Path:
    """数据集落盘目录。所有读写盘都要经过这里，所以在这里设防。

    ★ 为什么必须校验：ds_id 在 import_datadir / clone_dataset 里可由调用方
      指定，而删除数据集会 rmtree(该目录)。若放任 ds_id 带 ../ 或绝对路径，
      猜到一个 id 就能把 DATA_DIR 之外的东西删掉。当前所有 API 入口都会先用
      db.get_dataset() 查库校验归属（库里只有合法 id），所以不可利用 —— 但
      这里是最靠近危险动作的一层，纵深防御值得这 4 行。
    """
    if not _DS_ID_RE.match(ds_id or ""):
        raise ValueError(f"非法数据集 id：{ds_id!r}")
    p = (settings.DATA_DIR / ds_id).resolve()
    if p.parent != settings.DATA_DIR.resolve():
        raise ValueError(f"数据集路径越界：{ds_id!r}")
    return p


def import_datadir(datadir: str, name: str, user_id: str,
                   ds_id: str | None = None,
                   max_symbols: int = 0,
                   progress: Callable[[float, str], None] | None = None,
                   use_adjust: bool = True) -> ImportResult:
    """把 iQuant datadir 的日线全部导入为数据集。

    Args:
        datadir: 平台 datadir 根目录
        name: 数据集显示名
        ds_id: 指定 ID（缺省自动生成）
        max_symbols: 最多导入多少只（0 = 全部），用于快速体验
        progress: 回调 (0~1, 文案)
        use_adjust: 是否拉分红做前复权（离线时自动降级）

    Returns:
        ImportResult
    """
    ds_id = ds_id or db.new_id("ds_")
    root = _ds_dir(ds_id)
    (root / "prices").mkdir(parents=True, exist_ok=True)

    files = dr.scan_datadir(datadir, only_a_share=True)
    if max_symbols:
        files = files[:max_symbols]
    total = len(files)
    if total == 0:
        raise ValueError(f"{datadir} 下没有找到可用的 A 股日线 DAT")

    if progress:
        progress(0.02, f"发现 {total} 只标的，开始解析…")

    frames: dict[str, pd.DataFrame] = {}
    failed: list[str] = []
    done = 0
    workers = max(1, min(settings.IMPORT_WORKERS, os.cpu_count() or 4))

    def _one(item: dict) -> tuple[str, pd.DataFrame | None]:
        try:
            df, st = dr.read_dat(item["path"], item["code"])
            if df is None or len(df) == 0:
                return item["code"], None
            return item["code"], df
        except Exception:  # noqa: BLE001  单个坏文件不应中断整批
            return item["code"], None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_one, f): f["code"] for f in files}
        for fut in as_completed(futs):
            code, df = fut.result()
            if df is None:
                failed.append(code)
            else:
                frames[code] = df
            done += 1
            if progress and done % 25 == 0:
                progress(0.05 + 0.75 * done / total,
                         f"解析 {done}/{total}（成功 {len(frames)}）")

    if not frames:
        raise ValueError("所有文件解析失败，请确认目录指向 iQuant 的 datadir")

    # 分红 → 前复权因子
    events: dict[str, list[dict]] = {}
    adjusted = False
    if use_adjust:
        if progress:
            progress(0.82, "拉取分红事件（用于前复权）…")
        try:
            events = fetch_dividends(set(frames))
            adjusted = bool(events)
        except Exception:  # noqa: BLE001
            adjusted = False

    if progress:
        progress(0.86, "写入逐标 parquet…")

    symbols: list[dict] = []
    all_dates: list[str] = []
    for i, (code, df) in enumerate(frames.items()):
        adj = build_adj_factor(df, events.get(code, [])) if adjusted else np.ones(len(df))
        out = df.copy()
        out["adj"] = adj.astype(np.float32)
        out["date"] = out["date"].astype(str)
        fp = root / "prices" / f"{code.replace('.', '_')}.parquet"
        out.to_parquet(fp, index=False, compression="zstd")
        symbols.append({
            "code": code, "rows": len(out),
            "first_date": str(out["date"].iloc[0]),
            "last_date": str(out["date"].iloc[-1]),
        })
        if i % 200 == 0:
            all_dates.append(str(out["date"].iloc[0]))
            all_dates.append(str(out["date"].iloc[-1]))

    start = min(s["first_date"] for s in symbols)
    end = max(s["last_date"] for s in symbols)
    n_rows = sum(s["rows"] for s in symbols)

    meta = {
        "source_dir": str(datadir),
        "adjusted": adjusted,
        "adj_note": ("前复权（东财分红事件自算）" if adjusted
                     else "未复权（未取到分红事件，收益率在除权日会有跳空）"),
        "failed": len(failed),
        "failed_sample": failed[:20],
        "delisted_included": True,
        "survivorship_note": "含历史上存续但已退市标的（本地 DAT 保留），"
                             "但 ST/停牌状态未做点对点标注",
        "built_at": db.now_iso(),
    }
    (root / "manifest.json").write_text(
        json.dumps({"id": ds_id, "name": name, "symbols": symbols, "meta": meta},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    (root / "div_events.json").write_text(
        json.dumps(events, ensure_ascii=False), encoding="utf-8")

    try:
        db.upsert_dataset(ds_id, user_id, name, "iquant_datadir", str(datadir),
                          len(symbols), n_rows, start, end, meta)
    except KeyError:
        # 账号在中途被删（游客到期）→ 不写库，自己清掉刚建的目录
        import shutil
        shutil.rmtree(root, ignore_errors=True)
        raise
    db.replace_symbols(ds_id, symbols)
    if progress:
        progress(1.0, f"完成：{len(symbols)} 只 / {n_rows:,} 行")
    return ImportResult(ds_id, len(symbols), n_rows, start, end, failed, adjusted)


def import_csv(paths: list[str], name: str, user_id: str,
               ds_id: str | None = None,
               progress: Callable[[float, str], None] | None = None) -> ImportResult:
    """导入用户 CSV（长表一次搞定，或每文件一只标的的宽表）。"""
    ds_id = ds_id or db.new_id("ds_")
    root = _ds_dir(ds_id)
    (root / "prices").mkdir(parents=True, exist_ok=True)

    frames: dict[str, list[pd.DataFrame]] = {}
    failed: list[str] = []
    for i, p in enumerate(paths):
        if progress:
            progress(0.1 + 0.7 * i / max(1, len(paths)), f"读取 {Path(p).name}")
        try:
            df, _st = dr.read_csv_auto(p)
        except Exception:  # noqa: BLE001
            failed.append(Path(p).name)
            continue
        if df is None or len(df) == 0:
            failed.append(Path(p).name)
            continue
        for code, g in df.groupby("code"):
            frames.setdefault(code, []).append(g)

    if not frames:
        raise ValueError("CSV 中没有解析出任何有效的 (date, code, close) 数据")

    symbols = []
    for code, parts in frames.items():
        df = pd.concat(parts, ignore_index=True)
        df = df.drop_duplicates(subset=["date"], keep="last").sort_values("date")
        df["adj"] = 1.0
        fp = root / "prices" / f"{code.replace('.', '_')}.parquet"
        df.to_parquet(fp, index=False, compression="zstd")
        symbols.append({"code": code, "rows": len(df),
                        "first_date": str(df["date"].iloc[0]),
                        "last_date": str(df["date"].iloc[-1])})

    start = min(s["first_date"] for s in symbols)
    end = max(s["last_date"] for s in symbols)
    meta = {"source_dir": "csv_upload", "adjusted": False,
            "adj_note": "CSV 导入不做复权（请自行保证已是复权价或收益类因子足够）",
            "failed": len(failed), "failed_sample": failed[:20],
            "built_at": db.now_iso()}
    (root / "manifest.json").write_text(
        json.dumps({"id": ds_id, "name": name, "symbols": symbols, "meta": meta},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        db.upsert_dataset(ds_id, user_id, name, "csv", str(Path(paths[0]).parent),
                          len(symbols), sum(s["rows"] for s in symbols), start, end, meta)
    except KeyError:
        import shutil
        shutil.rmtree(root, ignore_errors=True)
        raise
    db.replace_symbols(ds_id, symbols)
    if progress:
        progress(1.0, f"完成：{len(symbols)} 只")
    return ImportResult(ds_id, len(symbols), sum(s["rows"] for s in symbols),
                        start, end, failed, False)


def import_online(codes: list[str], name: str, user_id: str,
                  start: str = "20100101", end: str = "20991231",
                  adjust: str = "qfq", provider: str = "auto",
                  ds_id: str | None = None,
                  skip_adjust_fetch: bool = False,
                  progress: Callable[[float, str], None] | None = None
                  ) -> ImportResult:
    """从免费在线数据源拉取日线并建成数据集。

    与 DAT 导入的关键差异
    ---------------------
    - DAT 存的是**不复权**价，所以必须自算 adj。
    - 在线源里东财能直接给**前复权/后复权**价（qfq/hfq），此时 adj 全置 1
      （数据本身已是复权价，再乘一次就重复了）。
    - 搜狐只给不复权价，落到它时会自动走「自算前复权」这条路。
      两条路径由 `df.attrs['_adjust']` 区分，绝不会混淆。

    Args:
        codes: 标的列表（任意写法，内部会规范化）
        start/end: `YYYYMMDD` 或 `YYYY-MM-DD`
        adjust: 传给数据源的复权口径（qfq 优先）
        provider: eastmoney | sohu | auto
        skip_adjust_fetch: 即使拿到不复权数据也不去拉分红（离线场景）
    """
    from . import datasource as dsrc

    ds_id = ds_id or db.new_id("ds_")
    root = _ds_dir(ds_id)
    (root / "prices").mkdir(parents=True, exist_ok=True)

    codes = [dsrc.normalize_code(c) for c in codes]
    if not codes:
        raise ValueError("请至少指定一只标的")

    if progress:
        progress(0.02, f"准备拉取 {len(codes)} 只…")

    def _cb(p: float, msg: str) -> None:
        if progress:
            # 拉取占 5%~70%
            progress(0.05 + 0.65 * p, msg)

    frames, failed = dsrc.fetch_klines_batch(
        codes, start=start, end=end, adjust=adjust,
        provider=provider, progress=_cb)

    if not frames:
        raise ValueError(
            "所有标的都拉取失败。常见原因：① 网络无法访问数据源；"
            "② 代码不存在或已退市；③ 被数据源限流（可稍后重试或减少标的数）")

    # 判断这批数据是否已含复权
    need_self_adjust = any(
        (df.attrs.get("_adjust") or "none") == "none" for df in frames.values())
    used_providers = sorted({df.attrs.get("_provider", "?") for df in frames.values()})

    events: dict[str, list[dict]] = {}
    adjusted = False
    if need_self_adjust and not skip_adjust_fetch:
        if progress:
            progress(0.72, "部分标的是不复权价，拉取分红事件做前复权…")
        try:
            events = fetch_dividends(set(frames))
            adjusted = bool(events)
        except Exception:  # noqa: BLE001  拿不到分红就退回不复权，但要如实标注
            adjusted = False
    elif not need_self_adjust:
        adjusted = True      # 数据源直接给了复权价

    if progress:
        progress(0.80, "写入逐标 parquet…")

    symbols: list[dict] = []
    for code, df in frames.items():
        out = df.copy()
        if not df.empty and (df.attrs.get("_adjust") or "none") != "none":
            # 已是复权价：adj=1，面板读取时乘 1 不变
            adj_arr = np.ones(len(out), dtype=np.float64)
            note_flag = True
        elif events.get(code):
            adj_arr = build_adj_factor(out, events.get(code, []))
            note_flag = True
        else:
            adj_arr = np.ones(len(out), dtype=np.float64)
            note_flag = False
        out["adj"] = adj_arr.astype(np.float32)
        out["date"] = out["date"].astype(str)
        # 只保留面板需要的列，避免 schema 漂移
        keep = ["date", "code", "open", "high", "low", "close",
                "volume", "amount", "adj"]
        for k in keep:
            if k not in out.columns:
                out[k] = 0.0 if k != "code" else code
        out = out[keep]
        fp = root / "prices" / f"{code.replace('.', '_')}.parquet"
        out.to_parquet(fp, index=False, compression="zstd")
        symbols.append({
            "code": code, "rows": len(out),
            "first_date": str(out["date"].iloc[0]),
            "last_date": str(out["date"].iloc[-1]),
        })

    start_d = min(s["first_date"] for s in symbols)
    end_d = max(s["last_date"] for s in symbols)
    n_rows = sum(s["rows"] for s in symbols)

    adj_note = ("数据源直接提供复权价" if not need_self_adjust
                else ("前复权（东财分红事件自算）" if adjusted
                      else "未复权（未取到分红事件，除权日收益率会跳空）"))
    meta = {
        "source_dir": f"online:{','.join(used_providers)}",
        "provider": used_providers,
        "adjust_request": adjust,
        "adjusted": adjusted or not need_self_adjust,
        "adj_note": adj_note,
        "requested_range": [str(start), str(end)],
        "failed": len(failed),
        "failed_sample": failed[:20],
        "delisted_included": False,
        "survivorship_note": "只含拉取成功且当前仍可查询的标的，"
                             "天然存在生存者偏差 —— 长周期回测结论偏乐观",
        "built_at": db.now_iso(),
    }
    (root / "manifest.json").write_text(
        json.dumps({"id": ds_id, "name": name, "symbols": symbols, "meta": meta},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    (root / "div_events.json").write_text(
        json.dumps(events, ensure_ascii=False), encoding="utf-8")

    try:
        db.upsert_dataset(ds_id, user_id, name,
                          f"online_{'+'.join(used_providers)}", "online",
                          len(symbols), n_rows, start_d, end_d, meta)
    except KeyError:
        # 拉数据耗时几十秒，这期间账号可能已被删（游客到期 purge）。
        # 不写库就没有任何东西指向这个目录，必须自己清掉，否则成孤儿。
        import shutil
        shutil.rmtree(root, ignore_errors=True)
        raise
    db.replace_symbols(ds_id, symbols)
    if progress:
        progress(1.0, f"完成：{len(symbols)} 只 / {n_rows:,} 行")
    return ImportResult(ds_id, len(symbols), n_rows, start_d, end_d,
                        [f["code"] for f in failed], meta["adjusted"])


# --------------------------------------------------------------------------
# 面板读取（宽表，带内存缓存）
# --------------------------------------------------------------------------
_PANEL_CACHE: dict[str, dict] = {}
_CACHE_MAX = 4


@dataclass
class Panel:
    """宽表面板：index=交易日(str), columns=代码。

    fields: open/high/low/close/volume/amount (float32, 已按 adj 前复权；
            volume/amount 保持原始量，复权只作用于价格)
    """
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame
    amount: pd.DataFrame
    raw_close: pd.DataFrame

    @property
    def dates(self) -> pd.Index:
        return self.close.index

    @property
    def codes(self) -> pd.Index:
        return self.close.columns

    def __len__(self) -> int:
        return len(self.close)

    def slice(self, start: int | None = None, stop: int | None = None) -> "Panel":
        """按行（交易日）切片，返回新 Panel（不共享底层数据）。

        快速回测用它把「调参 → 看结果」压到秒级：只取最近 N 个交易日。
        注意切片发生在因子计算**之前**，所以长窗口因子（60 日动量）在
        切片边界上会缺值 —— 这是可接受的，因为预热期本来就不该计入 IC。
        """
        sl = slice(start, stop)
        return Panel(
            open=self.open.iloc[sl], high=self.high.iloc[sl],
            low=self.low.iloc[sl], close=self.close.iloc[sl],
            volume=self.volume.iloc[sl], amount=self.amount.iloc[sl],
            raw_close=self.raw_close.iloc[sl],
        )

    def tail(self, n: int) -> "Panel":
        return self.slice(-n, None)

    def head(self, n: int) -> "Panel":
        return self.slice(0, n)


def load_panel(ds_id: str, start: str | None = None, end: str | None = None,
               codes: list[str] | None = None) -> Panel:
    """加载面板。带内存 LRU；同一 (ds, start, end, codes) 只解析一次。"""
    key = hashlib.md5(
        f"{ds_id}|{start}|{end}|{len(codes) if codes else 0}|"
        f"{(','.join(sorted(codes))[:4000] if codes else 'all')}".encode()
    ).hexdigest()
    if key in _PANEL_CACHE:
        _PANEL_CACHE[key]["hits"] += 1
        return _PANEL_CACHE[key]["panel"]

    root = _ds_dir(ds_id)
    if not (root / "prices").is_dir():
        raise FileNotFoundError(f"数据集 {ds_id} 的 prices 目录不存在")

    want = set(codes) if codes else None
    o, h, l, c, v, a, rc = {}, {}, {}, {}, {}, {}, {}
    for fp in (root / "prices").glob("*.parquet"):
        code = fp.stem.replace("_", ".")
        if want is not None and code not in want:
            continue
        try:
            df = pd.read_parquet(fp)
        except Exception:  # noqa: BLE001
            continue
        if len(df) == 0:
            continue
        d = df["date"].astype(str)
        m = pd.Series(True, index=df.index)
        if start:
            m &= d >= start
        if end:
            m &= d <= end
        df = df[m]
        if len(df) == 0:
            continue
        idx = pd.Index(df["date"].astype(str).to_numpy(), name="date")
        adj = df["adj"].to_numpy(dtype=np.float32) if "adj" in df else 1.0
        o[code] = pd.Series(df["open"].to_numpy(np.float32) * adj, index=idx)
        h[code] = pd.Series(df["high"].to_numpy(np.float32) * adj, index=idx)
        l[code] = pd.Series(df["low"].to_numpy(np.float32) * adj, index=idx)
        c[code] = pd.Series(df["close"].to_numpy(np.float32) * adj, index=idx)
        rc[code] = pd.Series(df["close"].to_numpy(np.float32), index=idx)
        v[code] = pd.Series(df["volume"].to_numpy(np.float32), index=idx)
        a[code] = pd.Series(df["amount"].to_numpy(np.float32), index=idx)

    if not c:
        raise ValueError("该时间区间内没有任何数据，请放宽起止日期")

    dates = sorted(set().union(*[s.index for s in c.values()]))
    didx = pd.Index(dates, name="date")

    panel = Panel(
        open=pd.DataFrame(o).reindex(didx),
        high=pd.DataFrame(h).reindex(didx),
        low=pd.DataFrame(l).reindex(didx),
        close=pd.DataFrame(c).reindex(didx),
        volume=pd.DataFrame(v).reindex(didx),
        amount=pd.DataFrame(a).reindex(didx),
        raw_close=pd.DataFrame(rc).reindex(didx),
    )
    # 列名排序保证可复现
    for attr in ("open", "high", "low", "close", "volume", "amount", "raw_close"):
        setattr(panel, attr, getattr(panel, attr).sort_index(axis=1))

    if len(_PANEL_CACHE) >= _CACHE_MAX:
        oldest = min(_PANEL_CACHE, key=lambda k: _PANEL_CACHE[k]["hits"])
        _PANEL_CACHE.pop(oldest, None)
    _PANEL_CACHE[key] = {"panel": panel, "hits": 0}
    return panel


def clear_cache() -> None:
    _PANEL_CACHE.clear()


def dataset_summary(ds_id: str, user_id: str | None = None) -> dict:
    """给前端的数据概览：标的数、日期跨度、字段覆盖、复权口径。

    user_id 传了就会做归属校验 —— 别人拿着 ds_id 也查不到。
    """
    ds = db.get_dataset(ds_id, user_id)
    if not ds:
        raise KeyError(ds_id)
    root = _ds_dir(ds_id)
    syms = db.list_symbols(ds_id)
    n_px = len(list((root / "prices").glob("*.parquet"))) if (root / "prices").is_dir() else 0
    return {
        **ds,
        "n_price_files": n_px,
        "symbols_sample": syms[:50],
        "size_mb": _dir_size_mb(root),
    }


def _dir_size_mb(p: Path) -> float:
    total = 0
    for fp in p.rglob("*"):
        if fp.is_file():
            try:
                total += fp.stat().st_size
            except OSError:
                pass
    return round(total / 1024 / 1024, 2)


def delete_dataset(ds_id: str, user_id: str | None = None) -> None:
    """删除数据集（含落盘目录）。

    先校验归属再动手删目录 —— 顺序反了的话，别人猜到一个 ds_id
    就能把你 400MB 的数据盘清掉，而数据库里那行还在。
    """
    import shutil
    if not db.get_dataset(ds_id, user_id):
        raise KeyError(ds_id)
    db.delete_dataset(ds_id, user_id)
    root = _ds_dir(ds_id)
    if root.is_dir():
        shutil.rmtree(root, ignore_errors=True)
    clear_cache()


def clone_dataset(src_ds_id: str, src_user_id: str, dst_user_id: str,
                  name: str | None = None) -> str:
    """把一个数据集的 parquet 目录整个复制给另一个用户，返回新 ds_id。

    ★ 为什么不重新 import 一遍：
      游客进站要"秒开"，重跑一次在线拉取得几十秒还会被源站限流。
      数据集本体就是一堆 parquet + manifest，直接 shutil.copytree 最快。
      copytree 而非 hardlink，是因为删除游客时我们要 rmtree 他那一份，
      用硬链接会连源文件一起废掉。

    ★ 用途明确：给游客送一份演示数据。src 必须是**同一实例上的真实数据集**，
      归属校验照做，避免把别人的私有数据当模板。
    """
    import shutil
    src = db.get_dataset(src_ds_id, src_user_id)
    if not src:
        raise KeyError(src_ds_id)
    src_root = _ds_dir(src_ds_id)
    if not (src_root / "prices").is_dir():
        raise KeyError(f"{src_ds_id} 缺少 prices 目录")

    dst_ds_id = db.new_id("ds_")
    dst_root = _ds_dir(dst_ds_id)
    dst_root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_root, dst_root)

    try:
        db.upsert_dataset(
            dst_ds_id, dst_user_id,
            name or ("演示数据 · " + (src.get("name") or "样本")),
            source=str(src.get("source") or "clone"),
            root=str(dst_root),
            n_codes=int(src.get("n_codes") or 0),
            n_rows=int(src.get("n_rows") or 0),
            start_date=src.get("start_date") or "",
            end_date=src.get("end_date") or "",
            meta={**(src.get("meta") or {}), "cloned_from": src_ds_id,
                  "note": "由系统赠送的演示数据集，可随时删除"},
        )
    except KeyError:
        # 目标账号不存在 → 刚复制的那份副本没人认领，自己删掉
        shutil.rmtree(dst_root, ignore_errors=True)
        raise
    # symbols 行要一起复制：数据集列表/去重统计都靠它
    syms = db.list_symbols(src_ds_id)
    if syms:
        db.replace_symbols(dst_ds_id, [
            {"code": s["code"], "name": s.get("name", ""),
             "rows": s.get("rows", 0),
             "first_date": s.get("first_date", ""),
             "last_date": s.get("last_date", "")} for s in syms])
    return dst_ds_id