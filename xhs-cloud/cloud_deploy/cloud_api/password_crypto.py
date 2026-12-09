# -*- coding: utf-8 -*-
"""会员密码哈希：新口令用 scrypt；旧 salt$sha256 仍可校验，登录成功后重哈希。"""
from __future__ import annotations

import hashlib
import hmac
import secrets

# 登录路径可接受的成本（约几十 ms 级）；勿再抬高以免拖垮云机
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"
    )


def needs_rehash(stored: str) -> bool:
    return not str(stored or "").startswith("scrypt$")


def verify_password(password: str, stored: str) -> bool:
    raw = str(stored or "")
    if not raw or password is None:
        return False
    if raw.startswith("scrypt$"):
        try:
            _tag, n_s, r_s, p_s, salt_hex, dig_hex = raw.split("$", 5)
            n, r, p = int(n_s), int(r_s), int(p_s)
            salt = bytes.fromhex(salt_hex)
            expect = bytes.fromhex(dig_hex)
            got = hashlib.scrypt(
                password.encode("utf-8"),
                salt=salt,
                n=n,
                r=r,
                p=p,
                dklen=len(expect),
            )
            return hmac.compare_digest(got, expect)
        except Exception:
            return False
    # 旧格式：salt$sha256hex
    try:
        salt, digest = raw.split("$", 1)
    except ValueError:
        return False
    if not salt or not digest:
        return False
    legacy = hashlib.sha256(f"{salt}:{password}".encode()).hexdigest()
    return hmac.compare_digest(legacy, digest)
