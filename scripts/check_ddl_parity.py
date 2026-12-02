# -*- coding: utf-8 -*-
"""校验 scripts/mysql_init.sql 与 app/core/db.py 的 MYSQL_DDL 是否一致。

为什么需要这个：
    同一套表结构存在两处（代码里自动建表 + 给人审阅的 SQL 脚本），
    任何一边改了忘记同步，就会出现「手工建库」和「程序建库」两种结构。
    这种漂移在线上极难发现，所以在 CI 里卡死它。

用法：
    python -m scripts.check_ddl_parity
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.db import MYSQL_DDL  # noqa: E402

SQL_FILE = ROOT / "scripts" / "mysql_init.sql"


def parse_create(stmt: str) -> tuple[str, dict[str, str], list[str]]:
    """从 CREATE TABLE 语句里抽出 (表名, {列名: 类型串}, [索引行])。

    注意：列定义里的内联 `PRIMARY KEY` / `UNIQUE` 会被归一化成独立的
    索引行 —— 否则「id VARCHAR(64) PRIMARY KEY」与「id VARCHAR(64) ...
    PRIMARY KEY (id)」这两种等价写法会被误判成结构差异。
    """
    m = re.search(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*)\)\s*ENGINE",
                  stmt, re.S | re.I)
    if not m:
        return "", {}, []
    table = m.group(1).lower()
    body = m.group(2)

    cols: dict[str, str] = {}
    keys: list[str] = []
    for raw in body.split(","):
        line = raw.strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith(("PRIMARY KEY", "KEY ", "UNIQUE", "INDEX", "CONSTRAINT")):
            keys.append(re.sub(r"\s+", " ", line))
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].strip("`").lower()
        # 类型 = 第二段（去掉长度/枚举后仍保留，如 varchar(64)）
        ctype = parts[1].upper()
        rest = " ".join(parts[2:]).upper()

        # 内联约束 → 拆成独立索引行，同时从列定义里摘掉
        is_pk = "PRIMARY KEY" in rest
        if is_pk:
            keys.append(f"PRIMARY KEY ({name})")
            rest = rest.replace("PRIMARY KEY", "")
        if " UNIQUE" in " " + rest:
            keys.append(f"UNIQUE KEY uk_{table}_{name} ({name})")
            rest = rest.replace("UNIQUE", "")

        dflt = ""
        dm = re.search(r"DEFAULT\s+('(?:[^']*)'|[\w.]+)", rest)
        if dm:
            dflt = dm.group(1).strip("'")
        # 主键列隐含 NOT NULL（MySQL 行为），不显式写也算非空
        nullable = ("NOT NULL" not in rest) and not is_pk
        cols[name] = f"{ctype}|{'NULL' if nullable else 'NOTNULL'}|{dflt}"
    return table, cols, keys


def main() -> int:
    code_tables: dict[str, tuple[dict[str, str], list[str]]] = {}
    for stmt in MYSQL_DDL:
        t, cols, keys = parse_create(stmt)
        if t:
            code_tables[t] = (cols, keys)

    sql_text = SQL_FILE.read_text(encoding="utf-8")
    # 去掉 -- 注释，避免把注释里的内容当成语句
    sql_text = "\n".join(ln for ln in sql_text.splitlines()
                         if not ln.strip().startswith("--"))
    sql_tables: dict[str, tuple[dict[str, str], list[str]]] = {}
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\(.*?\)\s*ENGINE",
                         sql_text, re.S | re.I):
        t, cols, keys = parse_create(m.group(0) + " ENGINE=InnoDB")
        if t:
            sql_tables[t] = (cols, keys)

    fails: list[str] = []
    for t in sorted(set(code_tables) | set(sql_tables)):
        if t not in code_tables:
            fails.append(f"表 {t} 只在 SQL 脚本里，代码 MYSQL_DDL 缺失")
            continue
        if t not in sql_tables:
            fails.append(f"表 {t} 只在代码里，SQL 脚本缺失")
            continue
        c_cols, c_keys = code_tables[t]
        s_cols, s_keys = sql_tables[t]
        for c in sorted(set(c_cols) | set(s_cols)):
            if c not in s_cols:
                fails.append(f"{t}.{c} 只在代码里")
            elif c not in c_cols:
                fails.append(f"{t}.{c} 只在 SQL 脚本里")
            elif c_cols[c] != s_cols[c]:
                fails.append(f"{t}.{c} 定义不同：代码={c_cols[c]} 脚本={s_cols[c]}")

        # 索引比较：主键一律归一成 "PRIMARY KEY (列,...)"，普通索引比对
        # 「列组合」，不比对索引名（两边起名习惯不同，不影响结构）
        def norm(keys: list[str]) -> set[str]:
            out: set[str] = set()
            for k in keys:
                kk = re.sub(r"\s+", " ", k).upper()
                if kk.startswith("PRIMARY KEY"):
                    out.add("PK:" + re.sub(r"[^A-Z0-9_,]", "", kk))
                elif "(" in kk:
                    cols = re.search(r"\((.*)\)", kk)
                    out.add("IDX:" + re.sub(r"[^A-Z0-9_,]", "",
                                            cols.group(1) if cols else kk))
            return out

        for k in sorted(norm(c_keys) - norm(s_keys)):
            fails.append(f"{t} 索引只在代码里：{k}")
        for k in sorted(norm(s_keys) - norm(c_keys)):
            fails.append(f"{t} 索引只在 SQL 脚本里：{k}")

    print(f"代码 MYSQL_DDL：{len(code_tables)} 表 | SQL 脚本：{len(sql_tables)} 表")
    if fails:
        print(f"\n发现 {len(fails)} 处不一致：")
        for f in fails:
            print("  -", f)
        return 1
    print("两边表结构完全一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())