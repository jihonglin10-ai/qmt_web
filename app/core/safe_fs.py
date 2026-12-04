# -*- coding: utf-8 -*-
"""datadir 安全访问层：只读、限速、重试、可整体关闭。

## 为什么要这一层

网站和国信 iQuant 客户端**同时读写同一个 `datadir`**。
虽然我们全程只读（`rb`），但 Windows 上仍有两类真实冲突：

1. **iQuant 正以独占方式写某个 `.DAT` 时，我们的读会失败**
   （`PermissionError: [Errno 13]`）。裸 `read_bytes()` 会直接把异常
   扔到 API 层，页面上表现为"数据读不出来"，看起来像网站坏了。
2. **大批量读取会和 iQuant 抢磁盘 IO**。导入 5000 只票时如果全速读，
   iQuant 的补数据 / 下单一并变慢 —— 用户会感觉"开了网站平台就卡"。

所以所有对 `datadir` 的读取都必须经过这里，而不是各自 `Path.read_bytes()`。

## 三道保护

| 保护 | 作用 |
|---|---|
| 只读 + 重试 | 撞上 iQuant 正在写 → 退避后重读，不让一次瞬时冲突变成报错 |
| 并发上限 + 最小间隔 | 给 iQuant 的 IO 让路，慢一点但不会拖死平台 |
| `DATADIR_ACCESS=off` | 一刀切禁读。已导入的数据集仍可正常回测，只是不再碰磁盘 |

## 和「隔离」的关系

这一层是**运行期隔离**：把"网站碰 datadir"限制成可控、可观测、可关闭。
真正的**物理隔离**是把数据一次性导入数据集（`storage/` 下的副本），
之后回测只读副本。两者叠加才完整：

* 导入阶段：受限直读（本模块限速）
* 回测阶段：只读 `storage/`，完全不碰 `datadir`

`GET /api/health` 里的 `datadir_access` 字段会如实报出当前模式与计数。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from ..config import settings

log = logging.getLogger(__name__)


class DatadirDisabled(RuntimeError):
    """`DATADIR_ACCESS=off` 时对 datadir 的任何读取都会抛这个。

    上层应把它翻译成「请先导入数据集，或把 DATADIR_ACCESS 改回 on」，
    而不是当成程序错误。
    """


# ---------------------------------------------------------------- 统计
_STATS_LOCK = threading.Lock()
_STATS = {
    "reads": 0,          # 成功读取次数
    "bytes": 0,          # 累计读取字节
    "retries": 0,        # 重试次数（撞上占用）
    "failures": 0,       # 最终失败次数
    "blocked": 0,        # 被开关拦下的次数
    "wait_ms": 0.0,      # 累计为了限速而等待的时间
}

# 最多同时 2 个读，避免把 iQuant 的 IO 挤掉
_SEM = threading.BoundedSemaphore(2)

# 上一次读取结束的时间点，用于最小间隔限速
_LAST_DONE = 0.0
_LAST_LOCK = threading.Lock()


def _bump(key: str, n: float = 1) -> None:
    with _STATS_LOCK:
        _STATS[key] = _STATS.get(key, 0) + n


def stats() -> dict:
    """当前访问统计（给 /api/health 用）。"""
    with _STATS_LOCK:
        snap = dict(_STATS)
    return {
        **snap,
        "access": access_mode(),
        "min_interval_ms": float(getattr(settings, "DATADIR_MIN_INTERVAL_MS", 0) or 0),
        "max_concurrency": 2,
    }


def access_mode() -> str:
    """当前模式：`on` / `off`。"""
    return str(getattr(settings, "DATADIR_ACCESS", "on") or "on").strip().lower()


def enabled() -> bool:
    return access_mode() != "off"


def _throttle() -> None:
    """最小间隔限速：两次读取之间至少间隔 N 毫秒。"""
    global _LAST_DONE
    gap = float(getattr(settings, "DATADIR_MIN_INTERVAL_MS", 0) or 0) / 1000.0
    if gap <= 0:
        return
    with _LAST_LOCK:
        now = time.monotonic()
        wait = _LAST_DONE + gap - now
        if wait > 0:
            time.sleep(wait)
            _bump("wait_ms", wait * 1000)
        _LAST_DONE = time.monotonic()


def read_bytes(path, retries: int = 3) -> bytes:
    """只读一个数据文件，带限速与重试。

    Args:
        path: 文件路径（str / Path）。
        retries: 撞上占用时的重试次数（默认 3）。

    Raises:
        DatadirDisabled: 开关为 off。
        OSError: 重试耗尽仍失败（原始异常保留，便于定位）。
    """
    if not enabled():
        _bump("blocked")
        raise DatadirDisabled(
            "已关闭对 iQuant datadir 的直读（DATADIR_ACCESS=off）。"
            "请先在「数据仓库」导入数据集，或把该开关改回 on。"
        )

    p = Path(path)
    last_exc: OSError | None = None
    # 退避间隔：60 / 180 / 420 ms。iQuant 写单个 .DAT 通常是毫秒级，
    # 这个量级足够躲过瞬时独占，又不会让一次请求等太久。
    delays = [0.06, 0.18, 0.42]

    for attempt in range(max(1, retries)):
        _throttle()
        acquired = _SEM.acquire(timeout=10)
        if not acquired:
            last_exc = OSError("等待 datadir 读取名额超时（并发上限 2）")
            _bump("failures")
            raise last_exc
        try:
            raw = p.read_bytes()
            _bump("reads")
            _bump("bytes", len(raw))
            return raw
        except (PermissionError, OSError) as exc:
            last_exc = exc
            if attempt < retries - 1:
                _bump("retries")
                time.sleep(delays[min(attempt, len(delays) - 1)])
        finally:
            _SEM.release()

    _bump("failures")
    log.warning("datadir 读取失败 %s（重试 %d 次）：%s", p, retries - 1, last_exc)
    raise last_exc  # type: ignore[misc]


def count_blocked() -> None:
    """显式记一次「因开关关闭而拒绝服务」。

    有些调用点（如 `minute_meta`）在开关关闭时会提前返回、根本不进
    `read_bytes`，但用户看到的确实是一次"被拦住"的请求 ——
    不记的话「被拦截」永远是 0，界面上会显示得像没生效。
    """
    _bump("blocked")


def reset_stats() -> None:
    """清零统计（测试用）。"""
    with _STATS_LOCK:
        for k in _STATS:
            _STATS[k] = 0 if k != "wait_ms" else 0.0
