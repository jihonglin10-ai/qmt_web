# -*- coding: utf-8 -*-
"""把某个数据集设为「游客演示模板」。

游客进站时会得到这个数据集的一份独立副本，这样他们一登录就有数据可玩，
不必先等几十秒拉在线行情。

用法：
    # 1) 让 demo 账号的 11 只票数据集成为模板（推荐样板数据量）
    python scripts/make_guest_seed.py --from-user demo --ds ds_6db5096185dd

    # 2) 看看当前模板是谁
    python scripts/make_guest_seed.py --show

    # 3) 取消模板
    python scripts/make_guest_seed.py --clear

原理：把数据集的 user_id 转给 `system` 账号（那个专门承接"不属于任何人"的账号）。
      GUEST_SEED_DATASET 指向它之后，游客复制走的是它，删游客不会动到模板本身。

★ 为什么不直接复用 demo 账号的数据集：
  游客复制时要做归属校验（get_dataset(ds_id, owner)）。挂在 demo 名下的话，
  哪天把 demo 删了，模板就跟着没了，游客全变成空账号。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config as cfg                      # noqa: E402
from app.core import auth as auth_mod              # noqa: E402
from app.core import db                            # noqa: E402


SYSTEM_UID = "u_system0001"
SYSTEM_NAME = "system"


def ensure_system() -> str:
    """确保 system 账号存在（它不可登录，只用来承接归属）。"""
    u = db.get_user_by_name(SYSTEM_NAME)
    if u:
        return u["id"]
    # 密码哈希用一个随机串算，原文丢弃 → 永远无法登录
    db.create_user(SYSTEM_UID, SYSTEM_NAME, auth_mod.guest_pass_hash(),
                   email="", role="user")
    return SYSTEM_UID


def set_env_value(key: str, value: str) -> None:
    """只改 .env 里的一行，其余原样保留。"""
    path = ROOT / ".env"
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()

    out, seen = [], False
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k == key:
                out.append(f"{key}={value}")
                seen = True
                continue
        out.append(line)
    if not seen:
        out.append(f"{key}={value}")

    text = "\n".join(out).rstrip() + "\n"
    path.write_text(text, encoding="utf-8")


def show() -> int:
    ds = cfg.settings.GUEST_SEED_DATASET
    print(f"当前模板  GUEST_SEED_DATASET = {ds or '（未设置）'}")
    if not ds:
        print("  游客登录后只有内置因子，没有数据。")
        return 0
    sysu = db.get_user_by_name(SYSTEM_NAME)
    if not sysu:
        print("  [警告] system 账号不存在，复制会失败")
        return 1
    row = db.get_dataset(ds, sysu["id"])
    if not row:
        print(f"  [警告] {ds} 不存在，或不属于 system（归属错了，复制会失败）")
        cur = db.get_dataset(ds)
        if cur:
            owner = db.get_user(cur.get("user_id") or "")
            print(f"         它属于账号 {(owner or {}).get('username')}")
        return 1
    print(f"  {row['id']}  {row['name']}  "
          f"{row.get('n_codes')} 只 / {row.get('n_rows')} 行  "
          f"{row.get('start_date')} ~ {row.get('end_date')}")

    n_guest = db.count_guests()
    print(f"当前游客 {n_guest} 个；每个游客会复制一份 "
          f"≈{row.get('n_rows')} 行数据")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="设置游客演示数据模板")
    ap.add_argument("--from-user", help="数据集当前所属账号的用户名")
    ap.add_argument("--ds", help="数据集 id")
    ap.add_argument("--show", action="store_true", help="只查看当前模板")
    ap.add_argument("--clear", action="store_true", help="取消模板")
    args = ap.parse_args()

    if args.show:
        return show()

    if args.clear:
        set_env_value("QP_GUEST_SEED_DATASET", "")
        print("已取消游客演示数据（游客登录后只有内置因子）")
        return 0

    if not (args.from_user and args.ds):
        ap.print_help()
        print("\n至少需要 --from-user 和 --ds，或使用 --show / --clear")
        return 1

    owner = db.get_user_by_name(args.from_user)
    if not owner:
        print(f"[FAIL] 账号不存在：{args.from_user}")
        return 1
    row = db.get_dataset(args.ds, owner["id"])
    if not row:
        print(f"[FAIL] {args.from_user} 名下没有数据集 {args.ds}")
        print("       可用数据集：")
        for d in db.list_datasets(owner["id"]):
            print(f"         {d['id']}  {d['name']}  {d.get('n_rows')} 行")
        return 1

    from pathlib import Path as P
    prices = cfg.settings.DATA_DIR / args.ds / "prices"
    if not prices.is_dir():
        print(f"[FAIL] 数据集缺少 prices 目录：{prices}")
        return 1

    sys_uid = ensure_system()
    db.upsert_dataset(
        args.ds, sys_uid, row["name"], row["source"], row["root"],
        n_codes=int(row.get("n_codes") or 0),
        n_rows=int(row.get("n_rows") or 0),
        start_date=row.get("start_date") or "",
        end_date=row.get("end_date") or "",
        meta={**(row.get("meta") or {}), "guest_seed": True},
    )
    set_env_value("QP_GUEST_SEED_DATASET", args.ds)

    print(f"[OK] 已把 {args.ds}（{row['name']}）转为 system 名下的游客模板")
    print(f"     .env 已写入 QP_GUEST_SEED_DATASET={args.ds}")
    print(f"     重启服务后生效：python run.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())