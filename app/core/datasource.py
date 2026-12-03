# -*- coding: utf-8 -*-
"""免费行情数据源适配器（东方财富 / 新浪 / 腾讯）。

为什么选这三个
--------------
- **东方财富**：唯一能直接给「前复权 / 后复权 / 不复权」三套日线的免费接口，
  字段最全（开高低收、成交量、成交额、振幅、涨跌幅、换手率）。
  因子研究离不开复权价，所以这个必须是主力。
- **新浪**：实时快照最轻量，但它只给"当前价"，拿不到历史。用于看一眼现价。
- **腾讯**：实时快照字段比新浪全（含买卖五档），同样没有历史。

**这些接口都不是官方 API**，是网页前端在用的公开端点。
所以：① 必然有改版风险；② 必须限速，别把人网站打挂。
本项目默认 4 并发 + 每请求间隔 120ms，单次拉取上限可配置。

复权说明（关键，别搞混）
------------------------
- `fqt=0` 不复权：价格与交易所一致，但除权日会跳空，**不能直接算收益率**。
- `fqt=1` 前复权：以最新价为基准回溯调整，历史价被改小。
  **回测/因子用它**——收益率连续，且与"现在买入"口径一致。
- `fqt=2` 后复权：以上市首日为基准，价格越往后越大。适合算长期持有收益。

股票代码格式
------------
东财用 `secid`：沪市 `1.600000`、深市 `0.000001`、北交所 `0.8xxxxx`。
本项目内部统一用 `600000.SH` 这种带后缀格式，转换函数见 `to_secid()`。
"""
from __future__ import annotations

import json
import random
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable

import pandas as pd

from ..config import settings


class SourceError(RuntimeError):
    """数据源错误（网络、限流、格式变更）。"""


_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 复用连接：东财对"每次新建 TLS 连接"的客户端更容易直接断链，
# 保持 keep-alive 能显著降低 RemoteDisconnected。
import http.client  # noqa: E402
import threading  # noqa: E402
import urllib.parse  # noqa: E402

_conn_lk = threading.Lock()
_conns: dict[str, http.client.HTTPSConnection] = {}


def _browser_headers(referer: str | None = None) -> dict:
    return {
        "User-Agent": _UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Connection": "keep-alive",
        "Referer": referer or "https://quote.eastmoney.com/",
    }


def _http_get_via_conn(url: str, timeout: float,
                       referer: str | None = None) -> bytes:
    """用持久连接发请求（失败自动丢弃连接，下次重建）。"""
    u = urllib.parse.urlsplit(url)
    key = f"{u.scheme}://{u.netloc}"
    path = u.path + ("?" + u.query if u.query else "")
    with _conn_lk:
        conn = _conns.get(key)
        if conn is None:
            conn = http.client.HTTPSConnection(u.netloc, timeout=timeout)
            _conns[key] = conn
    try:
        conn.request("GET", path, headers=_browser_headers(referer))
        resp = conn.getresponse()
        if resp.status != 200:
            raise SourceError(f"HTTP {resp.status} {resp.reason}")
        return resp.read()
    except Exception:
        # 连接可能已被对端关闭，丢弃它
        with _conn_lk:
            if _conns.get(key) is conn:
                _conns.pop(key, None)
        try:
            conn.close()
        except Exception:
            pass
        raise


def _http_get(url: str, timeout: float = 15.0,
              referer: str | None = None, retries: int = 3) -> bytes:
    """带指数退避的 GET。

    ★ 东财/新浪这类免费端点会做频率限制，偶发 429/断连是常态。
      这里用「指数退避 + 抖动」重试，而不是一失败就抛错 ——
      否则批量导入会在某个瞬时峰值处整批失败。
    """
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return _http_get_via_conn(url, timeout, referer)
        except Exception as exc:
            last = exc
            if attempt < retries:
                # 0.6s, 1.2s, 2.4s + 抖动，避免多线程同时重试造成尖峰
                time.sleep(0.6 * (2 ** attempt) + random.random() * 0.4)

    # 持久连接全失败时，退回 urllib 再试一次（走不同 TLS 栈，偶尔能过）
    try:
        headers = _browser_headers(referer)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception as exc:
        last = exc
    raise SourceError(f"请求失败（已重试 {retries} 次）：{type(last).__name__}: {last}")


# ============================================================================
# 代码格式转换
# ============================================================================
_SUFFIX_RE = re.compile(r"^(\d{5,6})\.(SH|SZ|BJ)$", re.I)


