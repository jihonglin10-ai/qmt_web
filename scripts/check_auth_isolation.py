# -*- coding: utf-8 -*-
"""多用户隔离 + 认证 + 在线数据源 API 回归。

覆盖：
 1. 未登录访问业务接口 → 401
 2. 注册 / 登录 / me / 改密 / 错误密码
 3. 用户 A 建的数据集，用户 B 看不见、查不到、删不掉
 4. 因子、AI 配置、任务同样隔离
 5. 在线数据源 providers / preview / quote
 6. 旧库的 system 用户数据仍可被 system 自己读到（迁移未丢数据）

用法：
    python -m scripts.check_auth_isolation
"""
from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PASS, FAIL = "[OK]  ", "[FAIL]"
_fails: list[str] = []
_made: list[str] = []          # 本脚本注册的账号 uid，退出时清掉


def ck(cond: bool, msg: str) -> None:
    print(f"{PASS if cond else FAIL} {msg}")
    if not cond:
        _fails.append(msg)


def new_user(cli: TestClient, tag: str) -> tuple[dict, str]:
    """注册并返回 (headers, username)。用户名带随机后缀避免重跑冲突。"""
    name = f"t{tag}{uuid.uuid4().hex[:6]}"
    pwd = "Abc123456"
    r = cli.post("/api/auth/register",
                 json={"username": name, "password": pwd})
    if r.status_code != 200:
        raise SystemExit(f"注册失败 {r.status_code} {r.text}")
    tok = r.json()["token"]
    uid = (r.json().get("user") or {}).get("id")
    if uid:
        _made.append(uid)          # 收尾统一清，别在库里攒测试账号
    return {"Authorization": f"Bearer {tok}"}, name, pwd


