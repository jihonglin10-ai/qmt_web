# -*- coding: utf-8 -*-
"""MySQL 后端连通性预检。

用途：在真正切换 QP_DB_BACKEND=mysql 之前，先用它确认
「连得上 / 有权建库 / 建表成功 / 能读写中文」这四件事，
避免启动服务时才发现问题。

用法：
    # 用 root 探测（默认）
    set QP_MYSQL_PASSWORD=你的root密码
    python -m scripts.check_mysql

    # 用专门的应用账号探测
    set QP_MYSQL_USER=quantpulse
    set QP_MYSQL_PASSWORD=******
    python -m scripts.check_mysql

退出码：0 = 全部通过；1 = 有失败项（会打印具体原因）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FAILS: list[str] = []


def ck(cond: bool, ok_msg: str, fail_msg: str) -> bool:
    if cond:
        print(f"[OK]   {ok_msg}")
    else:
        print(f"[FAIL] {fail_msg}")
        FAILS.append(fail_msg)
    return cond


def main() -> int:
    try:
        import pymysql
    except ImportError:
        print("[FAIL] 没有装 pymysql，先 `pip install pymysql`")
        return 1

    from app.config import settings
    from pymysql.cursors import DictCursor

    host, port = settings.MYSQL_HOST, settings.MYSQL_PORT
    user, pwd, dbname = settings.MYSQL_USER, settings.MYSQL_PASSWORD, settings.MYSQL_DB
    print(f"目标：mysql://{user}@{host}:{port}/{dbname}\n")

    base = dict(host=host, port=port, user=user, password=pwd,
                charset="utf8mb4", cursorclass=DictCursor,
                autocommit=True, connect_timeout=10)

    # ---------- 1. 能不能连上 ----------
    try:
        root = pymysql.connect(**base)
    except pymysql.err.OperationalError as exc:
        code = exc.args[0] if exc.args else 0
        hint = {
            1045: "用户名或密码不对（Access denied）。请检查 QP_MYSQL_USER / QP_MYSQL_PASSWORD。",
            2003: f"{host}:{port} 连不上。MySQL 服务没启动，或端口不对。",
        }.get(code, "")
        print(f"[FAIL] 连接失败：{exc}")
        if hint:
            print(f"       {hint}")
        return 1

    print("[OK]   连接成功")
    with root.cursor() as cur:
        cur.execute("SELECT VERSION() AS v")
        ver = (cur.fetchone() or {}).get("v", "")
        print(f"[OK]   MySQL 版本 {ver}")

    # ---------- 2. 权限 ----------
    try:
        with root.cursor() as cur:
            cur.execute("SHOW GRANTS")
            grants = " | ".join(str(list(r.values())[0]) for r in cur.fetchall())
        can_create = ("ALL PRIVILEGES" in grants.upper()
                      or "CREATE" in grants.upper())
        ck(can_create,
           "有 CREATE 权限（程序可自动建库）",
           "缺少 CREATE 权限：程序自动建库会失败，请改用 scripts/mysql_init.sql 手工建库")
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 读 SHOW GRANTS 失败（不影响继续）：{exc}")

    # ---------- 3. 建库 ----------
    try:
        with root.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{dbname}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        print(f"[OK]   数据库 `{dbname}` 就绪")
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 建库失败：{exc}")
        print("       改用：mysql -u root -p < scripts/mysql_init.sql")
        root.close()
        return 1
    root.close()

    # ---------- 4. 建表（直接用应用代码的 DDL）----------
    base["database"] = dbname
    conn = pymysql.connect(**base)
    try:
        from app.core.db import MYSQL_DDL
        with conn.cursor() as cur:
            for ddl in MYSQL_DDL:
                cur.execute(ddl)
        print(f"[OK]   {len(MYSQL_DDL)} 张表建好（IF NOT EXISTS，可重复执行）")

        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = sorted(list(r.values())[0] for r in cur.fetchall())
        print(f"[OK]   实际存在的表：{', '.join(tables)}")

        need = {"users", "datasets", "symbols", "factors", "backtests",
                "ai_configs", "tasks"}
        missing = need - set(tables)
        ck(not missing, "7 张业务表齐全", f"缺表：{sorted(missing)}")

        # ---------- 5. 中文写入回读（utf8mb4 验证）----------
        with conn.cursor() as cur:
            cur.execute("DROP TEMPORARY TABLE IF EXISTS _qp_probe")
            cur.execute("CREATE TEMPORARY TABLE _qp_probe ("
                        "t VARCHAR(64) NOT NULL) DEFAULT CHARSET=utf8mb4")
            probe = "中文·🙂·测试"
            cur.execute("INSERT INTO _qp_probe (t) VALUES (%s)", (probe,))
            cur.execute("SELECT t FROM _qp_probe")
            got = (cur.fetchone() or {}).get("t")
        ck(got == probe,
           f"utf8mb4 中文与 emoji 正常（写入/回读一致：{got}）",
           f"字符集有问题：写入 {probe!r} 回读 {got!r}")

        # ---------- 6. 与 SQLite 侧的 DDL 一致性 ----------
        try:
            from scripts.check_ddl_parity import main as parity
            print("\n--- DDL 一致性 ---")
            parity()
        except SystemExit:
            pass
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] DDL 一致性校验跳过：{type(exc).__name__}: {exc}")
    finally:
        conn.close()

    print("\n" + "=" * 60)
    if FAILS:
        print(f"有 {len(FAILS)} 项未通过：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("MySQL 后端可用。切换方式：")
    print("  set QP_DB_BACKEND=mysql")
    print("  set QP_MYSQL_USER=... & set QP_MYSQL_PASSWORD=...")
    print("  然后正常启动 python run.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())