def normalize_code(code: str) -> str:
    """把各种写法统一成 `600000.SH`。

    接受：600000 / 600000.SH / sh600000 / SH600000 / 600000.sh
    """
    raw = (code or "").strip().upper()
    if not raw:
        raise ValueError("代码为空")

    m = _SUFFIX_RE.match(raw)
    if m:
        num, suf = m.group(1), m.group(2).upper()
        return f"{num}.{suf}"

    m = re.match(r"^(SH|SZ|BJ)(\d{5,6})$", raw)
    if m:
        return f"{m.group(2)}.{m.group(1)}"

    if re.fullmatch(r"\d{5,6}", raw):
        return f"{raw}.{infer_suffix(raw)}"

    raise ValueError(f"无法识别的代码：{code}")


def infer_suffix(num: str) -> str:
    """按代码段推断交易所。"""
    n = num.zfill(6)
    if n.startswith(("600", "601", "603", "605", "688", "689", "900")):
        return "SH"
    if n.startswith(("000", "001", "002", "003", "300", "301", "200")):
        return "SZ"
    if n.startswith(("8", "4", "920")):
        return "BJ"
    # 兜底：6/9 开头算上海，其余深圳
    return "SH" if n[0] in "69" else "SZ"


def to_secid(code: str) -> str:
    """`600000.SH` → 东财 secid `1.600000`。"""
    full = normalize_code(code)
    num, suf = full.split(".")
    market = {"SH": "1", "SZ": "0", "BJ": "0"}[suf]
    return f"{market}.{num}"


def to_sina_code(code: str) -> str:
    full = normalize_code(code)
    num, suf = full.split(".")
    pre = {"SH": "sh", "SZ": "sz", "BJ": "bj"}[suf]
    return f"{pre}{num}"


def to_tencent_code(code: str) -> str:
    return to_sina_code(code)


def is_a_share(code: str) -> bool:
    """是否 A 股主体（排除指数、B 股、基金）。"""
    try:
        full = normalize_code(code)
    except ValueError:
        return False
    num, suf = full.split(".")
    if num.startswith(("900", "200")):        # B 股
        return False
    if suf == "SH":
        return num.startswith(("600", "601", "603", "605", "688", "689"))
    if suf == "SZ":
        return num.startswith(("000", "001", "002", "003", "300", "301"))
    if suf == "BJ":
        return num.startswith(("8", "4", "920"))
    return False


# ============================================================================
# 东方财富：历史日线
# ============================================================================
_FQT_MAP = {"none": 0, "qfq": 1, "hfq": 2, "不复权": 0, "前复权": 1, "后复权": 2}


def fetch_kline_eastmoney(code: str, start: str = "19900101",
                          end: str = "20991231", adjust: str = "qfq",
                          timeout: float = 20.0) -> pd.DataFrame:
    """拉单只股票日线。

    Args:
        code: 任意写法（600000 / 600000.SH / sh600000）
        start, end: `YYYYMMDD` 或 `YYYY-MM-DD`
        adjust: qfq(前复权，默认) / hfq(后复权) / none(不复权)

    Returns:
        DataFrame[date, open, high, low, close, volume, amount, amplitude, pct_chg, turnover]
        volume 单位 = 手（与 iQuant DAT 一致），amount 单位 = 元
    """
    full = normalize_code(code)
    secid = to_secid(full)
    fqt = _FQT_MAP.get(str(adjust).lower())
    if fqt is None:
        raise ValueError(f"adjust 只能是 qfq/hfq/none，收到 {adjust!r}")
    beg = str(start).replace("-", "")
    fin = str(end).replace("-", "")

    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid={secid}"
        "&fields1=f1,f2,f3,f4,f5,f6"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
        f"&klt=101&fqt={fqt}&beg={beg}&end={fin}&lmt=100000"
    )
    raw = _http_get(url, timeout=timeout)
    try:
        js = json.loads(raw.decode("utf-8", "ignore"))
    except json.JSONDecodeError as exc:
        raise SourceError(f"{full} 返回非 JSON：{raw[:120]!r}") from exc

    data = js.get("data")
    if not data:
        # 东财对不存在的代码返回 data:null，不报错
        return _empty_frame()

    klines = data.get("klines") or []
    if not klines:
        return _empty_frame()

    rows = []
    for line in klines:
        p = line.split(",")
        if len(p) < 9:
            continue
        # 东财字段顺序（fields2=f51..f61）：
        #   f51 日期, f52 开, f53 收, f54 高, f55 低,
        #   f56 成交量(手), f57 成交额(元), f58 振幅%, f59 涨跌幅%, f60 涨跌额, f61 换手率%
        # ★ 注意 f53=收 在前、f54=高 在后 —— 按 OHLC 习惯直觉去读会全错位。
        def _f(idx: int) -> float:
            if idx >= len(p):
                return 0.0
            v = p[idx]
            return float(v) if v not in ("", "-", None) else 0.0

        try:
            rows.append((
                p[0],                # date
                _f(1),               # open
                _f(3),               # high
                _f(4),               # low
                _f(2),               # close
                _f(5),               # volume(手)
                _f(6),               # amount(元)
                _f(7),               # amplitude %
                _f(8),               # pct_chg %
                _f(9),               # turnover %
            ))
        except (ValueError, IndexError):
            continue

    if not rows:
        return _empty_frame()

    df = pd.DataFrame(rows, columns=[
        "date", "open", "high", "low", "close", "volume", "amount",
        "amplitude", "pct_chg", "turnover"])
    df.insert(1, "code", full)
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    # 东财给的 volume 就是"手"，与 iQuant DAT 口径一致，不再换算
    return df


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=[
        "date", "code", "open", "high", "low", "close", "volume", "amount",
        "amplitude", "pct_chg", "turnover"])