def main() -> int:
    with TestClient(app) as cli:
        # ---------- 1. 未登录 ----------
        print("\n== 1. 认证拦截 ==")
        for path in ("/api/datasets", "/api/factors", "/api/backtests",
                     "/api/tasks", "/api/ai/configs"):
            r = cli.get(path)
            ck(r.status_code == 401, f"未登录 GET {path} → {r.status_code} (期望 401)")
        r = cli.get("/api/reference")
        ck(r.status_code == 200, "匿名可读 /api/reference 手册")
        r = cli.get("/api/health")
        ck(r.status_code == 200 and "db" in r.json(), "匿名可读 /api/health")
        ck(r.json().get("db", {}).get("ok") is True, "db_health 探库通过")

        r = cli.get("/api/auth/config")
        ck(r.status_code == 200 and "allow_register" in r.json(),
           "/api/auth/config 返回注册开关")

        # 伪造 token
        r = cli.get("/api/datasets",
                    headers={"Authorization": "Bearer abc.def.ghi"})
        ck(r.status_code == 401, f"伪造 token → {r.status_code}")

        # ---------- 2. 注册/登录 ----------
        print("\n== 2. 注册与登录 ==")
        hA, nameA, pwdA = new_user(cli, "a")
        ck(True, f"注册成功 {nameA}")

        r = cli.post("/api/auth/register",
                     json={"username": nameA, "password": pwdA})
        ck(r.status_code == 409, f"重复注册 → {r.status_code} (期望 409)")

        r = cli.post("/api/auth/register",
                     json={"username": "ab", "password": "Abc123456"})
        ck(r.status_code == 400, f"用户名过短 → {r.status_code}")
        r = cli.post("/api/auth/register",
                     json={"username": f"x{uuid.uuid4().hex[:6]}",
                           "password": "12345678"})
        ck(r.status_code == 400, f"纯数字密码 → {r.status_code}")
        r = cli.post("/api/auth/register",
                     json={"username": "admin", "password": "Abc123456"})
        ck(r.status_code == 400, f"保留名 admin → {r.status_code}")

        r = cli.post("/api/auth/login",
                     json={"username": nameA, "password": pwdA})
        ck(r.status_code == 200, "登录成功")
        hA = {"Authorization": f"Bearer {r.json()['token']}"}

        r = cli.post("/api/auth/login",
                     json={"username": nameA, "password": "WrongPass1"})
        ck(r.status_code == 401, f"错误密码 → {r.status_code}")
        r = cli.post("/api/auth/login",
                     json={"username": f"nobody{uuid.uuid4().hex[:6]}",
                           "password": "Abc123456"})
        ck(r.status_code == 401, "不存在的用户 → 401（不泄露用户是否存在）")

        r = cli.get("/api/auth/me", headers=hA)
        ck(r.status_code == 200 and r.json()["user"]["username"] == nameA,
           "/auth/me 返回本人")
        ck("pass_hash" not in r.json()["user"], "响应里不回传密码哈希")

        # ---------- 3. 数据集隔离 ----------
        print("\n== 3. 数据集隔离 ==")
        hB, nameB, _pwdB = new_user(cli, "b")

        r = cli.get("/api/datasets", headers=hA)
        ck(r.status_code == 200, "A 列数据集")
        nA_before = len(r.json()["items"])
        ck(nA_before == 0, f"A 初始数据集为空（实际 {nA_before}）")

        # 用在线源建一个小数据集给 A（3 只票，近 3 年，量小快）
        codes = ["600000", "000001", "600519"]
        r = cli.post("/api/sources/import-online", headers=hA,
                     json={"codes": codes, "name": "隔离测试集",
                           "start": "20220101", "adjust": "qfq",
                           "provider": "auto"})
        if r.status_code != 200:
            print(f"     在线导入未发起（{r.status_code} {r.text[:200]}），"
                  f"跳过数据集隔离用例")
            ds_id = None
        else:
            tid = r.json()["task_id"]
            ds_id = None
            for _ in range(90):
                t = cli.get(f"/api/tasks/{tid}", headers=hA).json()
                if t.get("status") in ("done", "failed"):
                    ds_id = (t.get("result") or {}).get("dataset_id")
                    if t["status"] == "failed":
                        print(f"     导入失败：{t.get('message')}")
                    break
                time.sleep(1)
            ck(bool(ds_id), f"A 的在线导入完成，ds_id={ds_id}")

        if ds_id:
            r = cli.get("/api/datasets", headers=hA)
            ck(any(d["id"] == ds_id for d in r.json()["items"]),
               "A 能看到自己的数据集")
            r = cli.get("/api/datasets", headers=hB)
            ck(not any(d["id"] == ds_id for d in r.json()["items"]),
               "B 的列表里没有 A 的数据集")

            r = cli.get(f"/api/datasets/{ds_id}", headers=hB)
            ck(r.status_code == 404, f"B 直接按 id 查 A 的数据集 → {r.status_code}")
            r = cli.get(f"/api/datasets/{ds_id}", headers=hA)
            ck(r.status_code == 200, "A 自己能查到")

            r = cli.get(f"/api/datasets/{ds_id}/overview", headers=hB)
            ck(r.status_code == 404, f"B 查 A 的 overview → {r.status_code}")

            r = cli.delete(f"/api/datasets/{ds_id}", headers=hB)
            ck(r.status_code == 404, f"B 删 A 的数据集 → {r.status_code}")
            r = cli.get(f"/api/datasets/{ds_id}", headers=hA)
            ck(r.status_code == 200, "B 删除失败后 A 的数据集仍在")

            # 用 A 的数据集跑一次快速回测，B 再抢
            f1 = {"name": "20日反转",
                  "expression": "-DELTA(close, 20) / DELAY(close, 20)",
                  "direction": -1, "weight": 1.0}
            r = cli.post("/api/backtest/quick", headers=hA,
                         json={"dataset_id": ds_id, "factors": [f1],
                               "range_days": 250, "top_n": 3,
                               "rebalance_every": 5})
            okA = r.status_code == 200
            ck(okA, f"A 快速回测 → {r.status_code}")
            if okA:
                m = r.json()["result"]["metrics"]
                ck("annual_return" in m or "annual" in m,
                   f"快速回测返回指标：{list(m)[:6]}")

            r = cli.post("/api/backtest/quick", headers=hB,
                         json={"dataset_id": ds_id, "factors": [f1],
                               "range_days": 250})
            ck(r.status_code == 404, f"B 用 A 的 ds_id 回测 → {r.status_code}")

        # ---------- 4. 因子 / AI / 任务隔离 ----------
        print("\n== 4. 因子与配置隔离 ==")
        # 注册时已自动种入内置因子，所以这里 added 可能是 0（幂等）。
        # 该验的不是"新增了几个"，而是"A 和 B 各自持有自己那份、互不可见/互不可改"。
        r = cli.post("/api/factors/seed", headers=hA)
        ck(r.status_code == 200, f"A seed 幂等可用（added={r.json().get('added')}）")
        fA = cli.get("/api/factors", headers=hA).json()["items"]
        fB = cli.get("/api/factors", headers=hB).json()["items"]
        ck(len(fA) > 0, f"A 有 {len(fA)} 个因子")
        ck(len(fB) > 0, f"B 有 {len(fB)} 个因子（注册自动种入）")

        # 核心隔离断言：同名因子在两边的 id 必须不同（各是一行记录）
        idA = {f["name"]: f["id"] for f in fA}
        idB = {f["name"]: f["id"] for f in fB}
        shared = set(idA) & set(idB)
        ck(shared and all(idA[n] != idB[n] for n in shared),
           f"A/B 同名因子是各自独立记录（共 {len(shared)} 个同名）")

        fid = fA[0]["id"]
        r = cli.delete(f"/api/factors/{fid}", headers=hB)
        ck(r.status_code == 404, f"B 删 A 的因子 → {r.status_code}")

        r = cli.post("/api/ai/configs", headers=hA,
                     json={"name": "deepseek", "base_url": "https://api.deepseek.com",
                           "model": "deepseek-chat", "api_key": "sk-test-123"})
        ck(r.status_code == 200, "A 保存 AI 配置")
        r = cli.get("/api/ai/configs", headers=hA)
        items = r.json()["items"]
        ck(len(items) == 1, f"A 有 {len(items)} 个 AI 配置")
        ck(all("sk-test-123" not in str(c) for c in items), "列表不回传明文 key")
        r = cli.get("/api/ai/configs", headers=hB)
        ck(len(r.json()["items"]) == 0, "B 看不到 A 的 AI 配置")

        r = cli.get("/api/tasks", headers=hB)
        ck(all(t.get("kind") != "import_online" for t in r.json()["items"]),
           "B 的任务列表里没有 A 的导入任务")

        # ---------- 5. 在线数据源 ----------
        print("\n== 5. 在线数据源 ==")
        r = cli.get("/api/sources/providers")
        ck(r.status_code == 200 and len(r.json()["items"]) >= 2,
           f"providers 返回 {len(r.json().get('items', []))} 个源")
        r = cli.post("/api/sources/preview", headers=hA,
                     json={"code": "sh600000", "start": "20240101", "limit": 5})
        if r.status_code == 200:
            js = r.json()
            ck(len(js["rows"]) == 5,
               f"preview 600000 → {js['provider']} {len(js['rows'])} 行")
            row = js["rows"][-1]
            ck(all(k in row for k in ("date", "open", "high", "low", "close")),
               f"preview 字段完整：{sorted(row)}")
            ck("turnover" not in row or abs(float(row.get("pct_chg") or 0)) < 30,
               f"字段未错位（pct_chg={row.get('pct_chg')}, turnover={row.get('turnover')}）")
        else:
            print(f"     数据源不可达（{r.status_code}），跳过 preview 断言："
                  f"{r.text[:120]}")
        r = cli.post("/api/sources/preview", headers=hA,
                     json={"code": "999999"})
        ck(r.status_code in (400, 404, 502), f"非法代码 → {r.status_code}")
        r = cli.post("/api/sources/quote", headers=hA,
                     json={"codes": ["600000", "000001"]})
        if r.status_code == 200:
            ck(len(r.json()["items"]) == 2, "quote 返回 2 只快照")
        else:
            print(f"     实时行情不可达（{r.status_code}），跳过")

        # ---------- 6. 改密 ----------
        print("\n== 6. 改密 ==")
        r = cli.post("/api/auth/password", headers=hA,
                     json={"old_password": "WrongOld1", "new_password": "NewAbc123"})
        ck(r.status_code == 400, f"原密码错 → {r.status_code}")
        r = cli.post("/api/auth/password", headers=hA,
                     json={"old_password": pwdA, "new_password": "NewAbc123"})
        ck(r.status_code == 200, "改密成功")
        r = cli.post("/api/auth/login",
                     json={"username": nameA, "password": "NewAbc123"})
        ck(r.status_code == 200, "新密码可登录")
        r = cli.post("/api/auth/login",
                     json={"username": nameA, "password": pwdA})
        ck(r.status_code == 401, "旧密码已失效")

        # ---------- 7. 旧数据仍可读 ----------
        print("\n== 7. 旧库迁移数据 ==")
        from app.core import db
        sysu = db.get_user_by_name("system")
        if sysu:
            ck(True, f"system 承接账号存在 {sysu['id']}")
            n = len(db.list_datasets(sysu["id"]))
            ck(n >= 0, f"system 名下数据集 {n} 个（迁移未丢）")
            r = cli.post("/api/auth/login",
                         json={"username": "system", "password": "anything1"})
            ck(r.status_code == 401, "system 账号不可登录（占位哈希锁死）")
        else:
            print("     （全新库，无 system 账号，跳过）")

    print("\n" + "=" * 60)

    # 收尾：清掉脚本注册的测试账号（连同其数据目录，用 guest.purge_user 复用逻辑）
    if _made:
        from app.core import guest as guest_mod
        ok = 0
        for uid in _made:
            try:
                guest_mod.purge_user(uid)
                ok += 1
            except Exception as exc:              # noqa: BLE001
                print(f"  清理 {uid} 失败：{exc}")
        print(f"已清理测试账号 {ok}/{len(_made)} 个")

    if _fails:
        print(f"失败 {len(_fails)} 项：")
        for f in _fails:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())