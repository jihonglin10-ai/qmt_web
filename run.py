# -*- coding: utf-8 -*-
"""QuantPulse 启动入口。

用法：
    python run.py                      # 用 .env 里的配置（推荐）
    python run.py --db mysql           # 本次强制用 MySQL
    python run.py --db sqlite          # 本次强制用 SQLite
    python run.py --mysql-password xx  # 临时覆盖密码，不写进 .env
    python run.py --port 9000          # 换端口
    python run.py --host 0.0.0.0       # 局域网内其它设备可访问
    python run.py --reload             # 开发模式（改代码自动重启）
    python run.py --check              # 只体检配置与数据库连通性，不启动服务
    python run.py --write-env          # 把当前命令行参数写进 .env 并退出

首次运行会自动建目录、建库、写入内置因子种子。

★ 顺序很重要：命令行参数必须**在 import app.config 之前**写进 os.environ。
   app.config 里的 Settings 是普通类的类属性，模块导入的那一刻就求值完了，
   之后再改 os.environ 不会回灌——所以不能先 import 再设环境变量。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------- 参数定义
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="QuantPulse 量化研究终端",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="配置优先级：命令行 > 环境变量 > .env > 默认值",
    )
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址（0.0.0.0 = 允许局域网访问）")
    ap.add_argument("--port", type=int, default=8899, help="端口")
    ap.add_argument("--reload", action="store_true", help="开发模式（热重载）")
    ap.add_argument("--workers", type=int, default=1,
                    help="进程数。★ 任务队列是进程内线程池，"
                         "多进程会让任务状态不同步，建议保持 1")

    g = ap.add_argument_group("数据库")
    g.add_argument("--db", choices=("sqlite", "mysql"),
                   help="数据库后端（覆盖 .env 里的 QP_DB_BACKEND）")
    g.add_argument("--mysql-host", help="MySQL 主机，默认 127.0.0.1")
    g.add_argument("--mysql-port", type=int, help="MySQL 端口，默认 3306")
    g.add_argument("--mysql-user", help="MySQL 用户名，默认 root")
    g.add_argument("--mysql-password", help="MySQL 密码（也可写进 .env）")
    g.add_argument("--mysql-db", help="MySQL 库名，默认 quantpulse")

    ap.add_argument("--check", action="store_true",
                    help="只体检（配置 + 数据库连通性），不启动服务")
    ap.add_argument("--write-env", action="store_true",
                    help="把命令行里的数据库配置写进 .env 后退出")
    return ap


# ---------------------------------------------------------------- 环境注入
_CLI_TO_ENV = {
    "db": "QP_DB_BACKEND",
    "mysql_host": "QP_MYSQL_HOST",
    "mysql_port": "QP_MYSQL_PORT",
    "mysql_user": "QP_MYSQL_USER",
    "mysql_password": "QP_MYSQL_PASSWORD",
    "mysql_db": "QP_MYSQL_DB",
}


def apply_cli_env(args: argparse.Namespace) -> list[str]:
    """把命令行参数写进 os.environ，返回被覆盖的键名（用于日志）。

    ★ 除了写真正的配置键，还写一个下划线前缀的 `_QP_CLI_KEYS`，
      让 app.config 能分辨"这个值来自命令行还是 .env"。
      config 是在本函数执行完之后才被 import 的，所以这时写一定来得及。
    """
    touched: list[str] = []
    for attr, key in _CLI_TO_ENV.items():
        val = getattr(args, attr, None)
        if val is None:
            continue
        os.environ[key] = str(val)
        touched.append(key)
    if touched:
        os.environ["_QP_CLI_KEYS"] = ",".join(touched)
    return touched


def write_env_file(args: argparse.Namespace) -> int:
    """把命令行给出的数据库配置持久化到 .env。

    只写用户显式传了的键，其余行原样保留 —— 不能整个文件重写，
    否则 .env 里别人手填的其它配置（比如 QP_ALLOW_REGISTER）会被抹掉。
    """
    env_path = ROOT / ".env"
    updates: dict[str, str] = {}
    for attr, key in _CLI_TO_ENV.items():
        val = getattr(args, attr, None)
        if val is not None:
            updates[key] = str(val)

    if not updates:
        print("没有可写入的数据库参数。示例：")
        print("  python run.py --db mysql --mysql-password 你的密码 --write-env")
        return 1

    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                out.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")

    header = ("# QuantPulse 本地配置。★ 含数据库密码，不要提交到版本库。\n"
              "# 优先级低于 shell 环境变量，高于代码里的默认值。\n")
    text = "\n".join(out).rstrip() + "\n"
    if not env_path.is_file():
        text = header + text
    env_path.write_text(text, encoding="utf-8")

    try:                      # 尽量收紧权限（Windows 上基本是 no-op）
        os.chmod(env_path, 0o600)
    except OSError:
        pass

    masked = {k: ("***" if "PASSWORD" in k else v) for k, v in updates.items()}
    print(f"已写入 {env_path}")
    for k, v in masked.items():
        print(f"  {k}={v}")
    print("下次直接 `python run.py` 即可，不必再带参数。")
    return 0


def do_check() -> int:
    """体检：配置合法性 + 数据库连通性。返回退出码。"""
    from app import config as cfg
    s = cfg.settings

    print("=" * 64)
    print(f"  {s.APP_NAME} v{s.VERSION} · 配置体检")
    print("=" * 64)
    print(f"  工作目录  {s.BASE_DIR}")
    print(f"  .env      {s.ENV_FILE}"
          f"{'' if s.ENV_FILE.is_file() else '   (不存在，用默认值)'}")
    print(f"  数据库    {s.db_banner()}")
    print(f"  存储目录  {s.STORAGE_DIR}")
    print(f"  iQuant 数据  {s.IQUANT_DATADIR} "
          f"{'[存在]' if s.IQUANT_DATADIR.is_dir() else '[不存在]'}")
    print(f"  注册开关  {'开' if s.ALLOW_REGISTER else '关'}")
    print(f"  游客模式  {'开' if s.ALLOW_GUEST else '关'}"
          + (f"（上限 {s.GUEST_MAX} 个，保留 {s.GUEST_TTL_HOURS} 小时）"
             if s.ALLOW_GUEST else ""))
    print("-" * 64)

    try:
        from app.core import db
        h = db.db_health()
    except Exception as e:                    # noqa: BLE001
        print(f"  [FAIL] 数据库不可用：{type(e).__name__}: {e}")
        print(f"  连接串：{s.mysql_dsn}")
        return 2

    if not h.get("ok"):
        print(f"  [FAIL] {h.get('error')}")
        print(f"  连接串：{s.mysql_dsn}")
        return 2

    print(f"  [OK]   后端 {h.get('backend')}，用户数 {h.get('n_users')}")
    print(f"  [OK]   连接串 {s.mysql_dsn}")
    print("=" * 64)
    print("  配置可用，直接 `python run.py` 启动。")
    return 0


def main() -> None:
    args = build_parser().parse_args()

    # ★ 先注入环境变量，再 import 任何 app.* 模块
    touched = apply_cli_env(args)

    if args.write_env:
        sys.exit(write_env_file(args))

    if args.check:
        sys.exit(do_check())

    try:
        import uvicorn
    except ImportError:
        print("缺少依赖：uvicorn。请先执行  pip install -r requirements.txt")
        sys.exit(1)

    # 这里才 import config，此时 env 已就位
    from app import config as cfg
    s = cfg.settings

    print("=" * 64)
    print(f"  {s.APP_NAME} v{s.VERSION} · 量化研究终端")
    print(f"  访问地址  http://{args.host}:{args.port}")
    print(f"  工作目录  {ROOT}")
    print(f"  数据库    {s.db_banner()}")
    print(f"  注册入口  {'开放' if s.ALLOW_REGISTER else '关闭'}")
    print(f"  游客模式  {'开放' if s.ALLOW_GUEST else '关闭'}"
          + (f"（{s.GUEST_MAX} 个 · {s.GUEST_TTL_HOURS}h）"
             if s.ALLOW_GUEST else ""))
    if touched:
        print(f"  本次覆盖  {', '.join(touched)}（来自命令行）")
    print("=" * 64)

    if args.reload:
        uvicorn.run("app.main:app", host=args.host, port=args.port,
                    reload=True, reload_dirs=[str(ROOT / "app")])
    else:
        uvicorn.run("app.main:app", host=args.host, port=args.port,
                    workers=args.workers)


if __name__ == "__main__":
    main()