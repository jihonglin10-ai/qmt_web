# -*- coding: utf-8 -*-
"""Python 策略执行：iQuant 兼容 API + 隔离子进程。

    from app.core.pystrategy import sandbox
    res = sandbox.run_strategy(code_text, dataset_id, capital=100_000)
"""
from .sandbox import TEMPLATE, StrategyTimeout, run_strategy

__all__ = ["run_strategy", "StrategyTimeout", "TEMPLATE"]
