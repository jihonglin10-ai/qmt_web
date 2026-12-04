# -*- coding: utf-8 -*-
"""xtdata 桥：让网站通过 iQuant 官方 SDK 取数，而不是直读 datadir。

## 为什么是独立进程

xtquant 的 C 扩展只提供到 **cp311**（`IPythonApiClient.cp311-win_amd64.pyd`），
而网站跑在 3.13 上，`import xtquant` 会直接 `ModuleNotFoundError`。
所以这里单独起一个 3.11 进程，网站通过 HTTP 找它要数据：

```
网站(3.13) ──HTTP──> 本桥(3.11 + xtquant) ──58610──> iQuant 客户端
```

好处是**网站完全不碰 datadir 文件**，数据由客户端自己的服务提供。

## 前提：客户端必须给出 xtdata 授权

实测当前账号返回：

```
se::IPythonApiClient::getInstrumentDetail ERROR:
    { error: { error: "not authenticated" } }
```

这**不是代码问题**，是客户端侧没给 xtdata 权限（报价登录响应里 `xtdata: ""`，
权限串 `rawPermission` 里也没有 xtdata 位）。需要：

1. 在 iQuant 客户端里开启「xtquant / 开放接口」相关开关；
2. 或让国信开通该账号的 xtdata 权限；
3. 确认客户端保持登录状态（58610 端口在监听）。

开通后用 `python scripts/xtdata_bridge.py --check` 自检。

## 用法

```bash
# 自检（能不能拿到数据）
D:/iq_bridge/venv/Scripts/python.exe scripts/xtdata_bridge.py --check

# 起服务（默认 127.0.0.1:8898）
D:/iq_bridge/venv/Scripts/python.exe scripts/xtdata_bridge.py --port 8898

# 起好之后，把网站的数据源指向它
# .env:  QP_XTDATA_BRIDGE=http://127.0.0.1:8898
```
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# xtquant 位置：优先环境变量，其次 iQuant 默认安装路径
CANDIDATES = [
    Path(r"D:\iq_bridge\libs"),
    Path(r"D:\国信iQuant策略交易平台\bin.x64\Lib\site-packages"),
]


def load_xtdata():
    for p in CANDIDATES:
        if p.is_dir():
            sys.path.insert(0, str(p))
            try:
                from xtquant import xtdata  # noqa: WPS433
                return xtdata
            except Exception:  # noqa: BLE001
                sys.path.pop(0)
                continue
    raise RuntimeError(
        "找不到可用的 xtquant。请确认 xtquant 目录里有与当前 Python 版本\n"
        "匹配的 `IPythonApiClient.cp3XX-win_amd64.pyd`（本项目用 3.11）。"
    )


xtdata = load_xtdata()

PERIODS = {"1m", "5m", "15m", "30m", "1h", "1d", "1w", "1M"}


def _df_to_records(df, limit: int | None = None) -> dict:
    """pandas → JSON 友好结构（index 当时间轴）。"""
    if df is None or len(df) == 0:
        return {"columns": [], "rows": []}
    if limit:
        df = df.tail(limit)
    cols = [str(c) for c in df.columns]
    rows = []
    for idx, r in df.iterrows():
        row = {"dt": str(idx)}
        for c in df.columns:
            v = r[c]
            try:
                v = float(v)
                if v != v:      # NaN
                    v = None
            except (TypeError, ValueError):
                v = str(v)
            row[str(c)] = v
        rows.append(row)
    return {"columns": cols, "rows": rows}


def api_health() -> dict:
    out = {"ok": False, "ts": time.strftime("%H:%M:%S"), "error": ""}
    try:
        d = xtdata.get_instrument_detail("600519.SH")
        if d:
            out.update(ok=True, sample=d.get("InstrumentName") or "600519.SH")
        else:
            out["error"] = ("xtdata 返回空（多为 not authenticated）—— "
                            "需要客户端开启 xtquant 授权，详见文件头说明")
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def api_kline(code: str, period: str, count: int) -> dict:
    if period not in PERIODS:
        raise ValueError(f"period 只能是 {sorted(PERIODS)}")
    data = xtdata.get_market_data_ex(
        ["open", "high", "low", "close", "volume", "amount"],
        [code], period=period, count=max(1, min(count, 5000)),
    )
    df = (data or {}).get(code)
    return {"code": code, "period": period, **_df_to_records(df)}


def api_stocklist(sector: str) -> dict:
    lst = xtdata.get_stock_list_in_sector(sector) or []
    return {"sector": sector, "n": len(lst), "codes": list(lst)[:2000]}


ROUTES = {
    "/health": lambda q: api_health(),
    "/kline": lambda q: api_kline(
        q.get("code", ["600519.SH"])[0],
        q.get("period", ["1d"])[0],
        int(q.get("count", ["100"])[0]),
    ),
    "/stocklist": lambda q: api_stocklist(q.get("sector", ["沪深A股"])[0]),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        fn = ROUTES.get(u.path)
        if fn is None:
            self._send(404, {"error": f"未知路径 {u.path}，可用：{sorted(ROUTES)}"})
            return
        q = parse_qs(u.query)
        t0 = time.time()
        try:
            res = fn(q)
            res["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
            self._send(200, res)
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"{type(exc).__name__}: {exc}",
                             "trace": traceback.format_exc(limit=3)})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[bridge] " + (fmt % args) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="xtdata HTTP 桥")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8898)
    ap.add_argument("--check", action="store_true", help="只自检，不起服务")
    a = ap.parse_args()

    if a.check:
        print(json.dumps(api_health(), ensure_ascii=False, indent=2))
        try:
            r = api_kline("600519.SH", "1d", 5)
            print(f"kline rows = {len(r['rows'])}")
            if r["rows"]:
                print(json.dumps(r["rows"][-1], ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            print("kline 失败：", exc)
        return 0

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"xtdata 桥已启动 http://{a.host}:{a.port}  "
          f"（/health /kline /stocklist）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