def fetch_kline_sohu(code: str, start: str = "19900101",
                     end: str = "20991231",
                     timeout: float = 20.0) -> pd.DataFrame:
    """搜狐财经历史日线（**只有不复权原始价**）。

    字段顺序（官方返回的数组）：
      [日期, 开盘, 收盘, 涨跌额, 涨跌幅%, 最低, 最高, 成交量(手), 成交额(万元), 换手率%]
    ★ 注意是「开、收」在前，「低、高」在后 —— 非常规顺序，容易读错。
    返回按日期升序；成交额换算成「元」以对齐东财口径。
    """
    full = normalize_code(code)
    num, suf = full.split(".")
    prefix = "cn_" if suf in ("SH", "SZ") else "cn_"
    beg = str(start).replace("-", "")
    fin = str(end).replace("-", "")
    url = (f"https://q.stock.sohu.com/hisHq?code={prefix}{num}"
           f"&start={beg}&end={fin}&stat=1&order=D&period=d")
    raw = _http_get(url, timeout=timeout, referer="https://q.stock.sohu.com/")
    try:
        js = json.loads(raw.decode("utf-8", "ignore"))
    except json.JSONDecodeError as exc:
        raise SourceError(f"{full} 搜狐返回非 JSON") from exc

    if not isinstance(js, list) or not js:
        return _empty_frame()
    block = js[0]
    if block.get("status") != 0:
        raise SourceError(f"{full} 搜狐返回错误码 {block.get('status')}")
    hq = block.get("hq") or []
    if not hq:
        return _empty_frame()

    rows = []
    for r in hq:
        if len(r) < 10:
            continue
        try:
            def pct(v: str) -> float:
                return float(str(v).rstrip("%")) if v not in ("", "-") else 0.0

            rows.append((
                r[0],
                float(r[1]),          # open
                float(r[6]),          # high
                float(r[5]),          # low
                float(r[2]),          # close
                float(r[7]),          # volume 手
                float(r[8]) * 1e4,    # amount 万元 → 元
                0.0,                  # amplitude 搜狐不给
                pct(r[4]),            # pct_chg
                pct(r[9]),            # turnover
            ))
        except (ValueError, IndexError):
            continue
    if not rows:
        return _empty_frame()

    df = pd.DataFrame(rows, columns=[
        "date", "open", "high", "low", "close", "volume", "amount",
        "amplitude", "pct_chg", "turnover"])
    df.insert(1, "code", full)
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    return df


def fetch_kline(code: str, start: str = "19900101", end: str = "20991231",
                adjust: str = "qfq", provider: str = "auto",
                timeout: float = 20.0) -> pd.DataFrame:
    """统一历史日线入口。

    provider:
      - ``eastmoney``：东财，支持 qfq/hfq/none 三套复权价（首选）
      - ``sohu``：搜狐，**仅不复权**；若请求 qfq/hfq 会拿到原始价并打标，
        由上层用自家复权引擎处理
      - ``auto``（默认）：先东财；失败或拿到空数据就切搜狐

    返回的 DataFrame 带 ``_adjust`` 属性说明实际口径，
    上层据此决定是否还要自己做前复权。
    """
    provider = (provider or "auto").lower()

    if provider in ("eastmoney", "auto"):
        try:
            df = fetch_kline_eastmoney(code, start=start, end=end,
                                       adjust=adjust, timeout=timeout)
            if not df.empty:
                df.attrs["_adjust"] = adjust
                df.attrs["_provider"] = "eastmoney"
                return df
            if provider == "eastmoney":
                df.attrs["_adjust"] = adjust
                df.attrs["_provider"] = "eastmoney"
                return df
        except Exception:
            if provider == "eastmoney":
                raise

    if provider in ("sohu", "auto"):
        df = fetch_kline_sohu(code, start=start, end=end, timeout=timeout)
        df.attrs["_adjust"] = "none"      # 搜狐只给原始价
        df.attrs["_provider"] = "sohu"
        return df

    raise ValueError(f"未知 provider: {provider}")
    return pd.DataFrame(columns=[
        "date", "code", "open", "high", "low", "close", "volume", "amount",
        "amplitude", "pct_chg", "turnover"])


