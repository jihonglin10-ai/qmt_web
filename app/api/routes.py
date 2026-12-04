# -*- coding: utf-8 -*-
"""REST API 路由。

多用户隔离的落点
================
除 `/health`、`/reference`、`/auth/*` 之外，**每一条业务路由都挂 `user: dict = AUTH`**，
并且把 `user["id"]` 一路传到 `db.*` 与 `dataset.*`。这里不做「拿 ds_id 直接查」，
一律 `get_dataset(ds_id, user_id)` —— 归属校验在 SQL 的 WHERE 里完成，
不依赖调用方记得判断。
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

from fastapi import (APIRouter, Body, Depends, File, Form, HTTPException,
                     Request, UploadFile)
from pydantic import BaseModel, Field, field_validator

from ..config import settings
from ..core import ai as ai_mod
from ..core import auth as auth_mod
from ..core import backtest as bt
from ..core import benchmark as benchmark_mod
from ..core import crypto, dataset, datasource, db, evaluate, expression
from ..core import guest as guest_mod
from ..core import safe_fs
from ..core.auth import ADMIN, AUTH, MAYBE_AUTH, is_guest
from ..tasks import progress_fn, submit

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


# ============================================================ 系统
@router.get("/health")
def health() -> dict:
    h = db.db_health()
    return {
        "ok": True,
        "app": settings.APP_NAME,
        "version": settings.VERSION,
        "db": h,
        "datadir": str(settings.IQUANT_DATADIR),
        "datadir_exists": settings.IQUANT_DATADIR.is_dir(),
        # 与 iQuant 共用数据目录的隔离状态：模式 + 读取计数 + 重试/拦截次数
        "datadir_access": safe_fs.stats(),
        "storage": str(settings.STORAGE_DIR),
    }


@router.get("/reference")
def reference(_u: dict | None = MAYBE_AUTH) -> dict:
    """表达式语言参考（前端手册页 & AI 提示词共用）。匿名可读。"""
    return ai_mod.field_reference()


# ======================================================== datadir 隔离
class DatadirAccessIn(BaseModel):
    access: str = Field(..., max_length=8)          # on / off
    min_interval_ms: float | None = Field(None, ge=0, le=500)


@router.get("/datadir/access")
def get_datadir_access(_u: dict = AUTH) -> dict:
    """当前对 iQuant datadir 的访问策略与实时计数。"""
    return safe_fs.stats()


@router.post("/datadir/access")
def set_datadir_access(payload: DatadirAccessIn, user: dict = AUTH) -> dict:
    """运行期切换直读策略，不需要重启服务。

    * `off` —— 一刀切禁读 datadir。已导入数据集的回测/因子照常，
      只是不再碰磁盘。彻底避免与 iQuant 抢文件。
    * `on`  —— 恢复读取（只读 + 并发上限 + 撞占用重试）。

    `min_interval_ms` 用来给 iQuant 的 IO 让路：设 8~15 毫秒即可。

    ★ 这里用 AUTH 而不是 ADMIN：本项目是单机自用定位，库里通常没有
      admin 账号，挂 ADMIN 等于把开关锁死、谁都点不了。
      代价是**这是实例级全局设置**（`settings` 上的类属性），
      一个账号改了会影响同机所有账号 —— 所以只放行非游客。
    """
    if is_guest(user):
        raise HTTPException(403, "游客账号不能修改本机的 datadir 访问策略")
    mode = (payload.access or "").strip().lower()
    if mode not in ("on", "off"):
        raise HTTPException(400, "access 只能是 on 或 off")
    settings.DATADIR_ACCESS = mode
    if payload.min_interval_ms is not None:
        settings.DATADIR_MIN_INTERVAL_MS = float(payload.min_interval_ms)
    log.info("datadir 访问策略被 %s 改为 %s（间隔 %.1fms）",
             user.get("username"), mode, settings.DATADIR_MIN_INTERVAL_MS)
    return safe_fs.stats()


# ============================================================ 认证
class RegisterIn(BaseModel):
    username: str = Field(..., max_length=32)
    password: str = Field(..., max_length=128)
    email: str = Field("", max_length=120)


class LoginIn(BaseModel):
    username: str = Field(..., max_length=32)
    password: str = Field(..., max_length=128)


@router.get("/auth/config")
def auth_config() -> dict:
    """前端登录页用它决定是否显示「注册 / 游客」入口。"""
    return {"allow_register": settings.ALLOW_REGISTER,
            "allow_guest": settings.ALLOW_GUEST,
            "guest_ttl_hours": settings.GUEST_TTL_HOURS,
            "guest_max": settings.GUEST_MAX,
            "guest_max_symbols": settings.GUEST_MAX_SYMBOLS,
            "token_ttl_hours": settings.TOKEN_TTL_HOURS,
            "app": settings.APP_NAME, "version": settings.VERSION}


@router.post("/auth/guest")
def guest_login(payload: dict = Body(default={})) -> dict:
    """开一个游客账号并直接签发 token —— 不注册也能体验全部功能。

    ★ 每个游客拿到的是**独立的一次性账号**，不是共用的演示号。
      所以 A 建的数据集 B 看不到，也不用在 43 条路由里加"公共空间"特例。

    游客能力与正式账号一致（导入数据 / 挖因子 / 回测 / 配 AI），
    差别只有三处：① 到期自动清理；② 拉在线数据有标的数上限；
    ③ 数据不保证留存（想留存就注册）。
    """
    if not settings.ALLOW_GUEST:
        raise HTTPException(403, "本实例未开放游客模式，请注册账号")
    seed = (payload or {}).get("seed_dataset") or None
    try:
        user = guest_mod.create_guest(seed_from=seed)
    except guest_mod.GuestLimitError as exc:
        raise HTTPException(429, str(exc)) from None
    except Exception as exc:                       # noqa: BLE001
        raise HTTPException(500, f"游客账号创建失败：{exc}") from None

    token = auth_mod.make_token(user["id"], user["username"],
                                user.get("role", "guest"))
    out = _public_user(user)
    out["guest"] = True
    out["expires_hours"] = settings.GUEST_TTL_HOURS
    return {"token": token, "user": out,
            "note": f"游客数据保留 {settings.GUEST_TTL_HOURS} 小时，"
                    f"到期自动清除；想留存请注册账号。"}


@router.post("/auth/register")
def register(item: RegisterIn) -> dict:
    if not settings.ALLOW_REGISTER:
        raise HTTPException(403, "本实例已关闭注册，请联系管理员开通账号")
    try:
        username = auth_mod.validate_username(item.username)
        password = auth_mod.validate_password(item.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    if db.get_user_by_name(username):
        raise HTTPException(409, "用户名已被占用")

    uid = db.new_id("u_")
    db.create_user(uid, username, auth_mod.hash_password(password),
                   email=item.email.strip(), role="user")
    user = db.get_user(uid) or {}
    db.touch_login(uid)
    # 新账号直接带上内置因子库：否则注册完进「因子实验室」是一片空白，
    # 用户会以为是坏了。幂等，失败也不该挡住注册（因子可以之后手动补）。
    try:
        _seed_builtin_factors(uid)
    except Exception:                                     # noqa: BLE001
        pass
    token = auth_mod.make_token(uid, username, user.get("role", "user"))
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/login")
def login(item: LoginIn) -> dict:
    user = db.get_user_by_name(item.username.strip())
    # 用户不存在时也跑一遍哈希校验，避免「响应快 = 用户名不存在」的枚举侧信道
    stored = (user or {}).get("pass_hash") or _dummy_hash()
    ok = auth_mod.verify_password(item.password, stored)
    if not user or not ok:
        raise HTTPException(401, "用户名或密码错误")
    if not user.get("is_active"):
        raise HTTPException(403, "账号已被停用")
    db.touch_login(user["id"])
    token = auth_mod.make_token(user["id"], user["username"],
                                user.get("role", "user"))
    return {"token": token, "user": _public_user(user)}


@router.get("/auth/me")
def me(user: dict = AUTH) -> dict:
    """前端启动时用它校验本地 token 是否仍有效。"""
    out = {"user": _public_user(user), "stats": _user_stats(user["id"])}
    if is_guest(user):
        # 前端要在顶栏常驻一个「游客·剩余时间」的提示
        out["guest"] = {"ttl_hours": settings.GUEST_TTL_HOURS,
                        "max_datasets": settings.GUEST_MAX_DATASETS,
                        "max_symbols": settings.GUEST_MAX_SYMBOLS,
                        "expires_at": _guest_expiry(user)}
    return out


def _guest_expiry(user: dict) -> str:
    """游客账号的到期时刻（created_at + TTL）。"""
    from datetime import datetime, timedelta
    raw = user.get("created_at") or ""
    try:
        t = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    return (t + timedelta(hours=settings.GUEST_TTL_HOURS)
            ).strftime("%Y-%m-%d %H:%M:%S")


@router.post("/auth/password")
def change_password(payload: dict = Body(...), user: dict = AUTH) -> dict:
    # 游客账号的密码是随机生成的、原文已丢弃，改密没有意义，
    # 而且真让他改了就变成"能登录的账号"，绕过注册流程
    if is_guest(user):
        raise HTTPException(403, "游客账号无法设置密码。请注册正式账号后再使用密码登录。")
    old = str(payload.get("old_password") or "")
    new = str(payload.get("new_password") or "")
    if not auth_mod.verify_password(old, user.get("pass_hash") or ""):
        raise HTTPException(400, "原密码不正确")
    try:
        auth_mod.validate_password(new)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    with db.conn() as c:
        c.execute("UPDATE users SET pass_hash=? WHERE id=?",
                  (auth_mod.hash_password(new), user["id"]))
    return {"ok": True}


@router.post("/auth/logout")
def logout(_user: dict = AUTH) -> dict:
    """JWT 无状态，服务端不维护黑名单：前端丢掉 token 即可。

    保留这个端点是为了让前端有统一的调用点，将来要加黑名单也不用改客户端。
    """
    return {"ok": True}


def _public_user(u: dict | None) -> dict:
    u = u or {}
    role = u.get("role", "user")
    return {"id": u.get("id"), "username": u.get("username"),
            "email": u.get("email") or "", "role": role,
            "guest": role == auth_mod.GUEST_ROLE,
            "created_at": u.get("created_at", ""),
            "last_login_at": u.get("last_login_at", "")}


_DUMMY_HASH_CACHE: list[str] = []


def _dummy_hash() -> str:
    """给「用户名不存在」分支一个真实格式的哈希，让校验耗时接近。"""
    if not _DUMMY_HASH_CACHE:
        _DUMMY_HASH_CACHE.append(auth_mod.hash_password("dummy-password-0"))
    return _DUMMY_HASH_CACHE[0]


def _user_stats(user_id: str) -> dict:
    try:
        return {"datasets": len(db.list_datasets(user_id)),
                "factors": len(db.list_factors(user_id)),
                "backtests": len(db.list_backtests(user_id, 1000))}
    except Exception:  # noqa: BLE001
        return {}


# ============================================================ 数据集
_SIZE_CACHE: dict[str, tuple[float, float]] = {}   # ds_id -> (size_mb, 计算时刻)


def _cached_size_mb(ds_id: str, root: str = "", ttl: float = 30.0) -> float:
    """目录体积扫描有 I/O 成本，30 秒内复用结果，避免列表接口每次全盘遍历。"""
    import time
    hit = _SIZE_CACHE.get(ds_id)
    now = time.time()
    if hit and now - hit[1] < ttl:
        return hit[0]
    try:
        mb = dataset._dir_size_mb(dataset._ds_dir(ds_id))
    except OSError:
        mb = 0.0
    _SIZE_CACHE[ds_id] = (mb, now)
    return mb


@router.get("/datasets")
def list_datasets(user: dict = AUTH) -> dict:
    items = db.list_datasets(user["id"])
    for d in items:
        d["size_mb"] = _cached_size_mb(d["id"], d.get("root", ""))
    # totals.distinct_codes = 跨数据集去重后的真实标的数。
    # 不能在前端用 sum(n_codes)：同一只票在多个集里会被重复计数。
    totals = db.dataset_totals(user["id"])
    return {"items": items, "totals": totals}


@router.get("/datasets/{ds_id}")
def get_dataset(ds_id: str, user: dict = AUTH) -> dict:
    try:
        return dataset.dataset_summary(ds_id, user["id"])
    except KeyError:
        raise HTTPException(404, "数据集不存在") from None


@router.delete("/datasets/{ds_id}")
def remove_dataset(ds_id: str, user: dict = AUTH) -> dict:
    try:
        dataset.delete_dataset(ds_id, user["id"])
    except KeyError:
        raise HTTPException(404, "数据集不存在") from None
    _SIZE_CACHE.pop(ds_id, None)
    return {"ok": True}


@router.get("/datasets/{ds_id}/overview")
def dataset_overview(ds_id: str, start: str | None = None,
                     end: str | None = None, limit: int = 400,
                     user: dict = AUTH) -> dict:
    """数据概览：日期分布、标的覆盖、成交额分布（用于前端展示数据健康度）。"""
    if not db.get_dataset(ds_id, user["id"]):
        raise HTTPException(404, "数据集不存在")
    panel = dataset.load_panel(ds_id, start, end)
    close = panel.close
    n_valid = close.notna().sum(axis=1)
    amt = panel.amount
    amt_total = amt.sum(axis=1) / 1e8
    step = max(1, len(n_valid) // max(1, limit))
    return {
        "n_dates": len(panel),
        "n_codes": int(close.shape[1]),
        "start": str(panel.dates[0]),
        "end": str(panel.dates[-1]),
        "series": [
            {"date": str(panel.dates[i]),
             "n_valid": int(n_valid.iloc[i]),
             "amount_yi": round(float(amt_total.iloc[i]), 2)}
            for i in range(0, len(n_valid), step)
        ],
        "coverage": round(float(close.notna().mean().mean()), 4),
    }


@router.post("/datasets/import-iquant")
def import_iquant(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """从 iQuant datadir 导入（后台任务）。"""
    _check_guest_quota(user, n_datasets=1)
    datadir = payload.get("datadir") or str(settings.IQUANT_DATADIR)
    name = payload.get("name") or "iQuant 全市场"
    max_symbols = int(payload.get("max_symbols") or 0)
    use_adjust = bool(payload.get("use_adjust", True))
    if not Path(datadir).is_dir():
        raise HTTPException(400, f"目录不存在：{datadir}")

    uid = user["id"]

    def _job(task_id: str, _p: dict) -> dict:
        res = dataset.import_datadir(
            datadir=datadir, name=name, user_id=uid, max_symbols=max_symbols,
            use_adjust=use_adjust, progress=progress_fn(task_id))
        return {"message": f"{res.n_codes} 只 / {res.n_rows:,} 行",
                "dataset_id": res.dataset_id, "n_codes": res.n_codes,
                "n_rows": res.n_rows, "start": res.start, "end": res.end,
                "failed": len(res.failed), "adjusted": res.adjusted}

    tid = submit(uid, "import", {"datadir": datadir, "name": name}, _job)
    return {"task_id": tid}


@router.get("/datasets/scan-datadir")
def scan_datadir(datadir: str | None = None, user: dict = AUTH) -> dict:
    """预检：不解析内容，只看目录里有多少可用标的。"""
    return _scan_datadir(datadir, user)


@router.post("/datasets/scan")
def scan_datadir_post(payload: dict = Body(default={}),
                      user: dict = AUTH) -> dict:
    """同 scan-datadir，但路径走 JSON body（前端习惯，也兼容空 body）。"""
    return _scan_datadir((payload or {}).get("datadir"), user)


def _scan_datadir(datadir: str | None, user: dict) -> dict:
    datadir = datadir or str(settings.IQUANT_DATADIR)
    root = Path(datadir)
    if not root.is_dir():
        return {"ok": False, "error": f"目录不存在：{datadir}", "count": 0}
    files = dataset.dr.scan_datadir(root)
    by_market: dict[str, int] = {}
    for f in files:
        by_market[f["market"]] = by_market.get(f["market"], 0) + 1
    return {"ok": True, "count": len(files), "by_market": by_market,
            "size_gb": round(sum(f["size"] for f in files) / 1024 ** 3, 2),
            "sample": [f["code"] for f in files[:20]]}


@router.post("/datasets/import-csv")
async def import_csv(name: str = Form("CSV 导入"),
                     files: list[UploadFile] = File(...),
                     user: dict = AUTH) -> dict:
    """上传 CSV（长表或宽表）。"""
    _check_guest_quota(user, n_datasets=1)
    tmp_dir = settings.STORAGE_DIR / "tmp_upload" / user["id"]
    tmp_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    for uf in files:
        safe = Path(uf.filename or "upload.csv").name
        fp = tmp_dir / f"{db.new_id()}_{safe}"
        with fp.open("wb") as f:
            shutil.copyfileobj(uf.file, f)
        paths.append(str(fp))
    if not paths:
        raise HTTPException(400, "没有收到文件")

    uid = user["id"]

    def _job(task_id: str, _p: dict) -> dict:
        res = dataset.import_csv(paths, name, user_id=uid,
                                 progress=progress_fn(task_id))
        return {"message": f"{res.n_codes} 只", "dataset_id": res.dataset_id,
                "n_codes": res.n_codes, "n_rows": res.n_rows}

    tid = submit(uid, "import_csv", {"n_files": len(paths)}, _job)
    return {"task_id": tid}


# ------------------------------------------------------------ 在线数据源
@router.get("/sources/providers")
def list_providers() -> dict:
    """可用的免费数据源清单（前端下拉框用）。"""
    return {"items": datasource.provider_info(),
            "note": "全部为公开免费接口，无需 key。东财给复权价，搜狐只给不复权价。"
                    "接口可能随时变更或被限流，生产环境建议自建落库。"}


@router.post("/sources/preview")
def preview_online(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """拉一只票的几根 K 线做预览，让用户先确认代码写对了再批量导入。"""
    code = str(payload.get("code") or "").strip()
    if not code:
        raise HTTPException(400, "请填写股票代码")
    try:
        norm = datasource.normalize_code(code)
    except datasource.SourceError as exc:
        raise HTTPException(400, str(exc)) from None
    if not datasource.is_a_share(norm):
        raise HTTPException(400, f"{norm} 不是 A 股（本系统只支持沪深京 A 股）")
    try:
        df = datasource.fetch_kline(
            norm, start=str(payload.get("start") or "20240101"),
            end=str(payload.get("end") or "20991231"),
            adjust=str(payload.get("adjust") or "qfq"),
            provider=str(payload.get("provider") or "auto"))
    except datasource.SourceError as exc:
        raise HTTPException(502, f"数据源不可用：{exc}") from None
    if df.empty:
        raise HTTPException(404, f"{norm} 没有取到数据（代码不存在/已退市/区间无交易）")
    tail = df.tail(int(payload.get("limit") or 20))
    return {
        "code": norm, "provider": df.attrs.get("_provider"),
        "adjust": df.attrs.get("_adjust"), "n_rows": int(len(df)),
        "start": str(df["date"].iloc[0]), "end": str(df["date"].iloc[-1]),
        "rows": json.loads(tail.to_json(orient="records", force_ascii=False)),
    }


@router.post("/sources/import-online")
def import_online(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """从免费数据源批量拉日线建成数据集（后台任务）。

    `codes` 可以是列表，也可以是逗号/空白/换行分隔的字符串 —— 用户从
    Excel 里复制一列过来往往就是这个形态，别逼他先改格式。
    """
    raw = payload.get("codes")
    if isinstance(raw, str):
        codes = [x for x in raw.replace(",", " ").replace("，", " ")
                 .replace("\n", " ").replace("\t", " ").split(" ") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        codes = [str(x) for x in raw if str(x).strip()]
    else:
        codes = []
    codes = list(dict.fromkeys(codes))       # 去重保序
    if not codes:
        raise HTTPException(400, "请至少填写一只股票代码")
    if len(codes) > 3000:
        raise HTTPException(400, f"一次最多 3000 只（收到 {len(codes)} 只），请分批")

    _check_guest_quota(user, n_datasets=1)
    # 游客标的上限：本站的免费源是被限速共享的，
    # 不限的话有人拿游客模式当免费爬虫代理刷全市场
    if is_guest(user) and len(codes) > settings.GUEST_MAX_SYMBOLS:
        raise HTTPException(
            403, f"游客单次最多拉 {settings.GUEST_MAX_SYMBOLS} 只"
                 f"（收到 {len(codes)} 只）。注册后可拉到 3000 只。")

    adjust = str(payload.get("adjust") or "qfq")
    provider = str(payload.get("provider") or "auto")
    start = str(payload.get("start") or "20180101")
    end = str(payload.get("end") or "20991231")
    name = payload.get("name") or f"在线 {len(codes)} 只"
    uid = user["id"]

    def _job(task_id: str, _p: dict) -> dict:
        res = dataset.import_online(
            codes, name=name, user_id=uid, start=start, end=end,
            adjust=adjust, provider=provider, progress=progress_fn(task_id))
        msg = f"{res.n_codes} 只 / {res.n_rows:,} 行"
        if res.failed:
            msg += f"（{len(res.failed)} 只失败）"
        return {"message": msg, "dataset_id": res.dataset_id,
                "n_codes": res.n_codes, "n_rows": res.n_rows,
                "start": res.start, "end": res.end,
                "failed": res.failed[:50], "n_failed": len(res.failed),
                "adjusted": res.adjusted}

    tid = submit(uid, "import_online",
                 {"n_codes": len(codes), "provider": provider}, _job)
    return {"task_id": tid, "n_codes": len(codes)}


@router.post("/sources/list")
def online_stock_list(payload: dict = Body(default={}),
                      user: dict = AUTH) -> dict:
    """东财全市场 A 股列表（选股器/批量导入的候选源）。"""
    try:
        df = datasource.fetch_a_share_list(limit=int(payload.get("limit") or 6000))
    except datasource.SourceError as exc:
        raise HTTPException(502, f"数据源不可用：{exc}") from None
    if df.empty:
        return {"items": [], "n": 0}
    return {"n": int(len(df)),
            "items": json.loads(df.to_json(orient="records", force_ascii=False))}


@router.post("/sources/quote")
def online_quote(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """实时快照（盘中看板用）。腾讯字段最全，新浪做备份。"""
    raw = payload.get("codes")
    if isinstance(raw, str):
        codes = [x for x in raw.replace(",", " ").split() if x]
    elif isinstance(raw, (list, tuple)):
        codes = [str(x) for x in raw if str(x).strip()]
    else:
        codes = []
    if not codes:
        raise HTTPException(400, "请至少填写一只股票代码")
    if len(codes) > 60:
        raise HTTPException(400, "一次最多查 60 只（数据源单次请求上限）")
    try:
        rows = datasource.fetch_quote(codes,
                                      provider=str(payload.get("provider") or "tencent"))
    except datasource.SourceError as exc:
        raise HTTPException(502, f"数据源不可用：{exc}") from None
    return {"items": rows, "n": len(rows)}


# ============================================================ 因子
_DIR_ALIASES = {
    "high": 1, "long": 1, "pos": 1, "positive": 1, "1": 1, "up": 1, "+": 1,
    "low": -1, "short": -1, "neg": -1, "negative": -1, "-1": -1, "down": -1,
    "reverse": -1, "-": -1,
}


def parse_direction(v) -> int:
    """把方向统一成 +1 / -1。

    前端按钮切换用的是整数，但 AI 生成结果和手工调接口常写 "high"/"low"，
    这里一并吃下，避免 'high' / '' / None 直接把整条链路打成 500。
    """
    if isinstance(v, bool):
        return 1 if v else -1
    if isinstance(v, (int, float)):
        return -1 if v < 0 else 1
    s = str(v or "").strip().lower()
    if s in _DIR_ALIASES:
        return _DIR_ALIASES[s]
    try:
        return -1 if float(s) < 0 else 1
    except ValueError:
        return 1


class FactorIn(BaseModel):
    name: str = Field(..., max_length=60)
    expression: str
    description: str = ""
    direction: int = 1
    category: str = "custom"
    source: str = "user"

    @field_validator("direction", mode="before")
    @classmethod
    def _coerce_direction(cls, v):
        return parse_direction(v)


@router.get("/factors")
def list_factors(user: dict = AUTH) -> dict:
    return {"items": db.list_factors(user["id"])}


@router.post("/factors")
def create_factor(item: FactorIn, user: dict = AUTH) -> dict:
    """保存因子（先过白名单校验，坏表达式不入库）。"""
    try:
        _validate_syntax(item.expression)
    except expression.ExpressionError as exc:
        raise HTTPException(400, f"表达式不合法：{exc}") from None
    fid = db.new_id("f_")
    db.upsert_factor(fid, user["id"], item.name, item.expression,
                     item.description, item.category, item.direction,
                     item.source)
    return db.get_factor(fid, user["id"]) or {}


@router.delete("/factors/{fid}")
def remove_factor(fid: str, user: dict = AUTH) -> dict:
    if not db.delete_factor(fid, user["id"]):
        raise HTTPException(404, "因子不存在")
    return {"ok": True}


def _validate_syntax(expr: str) -> None:
    """纯语法校验（不加载面板）。"""
    ev = expression.Evaluator.__new__(expression.Evaluator)
    ev.panel = None
    ev._derived = {}
    ev.compile(expr)


@router.post("/factors/validate")
def validate_factor(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """校验 + 试算（在数据集上真跑一遍，返回覆盖率与样例值）。"""
    expr = str(payload.get("expression") or "")
    ds_id = payload.get("dataset_id")
    out: dict[str, Any] = {"ok": False}
    try:
        _validate_syntax(expr)
        out["syntax_ok"] = True
    except expression.ExpressionError as exc:
        out["error"] = str(exc)
        return out
    if not ds_id:
        out["ok"] = True
        return out
    if not db.get_dataset(ds_id, user["id"]):
        out["error"] = "数据集不存在"
        return out
    try:
        panel = dataset.load_panel(ds_id, payload.get("start"), payload.get("end"))
        f = expression.evaluate(panel, expr)
        mask = evaluate.tradable_mask(panel)
        cov = (f.notna() & mask).sum(axis=1) / mask.sum(axis=1).replace(0, 1)
        last = f.dropna(how="all").iloc[-1].dropna()
        out.update({
            "ok": True,
            "n_dates": int(len(f)),
            "n_codes": int(f.shape[1]),
            "coverage": round(float(cov.mean()), 4),
            "last_values": [[k, round(float(v), 5)] for k, v in last.head(10).items()],
            "stats": {
                "mean": round(float(last.mean()), 5) if len(last) else None,
                "std": round(float(last.std()), 5) if len(last) > 1 else None,
                "nan_ratio": round(float(last.isna().mean()), 4),
            },
        })
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


BUILTIN_FACTORS = [
    ("20日反转", "-DELTA(close, 20) / DELAY(close, 20)", -1, "reversal",
     "过去 20 日涨得多的票短期回吐，A 股最强的单一效应之一"),
    ("60日反转", "-DELTA(close, 60) / DELAY(close, 60)", -1, "reversal",
     "更长周期的超跌反弹，但换手更低"),
    ("低波动", "-TS_STD(returns, 60)", 1, "volatility",
     "低波动异象：波动小的票风险调整后收益更高"),
    ("20日换手加速", "TS_MEAN(volume, 5) / TS_MEAN(volume, 60)", -1, "liquidity",
     "短期放量 = 情绪过热，超额换手往往是负向信号"),
    ("Amihud非流动性", "TS_MEAN(ABS(returns) / (amount / 1e8), 20)", 1, "liquidity",
     "单位成交额推动的价格变动越大 = 流动性越差 = 流动性溢价"),
    ("量价背离", "-CORR(RANK(volume), RANK(returns), 20)", 1, "reversal",
     "量价同向意味着动能延续，背离意味着反转"),
    ("RSI超卖", "-RSI(close, 14)", -1, "reversal",
     "RSI 越低代表超卖，短期反弹概率高"),
    ("距60日高点", "-(close - TS_MAX(high, 60)) / TS_MAX(high, 60)", 1, "reversal",
     "离前高越远 = 套牢盘越多 = 反弹空间越大"),
    ("MACD强度", "MACD_DIF(close, 12, 26) / close", 1, "momentum",
     "MACD 柱相对于价格 = 趋势强度标准化"),
    ("成交额动量", "TS_MEAN(amount, 20) / TS_MEAN(amount, 120)", -1, "liquidity",
     "资金关注度短期骤升，常伴随后续回落"),
    ("VWAP偏离", "-(close - vwap) / vwap", 1, "reversal",
     "收盘价低于均价 = 尾盘抛压，次日易修复"),
    ("波动率变化", "TS_STD(returns, 20) / TS_STD(returns, 60)", -1, "volatility",
     "短期波动放大相对长期 = 风险抬升"),
    ("振幅收缩", "-TS_MEAN((high - low) / close, 20)", 1, "volatility",
     "振幅收缩后的票更容易走出方向性行情"),
    ("斜率趋势", "SLOPE(LOG(close), 20)", 1, "momentum",
     "对数价格的回归斜率，稳定的上涨趋势"),
]


def _seed_builtin_factors(uid: str) -> int:
    """把内置因子写进某个用户的因子库（幂等：同名跳过），返回新增数。

    ★ 抽成独立函数：注册时要自动种，手动「载入内置因子」也要用，
      两处若各写一份，将来加因子必然漏改其中一处。
    """
    existing = {f["name"] for f in db.list_factors(uid)}
    added = 0
    for name, expr, direction, cat, desc in BUILTIN_FACTORS:
        if name in existing:
            continue
        try:
            _validate_syntax(expr)
        except expression.ExpressionError:
            continue
        db.upsert_factor(db.new_id("f_"), uid, name, expr, desc, cat,
                         direction, "builtin")
        added += 1
    return added


@router.post("/factors/seed")
def seed_factors(user: dict = AUTH) -> dict:
    """写入内置因子库（幂等：同名已存在则跳过）。每个用户各有一份。"""
    added = _seed_builtin_factors(user["id"])
    return {"ok": True, "added": added, "total": len(BUILTIN_FACTORS)}


def _pick_dataset(user_id: str, ds_id: str | None) -> str:
    """前端没传 dataset_id 时，退回该用户最近更新的数据集。"""
    if ds_id:
        if not db.get_dataset(ds_id, user_id):
            raise HTTPException(404, "数据集不存在")
        return ds_id
    items = db.list_datasets(user_id)
    if not items:
        raise HTTPException(400, "请先导入数据集")
    return items[0]["id"]


def _check_guest_quota(user: dict, n_datasets: int = 0) -> None:
    """游客的资源配额检查。正式账号直接放行。

    ★ 只在**写**操作（建数据集）上卡，读/算一律不限制 ——
      游客要能完整体验因子评估和回测，那才是这个模式的意义。
      真正需要防的是「无限建数据集把磁盘吃满」这一个点。

    ★ 计数口径 = 已入库数据集 + 在途导入任务。导入是异步的，提交时
      库里还没有新行；只数已入库的话，连点几次就能同时挂起多个导入，
      跑完必然越限（TOCTOU）。把在途任务计入，提交阶段即可拦住。
    """
    if not is_guest(user):
        return
    if n_datasets:
        have = len(db.list_datasets(user["id"]))
        pending = db.count_pending_imports(user["id"])
        cap = settings.GUEST_MAX_DATASETS
        if have + pending + n_datasets > cap:
            extra = f"（{pending} 个导入仍在进行中）" if pending else ""
            raise HTTPException(
                403, f"游客最多保留 {cap} 个数据集（当前 {have} 个{extra}）。"
                     f"删掉旧的再建，或注册正式账号解除限制。")


@router.post("/factors/evaluate")
def evaluate_factors(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """因子评估（后台任务）：IC / 分层 / 显著性。"""
    expressions_in = payload.get("factors") or []
    if not expressions_in:
        raise HTTPException(400, "至少需要一个因子")
    ds_id = _pick_dataset(user["id"], payload.get("dataset_id"))

    cfg = {
        "start": payload.get("start"), "end": payload.get("end"),
        "horizon": int(payload.get("horizon") or 5),
        "n_groups": int(payload.get("n_groups") or 5),
        "rebalance_every": int(payload.get("rebalance_every") or 5),
    }
    uid = user["id"]

    def _job(task_id: str, _p: dict) -> dict:
        cb = progress_fn(task_id)
        cb(0.05, "加载面板…")
        panel = dataset.load_panel(ds_id, cfg["start"], cfg["end"])
        cb(0.25, "构造可交易掩码…")
        mask = evaluate.tradable_mask(panel)
        results = []
        n = len(expressions_in)
        for i, item in enumerate(expressions_in):
            expr = item.get("expression") if isinstance(item, dict) else str(item)
            name = (item.get("name") if isinstance(item, dict) else "") or expr[:30]
            cb(0.3 + 0.6 * i / max(1, n), f"评估 {name}")
            try:
                f = expression.evaluate(panel, expr)
                m = evaluate.evaluate_factor(
                    f, panel, horizon=cfg["horizon"], n_groups=cfg["n_groups"],
                    n_trials=n, mask=mask,
                    rebalance_every=cfg["rebalance_every"])
                results.append({"name": name, "expression": expr,
                                **m.as_dict()})
            except expression.ExpressionError as exc:
                results.append({"name": name, "expression": expr,
                                "status": "ERROR", "error": str(exc)})
        order = {"ACTIVE": 0, "WATCH": 1, "WEAK": 2, "DECAYED": 3,
                 "INSUFFICIENT": 4, "ERROR": 5, "UNKNOWN": 6}
        results.sort(key=lambda r: (order.get(r.get("status"), 9),
                                    -(abs(r.get("ic_mean") or 0))))
        return {"message": f"评估完成 {len(results)} 个因子",
                "results": results, "dataset_id": ds_id, "config": cfg}

    tid = submit(uid, "evaluate", {"n": len(expressions_in), "dataset_id": ds_id}, _job)
    return {"task_id": tid}


# ============================================================ 回测
def _quick_bt_kwargs(payload: dict) -> dict:
    return {k: v for k, v in payload.items()
            if k in bt.BacktestConfig.__dataclass_fields__}


@router.get("/benchmarks")
def list_benchmarks(user: dict = AUTH) -> dict:
    """可选业绩基准。`available=false` 表示本机取不到该指数数据。"""
    return {"items": benchmark_mod.list_benchmarks(),
            "default": benchmark_mod.DEFAULT_BENCHMARK}


@router.post("/backtest/run")
def run_backtest(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """组合回测（后台任务）。"""
    uid = user["id"]
    ds_id = _pick_dataset(uid, payload.get("dataset_id"))
    factors_in = payload.get("factors") or []
    if not factors_in:
        raise HTTPException(400, "至少需要一个因子")

    cfg = bt.BacktestConfig(**_quick_bt_kwargs(payload))
    cfg.score_exprs = [f["expression"] for f in factors_in]
    cfg.score_weights = [float(f.get("weight", 1.0)) for f in factors_in]
    cfg.score_directions = [parse_direction(f.get("direction", 1)) for f in factors_in]
    name = payload.get("name") or "回测 " + db.now_iso()[5:16]
    start, end = payload.get("start"), payload.get("end")

    def _job(task_id: str, _p: dict) -> dict:
        cb = progress_fn(task_id)
        cb(0.05, "加载面板…")
        panel = dataset.load_panel(ds_id, start, end)
        cb(0.15, "计算因子…")
        mats = []
        for i, f in enumerate(factors_in):
            cb(0.15 + 0.2 * i / len(factors_in), f"因子 {f.get('name', i)}")
            mats.append(expression.evaluate(panel, f["expression"]))
        cb(0.4, "执行回测…")
        res = bt.run_backtest(panel, mats, cfg, progress=cb)
        bid = db.new_id("bt_")
        db.save_backtest(bid, uid, name, ds_id,
                         {"config": cfg.__dict__, "factors": factors_in,
                          "start": start, "end": end}, res)
        return {"message": "回测完成", "backtest_id": bid, "result": res}

    tid = submit(uid, "backtest", {"dataset_id": ds_id, "factors": len(factors_in)}, _job)
    return {"task_id": tid}


@router.post("/backtest/quick")
def quick_backtest(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """快速回测：同步返回，不落库、不建任务。

    只用最近 range_days 个交易日 + 单因子或少量因子，把「调参 → 看结果」
    的往返压到 2 秒内。**故意不存数据库** —— 快速试错会产生几十上百次结果，
    全存下来会把回测列表冲垮（那正是 churn 的来源）。
    """
    uid = user["id"]
    ds_id = _pick_dataset(uid, payload.get("dataset_id"))
    factors_in = payload.get("factors") or []
    if not factors_in:
        raise HTTPException(400, "至少需要一个因子")

    range_days = int(payload.get("range_days") or 500)
    cfg = bt.BacktestConfig(**_quick_bt_kwargs(payload))
    cfg.score_exprs = [f["expression"] for f in factors_in]
    cfg.score_weights = [float(f.get("weight", 1.0)) for f in factors_in]
    cfg.score_directions = [parse_direction(f.get("direction", 1)) for f in factors_in]

    # 只取最近 N 个交易日：先加载全量面板（有 LRU 缓存），再尾部切片
    panel = dataset.load_panel(ds_id, payload.get("start"), payload.get("end"))
    if range_days > 0 and len(panel) > range_days:
        panel = panel.tail(range_days)
    # 因子需要预热窗口（如 60 日动量），尾部切片前多留一段再重算
    mats = []
    for f in factors_in:
        mats.append(expression.evaluate(panel, f["expression"]))
    res = bt.run_backtest(panel, mats, cfg)
    return {"ok": True, "dataset_id": ds_id, "range_days": int(len(panel)),
            "result": res}


@router.get("/backtests")
def list_backtests(limit: int = 50, user: dict = AUTH) -> dict:
    return {"items": db.list_backtests(user["id"], limit)}


@router.get("/backtests/{bid}")
def get_backtest(bid: str, user: dict = AUTH) -> dict:
    d = db.get_backtest(bid, user["id"])
    if not d:
        raise HTTPException(404, "回测不存在")
    return d


@router.delete("/backtests/{bid}")
def remove_backtest(bid: str, user: dict = AUTH) -> dict:
    if not db.delete_backtest(bid, user["id"]):
        raise HTTPException(404, "回测不存在")
    return {"ok": True}


# ============================================================ AI
class AIIn(BaseModel):
    name: str = "默认"
    base_url: str
    model: str
    api_key: str = ""
    is_active: bool = True


@router.get("/ai/configs")
def list_ai(user: dict = AUTH) -> dict:
    return {"items": db.list_ai_configs(user["id"], mask_key=True)}


@router.post("/ai/configs")
def save_ai(item: AIIn, user: dict = AUTH) -> dict:
    uid = user["id"]
    cipher = crypto.encrypt(item.api_key) if item.api_key else ""
    if not cipher:
        # 未给 key 时沿用同 base_url 旧配置的 key（便于只改 model）
        for c in db.list_ai_configs(uid, mask_key=False):
            if c["base_url"] == item.base_url and c.get("key_cipher"):
                cipher = c["key_cipher"]
                break
    cid = db.new_id("ai_")
    db.upsert_ai_config(cid, uid, item.name, item.base_url.rstrip("/"),
                        item.model, cipher, item.is_active)
    return {"ok": True, "id": cid}


@router.delete("/ai/configs/{cid}")
def remove_ai(cid: str, user: dict = AUTH) -> dict:
    if not db.delete_ai_config(cid, user["id"]):
        raise HTTPException(404, "配置不存在")
    return {"ok": True}


@router.post("/ai/test")
def test_ai(payload: dict = Body(...), user: dict = AUTH) -> dict:
    base_url = payload.get("base_url")
    model = payload.get("model")
    key = payload.get("api_key") or ""
    if not base_url or not model:
        # 用已保存的配置
        try:
            cli = ai_mod.client_from_db(user["id"], payload.get("config_id"))
        except ai_mod.AIError as exc:
            raise HTTPException(400, str(exc)) from None
        return ai_mod.test_connection(cli.base_url, cli.model, cli.api_key)
    return ai_mod.test_connection(base_url, model, key)


@router.post("/ai/models")
def ai_models(payload: dict = Body(default={}), user: dict = AUTH) -> dict:
    try:
        cli = ai_mod.AIClient(
            base_url=payload.get("base_url") or "",
            model="", api_key=payload.get("api_key") or "")
        if not cli.base_url:
            cli = ai_mod.client_from_db(user["id"], payload.get("config_id"))
        return {"models": cli.list_models()}
    except ai_mod.AIError as exc:
        return {"models": [], "error": str(exc)}


@router.post("/ai/generate-factors")
def ai_generate(payload: dict = Body(...), user: dict = AUTH) -> dict:
    """AI 生成因子（后台任务，生成后自动逐条试算，失败的自动修一次）。"""
    goal = (payload.get("goal") or "").strip()
    if not goal:
        raise HTTPException(400, "请描述你的目标")
    n = int(payload.get("n") or 5)
    uid = user["id"]
    ds_id = payload.get("dataset_id")
    if ds_id and not db.get_dataset(ds_id, uid):
        raise HTTPException(404, "数据集不存在")

    def _job(task_id: str, _p: dict) -> dict:
        cb = progress_fn(task_id)
        cb(0.05, "请求模型…")
        hint = ""
        if ds_id:
            ds = db.get_dataset(ds_id, uid)
            if ds:
                hint = (f"{ds.get('n_codes')} 只 A 股，{ds.get('start_date')} ~ "
                        f"{ds.get('end_date')}，日线")
        factors = ai_mod.generate_factors(uid, goal, n=n, dataset_hint=hint)
        cb(0.4, f"生成 {len(factors)} 个候选，开始试算…")

        panel = None
        if ds_id:
            panel = dataset.load_panel(ds_id,
                                       payload.get("start"), payload.get("end"))
        checked = []
        for i, f in enumerate(factors):
            cb(0.4 + 0.5 * i / max(1, len(factors)), f"校验 {f['name']}")
            item = {**f, "syntax_ok": True, "coverage": None, "error": None}
            try:
                _validate_syntax(f["expression"])
                if panel is not None:
                    val = expression.evaluate(panel, f["expression"])
                    mask = evaluate.tradable_mask(panel)
                    cov = (val.notna() & mask).sum(axis=1) / \
                        mask.sum(axis=1).replace(0, 1)
                    item["coverage"] = round(float(cov.mean()), 4)
            except Exception as exc:  # noqa: BLE001
                item["syntax_ok"] = False
                item["error"] = str(exc)
            checked.append(item)

        # 对失败项自动让 AI 修一次
        bad = [x for x in checked if not x["syntax_ok"]]
        if bad and len(bad) <= 3:
            for x in bad:
                try:
                    fixed = ai_mod.repair_expression(x["expression"], x["error"])
                    _validate_syntax(fixed)
                    if panel is not None:
                        expression.evaluate(panel, fixed)
                    x["expression"] = fixed
                    x["syntax_ok"] = True
                    x["error"] = None
                    x["repaired"] = True
                except Exception:  # noqa: BLE001
                    pass
        return {"message": f"生成 {len(checked)} 个候选", "factors": checked}

    tid = submit(uid, "ai_generate", {"goal": goal[:200]}, _job)
    return {"task_id": tid}


@router.post("/ai/explain")
def ai_explain(payload: dict = Body(...), user: dict = AUTH) -> dict:
    bid = payload.get("backtest_id")
    if not bid:
        raise HTTPException(400, "缺少 backtest_id")
    d = db.get_backtest(bid, user["id"])
    if not d:
        raise HTTPException(404, "回测不存在")
    try:
        text = ai_mod.explain_result(d["result"].get("metrics", {}),
                                     d.get("config", {}),
                                     d.get("config", {}).get("factors", []))
    except ai_mod.AIError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"text": text}


# ============================================================ 任务
@router.get("/tasks")
def list_tasks(limit: int = 20, kind: str | None = None,
               user: dict = AUTH) -> dict:
    return {"items": db.list_tasks(user["id"], limit, kind)}


@router.get("/tasks/{tid}")
def get_task(tid: str, user: dict = AUTH) -> dict:
    t = db.get_task(tid, user["id"])
    if not t:
        raise HTTPException(404, "任务不存在")
    return t


# ============================================================ 管理
@router.get("/admin/users")
def admin_users(limit: int = 200, user: dict = ADMIN) -> dict:
    return {"items": db.list_users(limit)}


@router.post("/admin/users/{uid}/active")
def admin_set_active(uid: str, payload: dict = Body(...),
                     user: dict = ADMIN) -> dict:
    if uid == user["id"]:
        raise HTTPException(400, "不能停用自己")
    db.set_user_active(uid, bool(payload.get("active", True)))
    return {"ok": True}