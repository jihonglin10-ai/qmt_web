# -*- coding: utf-8 -*-
"""Python 策略：在隔离子进程里跑用户代码。

模块边界
--------
| 文件 | 职责 |
|---|---|
| `iquant_api.py` | iQuant 兼容层（ContextInfo / order_shares / passorder） |
| `worker.py` | 子进程入口：加载数据 → 回放 → 执行策略 → 写结果 |
| `sandbox.py` | 主进程侧：落临时文件、起进程、超时 kill、读结果 |

安全边界（本机自用定位，如实说明）
----------------------------------
- ✅ 死循环：子进程超时后被 `kill()`，Web 服务不受影响
- ✅ `sys.exit()` / `os._exit()`：只终止子进程
- ✅ 内存爆炸：子进程独立，被杀后释放
- ❌ **不限制文件系统和网络访问**。策略代码能读写你的磁盘、能发网络请求。
  这是刻意的取舍：真沙箱要容器或 seccomp，本机单用户场景下成本远大于收益。
  **不要运行来源不明的策略代码。**
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]
TMP_DIR = ROOT / "storage" / "pystrategy_tmp"


class StrategyTimeout(RuntimeError):
    pass


def run_strategy(code: str, dataset_id: str, *,
                 capital: float = 100_000,
                 start: str | None = None, end: str | None = None,
                 codes: list[str] | None = None,
                 fee_bps: float = 2.5, stamp_bps: float = 5.0,
                 slip_bps: float = 5.0,
                 timeout: int = 300) -> dict:
    """跑一次 Python 策略回测。

    Args:
        code: 策略源码（不是路径 —— 路径由本函数落到临时文件）。
        dataset_id: 用哪个数据集。
        timeout: 子进程硬超时（秒）。超时即 kill，不会留下僵尸。

    Returns:
        结果字典，含 `ok` / `metrics` / `nav` / `deals` / `rejects`。
    """
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:10]
    code_path = TMP_DIR / f"strat_{tag}.py"
    job_path = TMP_DIR / f"job_{tag}.json"
    out_path = TMP_DIR / f"res_{tag}.json"

    # 统一写成 UTF-8，worker 会按声明/探测解码
    code_path.write_text(code, encoding="utf-8")
    job = {
        "code_path": str(code_path),
        "dataset_id": dataset_id,
        "out": str(out_path),
        "capital": capital, "start": start, "end": end, "codes": codes,
        "fee_bps": fee_bps, "stamp_bps": stamp_bps, "slip_bps": slip_bps,
    }
    job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")

    t0 = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "app.core.pystrategy.worker", str(job_path)],
            cwd=str(ROOT), capture_output=True, timeout=timeout,
            env=_child_env(),
        )
    except subprocess.TimeoutExpired:
        raise StrategyTimeout(
            f"策略运行超过 {timeout} 秒被强制终止。常见原因："
            f"handlebar 里写了死循环，或每根 bar 都在拉外部数据。"
        ) from None
    finally:
        elapsed = time.time() - t0

    if not out_path.exists():
        # 子进程没写出结果 —— 把它的 stderr 带出来，比"未知错误"有用得多
        err = (proc.stderr or b"").decode("utf-8", "replace")[-1500:]
        _cleanup(code_path, job_path)
        raise RuntimeError(
            f"策略进程异常退出（code={proc.returncode}），没有产出结果。\n"
            f"{err or '（无 stderr 输出）'}"
        )

    try:
        res = json.loads(out_path.read_text(encoding="utf-8"))
    finally:
        _cleanup(code_path, job_path, out_path)

    res.setdefault("elapsed_ms", round(elapsed * 1000, 1))
    # 子进程里的 print 也会被捕获，附在结果里方便用户调试
    so = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if so:
        res["stdout"] = so[-4000:]
    return res


def _child_env() -> dict:
    """子进程环境：确保能 import 本项目的包，且编码稳定。"""
    import os
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _cleanup(*paths: Path) -> None:
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass


# ===========================================================================
# 模板：给前端"新建策略"用的骨架，也让用户知道该写什么
# ===========================================================================
TEMPLATE = '''# -*- coding: utf-8 -*-
"""双均线示例：5 日上穿 20 日买入，下穿卖出。

iQuant 写法，可直接粘回国信平台（那边把 'sim' 换成你的资金账号）。
"""

FAST, SLOW = 5, 20
MAX_HOLD = 0.2        # 单票目标仓位（占净值比例，0.2 = 20%）


def init(ContextInfo):
    """只跑一次。设置股票池。"""
    ContextInfo.set_universe(['600519.SH', '000001.SZ', '600000.SH'])


def handlebar(ContextInfo):
    """每根 bar 调用一次。"""
    if not ContextInfo.is_last_bar():
        return                    # 历史 bar 只用来预热

    for code in ContextInfo.get_universe():
        px = ContextInfo.get_history_data(SLOW + 1, '1d', 'close').get(code)
        if not px or len(px) < SLOW + 1:
            continue
        if any(v != v for v in px[-SLOW:]):      # NaN 跳过
            continue

        fast = sum(px[-FAST:]) / FAST
        slow = sum(px[-SLOW:]) / SLOW
        fast_prev = sum(px[-FAST - 1:-1]) / FAST
        slow_prev = sum(px[-SLOW - 1:-1]) / SLOW

        # 先取持仓，再决定买卖
        held = 0
        for p in get_trade_detail_data('sim', 'stock', 'position'):
            if f"{p.m_strInstrumentID}.{p.m_strExchangeID}" == code:
                held = p.m_nVolume

        if fast > slow and fast_prev <= slow_prev and held == 0:
            order_target_percent(code, MAX_HOLD, ContextInfo, 'sim')
        elif fast < slow and fast_prev >= slow_prev and held > 0:
            order_shares(code, -held, 'LATEST', 0, ContextInfo, 'sim')
'''
