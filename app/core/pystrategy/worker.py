# -*- coding: utf-8 -*-
"""策略执行子进程入口。

## 为什么不在主进程里 exec

用户策略是**任意 Python 代码**。一个 `while True:` 就能把整个 Web 服务拖死，
一次 `sys.exit()` 就能让所有用户断连。所以策略一律在独立子进程里跑：

    主进程 ──写 job.json──> 子进程（加载数据 + 回放 + 执行策略）──写 result.json──> 主进程

超时由主进程 `Popen.kill()` 兜底，子进程崩了也只影响自己。

## 编码

iQuant 策略通常是 GBK（`#coding:gbk`），工作区里可能是 UTF-8。
这里先按文件声明读，读不出再依次试 utf-8 / gb18030，避免"打开就是乱码"。
"""
from __future__ import annotations

import io
import json
import re
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _read_code(path: Path) -> str:
    """按声明编码读策略文件，失败再试 utf-8 / gb18030。"""
    raw = path.read_bytes()
    # 首两行找 coding 声明
    head = raw[:200].decode("ascii", "ignore")
    m = re.search(r"coding[:=]\s*([-\w.]+)", head)
    order = []
    if m:
        order.append(m.group(1))
    order += ["utf-8", "gb18030"]
    for enc in order:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _metrics(nav: list[dict], deals: list[dict], capital: float,
             n_days: int) -> dict:
    """口径与日线回测保持一致：几何年化、同费用模型。"""
    if len(nav) < 2:
        return {"days": n_days, "total_return": 0.0, "annual_return": None,
                "sharpe": None, "max_drawdown": 0.0}
    import numpy as np
    import pandas as pd

    s = pd.Series([r["nav"] for r in nav], dtype="float64")
    total = float(s.iloc[-1] / s.iloc[0] - 1)
    ret = s.pct_change().dropna()
    dd = s / s.cummax() - 1.0
    vol = float(ret.std(ddof=1) * np.sqrt(244)) if len(ret) > 1 else 0.0
    sharpe = None
    if len(ret) > 20 and vol > 0:
        sharpe = float((ret.mean() * 244) / vol)

    annual = None
    if n_days >= 60:
        years = n_days / 244.0
        annual = float((1 + total) ** (1 / years) - 1) if years > 0 else None

    # 逐笔盈亏直接用卖出时算好的实现盈亏（按加权持仓成本）
    sells = [d for d in deals if d["side"] == "sell"]
    wins = [d for d in sells if (d.get("pnl") or 0) > 0]
    pnls = [d["pnl_pct"] for d in sells if d.get("pnl_pct") is not None]

    return {
        "days": n_days,
        "total_return": round(total, 4),
        "annual_return": round(annual, 4) if annual is not None else None,
        "max_drawdown": round(float(dd.min()), 4),
        "volatility": round(vol, 4),
        "sharpe": round(sharpe, 3) if sharpe is not None else None,
        "n_deals": len(deals),
        "n_sells": len(sells),
        "win_rate": round(len(wins) / len(sells), 4) if sells else None,
        "avg_pnl_pct": round(float(np.mean(pnls)), 4) if pnls else None,
        "total_pnl": round(float(sum(d.get("pnl") or 0 for d in sells)), 2),
        "final_nav": round(float(s.iloc[-1]), 2),
    }


def main(job_path: str) -> int:
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    out_path = Path(job["out"])

    def dump(obj: dict) -> None:
        out_path.write_text(json.dumps(obj, ensure_ascii=False, default=str),
                            encoding="utf-8")

    t0 = time.time()
    try:
        from app.core import dataset
        from app.core.pystrategy.iquant_api import (BacktestEngine, ContextInfo,
                                                    SimAccount, make_globals)

        panel = dataset.load_panel(job["dataset_id"])
        eng = BacktestEngine(
            panel,
            capital=float(job.get("capital") or 100_000),
            fee_bps=float(job.get("fee_bps") or 2.5),
            stamp_bps=float(job.get("stamp_bps") or 5.0),
            slip_bps=float(job.get("slip_bps") or 5.0),
            start=job.get("start") or None,
            end=job.get("end") or None,
            codes=job.get("codes") or None,
        )
        if not eng.dates:
            dump({"ok": False, "error": "数据集在指定区间内没有可用交易日"})
            return 0

        ctx = ContextInfo(eng)
        ctx.capital = eng.capital

        src = _read_code(Path(job["code_path"]))
        g = make_globals(eng, ctx)
        g["__name__"] = "qp_strategy"
        g["__file__"] = job["code_path"]

        try:
            exec(compile(src, job["code_path"], "exec", dont_inherit=True), g)
        except Exception as exc:  # noqa: BLE001
            dump({"ok": False, "stage": "compile",
                  "error": f"策略代码执行失败：{type(exc).__name__}: {exc}",
                  "trace": traceback.format_exc(limit=6)})
            return 0

        handlebar = g.get("handlebar")
        if not callable(handlebar):
            dump({"ok": False, "stage": "compile",
                  "error": "策略里没有找到 handlebar(ContextInfo) 函数 —— "
                           "iQuant 策略必须有这个入口"})
            return 0

        init = g.get("init")
        if callable(init):
            try:
                init(ctx)
            except Exception as exc:  # noqa: BLE001
                dump({"ok": False, "stage": "init",
                      "error": f"init() 抛异常：{type(exc).__name__}: {exc}",
                      "trace": traceback.format_exc(limit=6)})
                return 0

        after_init = g.get("after_init")
        if callable(after_init):
            try:
                after_init(ctx)
            except Exception:  # noqa: BLE001 —— after_init 失败不该中断回测
                pass

        eng.run(ctx, lambda c: handlebar(c))

        n_days = len(eng.dates)
        m = _metrics(eng.nav_rows, eng.acc.deals, eng.capital, n_days)
        dump({
            "ok": True,
            "metrics": m,
            "nav": eng.nav_rows,
            "deals": eng.acc.deals,
            "rejects": eng.acc.rejects[:200],
            "n_orders": len(eng.acc.orders),
            "window": {"start": eng.dates[0], "end": eng.dates[-1],
                       "days": n_days, "codes": len(eng.codes)},
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "universe": ctx.get_universe()[:50],
        })
        return 0
    except Exception as exc:  # noqa: BLE001
        try:
            dump({"ok": False, "stage": "runtime",
                  "error": f"{type(exc).__name__}: {exc}",
                  "trace": traceback.format_exc(limit=8)})
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
