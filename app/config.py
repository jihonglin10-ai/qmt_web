# -*- coding: utf-8 -*-
"""全局配置（零额外依赖：.env + 环境变量 + 默认值）。

配置优先级（高 → 低）：
    1. 命令行参数（run.py --db mysql --mysql-password xxx）
    2. 环境变量（shell 里 export / 临时前缀）
    3. 项目根目录的 .env 文件
    4. 本文件里的默认值

★ 数据库后端可切换：
    QP_DB_BACKEND=mysql    → 生产/多用户（推荐）
    QP_DB_BACKEND=sqlite   → 单机零依赖（默认，开箱即跑）

MySQL 连接失败时**不会静默降级**——直接报错退出，
避免"以为在用 MySQL，其实写进了本地 SQLite"这种最难排查的事故。
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# .env 里真正提供了值的键（用于启动日志如实标注来源）
_FROM_ENV_FILE: set[str] = set()

# 命令行显式覆盖的键（run.py 通过 _QP_CLI_KEYS 传进来）
_FROM_CLI: set[str] = {
    k.strip() for k in os.environ.get("_QP_CLI_KEYS", "").split(",") if k.strip()
}


def _load_env_file() -> None:
    """读取项目根目录的 .env（极简实现，零依赖）。

    规则：
      - 只认 `KEY=VALUE`；空行与 `#` 注释跳过；行内 `#` **不**当注释
        （密码里可能带 #，按 INI 习惯处理反而会把密码截断）
      - 值两侧成对的引号会被剥掉，方便写带空格的路径
      - ★ 已存在的环境变量优先 —— .env 只做"补位"，不覆盖。
        这样 `QP_MYSQL_PASSWORD=xxx python run.py` 的临时覆盖仍然有效，
        也不会因为 .env 里有条老配置就把 shell 里显式传的值盖回去。
    """
    f = BASE_DIR / ".env"
    if not f.is_file():
        return
    try:
        # .env 一律按 UTF-8 读；老 Windows 记事本存成 GBK 的情况兜一下
        text = f.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = f.read_text(encoding="gb18030", errors="replace")
    except OSError:
        return
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, _, val = s.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
            # 记下来源，启动日志才能如实标注"这条是从 .env 读的"
            _FROM_ENV_FILE.add(key)


# ★ 必须在 Settings 类定义之前调用：字段是类属性，导入即求值，
#   之后再改 os.environ 不会回灌到 settings。
_load_env_file()


def _env_path(key: str, default: Path) -> Path:
    raw = os.environ.get(key)
    return Path(raw).expanduser() if raw else default


def _env_bool(key: str, default: bool = False) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_str(key: str, default: str = "") -> str:
    raw = os.environ.get(key)
    return raw.strip() if raw is not None else default


def _env_float(key: str, default: float = 0.0) -> float:
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


class Settings:
    """应用级配置。所有路径均可用环境变量覆盖，便于从这台机器迁到服务器。"""

    APP_NAME: str = "QuantPulse"
    VERSION: str = "1.6.0"

    BASE_DIR: Path = BASE_DIR
    ENV_FILE: Path = BASE_DIR / ".env"
    STORAGE_DIR: Path = _env_path("QP_STORAGE", BASE_DIR / "storage")
    DATA_DIR: Path = STORAGE_DIR / "data"
    FACTOR_DIR: Path = STORAGE_DIR / "factors"
    BACKTEST_DIR: Path = STORAGE_DIR / "backtests"
    KEY_DIR: Path = STORAGE_DIR / "keys"
    DB_PATH: Path = STORAGE_DIR / "quantpulse.db"
    STATIC_DIR: Path = BASE_DIR / "app" / "static"

    # ------------------------------------------------------------------ 隔离
    # 对 iQuant datadir 的直读策略。网站与国信客户端共用同一个数据目录，
    # 无节制的读取会让平台变卡、甚至撞上客户端正在写的文件。
    #
    #   on  —— 允许读，但只读 + 并发上限 2 + 撞占用时重试（默认）
    #   off —— 一律不读。已导入数据集的回测照常，只是不再碰磁盘
    #
    # 想彻底隔离：先导入数据集（复制到 STORAGE_DIR），再把它设成 off。
    DATADIR_ACCESS: str = _env_str("QP_DATADIR_ACCESS", "on").lower()
    # 两次读取之间的最小间隔（毫秒）。设 8~15 能明显给 iQuant 的 IO 让路。
    DATADIR_MIN_INTERVAL_MS: float = _env_float("QP_DATADIR_MIN_INTERVAL_MS", 0.0)

    # ------------------------------------------------------------ 数据库
    DB_BACKEND: str = os.environ.get("QP_DB_BACKEND", "sqlite").strip().lower()

    # 启动时用于日志：区分"从 .env 读的" 和 "默认值"
    DB_BACKEND_EXPLICIT: bool = "QP_DB_BACKEND" in os.environ

    MYSQL_HOST: str = os.environ.get("QP_MYSQL_HOST", "127.0.0.1")
    MYSQL_PORT: int = int(os.environ.get("QP_MYSQL_PORT", "3306"))
    MYSQL_USER: str = os.environ.get("QP_MYSQL_USER", "root")
    MYSQL_PASSWORD: str = os.environ.get("QP_MYSQL_PASSWORD", "")
    MYSQL_DB: str = os.environ.get("QP_MYSQL_DB", "quantpulse")
    MYSQL_CHARSET: str = "utf8mb4"
    MYSQL_POOL_SIZE: int = int(os.environ.get("QP_MYSQL_POOL", "8"))

    def validate(self) -> None:
        """配置合法性检查：宁可启动就炸，也别跑到半夜才发现连错库。

        注意：Settings 是普通类（没有 dataclass 的 __post_init__ 钩子），
        所以由本文件末尾的 `settings.validate()` 显式调用。
        """
        if self.DB_BACKEND not in ("sqlite", "mysql"):
            raise SystemExit(
                f"QP_DB_BACKEND 只能是 sqlite 或 mysql，当前是 "
                f"{self.DB_BACKEND!r}（改 .env 里的 QP_DB_BACKEND）")
        if self.use_mysql and not self.MYSQL_PASSWORD:
            raise SystemExit(
                "选了 MySQL 后端但没给密码。在 .env 里填 QP_MYSQL_PASSWORD=xxx，"
                "或启动时传 --mysql-password xxx。\n"
                "  想先零依赖跑起来：QP_DB_BACKEND=sqlite")
        if not 1 <= self.MYSQL_POOL_SIZE <= 64:
            raise SystemExit(f"QP_MYSQL_POOL 应在 1~64，当前 {self.MYSQL_POOL_SIZE}")
        if not 1 <= self.GUEST_TTL_HOURS <= 168:
            raise SystemExit(f"QP_GUEST_TTL_HOURS 应在 1~168，当前 {self.GUEST_TTL_HOURS}")
        if not 1 <= self.GUEST_MAX <= 500:
            raise SystemExit(f"QP_GUEST_MAX 应在 1~500，当前 {self.GUEST_MAX}")

    # ------------------------------------------------------------ 认证
    # 首次启动自动生成并落盘到 storage/keys/jwt.key，之后一直复用。
    JWT_SECRET_FILE: Path = KEY_DIR / "jwt.key"
    TOKEN_TTL_HOURS: int = int(os.environ.get("QP_TOKEN_TTL_HOURS", "168"))
    ALLOW_REGISTER: bool = _env_bool("QP_ALLOW_REGISTER", True)
    # 是否开放"游客模式"：不注册也能体验全部功能。
    # ★ 实现方式是给每个游客发一个**一次性临时账号**（role=guest），
    #   而不是让所有人共用一个 demo 账号 —— 共用的话 A 能看到 B 的数据集。
    ALLOW_GUEST: bool = _env_bool("QP_ALLOW_GUEST", True)
    # 游客账号存活时长（小时）。到期由后台清理线程连同其数据一起删掉。
    GUEST_TTL_HOURS: int = int(os.environ.get("QP_GUEST_TTL_HOURS", "12"))
    # 同时存在的游客账号上限。超了就让对方先注册，避免磁盘被撑爆。
    GUEST_MAX: int = int(os.environ.get("QP_GUEST_MAX", "20"))
    # 单个游客最多能建几个数据集（含系统送的那份演示数据）
    GUEST_MAX_DATASETS: int = int(os.environ.get("QP_GUEST_MAX_DATASETS", "3"))
    # 游客在线拉数据的单次标的数上限（防止被当成免费爬虫代理）
    GUEST_MAX_SYMBOLS: int = int(os.environ.get("QP_GUEST_MAX_SYMBOLS", "120"))
    # 游客进站时，若存在这个账号的数据集，就复制一份给他（0 = 不送）
    GUEST_SEED_DATASET: str = os.environ.get("QP_GUEST_SEED_DATASET", "")

    # ---------------- 交易域 ----------------
    # 策略调度线程。关掉之后策略只能在页面里手动"立即运行"，
    # 适合调试或不想让程序自动下单的场景。
    ENABLE_SCHEDULER: bool = _env_bool("QP_ENABLE_SCHEDULER", True)
    # 是否开放"游客只读"（无 token 也能看文档、但看不到任何数据）
    ALLOW_ANONYMOUS_DOCS: bool = _env_bool("QP_ALLOW_ANONYMOUS_DOCS", True)

    # iQuant 本地数据目录（用户填本机路径即可复用平台已下载的 DAT）
    IQUANT_DATADIR: Path = _env_path(
        "QP_IQUANT_DATADIR", Path(r"D:/国信iQuant策略交易平台/datadir")
    )

    # 单次导入的最大股票数（0 = 不限制）
    IMPORT_MAX_SYMBOLS: int = int(os.environ.get("QP_IMPORT_MAX", "0"))
    IMPORT_WORKERS: int = int(os.environ.get("QP_IMPORT_WORKERS", "8"))

    # 在线数据源（东财/新浪/腾讯）并发与限速，避免被风控
    SOURCE_WORKERS: int = int(os.environ.get("QP_SOURCE_WORKERS", "4"))
    SOURCE_QPS_DELAY: float = float(os.environ.get("QP_SOURCE_DELAY", "0.12"))

    # 回测默认参数
    # ★ 中性玩具档位：只为了让新用户点一下就有结果，不代表任何实盘口径。
    DEFAULT_CAPITAL: float = 100_000.0
    DEFAULT_FEE_BPS: float = 2.5        # 单边佣金（万分之2.5）
    DEFAULT_STAMP_BPS: float = 5.0      # 卖出印花税（万分之5）
    DEFAULT_SLIP_BPS: float = 5.0       # 单边滑点

    # AI 助手
    AI_TIMEOUT: int = 180
    AI_MAX_TOKENS: int = 3000

    def ensure_dirs(self) -> None:
        for p in (self.STORAGE_DIR, self.DATA_DIR, self.FACTOR_DIR,
                  self.BACKTEST_DIR, self.KEY_DIR):
            p.mkdir(parents=True, exist_ok=True)

    @property
    def use_mysql(self) -> bool:
        return self.DB_BACKEND == "mysql"

    @property
    def mysql_dsn(self) -> str:
        """脱敏的连接描述，用于启动日志与错误提示（不含密码）。"""
        if not self.use_mysql:
            return f"sqlite:///{self.DB_PATH}"
        return (f"mysql://{self.MYSQL_USER}@{self.MYSQL_HOST}:"
                f"{self.MYSQL_PORT}/{self.MYSQL_DB}")

    def public_dict(self) -> dict:
        """可以安全暴露给前端的配置（绝不含密码）。"""
        return {
            "app": self.APP_NAME,
            "version": self.VERSION,
            "db_backend": self.DB_BACKEND,
            "allow_register": self.ALLOW_REGISTER,
            "datadir": str(self.IQUANT_DATADIR),
            "datadir_exists": self.IQUANT_DATADIR.is_dir(),
            "storage": str(self.STORAGE_DIR),
        }

    def db_banner(self) -> str:
        """启动横幅那一行，带后端来源，便于一眼看出用的是哪套库。

        来源判定顺序与真实优先级一致：命令行 > shell 环境变量 > .env > 默认值。
        """
        if "QP_DB_BACKEND" in _FROM_CLI:
            src = "命令行"
        elif "QP_DB_BACKEND" in _FROM_ENV_FILE:
            src = ".env"
        elif "QP_DB_BACKEND" in os.environ:
            src = "环境变量"
        else:
            src = "默认值"
        return f"{self.mysql_dsn}    (来源 {src})"


settings = Settings()
settings.validate()
settings.ensure_dirs()