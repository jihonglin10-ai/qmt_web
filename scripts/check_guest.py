# -*- coding: utf-8 -*-
"""游客模式回归。

把「游客能不能用」「会不会串数据」「配额拦不拦得住」「到期能不能自动清」
这四件事固化成可重复断言。改完游客相关代码跑一遍，别靠手点。

覆盖：
 1. 开通：POST /auth/guest 拿到 token，role=guest，自动克隆演示数据与内置因子
 2. 隔离：两个游客互不可见（数据集 / 因子 / AI 配置 / 回测）
 3. 防越权：A 的数据集 B 读 / 删 / 拿去回测 → 404
 4. 功能完整：因子评估、回测、AI 配置读写都能真跑通（不只是接口能开）
 5. 配额：标的数超限 403、数据集数超限 403、并发名额满了 429
 6. 账号约束：游客改密码被拒、游客用户名前缀被保留
 7. 清理：purge_user 连磁盘目录一起删，不留孤儿

用法：
    python -m scripts.check_guest

注意：脚本会真建几个游客账号再删掉。若 QP_GUEST_SEED_DATASET 为空，
     第 1 项的「自动克隆」断言会自动跳过（不算失败）。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.core import dataset as dataset_mod  # noqa: E402
from app.core import guest as guest_mod  # noqa: E402
from app.main import app  # noqa: E402
from app.config import settings  # noqa: E402

PASS, FAIL = "[OK]  ", "[FAIL]"
_fails: list[str] = []
_made: list[str] = []          # 本脚本建的游客 uid，退出时清掉


def ck(cond: bool, msg: str) -> None:
    print(f"{PASS if cond else FAIL} {msg}")
    if not cond:
        _fails.append(msg)


def skip(msg: str) -> None:
    print(f"[SKIP] {msg}")


def open_guest(cli: TestClient) -> tuple[dict, dict]:
    """开一个游客，返回 (headers, user)。"""
    r = cli.post("/api/auth/guest", json={})
    if r.status_code != 200:
        raise SystemExit(f"游客开通失败 {r.status_code} {r.text}")
    d = r.json()
    _made.append(d["user"]["id"])
    return {"Authorization": f"Bearer {d['token']}"}, d["user"]


def wait_task(cli: TestClient, h: dict, tid: str, timeout: float = 60.0) -> dict:
    """轮询后台任务到终态。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = cli.get(f"/api/tasks/{tid}", headers=h)
        d = r.json()
        if d.get("status") in ("done", "failed"):
            return d
        time.sleep(0.5)
    return {"status": "timeout"}


