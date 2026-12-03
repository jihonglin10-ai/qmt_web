# -*- coding: utf-8 -*-
"""多市场行情桥接：A股 / 港股 / 美股 / 亚太 / 欧洲 的指数看板 + 个股 K 线。

为什么要有"桥接层"
------------------
同一个指数，不同免费源的代码写法完全不同：
    上证指数  → 腾讯 `sh000001` / 新浪 `s_sh000001` / 东财 `1.000001`
    日经225   → 腾讯（不支持）/ 新浪 `int_nikkei` / 东财 `100.N225`
如果把某一家写死在代码里，等于把可用性绑死在那家的接口上 ——
**换网络、换时段，它就可能整片拿不到**（实测：东财 push2 域在本机会被
直接断连，而腾讯/新浪正常）。

所以这里做两件事：
1. **每个指数声明多个「源→代码」候选**，逐个尝试，谁通用谁；
2. **每个源独立解析**（报文格式完全不同），失败只影响该源，不拖垮整块。

## 数据源开关

`preferred` 指定首选源（tencent / sina / eastmoney / custom）。
首选源拿不到的条目**自动降级**到备选源，并在结果里如实标出实际来源，
不假装是首选源给的。

## 复权口径（这一节很重要）

* **指数没有复权概念** —— 指数点位是加权计算的连续序列，不存在除权除息，
  所以指数 K 线传 `adjust` 会被忽略并标注 `adjust="none(指数无需复权)"`。
* **个股才有复权**：`none` 不复权 / `qfq` 前复权 / `hfq` 后复权。
  实测茅台同日收盘：不复权 1485.00，后复权 10160.55 —— 差 6.8 倍，
  混用两个口径算出来的收益率完全是两回事。
* **成交额 amount 永远是不复权的**（交易所原始值）。任何 `amount/volume`
  与复权价做比值都会失真 —— 这是本项目数据体检里踩过的坑，见 clean.py。

★ custom 源的安全边界：只允许 http/https，超时 8 秒，响应必须是 JSON。
  配置由前端传入（存在浏览器本地），后端不落库、不回传。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from . import datasource

log = logging.getLogger(__name__)

TIMEOUT = 12.0


# ===========================================================================
# 指数清单
# ===========================================================================
# src 里每个 key 是 provider，值是该源使用的代码。
# 一个指数可以只支持部分源 —— 缺的那个源会在轮到时跳过，不算失败。
GROUPS: list[dict] = [
    {
        "id": "cn", "name": "A 股",
        "items": [
            {"key": "sh000001", "name": "上证指数", "short": "上证",
             "src": {"tencent": "sh000001", "sina": "s_sh000001", "eastmoney": "1.000001"}},
            {"key": "sz399001", "name": "深证成指", "short": "深成",
             "src": {"tencent": "sz399001", "sina": "s_sz399001", "eastmoney": "0.399001"}},
            {"key": "sh000300", "name": "沪深300", "short": "沪深300",
             "src": {"tencent": "sh000300", "sina": "s_sh000300", "eastmoney": "1.000300"}},
            {"key": "sh000905", "name": "中证500", "short": "中证500",
             "src": {"tencent": "sh000905", "sina": "s_sh000905", "eastmoney": "1.000905"}},
            {"key": "sh000852", "name": "中证1000", "short": "中证1000",
             "src": {"tencent": "sh000852", "sina": "s_sh000852", "eastmoney": "1.000852"}},
            {"key": "sz399006", "name": "创业板指", "short": "创业板",
             "src": {"tencent": "sz399006", "sina": "s_sz399006", "eastmoney": "0.399006"}},
            {"key": "sh000688", "name": "科创50", "short": "科创50",
             "src": {"tencent": "sh000688", "sina": "s_sh000688", "eastmoney": "1.000688"}},
        ],
    },
    {
        "id": "hk", "name": "港股",
        "items": [
            {"key": "hkHSI", "name": "恒生指数", "short": "恒生",
             "src": {"tencent": "hkHSI", "sina": "int_hangseng", "eastmoney": "100.HSI"}},
            {"key": "hkHSCEI", "name": "国企指数", "short": "国企",
             "src": {"tencent": "hkHSCEI", "eastmoney": "100.HSCEI"}},
            {"key": "hkHSTECH", "name": "恒生科技", "short": "恒科",
             "src": {"tencent": "hkHSTECH", "eastmoney": "100.HSTECH"}},
        ],
    },
    {
        "id": "us", "name": "美股",
        "items": [
            {"key": "usDJI", "name": "道琼斯", "short": "道指",
             "src": {"tencent": "usDJI", "sina": "int_dji", "eastmoney": "100.DJIA"}},
            {"key": "usIXIC", "name": "纳斯达克", "short": "纳指",
             "src": {"tencent": "usIXIC", "sina": "int_nasdaq", "eastmoney": "100.NDX"}},
            {"key": "usINX", "name": "标普500", "short": "标普",
             "src": {"tencent": "usINX", "sina": "int_sp500", "eastmoney": "100.SPX"}},
            {"key": "usVIX", "name": "VIX 恐慌指数", "short": "VIX",
             "src": {"tencent": "usVIX", "eastmoney": "100.VIX"}},
        ],
    },
    {
        "id": "ap", "name": "亚太",
        "items": [
            {"key": "jpN225", "name": "日经225", "short": "日经",
             "src": {"sina": "int_nikkei", "eastmoney": "100.N225"}},
        ],
    },
    {
        "id": "eu", "name": "欧洲",
        "items": [
            {"key": "ukFTSE", "name": "英国富时100", "short": "富时",
             "src": {"sina": "int_ftse", "eastmoney": "100.FTSE"}},
        ],
    },
]

#: 源的中文名，前端显示用
PROVIDER_LABELS = {
    "tencent": "腾讯行情",
    "sina": "新浪财经",
    "eastmoney": "东方财富",
    "custom": "自定义接口",
}

#: 降级顺序：漏了 preferred 时按这个次序尝试
FALLBACK_ORDER = ["tencent", "sina", "eastmoney"]

_HEALTH: dict[str, dict] = {}
_HEALTH_LOCK = threading.Lock()
HEALTH_TTL = 60.0


def catalog() -> dict:
    """给前端渲染用：分组 + 条目 + 支持的源。"""
    return {
        "groups": GROUPS,
        "providers": [{"id": k, "label": v} for k, v in PROVIDER_LABELS.items()],
        "fallback_order": FALLBACK_ORDER,
    }


# ===========================================================================
# 各源解析
# ===========================================================================
_RE_TX = re.compile(r'v_([A-Za-z0-9_]+)="([^"]*)"')
_RE_SINA = re.compile(r'hq_str_([a-z0-9_]+)="([^"]*)"')


def _f(v: Any) -> float | None:
    try:
        x = float(v)
        return x
    except (TypeError, ValueError):
        return None


def _parse_tencent(txt: str, code_map: dict[str, str]) -> dict[str, dict]:
    """腾讯：`v_sh000001="1~上证指数~000001~3664.02~...~-0.10~..."`

    关键字段（不同市场字段数不同，但前 33 位布局一致）：
        f[1]=名称  f[3]=最新价  f[31]=涨跌额  f[32]=涨跌幅%
    """
    out: dict[str, dict] = {}
    for m in _RE_TX.finditer(txt):
        code, body = m.group(1), m.group(2)
        f = body.split("~")
        if len(f) < 33:
            continue
        price = _f(f[3])
        pct = _f(f[32])
        if price is None or price <= 0:
            continue
        out[code] = {
            "name": f[1] or code_map.get(code, code),
            "price": price,
            "chg": _f(f[31]),
            "chg_pct": pct,
            "ts": f[30] if len(f) > 30 else "",
        }
    return out


def _parse_sina(txt: str, code_map: dict[str, str]) -> dict[str, dict]:
    """新浪：两种格式

    A股简版 `s_sh000001`  → 名称,现价,涨跌额,涨跌幅%,成交量(手),成交额(万)
    国际   `int_nikkei`   → 名称,现价,涨跌额,涨跌幅%
    """
    out: dict[str, dict] = {}
    for m in _RE_SINA.finditer(txt):
        code, body = m.group(1), m.group(2)
        f = body.split(",")
        if len(f) < 4 or not f[0]:
            continue
        price = _f(f[1])
        if price is None or price <= 0:
            continue
        out[code] = {
            "name": f[0],
            "price": price,
            "chg": _f(f[2]),
            "chg_pct": _f(f[3]),
            "ts": "",
        }
    return out


def _parse_eastmoney(js: dict) -> dict[str, dict]:
    """东财 ulist.np：diff 里 f2=最新价 f3=涨跌幅 f12=代码 f14=名称。"""
    out: dict[str, dict] = {}
    for it in ((js.get("data") or {}).get("diff") or []):
        code = it.get("f12")
        price = _f(it.get("f2"))
        if not code or price is None or price <= 0:
            continue
        out[str(code)] = {
            "name": it.get("f14") or str(code),
            "price": price,
            "chg": _f(it.get("f4")),
            "chg_pct": _f(it.get("f3")),
            "ts": "",
        }
    return out


# ===========================================================================
# 取数
# ===========================================================================
def _fetch_tencent(codes: list[str], code_map: dict[str, str]) -> dict[str, dict]:
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    raw = datasource._http_get(url, timeout=TIMEOUT, referer="https://gu.qq.com/")
    return _parse_tencent(raw.decode("gbk", "ignore"), code_map)


def _fetch_sina(codes: list[str], code_map: dict[str, str]) -> dict[str, dict]:
    url = "https://hq.sinajs.cn/list=" + ",".join(codes)
    raw = datasource._http_get(url, timeout=TIMEOUT,
                              referer="https://finance.sina.com.cn/")
    return _parse_sina(raw.decode("gbk", "ignore"), code_map)


def _fetch_eastmoney(codes: list[str], code_map: dict[str, str]) -> dict[str, dict]:
    # 东财用 secid 作为 key，回填时按 secid 反查
    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
           "&fields=f2,f3,f4,f12,f13,f14&secids=" + ",".join(codes))
    raw = datasource._http_get(url, timeout=TIMEOUT,
                              referer="https://quote.eastmoney.com/")
    js = json.loads(raw.decode("utf-8", "ignore"))
    parsed = _parse_eastmoney(js)
    # secid 形如 1.000001；返回的 f12 只有 000001，这里靠 code_map 反查
    out: dict[str, dict] = {}
    for secid in codes:
        short = secid.split(".")[-1]
        if short in parsed:
            out[secid] = parsed[short]
    return out


def _fetch_custom(codes: list[str], code_map: dict[str, str],
                  cfg: dict) -> dict[str, dict]:
    """用户自填接口。

    配置（前端保存并随请求传入）：
        {
          "url": "https://my-api/quotes",     # 会把 codes 拼成 query 参数
          "list_path": "data",                # 列表在 JSON 里的路径，空=根
          "map": {"code": "symbol", "name": "name",
                  "price": "last", "chg_pct": "pct", "chg": "chg"}
        }
    """
    url = str(cfg.get("url") or "").strip()
    if not url:
        raise ValueError("自定义源未填写接口地址")
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise ValueError(f"自定义源只支持 http/https，收到 {u.scheme or '(空)'}")

    sep = "&" if u.query else "?"
    full = f"{url}{sep}codes={urllib.parse.quote(','.join(codes))}"
    req = urllib.request.Request(full, headers={
        "User-Agent": "QuantPulse/1.3",
        "Accept": "application/json",
        **(cfg.get("headers") or {}),
    })
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        body = json.loads(resp.read().decode("utf-8", "ignore"))

    rows = body
    for part in str(cfg.get("list_path") or "").split("."):
        if not part:
            continue
        if isinstance(rows, dict):
            rows = rows.get(part)
        else:
            rows = None
            break
    if not isinstance(rows, list):
        raise ValueError("自定义源返回里找不到列表（检查 list_path）")

    m = cfg.get("map") or {}
    out: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get(m.get("code") or "code") or "")
        price = _f(r.get(m.get("price") or "price"))
        if not code or price is None or price <= 0:
            continue
        out[code] = {
            "name": str(r.get(m.get("name") or "name") or code_map.get(code, code)),
            "price": price,
            "chg": _f(r.get(m.get("chg") or "chg")),
            "chg_pct": _f(r.get(m.get("chg_pct") or "chg_pct")),
            "ts": "",
        }
    return out


_FETCHERS = {
    "tencent": _fetch_tencent,
    "sina": _fetch_sina,
    "eastmoney": _fetch_eastmoney,
}


# ===========================================================================
# 快照
# ===========================================================================
def snapshot(preferred: str = "tencent", custom: dict | None = None,
             groups: list[str] | None = None) -> dict:
    """拉取指数快照。

    Args:
        preferred: 首选源（tencent / sina / eastmoney / custom）
        custom: 自定义源配置，preferred=="custom" 时必填
        groups: 只要这些分组（None = 全部）

    Returns:
        {
          "groups": [{id,name,items:[{key,name,short,price,chg,chg_pct,source,ok}]}],
          "summary": {ok, fail, providers:{src:{ok,fail,error}}},
          "ts": "..."
        }
    """
    want = set(groups) if groups else None
    selected: list[tuple[dict, dict]] = []      # (group, item)
    for g in GROUPS:
        if want and g["id"] not in want:
            continue
        for it in g["items"]:
            selected.append((g, it))

    # 每个源要请求的代码；code→item 反查
    plan: dict[str, dict[str, dict]] = {}
    for _, it in selected:
        for prov, code in (it.get("src") or {}).items():
            plan.setdefault(prov, {})[code] = it

    # 首选源先跑，其余在后（用于补漏）
    order = [preferred] + [p for p in FALLBACK_ORDER if p != preferred]
    if preferred == "custom":
        order = ["custom"] + FALLBACK_ORDER

    got: dict[str, dict] = {}       # item.key -> data(+source)
    prov_stat: dict[str, dict] = {}

    for prov in order:
        if prov == "custom":
            if preferred != "custom" or not plan.get("custom"):
                continue
            codes = list(plan["custom"])
            try:
                res = _fetch_custom(codes, {}, custom or {})
                prov_stat["custom"] = {"ok": 0, "fail": 0, "error": ""}
            except Exception as exc:  # noqa: BLE001
                prov_stat["custom"] = {"ok": 0, "fail": len(codes),
                                       "error": f"{type(exc).__name__}: {exc}"[:160]}
                continue
            for code in codes:
                it = plan["custom"][code]
                if it["key"] in got:
                    continue
                hit = res.get(code) or res.get(it.get("key"))
                if hit:
                    got[it["key"]] = {**hit, "source": "custom"}
                    prov_stat["custom"]["ok"] += 1
                else:
                    prov_stat["custom"]["fail"] += 1
            continue

        codes_map = plan.get(prov)
        if not codes_map:
            continue
        codes = list(codes_map)
        fetcher = _FETCHERS.get(prov)
        if not fetcher:
            continue
        try:
            res = fetcher(codes, {c: codes_map[c]["name"] for c in codes})
            st = {"ok": 0, "fail": 0, "error": ""}
        except Exception as exc:  # noqa: BLE001 —— 单源失败不影响其他源
            log.info("行情源 %s 失败: %s", prov, exc)
            prov_stat[prov] = {"ok": 0, "fail": len(codes),
                               "error": f"{type(exc).__name__}: {exc}"[:160]}
            _mark_health(prov, False, str(exc))
            continue

        for code in codes:
            it = codes_map[code]
            if it["key"] in got:
                st["ok"] += 1
                continue
            hit = res.get(code)
            if hit:
                got[it["key"]] = {**hit, "source": prov}
                st["ok"] += 1
            else:
                st["fail"] += 1
        prov_stat[prov] = st
        _mark_health(prov, st["ok"] > 0, st["error"])

    # 组装输出
    out_groups = []
    n_ok = n_fail = 0
    for g in GROUPS:
        if want and g["id"] not in want:
            continue
        items = []
        for it in g["items"]:
            d = got.get(it["key"])
            if d:
                n_ok += 1
                items.append({
                    "key": it["key"], "name": it["name"], "short": it["short"],
                    "price": d["price"], "chg": d.get("chg"),
                    "chg_pct": d.get("chg_pct"), "source": d.get("source"),
                    "ok": True,
                })
            else:
                n_fail += 1
                items.append({
                    "key": it["key"], "name": it["name"], "short": it["short"],
                    "price": None, "chg": None, "chg_pct": None,
                    "source": None, "ok": False,
                })
        out_groups.append({"id": g["id"], "name": g["name"], "items": items})

    return {
        "groups": out_groups,
        "summary": {"ok": n_ok, "fail": n_fail, "providers": prov_stat},
        "preferred": preferred,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _mark_health(prov: str, ok: bool, err: str = "") -> None:
    with _HEALTH_LOCK:
        _HEALTH[prov] = {"ok": ok, "error": err[:160], "at": time.time()}


def health() -> dict:
    """各源最近一次调用结果。前端用来提示"这个源在你这儿不通"。"""
    with _HEALTH_LOCK:
        return {p: dict(v) for p, v in _HEALTH.items()}


# ===========================================================================
# 指数 / 个股 K 线
# ===========================================================================
def is_index_code(code: str) -> bool:
    """是否指数。**只按市场前缀判断，不看纯数字**。

    ★ 这里踩过坑：早先用 `^(000|399)\\d{3}$` 匹配纯数字，结果把
      `sz000001`（平安银行，个股）判成了指数，复权被强制忽略、
      还提示"指数无需复权" —— 用户查个股却看到不复权数据。
      A 股指数只在 `sh000xxx` / `sz399xxx` 这两个命名空间里，
      深市 `000xxx` 是个股，必须靠**市场前缀**区分，不能靠数字本身。
    """
    c = str(code).strip().lower()
    if c.startswith("sh000") or c.startswith("sz399"):
        return True
    if c.startswith(("int_", "hk", "us", "jp")):
        return True
    return False


def kline(code: str, days: int = 240, adjust: str = "none",
          provider: str = "tencent") -> dict:
    """日 K 线。

    Args:
        code: 指数或个股代码，接受 `sh000001` / `600519` / `600519.SH` 等写法
        days: 取最近多少根
        adjust: none / qfq / hfq。**指数会忽略该参数**并如实标注
        provider: tencent（默认）/ eastmoney

    Returns:
        {code, bars, source, adjust, adjust_note, is_index}

    Raises:
        RuntimeError: 所有源都取不到
    """
    raw = str(code).strip()
    symbol = _to_symbol(raw)
    idx = is_index_code(symbol)
    adj = "none" if idx else (adjust if adjust in ("none", "qfq", "hfq") else "none")

    errors: list[str] = []
    order = [provider] + [p for p in ("tencent", "eastmoney") if p != provider]

    for prov in order:
        try:
            if prov == "tencent":
                bars = _kline_tencent(symbol, days, adj)
            elif prov == "eastmoney":
                bars = _kline_eastmoney(symbol, days, adj)
            else:
                continue
            if bars:
                note = ("指数点位不含除权除息，adjust 参数已忽略"
                        if idx else f"复权方式：{ {'none':'不复权','qfq':'前复权','hfq':'后复权'}[adj] }")
                return {"code": symbol, "bars": bars, "source": prov,
                        "adjust": "none" if idx else adj, "adjust_note": note,
                        "is_index": idx}
            errors.append(f"{prov}: 返回空")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{prov}: {type(exc).__name__}: {exc}"[:120])

    raise RuntimeError("取 K 线失败 —— " + "；".join(errors or ["无可用源"]))


def _to_symbol(code: str) -> str:
    """归一成行情源认的写法。

    `600519.SH` → `sh600519`；`sh000001` 原样；`hkHSI`/`usDJI` 原样。
    """
    c = str(code).strip()
    low = c.lower()
    if re.match(r"^(sh|sz|hk|us|int_|jp)", low):
        return c
    m = re.match(r"^(\d{6})\.(SH|SZ|BJ)$", c, re.I)
    if m:
        num, mk = m.group(1), m.group(2).upper()
        prefix = "sh" if mk == "SH" else "sz"
        return f"{prefix}{num}"
    if re.match(r"^\d{6}$", c):
        # 6 开头沪市，0/3 开头深市
        return ("sh" if c[0] == "6" else "sz") + c
    return c


def _kline_tencent(symbol: str, days: int, adjust: str) -> list[dict]:
    """腾讯日线。param = code,day,start,end,count,fq（fq 空=不复权）"""
    fq = "" if adjust == "none" else adjust
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
           f"param={symbol},day,,,{int(days)},{fq}")
    raw = datasource._http_get(url, timeout=TIMEOUT, referer="https://gu.qq.com/")
    js = json.loads(raw.decode("utf-8", "ignore"))
    data = js.get("data") or {}
    node = data.get(symbol) or (list(data.values())[0] if data else {})
    arr = node.get("day") or node.get("qfqday") or node.get("hfqday") or []
    out = []
    for row in arr:
        if len(row) < 6:
            continue
        out.append({
            "date": str(row[0])[:10],
            "open": _f(row[1]), "close": _f(row[2]),
            "high": _f(row[3]), "low": _f(row[4]),
            "volume": _f(row[5]),
        })
    return out


def _kline_eastmoney(symbol: str, days: int, adjust: str) -> list[dict]:
    secid = _to_secid(symbol)
    fqt = {"none": 0, "qfq": 1, "hfq": 2}[adjust]
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
           f"?secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56"
           f"&klt=101&fqt={fqt}&lmt={int(days)}&end=20500101")
    raw = datasource._http_get(url, timeout=TIMEOUT,
                              referer="https://quote.eastmoney.com/")
    js = json.loads(raw.decode("utf-8", "ignore"))
    lines = ((js.get("data") or {}).get("klines") or [])
    out = []
    for ln in lines:
        f = str(ln).split(",")
        if len(f) < 6:
            continue
        out.append({
            "date": f[0][:10], "open": _f(f[1]), "close": _f(f[2]),
            "high": _f(f[3]), "low": _f(f[4]), "volume": _f(f[5]),
        })
    return out


def _to_secid(symbol: str) -> str:
    """腾讯风格 → 东财 secid。"""
    s = symbol
    if re.match(r"^sh\d", s):
        return "1." + s[2:]
    if re.match(r"^sz\d", s):
        return "0." + s[2:]
    if s.startswith("hk"):
        return "100." + s[2:]
    if s.startswith("us"):
        return "100." + s[2:]
    if re.match(r"^\d{6}$", s):
        return ("1." if s[0] == "6" else "0.") + s
    return s


# ===========================================================================
# 复权口径说明（给前端展示，避免用户搞混）
# ===========================================================================
ADJUST_DOC = {
    "none": {
        "label": "不复权",
        "desc": "交易所原始价格。除权日会出现价格跳空（比如 10 送 10 后价格腰斩），"
                "用它算收益率会把分红送转当成暴跌。",
    },
    "qfq": {
        "label": "前复权",
        "desc": "以最新价为基准向前调整历史价格，**看图最直观**，"
                "当前价与真实盘口一致。回测/因子计算默认用它（本项目数据集即前复权）。",
    },
    "hfq": {
        "label": "后复权",
        "desc": "以上市首日为基准向后调整，**算长期收益率最准**（不会被最新价锚定）。"
                "缺点是价格数值与盘口对不上，不适合看报价。",
    },
}

ADJUST_WARNING = (
    "同一只股票，不复权与后复权的收盘价可能差好几倍"
    "（实测某票同日 1485.00 vs 10160.55）。"
    "混用两个口径算出来的收益率完全是两回事 —— 回测、因子、行情图必须统一。"
    "另外：成交额 amount 永远是交易所原始的不复权值，"
    "不要拿它与复权价做比值。"
)