def fetch_klines_batch(codes: list[str], start: str = "19900101",
                       end: str = "20991231", adjust: str = "qfq",
                       provider: str = "auto",
                       workers: int | None = None,
                       delay: float | None = None,
                       progress: Callable[[float, str], None] | None = None
                       ) -> tuple[dict[str, pd.DataFrame], list[dict]]:
    """并发批量拉取。

    Returns:
        (成功字典 {code: df}, 失败列表 [{code, error}])

    ★ 单只失败不影响整体 —— 数据源偶尔漏一两只很正常，
      整批 abort 反而让用户白等。
    ★ provider 默认 auto：东财优先，失败自动切搜狐（不复权）。
      两者混用时口径会不一致，所以返回后会按 df.attrs['_adjust'] 归类，
      上层据此决定是否补做前复权。
    """
    w = int(workers or settings.SOURCE_WORKERS)
    d = float(delay if delay is not None else settings.SOURCE_QPS_DELAY)
    codes = [normalize_code(c) for c in codes]
    ok: dict[str, pd.DataFrame] = {}
    fail: list[dict] = []
    total = len(codes)
    if not total:
        return ok, fail

    def _one(c: str):
        if d > 0:
            time.sleep(d)
        return c, fetch_kline(c, start=start, end=end, adjust=adjust,
                              provider=provider)

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, w)) as pool:
        futures = {pool.submit(_one, c): c for c in codes}
        for fut in as_completed(futures):
            c = futures[fut]
            done += 1
            try:
                code, df = fut.result()
                if df.empty:
                    fail.append({"code": code,
                                 "error": "无数据（可能已退市或代码有误）"})
                else:
                    ok[code] = df
            except Exception as exc:
                fail.append({"code": c, "error": f"{type(exc).__name__}: {exc}"})
            if progress and (done % max(1, total // 40) == 0 or done == total):
                progress(done / total, f"已拉取 {done}/{total}（成功 {len(ok)}）")
    return ok, fail


# ============================================================================
# 新浪 / 腾讯：实时快照
# ============================================================================
def fetch_quote_sina(codes: list[str], timeout: float = 10.0) -> list[dict]:
    """实时快照。批量接口一次可查多只（逗号分隔）。"""
    if not codes:
        return []
    full = [normalize_code(c) for c in codes]
    out: list[dict] = []
    # 新浪单次建议不超过 ~80 只
    for i in range(0, len(full), 60):
        chunk = full[i:i + 60]
        q = ",".join(to_sina_code(c) for c in chunk)
        raw = _http_get(f"https://hq.sinajs.cn/list={q}", timeout=timeout,
                        referer="https://finance.sina.com.cn")
        text = raw.decode("gb18030", "ignore")
        for line in text.splitlines():
            if "=" not in line:
                continue
            m = re.match(r'var hq_str_(\w+)="(.*)";?', line.strip())
            if not m:
                continue
            body = m.group(2)
            if not body:
                continue
            f = body.split(",")
            if len(f) < 32:
                continue
            try:
                out.append({
                    "code": normalize_code(m.group(1)[2:]),
                    "name": f[0],
                    "open": float(f[1]),
                    "prev_close": float(f[2]),
                    "price": float(f[3]),
                    "high": float(f[4]),
                    "low": float(f[5]),
                    "volume": float(f[8]),      # 股
                    "amount": float(f[9]),      # 元
                    "date": f[30],
                    "time": f[31],
                    "source": "sina",
                })
            except (ValueError, IndexError):
                continue
    return out


def fetch_quote_tencent(codes: list[str], timeout: float = 10.0) -> list[dict]:
    """实时快照（腾讯字段比新浪全，含换手率、量比、市盈率等）。"""
    if not codes:
        return []
    full = [normalize_code(c) for c in codes]
    out: list[dict] = []
    for i in range(0, len(full), 60):
        chunk = full[i:i + 60]
        q = ",".join(to_tencent_code(c) for c in chunk)
        raw = _http_get(f"https://qt.gtimg.cn/q={q}", timeout=timeout,
                        referer="https://gu.qq.com")
        text = raw.decode("gb18030", "ignore")
        for line in text.splitlines():
            if "=" not in line:
                continue
            m = re.match(r'v_\w+="(.*)";?', line.strip())
            if not m:
                continue
            f = m.group(1).split("~")
            if len(f) < 45:
                continue
            try:
                out.append({
                    "code": normalize_code(f[2]),
                    "name": f[1],
                    "price": float(f[3]),
                    "prev_close": float(f[4]),
                    "open": float(f[5]),
                    "volume": float(f[6]),       # 手
                    # 外盘（主动买）/ 内盘（主动卖），单位手。全天累计，
                    # 两者之和≈成交量。分笔接口一页只有 70 笔，用它算内外盘会严重失真。
                    "outer_vol": float(f[7]) if f[7] else 0.0,
                    "inner_vol": float(f[8]) if f[8] else 0.0,
                    "high": float(f[33]),
                    "low": float(f[34]),
                    "amount": float(f[37]) * 10000 if f[37] else 0.0,  # 万元→元
                    "turnover": float(f[38]) if f[38] else 0.0,
                    "pe": float(f[39]) if f[39] else 0.0,
                    "pb": float(f[46]) if len(f) > 46 and f[46] else 0.0,
                    "market_cap": float(f[45]) * 1e8 if len(f) > 45 and f[45] else 0.0,
                    "date": f[30][:8] if len(f) > 30 else "",
                    "time": f[30][8:14] if len(f) > 30 else "",
                    "source": "tencent",
                })
            except (ValueError, IndexError):
                continue
    return out


def fetch_quote(codes: list[str], provider: str = "tencent") -> list[dict]:
    """统一入口：provider = tencent | sina。"""
    if provider == "sina":
        return fetch_quote_sina(codes)
    return fetch_quote_tencent(codes)


# ============================================================================
# 股票列表（用于"一键导入某板块"之类的场景）
# ============================================================================
def fetch_a_share_list(limit: int = 6000, timeout: float = 25.0) -> pd.DataFrame:
    """拉全市场 A 股快照列表（代码 / 名称 / 现价 / 市值）。

    东财的行情列表接口一次最多约 100 条，这里按页翻。
    主要用途是让用户在前端选择"要导入哪些股票"，而不是让他手输代码。
    """
    rows: list[dict] = []
    page = 1
    while len(rows) < limit:
        url = (
            "https://push2.eastmoney.com/api/qt/clist/get"
            "?pn={}&pz=100&po=1&np=1&fltt=2&invt=2"
            "&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
            "&fields=f12,f14,f2,f3,f20,f21".format(page)
        )
        raw = _http_get(url, timeout=timeout)
        js = json.loads(raw.decode("utf-8", "ignore"))
        data = js.get("data") or {}
        diff = data.get("diff") or []
        if not diff:
            break
        for it in diff:
            num = str(it.get("f12") or "")
            if not re.fullmatch(r"\d{6}", num):
                continue
            full = f"{num}.{infer_suffix(num)}"
            if not is_a_share(full):
                continue
            rows.append({
                "code": full,
                "name": it.get("f14") or "",
                "price": it.get("f2"),
                "pct_chg": it.get("f3"),
                "total_cap": it.get("f20"),
                "float_cap": it.get("f21"),
            })
            if len(rows) >= limit:
                break
        total_pages = int(data.get("total") or 0)
        page += 1
        if page > max(1, total_pages // 100 + 2):
            break
        time.sleep(settings.SOURCE_QPS_DELAY)
    return pd.DataFrame(rows)


# ============================================================================
# 数据源元信息（前端展示用）
# ============================================================================
@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    kind: str          # history | realtime | both
    adjust: tuple[str, ...]
    note: str


PROVIDERS: list[Provider] = [
    Provider("eastmoney", "东方财富", "history", ("qfq", "hfq", "none"),
             "日/周/月 K 线，支持前复权、后复权、不复权。因子与回测的主力数据源。"),
    Provider("tencent", "腾讯财经", "realtime", (),
             "实时快照，字段较全（含换手率、市盈率、市值）。无历史数据。"),
    Provider("sina", "新浪财经", "realtime", (),
             "实时快照，最轻量。无历史数据。"),
]


def provider_info() -> list[dict]:
    return [
        {"id": p.id, "name": p.name, "kind": p.kind,
         "adjust": list(p.adjust), "note": p.note}
        for p in PROVIDERS
    ]