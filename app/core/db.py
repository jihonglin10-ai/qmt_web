# -*- coding: utf-8 -*-
"""元数据层：MySQL / SQLite 双后端，零 ORM。

只放「小而结构化的东西」：用户、数据集清单、因子库、回测记录、AI 配置、任务队列。
大块数据（行情面板、净值曲线）一律落 parquet，数据库里只存路径与摘要。

设计要点
--------
1. **方言差异集中在这一个文件里**：业务代码只调用本模块的函数，
   不关心底层是 MySQL 还是 SQLite。
2. **占位符统一写 `?`**，MySQL 侧在执行前替换成 `%s`
   （注意：不能无脑 replace，字符串字面量里的 `?` 会被误伤，
   所以用一个小状态机只替换引号外的 `?`）。
3. **UPSERT 语义统一**：MySQL 用 `ON DUPLICATE KEY UPDATE`，
   SQLite 用 `ON CONFLICT ... DO UPDATE`，各自写清楚。
4. **用户隔离**：除 users 表外，所有业务表都带 `user_id`，
   查询一律加 `WHERE user_id=?`。宁可多写一个条件，也不要漏。
5. **连接池**：MySQL 用 Queue 自建轻量池（不引入 SQLAlchemy）；
   SQLite 每次新建连接（打开开销极低）。
"""
from __future__ import annotations

import json
import queue
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from ..config import settings

_lock = threading.RLock()

