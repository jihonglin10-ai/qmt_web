# -*- coding: utf-8 -*-
"""密钥加密（Fernet，密钥文件本地 0600）。

原则：AI 的 api_key 绝不明文入库、绝不回传前端。
用 storage/keys/fernet.key 作为本地主密钥，只有同机器同用户能解。
"""
from __future__ import annotations

import base64
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from ..config import settings


def _key_path() -> Path:
    return settings.KEY_DIR / "fernet.key"


def _fernet() -> Fernet:
    p = _key_path()
    if not p.exists():
        key = Fernet.generate_key()
        p.write_bytes(key)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return Fernet(p.read_bytes().strip())


def encrypt(plain: str) -> str:
    if not plain:
        return ""
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""