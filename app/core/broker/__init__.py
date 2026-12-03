# -*- coding: utf-8 -*-
"""下单通道注册表 + 配置加解密。

对外只暴露两个函数：
    build(cfg, user_id, broker_id) -> BrokerAdapter
    load_for_user(broker_id, user_id) -> BrokerAdapter

`load_for_user` 负责从库里取密文并解密，调用方（策略层/路由层）
永远不接触明文密钥。

为什么密钥要二次加密
--------------------
数据库里 `broker_configs.config_enc` 存的是 Fernet 密文。即使库文件被拷走，
没有 `storage/keys/fernet.key` 也解不开。这和 AI 配置用同一套机制，
保持"一处实现、一处审计"。
"""
from __future__ import annotations

import json
import logging

from .. import crypto, db
from .base import BrokerAdapter, OrderRequest, OrderResult
from .http_api import HttpBroker
from .paper import PaperBroker
from .qmt_bridge import QmtBridgeBroker

log = logging.getLogger(__name__)

#: kind -> 实现类。新增通道只需在这里注册一行。
REGISTRY: dict[str, type[BrokerAdapter]] = {
    PaperBroker.kind: PaperBroker,
    QmtBridgeBroker.kind: QmtBridgeBroker,
    HttpBroker.kind: HttpBroker,
}

#: 前端下拉框用（含中文名与需要的字段提示）
KINDS: list[dict] = [
    {
        "kind": "paper",
        "label": "纸面账户（本地模拟）",
        "desc": "本地记账、按滑点撮合，不碰真钱。适合先把策略跑通。",
        "fields": [
            {"key": "capital", "label": "初始资金（元）", "type": "number", "default": 100000},
            {"key": "fee_bps", "label": "佣金（万分之）", "type": "number", "default": 2.5},
            {"key": "stamp_bps", "label": "印花税（万分之，卖出）", "type": "number", "default": 5},
            {"key": "slip_bps", "label": "滑点（万分之）", "type": "number", "default": 5},
        ],
    },
    {
        "kind": "qmt_bridge",
        "label": "QMT / iQuant 本地桥",
        "desc": "写 signals.json，由本机 iQuant 执行器下单。需部署桥执行器。",
        "fields": [
            {"key": "bridge_dir", "label": "桥目录", "type": "text", "default": r"D:\iq_bridge"},
            {"key": "account_id", "label": "资金账号", "type": "text", "default": ""},
            {"key": "expire_s", "label": "信号有效期（秒）", "type": "number", "default": 120},
            {"key": "dry_run", "label": "空跑（只写信号不成交）", "type": "bool", "default": True},
        ],
    },
    {
        "kind": "http",
        "label": "通用 HTTP 接口",
        "desc": "把委托 POST 到你自己的下单服务，字段映射可配。",
        "fields": [
            {"key": "url", "label": "接口地址", "type": "text", "default": ""},
            {"key": "method", "label": "方法", "type": "text", "default": "POST"},
            {"key": "account", "label": "账号标识", "type": "text", "default": ""},
            {"key": "auth.type", "label": "认证方式（none/header/bearer）", "type": "text", "default": "none"},
            {"key": "auth.name", "label": "认证头名（header 方式）", "type": "text", "default": ""},
            {"key": "auth.value", "label": "认证值 / API Key", "type": "password", "default": ""},
            {"key": "dry_run", "label": "空跑（只回显报文不发送）", "type": "bool", "default": True},
        ],
    },
]


def enc_config(cfg: dict) -> str:
    return crypto.encrypt(json.dumps(cfg, ensure_ascii=False))


def dec_config(enc: str) -> dict:
    if not enc:
        return {}
    try:
        raw = crypto.decrypt(enc)
        obj = json.loads(raw) if raw else {}
        return obj if isinstance(obj, dict) else {}
    except Exception as exc:  # noqa: BLE001 —— 解密失败不该让整个页面 500
        log.warning("通道配置解密失败（密钥可能已更换）: %s", exc)
        return {}


def build(kind: str, cfg: dict, user_id: str, broker_id: str) -> BrokerAdapter:
    cls = REGISTRY.get(kind)
    if cls is None:
        raise ValueError(f"未知的下单通道类型 {kind!r}，可选: {sorted(REGISTRY)}")
    return cls(cfg, user_id, broker_id)


def load_for_user(broker_id: str, user_id: str) -> BrokerAdapter:
    row = db.get_broker(broker_id, user_id)
    if not row:
        raise KeyError(f"下单通道不存在或不属于当前账号：{broker_id}")
    cfg = dec_config(row.get("config_enc") or "")
    return build(row["kind"], cfg, user_id, broker_id)


def masked(row: dict) -> dict:
    """列表展示用：把配置里的敏感值打码，明文永不回传前端。

    ★ 这是"不泄露密钥"的实际落点 —— 前端能改配置（整份覆盖提交），
      但永远读不到已存的 key。要改就必须重新输入。
    """
    cfg = dec_config(row.get("config_enc") or "")
    safe: dict = {}
    secret_keys = {"value", "api_key", "token", "password", "secret"}
    for k, v in cfg.items():
        if isinstance(v, dict):
            safe[k] = {kk: ("******" if kk in secret_keys and vv else vv)
                       for kk, vv in v.items()}
        elif k in secret_keys and v:
            safe[k] = "******"
        else:
            safe[k] = v
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "is_default": bool(row.get("is_default")),
        "config": safe,
        "created_at": row.get("created_at", ""),
        "updated_at": row.get("updated_at", ""),
    }


__all__ = ["REGISTRY", "KINDS", "build", "load_for_user", "enc_config",
           "dec_config", "masked", "BrokerAdapter", "OrderRequest", "OrderResult"]
