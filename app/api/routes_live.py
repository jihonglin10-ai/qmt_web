# -*- coding: utf-8 -*-
"""交易域 + 行情 + 数据质量 的路由。

与 `routes.py` 的分工
---------------------
`routes.py` 是研究域（数据/因子/回测/AI），文件已经 1000+ 行；
这里单独开一个文件放「会碰钱」的接口，方便审计时一眼看全：
**凡是能触发真实委托的入口，都在这个文件里，且都要求显式确认**。

安全约定（本文件强制）
----------------------
1. 所有接口挂 `AUTH`，且 `user_id` 一路传到 db / broker / runner。
2. 通道配置**只回打码后的内容**，明文密钥永不回传。
3. 真实下单（`dry_run=false`）必须在请求体里带 `confirm=true`，
   否则一律按空跑处理 —— 防止误点。
4. 急停（HALT）提供独立接口，任何角色都能立刻止血。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body, HTTPException

from ..core import broker as broker_mod
from ..core import clean, db, market, pit, quote_bridge
from ..core.auth import AUTH
from ..core.strategy import engine, guard, runner

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


# ============================================================================
# 下单通道
# ============================================================================
@router.get("/brokers")
def list_brokers(user: dict = AUTH) -> dict:
    rows = db.list_brokers(user["id"])
    return {"items": [broker_mod.masked(r) for r in rows],
            "kinds": broker_mod.KINDS}


@router.post("/brokers")
def create_broker(payload: dict = Body(...), user: dict = AUTH) -> dict:
    kind = str(payload.get("kind") or "").strip()
    if kind not in broker_mod.REGISTRY:
        raise HTTPException(400, f"不支持的通道类型 {kind!r}")
    name = str(payload.get("name") or kind).strip()[:60]
    cfg = payload.get("config") or {}
    if not isinstance(cfg, dict):
        raise HTTPException(400, "config 必须是对象")

    bid = db.new_id("br_")
    db.create_broker(bid, user["id"], name, kind,
                     broker_mod.enc_config(cfg),
                     is_default=1 if payload.get("is_default") else 0)
    # 立刻自检一次，把"配错了"在保存时就告诉用户，而不是等下单时才发现
    try:
        info = broker_mod.load_for_user(bid, user["id"]).test()
    except Exception as exc:  # noqa: BLE001
        info = {"ok": False, "message": f"自检异常：{exc}"}
    return {"id": bid, "test": info}


@router.put("/brokers/{bid}")
def update_broker(bid: str, payload: dict = Body(...), user: dict = AUTH) -> dict:
    if not db.get_broker(bid, user["id"]):
        raise HTTPException(404, "通道不存在")
    fields: dict = {}
    if "name" in payload:
        fields["name"] = str(payload["name"])[:60]
    if "config" in payload:
        fields["config_enc"] = broker_mod.enc_config(payload["config"] or {})
    if "is_default" in payload:
        fields["is_default"] = 1 if payload["is_default"] else 0
    db.update_broker(bid, user["id"], **fields)
    try:
        info = broker_mod.load_for_user(bid, user["id"]).test()
    except Exception as exc:  # noqa: BLE001
        info = {"ok": False, "message": f"自检异常：{exc}"}
    return {"id": bid, "test": info}


@router.delete("/brokers/{bid}")
def delete_broker(bid: str, user: dict = AUTH) -> dict:
    if not db.get_broker(bid, user["id"]):
        raise HTTPException(404, "通道不存在")
    db.delete_broker(bid, user["id"])
    return {"ok": True}


@router.post("/brokers/{bid}/test")
def test_broker(bid: str, user: dict = AUTH) -> dict:
    try:
        ad = broker_mod.load_for_user(bid, user["id"])
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    info = ad.test()
    try:
        a = ad.account()
        info["account"] = a.to_dict()
        info["positions"] = len(ad.positions())
    except Exception as exc:  # noqa: BLE001
        info["account_error"] = str(exc)
    return info


@router.post("/brokers/{bid}/reset-paper")
def reset_paper(bid: str, payload: dict = Body(default={}), user: dict = AUTH) -> dict:
    """重置纸面账户（清空持仓 + 现金回到初始）。只对 paper 通道有效。"""
    ad = broker_mod.load_for_user(bid, user["id"])
    if not hasattr(ad, "reset"):
        raise HTTPException(400, "该通道不是纸面账户，无法重置")
    return ad.reset(payload.get("capital"))


@router.post("/brokers/{bid}/halt")
def halt(bid: str, payload: dict = Body(default={}), user: dict = AUTH) -> dict:
    """急停：立刻建立 HALT 文件（QMT 桥），或把策略全部暂停。"""
    ad = broker_mod.load_for_user(bid, user["id"])
    out: dict = {}
    if hasattr(ad, "set_halt"):
        out = ad.set_halt(str(payload.get("reason") or ""))
    else:
        out = {"ok": True, "message": "该通道无 HALT 开关，已改为暂停关联策略"}
    # 无论哪种通道，都把关联策略暂停 —— 双保险
    paused = 0
    for st in db.list_strategies(user["id"]):
        if st.get("broker_id") == bid and st.get("status") == "running":
            db.update_strategy(st["id"], user["id"], status="paused")
            paused += 1
    out["paused_strategies"] = paused
    return out


@router.post("/brokers/{bid}/resume")
def resume(bid: str, user: dict = AUTH) -> dict:
    ad = broker_mod.load_for_user(bid, user["id"])
    out = ad.clear_halt() if hasattr(ad, "clear_halt") else {"ok": True, "message": "无 HALT 开关"}
    return out


# ============================================================================
# 策略
# ============================================================================
@router.get("/strategies")
def list_strategies(user: dict = AUTH) -> dict:
    rows = db.list_strategies(user["id"])
    out = []
    for r in rows:
        st = db.get_state(r["id"], user["id"])
        out.append({
            "id": r["id"], "name": r["name"], "status": r["status"],
            "dataset_id": r.get("dataset_id", ""),
            "broker_id": r.get("broker_id", ""),
            "config": r.get("config") or {},
            "last_run_bar": st.get("last_run_bar", ""),
            "last_run_at": st.get("last_run_at", ""),
            "targets": st.get("target", []),
            "run_count": st.get("run_count", 0),
            "note": st.get("note", ""),
            "created_at": r.get("created_at", ""),
        })
    return {"items": out,
            "weight_modes": engine.WEIGHT_MODES,
            "boards": engine.BOARD_LABELS,
            "default_config": engine.DEFAULT_CONFIG}


@router.post("/strategies")
def create_strategy(payload: dict = Body(...), user: dict = AUTH) -> dict:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "策略名称不能为空")
    ds_id = str(payload.get("dataset_id") or "")
    if ds_id and not db.get_dataset(ds_id, user["id"]):
        raise HTTPException(404, "数据集不存在或不属于当前账号")
    bid = str(payload.get("broker_id") or "")
    if bid and not db.get_broker(bid, user["id"]):
        raise HTTPException(404, "下单通道不存在或不属于当前账号")

    sid = db.new_id("st_")
    db.create_strategy(sid, user["id"], name[:60], ds_id, bid,
                       payload.get("config") or {})
    return {"id": sid}


@router.put("/strategies/{sid}")
def update_strategy(sid: str, payload: dict = Body(...), user: dict = AUTH) -> dict:
    if not db.get_strategy(sid, user["id"]):
        raise HTTPException(404, "策略不存在")
    fields: dict = {}
    for k in ("name", "dataset_id", "broker_id", "config", "status"):
        if k in payload:
            fields[k] = payload[k]
    if "status" in fields and fields["status"] not in ("draft", "running", "paused"):
        raise HTTPException(400, "status 只能是 draft/running/paused")
    db.update_strategy(sid, user["id"], **fields)
    return {"ok": True}


@router.delete("/strategies/{sid}")
def delete_strategy(sid: str, user: dict = AUTH) -> dict:
    if not db.get_strategy(sid, user["id"]):
        raise HTTPException(404, "策略不存在")
    db.delete_strategy(sid, user["id"])
    return {"ok": True}


@router.post("/strategies/{sid}/preview")
def preview_strategy(sid: str, payload: dict = Body(default={}),
                     user: dict = AUTH) -> dict:
    """信号预览：算出目标持仓与委托清单，不落库、不下单。"""
    try:
        return runner.preview(sid, user["id"], payload.get("as_of_idx"))
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/strategies/{sid}/run")
def run_strategy(sid: str, payload: dict = Body(default={}),
                 user: dict = AUTH) -> dict:
    """执行一轮调仓。

    ★ `confirm` 未显式置 true 时强制空跑。
      真实委托是"不可撤销的钱"，不能在用户没明确表示时发生。
    """
    if not db.get_strategy(sid, user["id"]):
        raise HTTPException(404, "策略不存在")
    confirm = bool(payload.get("confirm"))
    force = bool(payload.get("force"))
    # 用户点"运行"但没勾真实下单 → 强制 dry_run=on
    dry = None if confirm else "on"
    try:
        res = runner.run_once(sid, user["id"], force=force, dry_run=dry,
                             submit=True)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    if not confirm:
        res["message"] = "【空跑】" + str(res.get("message") or "")
        res["forced_dry_run"] = True
    return res


@router.get("/strategies/{sid}/state")
def strategy_state(sid: str, user: dict = AUTH) -> dict:
    if not db.get_strategy(sid, user["id"]):
        raise HTTPException(404, "策略不存在")
    return {"state": db.get_state(sid, user["id"]),
            "equity": db.list_equity(user["id"], sid),
            "orders": db.list_orders(user["id"], sid, limit=100),
            "journal": db.list_journal(user["id"], sid, limit=100)}


# ============================================================================
# 持仓 / 委托 / 流水
# ============================================================================
@router.get("/positions")
def list_positions(broker_id: str = "", user: dict = AUTH) -> dict:
    rows = db.list_positions(user["id"], broker_id)
    total_mv = sum(float(r.get("market_value") or 0) for r in rows)
    acct = None
    if broker_id:
        try:
            acct = broker_mod.load_for_user(broker_id, user["id"]).account().to_dict()
        except (KeyError, ValueError) as exc:
            acct = {"error": str(exc)}
    return {"items": rows, "total_market_value": round(total_mv, 2),
            "account": acct}


@router.get("/orders")
def list_orders(broker_id: str = "", strategy_id: str = "",
                status: str = "", limit: int = 200, user: dict = AUTH) -> dict:
    statuses = tuple(s.strip() for s in status.split(",") if s.strip())
    return {"items": db.list_orders(user["id"], strategy_id, statuses, limit)}


@router.get("/journal")
def list_journal(strategy_id: str = "", limit: int = 200, user: dict = AUTH) -> dict:
    return {"items": db.list_journal(user["id"], strategy_id, limit)}


# ============================================================================
# 行情
# ============================================================================
@router.get("/market/search")
def market_search(q: str = "", dataset_id: str = "", user: dict = AUTH) -> dict:
    return {"items": market.search(q, dataset_id)}


@router.get("/market/kline")
def market_kline(code: str, days: int = 250, dataset_id: str = "",
                 user: dict = AUTH) -> dict:
    try:
        return market.kline(code, days, dataset_id)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/market/quote")
def market_quote(payload: dict = Body(...), user: dict = AUTH) -> dict:
    codes = payload.get("codes") or []
    if not isinstance(codes, list) or len(codes) > 50:
        raise HTTPException(400, "codes 必须是数组，且最多 50 只")
    return market.quote([str(c) for c in codes])


@router.get("/market/overview")
def market_overview(dataset_id: str = "", user: dict = AUTH) -> dict:
    if not dataset_id:
        raise HTTPException(400, "需要 dataset_id")
    if not db.get_dataset(dataset_id, user["id"]):
        raise HTTPException(404, "数据集不存在")
    return market.overview(dataset_id)


# ============================================================================
# 数据质量
# ============================================================================
@router.get("/quality/audit")
def quality_audit(dataset_id: str, user: dict = AUTH) -> dict:
    if not db.get_dataset(dataset_id, user["id"]):
        raise HTTPException(404, "数据集不存在")
    return clean.audit(dataset_id)


# ============================================================================
# PIT 财务
# ============================================================================
@router.get("/pit/stats")
def pit_stats(user: dict = AUTH) -> dict:
    return pit.stats()


@router.post("/pit/sync")
def pit_sync(payload: dict = Body(default={}), user: dict = AUTH) -> dict:
    """同步 PIT 财报库。全市场 20 个报告期，可能耗时几分钟 —— 同步接口，前端要转圈。"""
    periods = payload.get("periods")
    if periods and not isinstance(periods, list):
        raise HTTPException(400, "periods 必须是数组，形如 ['2024-12-31']")
    try:
        return pit.sync(periods)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"同步失败：{exc}") from exc


@router.get("/pit/snapshot")
def pit_snapshot(as_of: str = "", codes: str = "", user: dict = AUTH) -> dict:
    code_list = [c.strip() for c in codes.split(",") if c.strip()] if codes else None
    return {"as_of": as_of or "today",
            "items": pit.latest_snapshot(as_of or None, code_list)}


# ============================================================================
# 行情桥接：多市场指数 / 复权（quote_bridge）
# ============================================================================
@router.get("/quote/catalog")
def quote_catalog(user: dict = AUTH) -> dict:
    """指数分组清单 + 可用数据源 + 复权口径说明。"""
    return {**quote_bridge.catalog(),
            "adjust_doc": quote_bridge.ADJUST_DOC,
            "adjust_warning": quote_bridge.ADJUST_WARNING}


@router.get("/quote/snapshot")
def quote_snapshot(preferred: str = "tencent", groups: str = "",
                   user: dict = AUTH) -> dict:
    """多市场指数快照。

    Args:
        preferred: 首选数据源 tencent / sina / eastmoney / custom
        groups: 逗号分隔的分组 id（cn,hk,us,ap,eu）；空 = 全部

    ★ 首选源拿不到的条目会自动降级到备选源，并在每条的 `source` 里
      如实标出实际来源 —— 不假装是首选源给的。
    """
    gs = [g.strip() for g in groups.split(",") if g.strip()] or None
    try:
        return quote_bridge.snapshot(preferred=preferred, groups=gs)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"取行情失败：{exc}") from exc


@router.post("/quote/snapshot")
def quote_snapshot_custom(payload: dict = Body(default={}),
                          user: dict = AUTH) -> dict:
    """带自定义源的快照。自定义源配置随请求传入，不落库。

    body: {preferred, groups, custom:{url, list_path, map, headers}}
    """
    preferred = str(payload.get("preferred") or "tencent")
    groups = payload.get("groups") or None
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    try:
        return quote_bridge.snapshot(preferred=preferred, groups=groups,
                                     custom=payload.get("custom") or None)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"取行情失败：{exc}") from exc


@router.get("/quote/kline")
def quote_kline(code: str, days: int = 240, adjust: str = "none",
                provider: str = "tencent", user: dict = AUTH) -> dict:
    """指数 / 个股日 K。个股支持 none / qfq / hfq，指数忽略 adjust。"""
    if not code:
        raise HTTPException(400, "需要 code")
    try:
        return quote_bridge.kline(code, days, adjust, provider)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/quote/health")
def quote_health(user: dict = AUTH) -> dict:
    """各行情源最近一次调用的结果，用来判断"这个源在你这儿通不通"。"""
    return {"sources": quote_bridge.health(),
            "labels": quote_bridge.PROVIDER_LABELS}


# ============================================================================
# 风控状态
# ============================================================================
@router.get("/risk/status")
def risk_status(strategy_id: str, user: dict = AUTH) -> dict:
    st = db.get_strategy(strategy_id, user["id"])
    if not st:
        raise HTTPException(404, "策略不存在")
    state = db.get_state(strategy_id, user["id"])
    cfg = st.get("config") or {}
    nav = float(state.get("peak_nav") or 0)
    equity = db.list_equity(user["id"], strategy_id, limit=1)
    if equity:
        nav = float(equity[-1]["nav"])
    return guard.risk_summary(nav, float(state.get("peak_nav") or 0), cfg)