# ============================================================================
# schema
# ============================================================================
# 说明：这里刻意只写"两种后端都认"的最基础类型。
# 时间统一用 VARCHAR(19) 存 'YYYY-MM-DD HH:MM:SS'（不用 TIMESTAMP，
# 免得 MySQL 时区转换把回测时间戳弄错）。
SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email         TEXT DEFAULT '',
    pass_hash     TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS datasets (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    source      TEXT NOT NULL,
    root        TEXT NOT NULL,
    n_codes     INTEGER DEFAULT 0,
    n_rows      INTEGER DEFAULT 0,
    start_date  TEXT,
    end_date    TEXT,
    meta        TEXT DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS symbols (
    dataset_id  TEXT NOT NULL,
    code        TEXT NOT NULL,
    name        TEXT DEFAULT '',
    `rows`      INTEGER DEFAULT 0,
    first_date  TEXT,
    last_date   TEXT,
    PRIMARY KEY (dataset_id, code)
);

CREATE TABLE IF NOT EXISTS factors (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    expression  TEXT NOT NULL,
    description TEXT DEFAULT '',
    category    TEXT DEFAULT 'custom',
    direction   INTEGER DEFAULT 1,
    source      TEXT DEFAULT 'user',
    metrics     TEXT DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backtests (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    dataset_id  TEXT,
    config      TEXT DEFAULT '{}',
    result      TEXT DEFAULT '{}',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_configs (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    base_url    TEXT NOT NULL,
    model       TEXT NOT NULL,
    key_cipher  TEXT DEFAULT '',
    is_active   INTEGER DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued',
    progress    REAL DEFAULT 0,
    message     TEXT DEFAULT '',
    payload     TEXT DEFAULT '{}',
    result      TEXT DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ds_user    ON datasets(user_id);
CREATE INDEX IF NOT EXISTS idx_fac_user   ON factors(user_id);
CREATE INDEX IF NOT EXISTS idx_bt_user    ON backtests(user_id);
CREATE INDEX IF NOT EXISTS idx_bt_created ON backtests(created_at);
CREATE INDEX IF NOT EXISTS idx_task_user  ON tasks(user_id);
CREATE INDEX IF NOT EXISTS idx_task_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_symbols_ds ON symbols(dataset_id);

-- ---------------------------------------------------------------- 交易域
-- 说明：交易域所有表都带 user_id，且查询一律 user_id 参与 WHERE。
-- 委托/持仓是"钱相关"的表，隔离漏一个就是串户，这里不留后门。

CREATE TABLE IF NOT EXISTS broker_configs (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,                 -- paper | qmt_bridge | http
    config_enc  TEXT DEFAULT '',               -- Fernet 密文，明文永不落库也永不回传
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategies (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    dataset_id  TEXT DEFAULT '',
    broker_id   TEXT DEFAULT '',
    config      TEXT NOT NULL DEFAULT '{}',    -- 表单配置 JSON
    status      TEXT NOT NULL DEFAULT 'draft', -- draft | running | paused
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_state (
    strategy_id   TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL,
    last_run_bar  TEXT DEFAULT '',
    last_run_at   TEXT DEFAULT '',
    target_json   TEXT DEFAULT '[]',
    peak_nav      REAL DEFAULT 0,
    halt_until    TEXT DEFAULT '',
    run_count     INTEGER NOT NULL DEFAULT 0,
    note          TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS orders (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    strategy_id TEXT DEFAULT '',
    broker_id   TEXT DEFAULT '',
    code        TEXT NOT NULL,
    side        TEXT NOT NULL,                 -- buy | sell
    qty         REAL NOT NULL,
    price       REAL DEFAULT 0,
    filled      REAL NOT NULL DEFAULT 0,
    avg_price   REAL DEFAULT 0,
    fee         REAL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'new',   -- new|submitted|filled|cancelled|rejected
    broker_oid  TEXT DEFAULT '',
    reason      TEXT DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    broker_id    TEXT NOT NULL,
    code         TEXT NOT NULL,
    qty          REAL NOT NULL,
    avail_qty    REAL NOT NULL DEFAULT 0,
    cost         REAL DEFAULT 0,
    last_price   REAL DEFAULT 0,
    market_value REAL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS equity_curve (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    strategy_id  TEXT NOT NULL,
    ts           TEXT NOT NULL,
    nav          REAL NOT NULL,
    cash         REAL DEFAULT 0,
    market_value REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS journal (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    strategy_id TEXT DEFAULT '',
    ts          TEXT NOT NULL,
    level       TEXT NOT NULL DEFAULT 'info',
    event       TEXT NOT NULL,
    detail      TEXT DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_broker_user  ON broker_configs(user_id);
CREATE INDEX IF NOT EXISTS idx_strat_user   ON strategies(user_id);
CREATE INDEX IF NOT EXISTS idx_order_user   ON orders(user_id);
CREATE INDEX IF NOT EXISTS idx_order_strat  ON orders(strategy_id);
CREATE INDEX IF NOT EXISTS idx_order_ts     ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_pos_user     ON positions(user_id);
CREATE INDEX IF NOT EXISTS idx_pos_broker   ON positions(broker_id);
CREATE INDEX IF NOT EXISTS idx_eq_strat     ON equity_curve(strategy_id);
CREATE INDEX IF NOT EXISTS idx_journal_str  ON journal(strategy_id);
CREATE INDEX IF NOT EXISTS idx_journal_ts    ON journal(ts);
"""

# MySQL 用 InnoDB + utf8mb4；索引在 CREATE TABLE 内联声明，
# 这样重复执行也不会报 "Duplicate key name"。
MYSQL_DDL = [
    """CREATE TABLE IF NOT EXISTS users (
        id            VARCHAR(64) PRIMARY KEY,
        username      VARCHAR(64) NOT NULL,
        email         VARCHAR(190) DEFAULT '',
        pass_hash     VARCHAR(255) NOT NULL,
        role          VARCHAR(16) NOT NULL DEFAULT 'user',
        is_active     TINYINT NOT NULL DEFAULT 1,
        created_at    VARCHAR(19) NOT NULL,
        last_login_at VARCHAR(19) DEFAULT '',
        UNIQUE KEY uk_users_username (username)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS datasets (
        id         VARCHAR(64) PRIMARY KEY,
        user_id    VARCHAR(64) NOT NULL,
        name       VARCHAR(190) NOT NULL,
        source     VARCHAR(64) NOT NULL,
        root       VARCHAR(512) NOT NULL,
        n_codes    INT DEFAULT 0,
        n_rows     BIGINT DEFAULT 0,
        start_date VARCHAR(19),
        end_date   VARCHAR(19),
        meta       MEDIUMTEXT,
        created_at VARCHAR(19) NOT NULL,
        updated_at VARCHAR(19) NOT NULL,
        KEY idx_ds_user (user_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS symbols (
        dataset_id VARCHAR(64) NOT NULL,
        code       VARCHAR(32) NOT NULL,
        name       VARCHAR(64) DEFAULT '',
        `rows`     INT DEFAULT 0,
        first_date VARCHAR(19),
        last_date  VARCHAR(19),
        PRIMARY KEY (dataset_id, code)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS factors (
        id          VARCHAR(64) PRIMARY KEY,
        user_id     VARCHAR(64) NOT NULL,
        name        VARCHAR(190) NOT NULL,
        expression  TEXT NOT NULL,
        description TEXT,
        category    VARCHAR(64) DEFAULT 'custom',
        direction   INT DEFAULT 1,
        source      VARCHAR(32) DEFAULT 'user',
        metrics     MEDIUMTEXT,
        created_at  VARCHAR(19) NOT NULL,
        updated_at  VARCHAR(19) NOT NULL,
        KEY idx_fac_user (user_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS backtests (
        id         VARCHAR(64) PRIMARY KEY,
        user_id    VARCHAR(64) NOT NULL,
        name       VARCHAR(190) NOT NULL,
        dataset_id VARCHAR(64),
        config     MEDIUMTEXT,
        result     LONGTEXT,
        created_at VARCHAR(19) NOT NULL,
        KEY idx_bt_user (user_id),
        KEY idx_bt_created (created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS ai_configs (
        id         VARCHAR(64) PRIMARY KEY,
        user_id    VARCHAR(64) NOT NULL,
        name       VARCHAR(190) NOT NULL,
        base_url   VARCHAR(512) NOT NULL,
        model      VARCHAR(190) NOT NULL,
        key_cipher TEXT,
        is_active  TINYINT DEFAULT 0,
        created_at VARCHAR(19) NOT NULL,
        KEY idx_ai_user (user_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS tasks (
        id         VARCHAR(64) PRIMARY KEY,
        user_id    VARCHAR(64) NOT NULL,
        kind       VARCHAR(64) NOT NULL,
        status     VARCHAR(16) NOT NULL DEFAULT 'queued',
        progress   DOUBLE DEFAULT 0,
        message    TEXT,
        payload    MEDIUMTEXT,
        result     LONGTEXT,
        created_at VARCHAR(19) NOT NULL,
        updated_at VARCHAR(19) NOT NULL,
        KEY idx_task_user (user_id),
        KEY idx_task_status (status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    # ------------------------------------------------------------ 交易域
    """CREATE TABLE IF NOT EXISTS broker_configs (
        id          VARCHAR(64) PRIMARY KEY,
        user_id     VARCHAR(64) NOT NULL,
        name        VARCHAR(128) NOT NULL,
        kind        VARCHAR(16) NOT NULL,
        config_enc  MEDIUMTEXT,
        is_default  INT NOT NULL DEFAULT 0,
        created_at  VARCHAR(19) NOT NULL,
        updated_at  VARCHAR(19) NOT NULL,
        KEY idx_broker_user (user_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS strategies (
        id          VARCHAR(64) PRIMARY KEY,
        user_id     VARCHAR(64) NOT NULL,
        name        VARCHAR(128) NOT NULL,
        dataset_id  VARCHAR(64) DEFAULT '',
        broker_id   VARCHAR(64) DEFAULT '',
        config      LONGTEXT,
        status      VARCHAR(16) NOT NULL DEFAULT 'draft',
        created_at  VARCHAR(19) NOT NULL,
        updated_at  VARCHAR(19) NOT NULL,
        KEY idx_strat_user (user_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS strategy_state (
        strategy_id   VARCHAR(64) PRIMARY KEY,
        user_id       VARCHAR(64) NOT NULL,
        last_run_bar  VARCHAR(10) DEFAULT '',
        last_run_at   VARCHAR(19) DEFAULT '',
        target_json   LONGTEXT,
        peak_nav      DOUBLE DEFAULT 0,
        halt_until    VARCHAR(19) DEFAULT '',
        run_count     INT NOT NULL DEFAULT 0,
        note          TEXT,
        KEY idx_state_user (user_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS orders (
        id          VARCHAR(64) PRIMARY KEY,
        user_id     VARCHAR(64) NOT NULL,
        strategy_id VARCHAR(64) DEFAULT '',
        broker_id   VARCHAR(64) DEFAULT '',
        code        VARCHAR(32) NOT NULL,
        side        VARCHAR(8) NOT NULL,
        qty         DOUBLE NOT NULL,
        price       DOUBLE DEFAULT 0,
        filled      DOUBLE NOT NULL DEFAULT 0,
        avg_price   DOUBLE DEFAULT 0,
        fee         DOUBLE DEFAULT 0,
        status      VARCHAR(16) NOT NULL DEFAULT 'new',
        broker_oid  VARCHAR(64) DEFAULT '',
        reason      TEXT,
        created_at  VARCHAR(19) NOT NULL,
        updated_at  VARCHAR(19) NOT NULL,
        KEY idx_order_user (user_id),
        KEY idx_order_strat (strategy_id),
        KEY idx_order_ts (created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS positions (
        id           VARCHAR(64) PRIMARY KEY,
        user_id      VARCHAR(64) NOT NULL,
        broker_id    VARCHAR(64) NOT NULL,
        code         VARCHAR(32) NOT NULL,
        qty          DOUBLE NOT NULL,
        avail_qty    DOUBLE NOT NULL DEFAULT 0,
        cost         DOUBLE DEFAULT 0,
        last_price   DOUBLE DEFAULT 0,
        market_value DOUBLE DEFAULT 0,
        updated_at   VARCHAR(19) NOT NULL,
        KEY idx_pos_user (user_id),
        KEY idx_pos_broker (broker_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS equity_curve (
        id           VARCHAR(64) PRIMARY KEY,
        user_id      VARCHAR(64) NOT NULL,
        strategy_id  VARCHAR(64) NOT NULL,
        ts           VARCHAR(19) NOT NULL,
        nav          DOUBLE NOT NULL,
        cash         DOUBLE DEFAULT 0,
        market_value DOUBLE DEFAULT 0,
        KEY idx_eq_strat (strategy_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

    """CREATE TABLE IF NOT EXISTS journal (
        id          VARCHAR(64) PRIMARY KEY,
        user_id     VARCHAR(64) NOT NULL,
        strategy_id VARCHAR(64) DEFAULT '',
        ts          VARCHAR(19) NOT NULL,
        level       VARCHAR(16) NOT NULL DEFAULT 'info',
        event       VARCHAR(64) NOT NULL,
        detail      MEDIUMTEXT,
        KEY idx_journal_str (strategy_id),
        KEY idx_journal_ts (ts)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]


# ============================================================================
# 公共工具
# ============================================================================
def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:12]
    return f"{prefix}{raw}" if prefix else raw


def _json(v: Any) -> str:
    return json.dumps(v or {}, ensure_ascii=False)


# ============================================================================
# 占位符转换：SQLite 的 ? → MySQL 的 %s（跳过引号内的 ?）
# ============================================================================
def _to_mysql_placeholders(sql: str) -> str:
    out = []
    quote = ""
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                # 处理 '' 转义：SQL 里两个连续的引号表示一个字面引号
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = ""
            elif ch == "\\" and i + 1 < n:
                out.append(sql[i + 1])
                i += 2
                continue
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            # 防止 pymysql 把 SQL 里的 % 当格式化符
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


# ============================================================================
# MySQL 轻量连接池
# ============================================================================
class _MySQLPool:
    """Queue 版连接池。MySQL 建连接比 SQLite 贵得多，必须复用。"""

    def __init__(self, size: int) -> None:
        self._q: queue.LifoQueue = queue.LifoQueue(maxsize=size)
        self._size = size
        self._created = 0
        self._lk = threading.Lock()
        self._broken = False

    def _connect(self):
        import pymysql
        from pymysql.cursors import DictCursor
        return pymysql.connect(
            host=settings.MYSQL_HOST,
            port=settings.MYSQL_PORT,
            user=settings.MYSQL_USER,
            password=settings.MYSQL_PASSWORD,
            database=settings.MYSQL_DB,
            charset=settings.MYSQL_CHARSET,
            cursorclass=DictCursor,
            autocommit=False,
            connect_timeout=10,
            read_timeout=120,
            write_timeout=120,
        )

    def acquire(self):
        try:
            return self._q.get_nowait()
        except queue.Empty:
            pass
        with self._lk:
            if self._created < self._size:
                self._created += 1
                try:
                    return self._connect()
                except Exception:
                    self._created -= 1
                    raise
        # 池满则阻塞等归还
        return self._q.get(timeout=30)

    def release(self, c) -> None:
        try:
            self._q.put_nowait(c)
        except queue.Full:
            try:
                c.close()
            except Exception:
                pass
            with self._lk:
                self._created -= 1

    def discard(self, c) -> None:
        try:
            c.close()
        except Exception:
            pass
        with self._lk:
            self._created -= 1

    def close_all(self) -> None:
        while True:
            try:
                c = self._q.get_nowait()
            except queue.Empty:
                break
            try:
                c.close()
            except Exception:
                pass


_pool: _MySQLPool | None = None
_pool_lk = threading.Lock()


def _get_pool() -> _MySQLPool:
    global _pool
    if _pool is None:
        with _pool_lk:
            if _pool is None:
                _pool = _MySQLPool(settings.MYSQL_POOL_SIZE)
    return _pool


# ============================================================================
# 统一游标包装：让 MySQL 的 DictCursor 与 SQLite 的 Row 用起来一致
# ============================================================================
class _Cur:
    """薄包装，统一 execute/fetchone/fetchall 的返回形态（都是 dict）。"""

    __slots__ = ("_c",)

    def __init__(self, cursor) -> None:
        self._c = cursor

    def execute(self, sql: str, args: tuple | list = ()) -> "_Cur":
        self._c.execute(_to_mysql_placeholders(sql), tuple(args))
        return self

    def executemany(self, sql: str, seq) -> "_Cur":
        self._c.executemany(_to_mysql_placeholders(sql), seq)
        return self

    def fetchone(self) -> dict | None:
        return self._c.fetchone()

    def fetchall(self) -> list[dict]:
        return list(self._c.fetchall())

    @property
    def rowcount(self) -> int:
        return self._c.rowcount

    @property
    def lastrowid(self):
        return self._c.lastrowid


@contextmanager
def conn() -> Iterator[_Cur]:
    """统一连接上下文。正常退出 commit，异常 rollback。"""
    if settings.use_mysql:
        pool = _get_pool()
        raw = pool.acquire()
        ok = False
        try:
            cur = _Cur(raw.cursor())
            yield cur
            raw.commit()
            ok = True
        except Exception:
            try:
                raw.rollback()
            except Exception:
                pass
            raise
        finally:
            if ok:
                pool.release(raw)
            else:
                pool.discard(raw)
    else:
        with _lock:
            c = sqlite3.connect(settings.DB_PATH, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            try:
                yield _SqliteCur(c)
                c.commit()
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()


class _SqliteCur(_Cur):
    """SQLite 侧同样返回 dict，屏蔽 Row 的差异。"""

    __slots__ = ("_raw",)

    def __init__(self, c: sqlite3.Connection) -> None:
        self._raw = c
        super().__init__(c.cursor())

    def execute(self, sql: str, args: tuple | list = ()) -> "_SqliteCur":
        self._c.execute(sql, tuple(args))
        return self

    def executemany(self, sql: str, seq) -> "_SqliteCur":
        self._c.executemany(sql, seq)
        return self

    def fetchone(self) -> dict | None:
        r = self._c.fetchone()
        return dict(r) if r is not None else None

    def fetchall(self) -> list[dict]:
        return [dict(r) for r in self._c.fetchall()]


# ============================================================================
# 初始化 / 健康检查
# ============================================================================
def init_db() -> None:
    if settings.use_mysql:
        _init_mysql()
    else:
        _init_sqlite()


def _init_sqlite() -> None:
    """建表 + 旧库自动迁移（v1.0 没有 user_id，升级时补齐）。"""
    with conn() as c:
        raw: sqlite3.Connection = c._raw
        # 1) 只建「库里还不存在」的表，避免 CREATE INDEX 引用尚不存在的列
        for stmt in _split_sql(SQLITE_SCHEMA):
            head = stmt.strip().upper()
            if head.startswith("CREATE TABLE"):
                raw.execute(stmt)
        # 2) 旧库补列
        _migrate_add_user_id(raw)
        # 3) 现在表结构完整了，再建索引
        for stmt in _split_sql(SQLITE_SCHEMA):
            if stmt.strip().upper().startswith("CREATE INDEX"):
                raw.execute(stmt)


def _split_sql(script: str) -> list[str]:
    return [s for s in script.split(";") if s.strip()]


def _migrate_add_user_id(raw: sqlite3.Connection) -> None:
    """给 v1.0 老表补 user_id（默认归给 system 用户），并建 system 用户。"""
    tables = ("datasets", "factors", "backtests", "ai_configs", "tasks")
    cur = raw.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
    if not cur.fetchone():
        return

    # 是否已存在 system 用户
    row = raw.execute(
        "SELECT id FROM users WHERE username='system'").fetchone()
    sys_id = row[0] if row else None
    if not sys_id:
        sys_id = "u_system0001"
        raw.execute(
            "INSERT INTO users (id,username,email,pass_hash,role,is_active,"
            "created_at,last_login_at) VALUES (?,?,?,?,?,1,?,'')",
            (sys_id, "system", "", _MIGRATED_LOCKED_HASH, "user",
             now_iso()))

    for t in tables:
        cols = {r[1] for r in raw.execute(f"PRAGMA table_info({t})").fetchall()}
        if not cols:
            continue                       # 表不存在
        if "user_id" not in cols:
            raw.execute(f"ALTER TABLE {t} ADD COLUMN user_id TEXT")
            raw.execute(f"UPDATE {t} SET user_id=? WHERE user_id IS NULL",
                        (sys_id,))


# system 账号的密码哈希：不可能被登录（随机占位），仅用于承接旧数据归属
_MIGRATED_LOCKED_HASH = (
    "pbkdf2_sha256$260000$bWlncmF0ZWQ$"
    "7Yb0dFqk9mQ0dW5jZ2VuZXJpY2xvY2tlZGFjY291bnQ="
)


def _init_mysql() -> None:
    """先确保库存在（连到 information_schema），再建表。"""
    import pymysql
    from pymysql.cursors import DictCursor

    dbname = settings.MYSQL_DB
    # 三步走：连服务器 → 建库 → 连库建表
    base = dict(host=settings.MYSQL_HOST, port=settings.MYSQL_PORT,
                user=settings.MYSQL_USER, password=settings.MYSQL_PASSWORD,
                charset=settings.MYSQL_CHARSET, cursorclass=DictCursor,
                autocommit=True, connect_timeout=10)
    root = pymysql.connect(**base)
    try:
        with root.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{dbname}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    finally:
        root.close()

    pool = _get_pool()
    with conn() as c:
        for ddl in MYSQL_DDL:
            c.execute(ddl)


def db_health() -> dict:
    """给 /health 用：真实探一次库，而不是只报配置。"""
    try:
        with conn() as c:
            r = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        n = int((r or {}).get("n") or 0)
        return {"ok": True, "backend": settings.DB_BACKEND, "n_users": n}
    except Exception as exc:
        return {"ok": False, "backend": settings.DB_BACKEND,
                "error": f"{type(exc).__name__}: {exc}"}


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close_all()
        _pool = None


# ============================================================================
# users
# ============================================================================
def create_user(uid: str, username: str, pass_hash: str,
                email: str = "", role: str = "user") -> dict:
    ts = now_iso()
    with conn() as c:
        c.execute(
            "INSERT INTO users (id,username,email,pass_hash,role,is_active,"
            "created_at,last_login_at) VALUES (?,?,?,?,?,1,?,'')",
            (uid, username, email, pass_hash, role, ts))
    return get_user(uid) or {}


def get_user(uid: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return _user_out(r)


def get_user_by_name(username: str) -> dict | None:
    with conn() as c:
        # MySQL 的 utf8mb4_unicode_ci 本身大小写不敏感；
        # SQLite 侧 schema 里声明了 COLLATE NOCASE，两边行为一致。
        r = c.execute("SELECT * FROM users WHERE username=?",
                      (username,)).fetchone()
    return _user_out(r)


def _user_out(r: dict | None) -> dict | None:
    if not r:
        return None
    d = dict(r)
    d["is_active"] = bool(d.get("is_active"))
    return d


def touch_login(uid: str) -> None:
    with conn() as c:
        c.execute("UPDATE users SET last_login_at=? WHERE id=?",
                  (now_iso(), uid))


def list_users(limit: int = 200) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT id,username,email,role,is_active,created_at,last_login_at"
            " FROM users ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [_user_out(r) for r in rows]


def set_user_active(uid: str, active: bool) -> None:
    with conn() as c:
        c.execute("UPDATE users SET is_active=? WHERE id=?",
                  (1 if active else 0, uid))


# ---------------------------------------------------------------- 游客
def count_guests() -> int:
    """当前存活的游客账号数（用于并发上限判断）。"""
    with conn() as c:
        r = c.execute("SELECT COUNT(*) AS n FROM users WHERE role='guest'"
                      ).fetchone()
    return int((r or {}).get("n") or 0)


def list_expired_guests(ttl_hours: int) -> list[dict]:
    """created_at 早于 (now - ttl) 的游客账号。

    时间统一用 `YYYY-MM-DD HH:MM:SS` 字符串比较 —— 两张表都这么存，
    字典序即时间序，不必在 SQL 里做日期函数（SQLite/MySQL 方言会分叉）。
    """
    from datetime import datetime, timedelta
    cutoff = (datetime.now() - timedelta(hours=ttl_hours)
              ).strftime("%Y-%m-%d %H:%M:%S")
    with conn() as c:
        rows = c.execute(
            "SELECT id,username,created_at FROM users"
            " WHERE role='guest' AND created_at < ?", (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def delete_user_cascade(uid: str) -> None:
    """删账号 + 该账号所有业务数据（数据集行、因子、回测、配置、任务）。

    ★ 调用方必须先自行删掉数据集的**磁盘目录**（这里只管数据库），
      因为 db 层不该直接碰 filesystem 路径规则。
    """
    with conn() as c:
        c.execute("DELETE FROM symbols WHERE dataset_id IN "
                  "(SELECT id FROM datasets WHERE user_id=?)", (uid,))
        for t in ("datasets", "factors", "backtests", "ai_configs", "tasks",
                  # 交易域一并清掉：委托/持仓/净值/流水属于个人交易记录，
                  # 账号删了还留着就是数据残留
                  "broker_configs", "strategies", "strategy_state",
                  "orders", "positions", "equity_curve", "journal"):
            c.execute(f"DELETE FROM {t} WHERE user_id=?", (uid,))
        c.execute("DELETE FROM users WHERE id=?", (uid,))


# ============================================================================
# datasets（全部按 user_id 隔离）
# ============================================================================
def upsert_dataset(ds_id: str, user_id: str, name: str, source: str, root: str,
                   n_codes: int = 0, n_rows: int = 0,
                   start_date: str = "", end_date: str = "",
                   meta: dict | None = None) -> None:
    """插入或更新数据集元数据。

    ★ UPDATE 分支也会改 user_id：否则「把数据集转给另一个账号」永远做不到
      （这条路径被 guest_seed 脚本依赖 —— 要把演示集转到 system 名下）。
      谁调用谁对此负责：`user_id` 就是归属声明，这里不该悄悄忽略。

    ★ 归属账号必须真实存在：在线导入要拉几十秒，这期间游客可能已到期被
      purge_user 删掉，任务跑完照样会来这里写库 —— 写进一个不存在的
      user_id 就是永久孤儿（谁也查不到、谁也删不掉，白占磁盘）。
      所以这里拒绝写入并抛 KeyError，让调用方把刚落盘的目录清掉。
    """
    ts = now_iso()
    with conn() as c:
        owner = c.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone()
        if not owner:
            raise KeyError(f"归属账号不存在：{user_id}")
        exists = c.execute(
            "SELECT id FROM datasets WHERE id=?", (ds_id,)).fetchone()
        if exists:
            c.execute(
                "UPDATE datasets SET user_id=?,name=?,source=?,root=?,"
                "n_codes=?,n_rows=?,start_date=?,end_date=?,meta=?,updated_at=?"
                " WHERE id=?",
                (user_id, name, source, root, n_codes, n_rows, start_date,
                 end_date, _json(meta), ts, ds_id))
        else:
            c.execute(
                "INSERT INTO datasets (id,user_id,name,source,root,n_codes,n_rows,"
                "start_date,end_date,meta,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (ds_id, user_id, name, source, root, n_codes, n_rows,
                 start_date, end_date, _json(meta), ts, ts))


def list_datasets(user_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM datasets WHERE user_id=? ORDER BY updated_at DESC",
            (user_id,)).fetchall()
    return [_row_to_dict(r, ("meta",)) for r in rows]


def dataset_totals(user_id: str) -> dict:
    """该用户「所有数据集合起来」的真实覆盖，按 code 去重。

    ★ 为什么要单独查：
      前端原来的算法是 sum(d.n_codes) —— 同一只股票出现在 3 个数据集里
      就被数 3 次，「标的覆盖 26 只」实际只有 18 只，用户会误以为自己
      有 26 只票可用。行数同理不能简单相加（重叠区间会重复计）。
      这里只对 symbols 表 DISTINCT code 计数，是真正"能用来跑回测的
      标的数"。行数仍按各集 n_rows 相加，但会额外给出 distinct 值。
    """
    with conn() as c:
        # symbols 没有 user_id 列，归属靠 JOIN datasets 判定。
        # DISTINCT code 跨数据集去重：600000 在 3 个集里只算 1 只。
        r = c.execute(
            "SELECT COUNT(DISTINCT s.code) AS n FROM symbols s "
            "JOIN datasets d ON d.id = s.dataset_id WHERE d.user_id=?",
            (user_id,)).fetchone()
        n_codes = int((_row_to_dict(r) or {}).get("n") or 0)
    return {"distinct_codes": n_codes}


def get_dataset(ds_id: str, user_id: str | None = None) -> dict | None:
    with conn() as c:
        if user_id:
            r = c.execute("SELECT * FROM datasets WHERE id=? AND user_id=?",
                          (ds_id, user_id)).fetchone()
        else:
            r = c.execute("SELECT * FROM datasets WHERE id=?",
                          (ds_id,)).fetchone()
    return _row_to_dict(r, ("meta",)) if r else None


def delete_dataset(ds_id: str, user_id: str | None = None) -> bool:
    with conn() as c:
        if user_id:
            cur = c.execute("DELETE FROM datasets WHERE id=? AND user_id=?",
                            (ds_id, user_id))
        else:
            cur = c.execute("DELETE FROM datasets WHERE id=?", (ds_id,))
        if cur.rowcount <= 0:
            return False
        c.execute("DELETE FROM symbols WHERE dataset_id=?", (ds_id,))
    return True


def replace_symbols(ds_id: str, symbols: list[dict]) -> None:
    # ★ `rows` 是 MySQL 8.0+ 的保留字（窗口函数 ROWS），必须反引号转义，
    #   否则 CREATE TABLE / INSERT 都会 1064 语法错误。SQLite 也接受反引号，
    #   所以两边共用同一条 SQL，不必按后端分支。
    rows = [(ds_id, s["code"], s.get("name", ""), int(s.get("rows", 0)),
             s.get("first_date", ""), s.get("last_date", "")) for s in symbols]
    with conn() as c:
        c.execute("DELETE FROM symbols WHERE dataset_id=?", (ds_id,))
        if rows:
            c.executemany(
                "INSERT INTO symbols (dataset_id,code,name,`rows`,first_date,"
                "last_date) VALUES (?,?,?,?,?,?)", rows)


def list_symbols(ds_id: str, limit: int = 20000) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM symbols WHERE dataset_id=? ORDER BY code LIMIT ?",
            (ds_id, limit)).fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# factors
# ============================================================================
def upsert_factor(fid: str, user_id: str, name: str, expression: str,
                  description: str = "", category: str = "custom",
                  direction: int = 1, source: str = "user",
                  metrics: dict | None = None) -> None:
    ts = now_iso()
    with conn() as c:
        exists = c.execute("SELECT id FROM factors WHERE id=?", (fid,)).fetchone()
        if exists:
            c.execute(
                "UPDATE factors SET name=?,expression=?,description=?,category=?,"
                "direction=?,source=?,metrics=?,updated_at=? WHERE id=?",
                (name, expression, description, category, direction, source,
                 _json(metrics), ts, fid))
        else:
            c.execute(
                "INSERT INTO factors (id,user_id,name,expression,description,"
                "category,direction,source,metrics,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (fid, user_id, name, expression, description, category,
                 direction, source, _json(metrics), ts, ts))


def list_factors(user_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM factors WHERE user_id=? ORDER BY updated_at DESC",
            (user_id,)).fetchall()
    return [_row_to_dict(r, ("metrics",)) for r in rows]


def get_factor(fid: str, user_id: str | None = None) -> dict | None:
    with conn() as c:
        if user_id:
            r = c.execute("SELECT * FROM factors WHERE id=? AND user_id=?",
                          (fid, user_id)).fetchone()
        else:
            r = c.execute("SELECT * FROM factors WHERE id=?", (fid,)).fetchone()
    return _row_to_dict(r, ("metrics",)) if r else None


def delete_factor(fid: str, user_id: str | None = None) -> bool:
    with conn() as c:
        if user_id:
            cur = c.execute("DELETE FROM factors WHERE id=? AND user_id=?",
                            (fid, user_id))
        else:
            cur = c.execute("DELETE FROM factors WHERE id=?", (fid,))
    return cur.rowcount > 0


# ============================================================================
# backtests
# ============================================================================
def save_backtest(bid: str, user_id: str, name: str, dataset_id: str,
                  config: dict, result: dict) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO backtests (id,user_id,name,dataset_id,config,result,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (bid, user_id, name, dataset_id, _json(config), _json(result),
             now_iso()))


def list_backtests(user_id: str, limit: int = 50) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT id,name,dataset_id,created_at,result FROM backtests"
            " WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        res = json.loads(d.pop("result") or "{}")
        d["metrics"] = res.get("metrics", {})
        out.append(d)
    return out


def get_backtest(bid: str, user_id: str | None = None) -> dict | None:
    with conn() as c:
        if user_id:
            r = c.execute("SELECT * FROM backtests WHERE id=? AND user_id=?",
                          (bid, user_id)).fetchone()
        else:
            r = c.execute("SELECT * FROM backtests WHERE id=?", (bid,)).fetchone()
    return _row_to_dict(r, ("config", "result")) if r else None


def delete_backtest(bid: str, user_id: str | None = None) -> bool:
    with conn() as c:
        if user_id:
            cur = c.execute("DELETE FROM backtests WHERE id=? AND user_id=?",
                            (bid, user_id))
        else:
            cur = c.execute("DELETE FROM backtests WHERE id=?", (bid,))
    return cur.rowcount > 0


# ============================================================================
# ai_configs
# ============================================================================
def upsert_ai_config(cid: str, user_id: str, name: str, base_url: str,
                     model: str, key_cipher: str = "",
                     is_active: bool = False) -> None:
    with conn() as c:
        if is_active:
            c.execute("UPDATE ai_configs SET is_active=0 WHERE user_id=?",
                      (user_id,))
        exists = c.execute("SELECT id FROM ai_configs WHERE id=?",
                           (cid,)).fetchone()
        if exists:
            c.execute(
                "UPDATE ai_configs SET name=?,base_url=?,model=?,key_cipher=?,"
                "is_active=? WHERE id=?",
                (name, base_url, model, key_cipher, int(is_active), cid))
        else:
            c.execute(
                "INSERT INTO ai_configs (id,user_id,name,base_url,model,"
                "key_cipher,is_active,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (cid, user_id, name, base_url, model, key_cipher,
                 int(is_active), now_iso()))


def list_ai_configs(user_id: str, mask_key: bool = True) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM ai_configs WHERE user_id=? ORDER BY created_at DESC",
            (user_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        cipher = d.pop("key_cipher", "") or ""
        d["has_key"] = bool(cipher)
        if not mask_key:
            d["key_cipher"] = cipher
        out.append(d)
    return out


def get_active_ai_config(user_id: str) -> dict | None:
    with conn() as c:
        r = c.execute(
            "SELECT * FROM ai_configs WHERE user_id=? AND is_active=1"
            " ORDER BY created_at DESC LIMIT 1", (user_id,)).fetchone()
        if not r:
            r = c.execute(
                "SELECT * FROM ai_configs WHERE user_id=?"
                " ORDER BY created_at DESC LIMIT 1", (user_id,)).fetchone()
    return dict(r) if r else None


def delete_ai_config(cid: str, user_id: str | None = None) -> bool:
    with conn() as c:
        if user_id:
            cur = c.execute("DELETE FROM ai_configs WHERE id=? AND user_id=?",
                            (cid, user_id))
        else:
            cur = c.execute("DELETE FROM ai_configs WHERE id=?", (cid,))
    return cur.rowcount > 0


# ============================================================================
# tasks
# ============================================================================
def create_task(task_id: str, user_id: str, kind: str, payload: dict) -> None:
    ts = now_iso()
    with conn() as c:
        c.execute(
            "INSERT INTO tasks (id,user_id,kind,status,progress,message,payload,"
            "result,created_at,updated_at) VALUES (?,?,?,'queued',0,'',?,'{}',?,?)",
            (task_id, user_id, kind, _json(payload), ts, ts))


def update_task(task_id: str, status: str | None = None,
                progress: float | None = None, message: str | None = None,
                result: dict | None = None) -> None:
    sets, vals = [], []
    if status is not None:
        sets.append("status=?"); vals.append(status)
    if progress is not None:
        sets.append("progress=?"); vals.append(float(progress))
    if message is not None:
        sets.append("message=?"); vals.append(message[:2000])
    if result is not None:
        sets.append("result=?"); vals.append(_json(result))
    if not sets:
        return
    sets.append("updated_at=?"); vals.append(now_iso())
    vals.append(task_id)
    with conn() as c:
        c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", vals)


def get_task(task_id: str, user_id: str | None = None) -> dict | None:
    with conn() as c:
        if user_id:
            r = c.execute("SELECT * FROM tasks WHERE id=? AND user_id=?",
                          (task_id, user_id)).fetchone()
        else:
            r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return _row_to_dict(r, ("payload", "result")) if r else None


def count_pending_imports(user_id: str) -> int:
    """该用户当前「在途」的导入任务数（queued / running）。

    ★ 为什么要数它：导入是异步任务，提交那一刻 datasets 表还没有新行。
      只看已入库数量的话，连点几次「导入」就能同时挂起 N 个任务，
      等它们跑完就突破了配额上限 —— 典型 TOCTOU。把在途任务算进去，
      提交阶段就能拦住。任务终态（done/failed）后自然不再计数。
    """
    with conn() as c:
        r = c.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE user_id=?"
            " AND kind IN ('import','import_online','import_csv')"
            " AND status IN ('queued','running')", (user_id,)).fetchone()
    # ★ fetchone() 返回的是行对象，只能按列名索引；按位置 r[0] 会抛 KeyError。
    #   这里显式 AS n 就是为了能这样取。
    return int(r["n"]) if r else 0


def list_tasks(user_id: str, limit: int = 30, kind: str | None = None) -> list[dict]:
    q = "SELECT * FROM tasks WHERE user_id=?"
    args: list[Any] = [user_id]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with conn() as c:
        rows = c.execute(q, args).fetchall()
    return [_row_to_dict(r, ("payload", "result")) for r in rows]


def recover_stale_tasks() -> int:
    """进程重启后把中断的任务标记失败，避免前端永远等。"""
    with conn() as c:
        cur = c.execute(
            "UPDATE tasks SET status='failed', message='服务重启，任务中断'"
            " WHERE status IN ('queued','running')")
    return cur.rowcount


# ============================================================================
# 行 → dict
# ============================================================================
def _row_to_dict(row: Any, json_cols: tuple[str, ...] = ()) -> dict[str, Any]:
    d = dict(row)
    for k in json_cols:
        v = d.get(k)
        if isinstance(v, (bytes, bytearray)):
            v = v.decode("utf-8", "ignore")
        if isinstance(v, str):
            try:
                d[k] = json.loads(v) if v else {}
            except (json.JSONDecodeError, TypeError):
                d[k] = {}
        elif v is None:
            d[k] = {}
    return d


# ============================================================================
# 交易域 CRUD
# ----------------------------------------------------------------------------
# 约定（与业务层一致，别再另发明一套）：
#   · 所有读函数都带 user_id，且写进 WHERE —— 隔离靠 SQL，不靠调用方记性；
#   · 委托/持仓/流水是"钱"的表，少一个 user_id 就是串户；
#   · 明文密钥只在 broker_configs.config_enc 里以密文存在，db 层不碰加解密。
# ============================================================================

# ---------------------------------------------------------------- 下单通道
def create_broker(cid: str, user_id: str, name: str, kind: str,
                  config_enc: str = "", is_default: int = 0) -> None:
    ts = now_iso()
    with conn() as c:
        if is_default:
            # 默认通道全账号唯一，先清掉旧的，避免出现两个"默认"
            c.execute("UPDATE broker_configs SET is_default=0 WHERE user_id=?", (user_id,))
        c.execute(
            "INSERT INTO broker_configs (id,user_id,name,kind,config_enc,"
            "is_default,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (cid, user_id, name, kind, config_enc, int(is_default), ts, ts))


def update_broker(cid: str, user_id: str, **fields: Any) -> None:
    allowed = ("name", "kind", "config_enc", "is_default")
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        sets.append(f"{k}=?")
        vals.append(int(v) if k == "is_default" else v)
    if not sets:
        return
    if fields.get("is_default"):
        with conn() as c:
            c.execute("UPDATE broker_configs SET is_default=0 WHERE user_id=?", (user_id,))
    sets.append("updated_at=?")
    vals.extend([now_iso(), cid, user_id])
    with conn() as c:
        c.execute(f"UPDATE broker_configs SET {', '.join(sets)} "
                  "WHERE id=? AND user_id=?", tuple(vals))


def list_brokers(user_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM broker_configs WHERE user_id=? "
            "ORDER BY is_default DESC, created_at ASC", (user_id,)).fetchall()
    return [dict(r) for r in rows]


def get_broker(cid: str, user_id: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM broker_configs WHERE id=? AND user_id=?",
                      (cid, user_id)).fetchone()
    return dict(r) if r else None


def delete_broker(cid: str, user_id: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM broker_configs WHERE id=? AND user_id=?", (cid, user_id))
    # 通道被删后，指向它的策略要退回草稿，否则调度器会拿空 id 去下单
    with conn() as c:
        c.execute("UPDATE strategies SET status='paused', broker_id='' "
                  "WHERE broker_id=? AND user_id=?", (cid, user_id))


# ---------------------------------------------------------------- 策略
def create_strategy(sid: str, user_id: str, name: str, dataset_id: str,
                    broker_id: str, config: dict) -> None:
    ts = now_iso()
    with conn() as c:
        c.execute(
            "INSERT INTO strategies (id,user_id,name,dataset_id,broker_id,config,"
            "status,created_at,updated_at) VALUES (?,?,?,?,?,?,'draft',?,?)",
            (sid, user_id, name, dataset_id, broker_id, _json(config), ts, ts))


def update_strategy(sid: str, user_id: str, **fields: Any) -> None:
    allowed = ("name", "dataset_id", "broker_id", "config", "status")
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        sets.append(f"{k}=?")
        vals.append(_json(v) if k == "config" else v)
    if not sets:
        return
    sets.append("updated_at=?")
    vals.extend([now_iso(), sid, user_id])
    with conn() as c:
        c.execute(f"UPDATE strategies SET {', '.join(sets)} WHERE id=? AND user_id=?",
                  tuple(vals))


def list_strategies(user_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM strategies WHERE user_id=? ORDER BY created_at DESC",
            (user_id,)).fetchall()
    return [_row_to_dict(r, ("config",)) for r in rows]


def get_strategy(sid: str, user_id: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM strategies WHERE id=? AND user_id=?",
                      (sid, user_id)).fetchone()
    return _row_to_dict(r, ("config",)) if r else None


def delete_strategy(sid: str, user_id: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM strategy_state WHERE strategy_id=? AND user_id=?",
                  (sid, user_id))
        c.execute("DELETE FROM strategies WHERE id=? AND user_id=?", (sid, user_id))


def list_running_strategies() -> list[dict]:
    """调度器专用：跨账号取所有 running 策略（不带 user 过滤，仅内部调用）。"""
    with conn() as c:
        rows = c.execute("SELECT * FROM strategies WHERE status='running'").fetchall()
    return [_row_to_dict(r, ("config",)) for r in rows]


# ---------------------------------------------------------------- 运行状态
def get_state(sid: str, user_id: str) -> dict:
    with conn() as c:
        r = c.execute("SELECT * FROM strategy_state WHERE strategy_id=? AND user_id=?",
                      (sid, user_id)).fetchone()
    if not r:
        return {"strategy_id": sid, "last_run_bar": "", "last_run_at": "",
                "target": [], "peak_nav": 0.0, "halt_until": "", "run_count": 0,
                "note": ""}
    d = _row_to_dict(r, ("target_json",))
    d["target"] = d.pop("target_json", []) or []
    return d


def save_state(sid: str, user_id: str, *, last_run_bar: str | None = None,
               target: list | None = None, peak_nav: float | None = None,
               halt_until: str | None = None, note: str | None = None,
               bump_run: bool = False) -> None:
    """UPSERT 运行状态。

    ★ 先落状态再下单：调仓是逐票长过程，进程随时可能被打断；
      等全部下完才写状态，重启后会「以为今天没跑过」而重复下一轮。
      先写盘最多损失「后半程没买完」，由下一轮差额对账补上。
    """
    cur = get_state(sid, user_id)
    last_run_bar = cur["last_run_bar"] if last_run_bar is None else last_run_bar
    target = cur["target"] if target is None else target
    peak_nav = cur["peak_nav"] if peak_nav is None else peak_nav
    halt_until = cur["halt_until"] if halt_until is None else halt_until
    note = cur["note"] if note is None else note
    run_count = int(cur.get("run_count") or 0) + (1 if bump_run else 0)
    ts = now_iso()
    with conn() as c:
        exists = c.execute("SELECT 1 AS x FROM strategy_state WHERE strategy_id=?",
                           (sid,)).fetchone()
        if exists:
            c.execute(
                "UPDATE strategy_state SET last_run_bar=?,last_run_at=?,target_json=?,"
                "peak_nav=?,halt_until=?,run_count=?,note=? WHERE strategy_id=?",
                (last_run_bar, ts, _json(target), float(peak_nav), halt_until,
                 run_count, note[:500], sid))
        else:
            c.execute(
                "INSERT INTO strategy_state (strategy_id,user_id,last_run_bar,"
                "last_run_at,target_json,peak_nav,halt_until,run_count,note) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, user_id, last_run_bar, ts, _json(target), float(peak_nav),
                 halt_until, run_count, note[:500]))


# ---------------------------------------------------------------- 委托
def create_order(oid: str, user_id: str, strategy_id: str, broker_id: str,
                 code: str, side: str, qty: float, price: float = 0.0,
                 status: str = "new", broker_oid: str = "",
                 reason: str = "") -> None:
    ts = now_iso()
    with conn() as c:
        c.execute(
            "INSERT INTO orders (id,user_id,strategy_id,broker_id,code,side,qty,"
            "price,filled,avg_price,fee,status,broker_oid,reason,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,0,0,0,?,?,?,?,?)",
            (oid, user_id, strategy_id, broker_id, code, side, float(qty),
             float(price), status, broker_oid, reason[:500], ts, ts))


def update_order(oid: str, user_id: str, **fields: Any) -> None:
    allowed = ("filled", "avg_price", "fee", "status", "broker_oid", "reason", "price")
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        sets.append(f"{k}=?")
        vals.append(v[:500] if k == "reason" else v)
    if not sets:
        return
    sets.append("updated_at=?")
    vals.extend([now_iso(), oid, user_id])
    with conn() as c:
        c.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id=? AND user_id=?",
                  tuple(vals))


def list_orders(user_id: str, strategy_id: str = "",
                statuses: tuple[str, ...] = (), limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM orders WHERE user_id=?"
    args: list[Any] = [user_id]
    if strategy_id:
        sql += " AND strategy_id=?"
        args.append(strategy_id)
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    args.append(int(limit))
    with conn() as c:
        rows = c.execute(sql, tuple(args)).fetchall()
    return [dict(r) for r in rows]


def count_open_orders(user_id: str, strategy_id: str = "") -> int:
    sql = ("SELECT COUNT(*) AS n FROM orders WHERE user_id=? "
           "AND status IN ('new','submitted','partial')")
    args: list[Any] = [user_id]
    if strategy_id:
        sql += " AND strategy_id=?"
        args.append(strategy_id)
    with conn() as c:
        r = c.execute(sql, tuple(args)).fetchone()
    return int((r or {}).get("n") or 0)


# ---------------------------------------------------------------- 持仓
def replace_positions(user_id: str, broker_id: str, rows: list[dict]) -> None:
    """整体覆盖某通道的持仓快照（先删后插，避免残留已清仓的票）。"""
    ts = now_iso()
    with conn() as c:
        c.execute("DELETE FROM positions WHERE user_id=? AND broker_id=?",
                  (user_id, broker_id))
        for p in rows:
            c.execute(
                "INSERT INTO positions (id,user_id,broker_id,code,qty,avail_qty,"
                "cost,last_price,market_value,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (new_id("pos_"), user_id, broker_id, p["code"], float(p["qty"]),
                 float(p.get("avail_qty", p["qty"])), float(p.get("cost", 0)),
                 float(p.get("last_price", 0)), float(p.get("market_value", 0)), ts))


def list_positions(user_id: str, broker_id: str = "") -> list[dict]:
    sql = "SELECT * FROM positions WHERE user_id=?"
    args: list[Any] = [user_id]
    if broker_id:
        sql += " AND broker_id=?"
        args.append(broker_id)
    sql += " ORDER BY market_value DESC"
    with conn() as c:
        rows = c.execute(sql, tuple(args)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 净值曲线
def append_equity(user_id: str, strategy_id: str, nav: float,
                  cash: float = 0.0, market_value: float = 0.0) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO equity_curve (id,user_id,strategy_id,ts,nav,cash,market_value)"
            " VALUES (?,?,?,?,?,?,?)",
            (new_id("eq_"), user_id, strategy_id, now_iso(), float(nav),
             float(cash), float(market_value)))


def list_equity(user_id: str, strategy_id: str, limit: int = 2000) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT ts,nav,cash,market_value FROM equity_curve "
            "WHERE user_id=? AND strategy_id=? ORDER BY ts ASC, id ASC LIMIT ?",
            (user_id, strategy_id, int(limit))).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 流水
def journal(user_id: str, strategy_id: str, event: str, detail: dict | None = None,
            level: str = "info") -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO journal (id,user_id,strategy_id,ts,level,event,detail)"
            " VALUES (?,?,?,?,?,?,?)",
            (new_id("j_"), user_id, strategy_id, now_iso(), level[:16],
             event[:64], _json(detail or {})))


def list_journal(user_id: str, strategy_id: str = "", limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM journal WHERE user_id=?"
    args: list[Any] = [user_id]
    if strategy_id:
        sql += " AND strategy_id=?"
        args.append(strategy_id)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    args.append(int(limit))
    with conn() as c:
        rows = c.execute(sql, tuple(args)).fetchall()
    return [_row_to_dict(r, ("detail",)) for r in rows]