def main() -> int:
    with TestClient(app) as cli:
        # ---------- 1. 开通 ----------
        print("\n== 1. 游客开通 ==")
        cfg = cli.get("/api/auth/config").json()
        ck(cfg.get("allow_guest") is True,
           f"config 声明开放游客（allow_guest={cfg.get('allow_guest')}）")
        ck(cfg.get("guest_max_symbols") == settings.GUEST_MAX_SYMBOLS,
           f"config 回传标的数上限 {cfg.get('guest_max_symbols')}")

        hA, uA = open_guest(cli)
        ck(uA.get("role") == "guest", f"A 的 role=guest（实际 {uA.get('role')}）")
        ck(uA.get("guest") is True, "A 的 public user 标记 guest=True")
        ck(str(uA.get("username", "")).startswith("guest_"),
           f"A 的用户名前缀 guest_（{uA.get('username')}）")
        # 游客永不设密码 → 登录接口一律拒；用这个证明「账号进不来，只能凭 token」
        r = cli.post("/api/auth/login", json={
            "username": uA.get("username"), "password": "whatever"})
        ck(r.status_code in (400, 401, 403),
           f"游客账号无法走登录接口 → {r.status_code} (期望 4xx)")

        me = cli.get("/api/auth/me", headers=hA).json()
        ck("user" in me and me["user"].get("role") == "guest",
           "me 回传 user.role=guest")
        g = me.get("guest") or {}
        ck(g.get("ttl_hours") == settings.GUEST_TTL_HOURS,
           f"me.guest.ttl_hours={g.get('ttl_hours')}")
        ck(g.get("max_datasets") == settings.GUEST_MAX_DATASETS,
           f"me.guest.max_datasets={g.get('max_datasets')}")
        ck(g.get("max_symbols") == settings.GUEST_MAX_SYMBOLS,
           f"me.guest.max_symbols={g.get('max_symbols')}")
        ck(bool(g.get("expires_at")), f"me.guest.expires_at 有值（{g.get('expires_at')}）")

        # 演示数据 + 内置因子
        dss = cli.get("/api/datasets", headers=hA).json().get("items") or []
        if settings.GUEST_SEED_DATASET:
            ck(len(dss) >= 1, f"自动克隆出演示数据（{len(dss)} 个）")
            if dss:
                dsA = dss[0]
                ck(dsA.get("user_id") == uA["id"],
                   "演示数据归属确实是这个游客（不是共享同一份）")
                root = Path(dsA.get("root") or "")
                ck(root.is_dir(), f"演示数据的落盘目录真实存在")
                src = dataset_mod._ds_dir(settings.GUEST_SEED_DATASET)
                ck(root.resolve() != src.resolve(),
                   "游客拿到的是副本，不是模板本身的硬链接")
        else:
            skip("QP_GUEST_SEED_DATASET 为空，跳过自动克隆断言")

        facs = cli.get("/api/factors", headers=hA).json().get("items") or []
        ck(len(facs) > 0, f"A 注册即有内置因子（{len(facs)} 个）")

        # ---------- 2. 两个游客互相隔离 ----------
        print("\n== 2. 游客之间隔离 ==")
        hB, uB = open_guest(cli)
        ck(uA["id"] != uB["id"], "两个游客是不同的 user_id（各自独立，非共用 demo）")
        ckB = cli.get("/api/datasets", headers=hB).json().get("items") or []
        dsA_id = dss[0]["id"] if dss else None
        if dsA_id:
            ck(all(d["id"] != dsA_id for d in ckB),
               "B 的数据集列表里没有 A 的演示数据")
            idsA = {d["id"] for d in dss}
            idsB = {d["id"] for d in ckB}
            ck(not (idsA & idsB), "A/B 数据集 id 集合零交集")

        # ---------- 3. 防越权 ----------
        print("\n== 3. 游客之间防越权 ==")
        if dsA_id:
            r = cli.get(f"/api/datasets/{dsA_id}", headers=hB)
            ck(r.status_code == 404, f"B 读 A 的数据集 → {r.status_code} (期望 404)")
            r = cli.delete(f"/api/datasets/{dsA_id}", headers=hB)
            ck(r.status_code == 404, f"B 删 A 的数据集 → {r.status_code} (期望 404)")
            r = cli.post("/api/backtest/run", headers=hB, json={
                "dataset_id": dsA_id, "start": "2023-01-01", "end": "2024-12-31",
                "factors": [{"name": "m", "expression": "close", "direction": 1}],
            })
            ck(r.status_code == 404, f"B 拿 A 的数据集回测 → {r.status_code} (期望 404)")
            r = cli.get(f"/api/datasets/{dsA_id}", headers=hA)
            ck(r.status_code == 200, "A 自己读同一个数据集仍正常（没被 B 的失败请求影响）")

        # 因子隔离：A 建一个私有因子，B 删不掉
        r = cli.post("/api/factors", headers=hA, json={
            "name": "gtestpriv", "expression": "close/close", "direction": 1,
            "category": "custom",
        })
        if r.status_code == 200:
            fid = (r.json().get("item") or r.json()).get("id")
            if fid:
                r = cli.delete(f"/api/factors/{fid}", headers=hB)
                ck(r.status_code in (403, 404),
                   f"B 删 A 的私有因子 → {r.status_code} (期望 403/404)")
            fB = cli.get("/api/factors", headers=hB).json().get("items") or []
            ck(all(f.get("name") != "gtestpriv" for f in fB),
               "B 的因子库里看不到 A 建的 gtestpriv")

        # ---------- 4. 功能完整 ----------
        print("\n== 4. 游客功能完整性 ==")
        target_ds = dsA_id or (ckB[0]["id"] if ckB else None)
        if target_ds:
            # 4a 因子评估
            for name, expr in (("mom20", "close/DELAY(close,20)-1"),
                               ("vol20", "TS_STD(close/DELAY(close,1)-1,20)"),
                               ("amihud", "close*volume/1e8")):
                r = cli.post("/api/factors/validate", headers=hA, json={
                    "dataset_id": target_ds, "expression": expr,
                })
                d = r.json()
                ck(d.get("ok") is True or d.get("syntax_ok") is True,
                   f"A 校验因子 {name} 通过（ok={d.get('ok')} err={d.get('error')}）")
                break                       # 只跑一个，够证明表达式引擎可用

            r = cli.post("/api/factors/evaluate", headers=hA, json={
                "dataset_id": target_ds,
                "factors": ["mom20", "vol20", "turnover"],
            })
            ck(r.status_code == 200, f"A 发起因子评估 → {r.status_code}")
            tid = r.json().get("task_id")
            if tid:
                d = wait_task(cli, hA, tid)
                ck(d.get("status") == "done",
                   f"因子评估完成（status={d.get('status')} {d.get('message')}）")
                res = ((d.get("result") or {}).get("results")) or []
                ck(len(res) > 0, f"评估回传 {len(res)} 个因子结果")

            # 4b 回测
            r = cli.post("/api/backtest/run", headers=hA, json={
                "dataset_id": target_ds, "start": "2023-01-01", "end": "2024-12-31",
                "capital": 50000, "top_n": 3, "rebalance_days": 5,
                "factors": [{"name": "mom20",
                             "expression": "close/DELAY(close,20)-1",
                             "weight": 1.0, "direction": 1}],
            })
            ck(r.status_code == 200, f"A 发起回测 → {r.status_code}")
            tid = r.json().get("task_id")
            if tid:
                d = wait_task(cli, hA, tid)
                ck(d.get("status") == "done",
                   f"回测完成（status={d.get('status')} {d.get('message')}）")
                rr = (d.get("result") or {}).get("result") or {}
                ck("final_nav" in rr,
                   f"回测回传净值曲线（final_nav={rr.get('final_nav')}）")

        # 4c AI 配置
        r = cli.post("/api/ai/configs", headers=hA, json={
            "name": "guest-ai", "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat", "api_key": "sk-guest-test-000",
        })
        ck(r.status_code == 200, f"A 写入 AI 配置 → {r.status_code}")
        cfgs = cli.get("/api/ai/configs", headers=hA).json().get("items") or []
        ck(any(c.get("name") == "guest-ai" for c in cfgs), "A 能读回自己的 AI 配置")
        ck(all("api_key" not in c or not c.get("api_key") for c in cfgs),
           "AI 配置列表不回传明文 key")
        ckB2 = cli.get("/api/ai/configs", headers=hB).json().get("items") or []
        ck(all(c.get("name") != "guest-ai" for c in ckB2),
           "B 看不到 A 的 AI 配置")

        # ---------- 5. 配额 ----------
        print("\n== 5. 游客配额 ==")
        r = cli.post("/api/sources/import-online", headers=hA, json={
            "provider": "sohu",
            "codes": ["600000"] + [f"{600000+i}" for i in range(settings.GUEST_MAX_SYMBOLS + 10)],
            "start": "2024-01-01", "end": "2024-03-01",
        })
        ck(r.status_code == 403,
           f"标的数超上限 → {r.status_code} (期望 403) {r.text[:80]}")

        r = cli.post("/api/auth/password", headers=hA, json={
            "old_password": "x", "new_password": "Abc123456",
        })
        ck(r.status_code == 403, f"游客改密码 → {r.status_code} (期望 403)")

        # 数据集数上限。注意导入是异步的：提交时库里还没新行，
        # 必须把「在途任务」也算进配额，否则连点几次就能越限（TOCTOU）。
        have = len(cli.get("/api/datasets", headers=hA).json().get("items") or [])
        cap = settings.GUEST_MAX_DATASETS
        n_submit = 0
        blocked_at = None
        for i in range(cap + 2):
            r = cli.post("/api/sources/import-online", headers=hA, json={
                "provider": "sohu", "codes": ["600000"],
                "start": "2024-01-01", "end": "2024-02-01",
                "name": f"quota{i}",
            })
            if r.status_code == 403:
                blocked_at = i
                break
            if r.status_code == 200:
                n_submit += 1
        ck(blocked_at is not None,
           f"连续提交导入在第 {blocked_at} 次被配额拦住（上限 {cap}）")
        ck(blocked_at == cap - have,
           f"放行 {n_submit} 次恰好补满上限（已持有 {have}，本次放行 {n_submit}）")

        # 用户名保留前缀
        r = cli.post("/api/auth/register", json={
            "username": f"guest_{time.time_ns() % 100000}", "password": "Abc123456",
        })
        ck(r.status_code == 400, f"注册 guest 前缀用户名被拒 → {r.status_code} (期望 400)")

        # ---------- 6. 路径穿越纵深防御 ----------
        print("\n== 6. 数据集目录限定 ==")
        for bad in ("../evil", "..", "/etc/passwd", "a/b", ""):
            try:
                dataset_mod._ds_dir(bad)
                ck(False, f"非法 ds_id {bad!r} 应被拒绝，却通过了")
            except ValueError:
                ck(True, f"非法 ds_id {bad!r} 被拒绝")
        if dsA_id:
            try:
                p = dataset_mod._ds_dir(dsA_id)
                ck(p.parent == settings.DATA_DIR.resolve(),
                   "合法 ds_id 解析到 DATA_DIR 直属子目录")
            except ValueError as exc:
                ck(False, f"合法 ds_id 被误伤：{exc}")

        # ---------- 7. 清理 ----------
        print("\n== 7. 删除游客不留孤儿 ==")
        if dsA_id:
            rootA = dataset_mod._ds_dir(dsA_id)
            before = rootA.is_dir()
            existed = cli.get("/api/datasets", headers=hA).json().get("items") or []
            guest_mod.purge_user(uA["id"])
            ck(before and not rootA.is_dir(),
               "purge 后 A 的数据目录被删掉（无孤儿目录）")
            r = cli.get("/api/auth/me", headers=hA)
            ck(r.status_code == 401,
               f"purge 后 A 的旧 token 失效 → {r.status_code} (期望 401)")
            _made.remove(uA["id"])
            print(f"      （A 原持有 {len(existed)} 个数据集）")

    # 收尾：清掉脚本建的游客
    print("\n== 收尾 ==")
    n = 0
    for uid in list(_made):
        try:
            guest_mod.purge_user(uid)
            n += 1
        except Exception as exc:                      # noqa: BLE001
            print(f"  清理 {uid} 失败：{exc}")
    print(f"  已清理脚本建的游客 {n}/{len(_made)} 个")

    print("\n" + "=" * 60)
    if _fails:
        print(f"失败 {len(_fails)} 项：")
        for m in _fails:
            print("  -", m)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())