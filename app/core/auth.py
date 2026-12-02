# -*- coding: utf-8 -*-
"""用户认证：密码哈希 + JWT 签名会话 + FastAPI 依赖注入。

为什么不用 passlib / python-jose：
- 本项目的依赖已经够多了，能少一个是一个；
- pbkdf2_hmac 是标准库 `hashlib` 提供的，RFC 2898 的实现，
  比手写任何东西都安全；260000 轮是 OWASP 2023 的建议下限。
- JWT 只用到 HS256（对称签名），用一个 30 行的实现足够，
  也顺便避免了第三方库把 `alg=none` 解析成有效 token 这类历史漏洞。
  **注意：我们显式校验 alg，不接受 header 里自报的算法。**

安全约定
--------
1. 密码永不明文落库、永不出现在日志与响应里。
2. token 里只放 uid / username / role / exp，不放任何敏感信息。
3. 比较签名用 `hmac.compare_digest`（常量时间），防时序侧信道。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any

from fastapi import Depends, HTTPException, Request

from ..config import settings

PBKDF2_ROUNDS = 260_000
_ALG = "HS256"


# ============================================================================
# 密码哈希
# ============================================================================
def hash_password(password: str) -> str:
    """返回 `pbkdf2_sha256$轮数$盐$哈希`（base64）。"""
    if not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                             PBKDF2_ROUNDS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ROUNDS,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                                 int(rounds))
        return hmac.compare_digest(dk, expect)
    except Exception:
        return False


# ============================================================================
# JWT（HS256 精简实现）
# ============================================================================
def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


_secret_cache: bytes | None = None
_secret_lk = __import__("threading").Lock()


def _secret() -> bytes:
    """签名密钥：首次启动生成并落盘，之后一直复用。

    落盘的好处：重启服务不会把所有人踢下线。
    """
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    with _secret_lk:
        if _secret_cache is not None:
            return _secret_cache
        p = settings.JWT_SECRET_FILE
        if p.is_file():
            raw = p.read_bytes().strip()
            if len(raw) >= 32:
                _secret_cache = raw
                return raw
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(48)
        p.write_bytes(raw)
        try:
            os.chmod(p, 0o600)       # Windows 上无效，Linux 上生效
        except OSError:
            pass
        _secret_cache = raw
        return raw


def make_token(uid: str, username: str, role: str = "user",
               ttl_hours: int | None = None) -> str:
    ttl = (ttl_hours if ttl_hours is not None else settings.TOKEN_TTL_HOURS)
    now = int(time.time())
    header = {"alg": _ALG, "typ": "JWT"}
    payload = {"sub": uid, "username": username, "role": role,
               "iat": now, "exp": now + ttl * 3600}
    seg = (_b64e(json.dumps(header, separators=(",", ":")).encode()) + "." +
           _b64e(json.dumps(payload, separators=(",", ":")).encode()))
    sig = hmac.new(_secret(), seg.encode(), hashlib.sha256).digest()
    return seg + "." + _b64e(sig)


class AuthError(Exception):
    pass


def decode_token(token: str) -> dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("token 格式错误")
        seg, sig_b64 = parts[0] + "." + parts[1], parts[2]
        # ★ 先验签，再解 JSON —— 顺序不能反，否则等于没验
        expect = hmac.new(_secret(), seg.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64d(sig_b64), expect):
            raise AuthError("签名不匹配")
        header = json.loads(_b64d(parts[0]))
        if header.get("alg") != _ALG:
            raise AuthError("不支持的算法")
        payload = json.loads(_b64d(parts[1]))
        if int(payload.get("exp") or 0) <= int(time.time()):
            raise AuthError("登录已过期")
        if not payload.get("sub"):
            raise AuthError("token 缺少主体")
        return payload
    except AuthError:
        raise
    except Exception as exc:
        raise AuthError(f"token 无效：{type(exc).__name__}") from None


# ============================================================================
# FastAPI 依赖
# ============================================================================
def _extract(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    # 也支持 ?token= 便于 curl 与 iframe 场景（只读用途）
    q = request.query_params.get("token")
    return (q or "").strip()


def current_user(request: Request) -> dict:
    """需要登录的接口用这个。"""
    from . import db
    token = _extract(request)
    if not token:
        raise HTTPException(401, "请先登录",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        payload = decode_token(token)
    except AuthError as exc:
        raise HTTPException(401, str(exc),
                            headers={"WWW-Authenticate": "Bearer"}) from None
    user = db.get_user(payload["sub"])
    if not user:
        raise HTTPException(401, "账号不存在或已被删除")
    if not user.get("is_active"):
        raise HTTPException(403, "账号已被停用")
    return user


def optional_user(request: Request) -> dict | None:
    """匿名也能访问的接口用这个（如 /reference 手册）。"""
    token = _extract(request)
    if not token:
        return None
    try:
        payload = decode_token(token)
    except AuthError:
        return None
    from . import db
    return db.get_user(payload["sub"])


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(403, "需要管理员权限")
    return user


# 便捷别名，路由里直接 `user: dict = AUTH`
AUTH = Depends(current_user)
MAYBE_AUTH = Depends(optional_user)
ADMIN = Depends(require_admin)


# ============================================================================
# 游客模式
# ============================================================================
GUEST_ROLE = "guest"


def is_guest(user: dict | None) -> bool:
    return (user or {}).get("role") == GUEST_ROLE


def guest_username() -> str:
    """一次性游客用户名：`guest_` + 10 位随机串。

    必须唯一且不可猜测 —— 用户名是库里的唯一键，撞了会直接 500。
    前缀 `guest_` 也让运维在用户列表里一眼认出哪些是可删的临时账号。
    """
    # 去掉容易混淆的 0/O/1/l/I
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    tail = "".join(secrets.choice(alphabet) for _ in range(10))
    return f"guest_{tail}"


def guest_pass_hash() -> str:
    """游客账号的密码哈希：用一个**谁也不知道**的随机串算出来。

    ★ 为什么要算真哈希而不是塞个占位符：
      如果写死一个假哈希，万一有人构造出能通过 verify 的输入就变成后门；
      用随机 32 字节做原文、算完就把原文丢掉，等于这个账号**永远无法登录**，
      只能靠签发的 token 使用。游客想保留数据就注册正式账号。
    """
    return hash_password(secrets.token_urlsafe(32))


def validate_username(name: str) -> str:
    name = (name or "").strip()
    if not (3 <= len(name) <= 32):
        raise ValueError("用户名需 3-32 个字符")
    # 允许中文、字母、数字、下划线、连字符
    for ch in name:
        if not (ch.isalnum() or ch in "_-" or "\u4e00" <= ch <= "\u9fff"):
            raise ValueError("用户名只能包含中英文、数字、下划线、连字符")
    if name.lower() in ("system", "admin", "root", "quantpulse"):
        raise ValueError("该用户名已被系统保留")
    # 游客前缀留给系统自动生成，防止有人注册个 guest_xxx 冒充/混淆
    if name.lower().startswith("guest"):
        raise ValueError("guest 开头的用户名由系统保留")
    return name


def validate_password(pwd: str) -> str:
    pwd = pwd or ""
    if len(pwd) < 8:
        raise ValueError("密码至少 8 位")
    if len(pwd) > 128:
        raise ValueError("密码不能超过 128 位")
    if pwd.isdigit() or pwd.isalpha():
        raise ValueError("密码需同时包含字母和数字")
    return pwd