"""信封加密与主密钥金丝雀(《15》§4.2–§4.3、06 §9.1;15:D-02、14-12)。

- 密钥加密密钥 KEK = HKDF-SHA256(DF_MASTER_KEY, salt="datafoundation", info="df/kek/v<kek_id>");
- 每条密文一把 32 字节随机数据密钥 DEK,用 KEK 以 AES-256-GCM 包裹(48 字节 = 32 + 16 标签,nonce 12);
- 明文用 DEK 以 AES-256-GCM 加密,nonce 每次随机;附加认证数据(AAD)把密文绑在所属记录上。
- 平台级密文(`platform_secrets`)的 AAD = `platform|<name>|<version>`(05 §2.2)。

主密钥金丝雀:首次启动写入 `master_key_canary`;之后每次启动用当前主密钥解开,解不开 →
`master_key_mismatch` 拒绝启动(14 §3.6 第 9 条),且不改库(14-12)。

实现只用 `cryptography`(15 §4.3「不自己写加密原语」)。主密钥、KEK、DEK 只在内存,不进日志与错误。
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from datafoundation.config import Secret
from datafoundation.store.db import Tx

HKDF_SALT = b"datafoundation"
CANARY_NAME = "master_key_canary"
# 金丝雀明文是固定的公开串:它只证明「这把主密钥就是写入时那把」,本身不是秘密。
CANARY_PLAINTEXT = b"datafoundation master key canary v1"
CURRENT_KEK_ID = 1  # 主密钥轮换时递增(15 §4.5);轮换流程归 P2 的 credential_rewrap


class DecryptError(Exception):
    """解不开:主密钥不对、密文或 AAD 被改、拷到了别的行。不带任何密钥材料。"""


@dataclass(frozen=True)
class Sealed:
    kek_id: int
    wrapped_dek: bytes
    dek_nonce: bytes
    nonce: bytes
    ciphertext: bytes


def _master_bytes(master_key: Secret) -> bytes:
    raw = base64.b64decode(master_key.reveal(), validate=True)
    if len(raw) != 32:  # config 已校验;这里再挡一次,防止绕过配置直接调用
        raise ValueError("主密钥长度不对")
    return raw


def derive_kek(master_key: Secret, kek_id: int) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=HKDF_SALT,
        info=f"df/kek/v{kek_id}".encode(),
    )
    return hkdf.derive(_master_bytes(master_key))


def seal(master_key: Secret, plaintext: bytes, aad: bytes, kek_id: int = CURRENT_KEK_ID) -> Sealed:
    dek = AESGCM.generate_key(bit_length=256)
    dek_nonce = os.urandom(12)
    wrapped = AESGCM(derive_kek(master_key, kek_id)).encrypt(dek_nonce, dek, aad)
    nonce = os.urandom(12)
    ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
    return Sealed(kek_id, wrapped, dek_nonce, nonce, ciphertext)


def unseal(master_key: Secret, sealed: Sealed, aad: bytes) -> bytes:
    try:
        dek = AESGCM(derive_kek(master_key, sealed.kek_id)).decrypt(
            sealed.dek_nonce, sealed.wrapped_dek, aad
        )
        return AESGCM(dek).decrypt(sealed.nonce, sealed.ciphertext, aad)
    except (InvalidTag, ValueError) as exc:
        raise DecryptError("解密失败") from exc


def rewrap_dek(
    old_master: Secret, new_master: Secret, sealed: Sealed, aad: bytes, new_kek_id: int
) -> Sealed:
    """Prepare one new authenticated DEK wrapping without touching the payload.

    This primitive performs no database write or key selection. A rotation
    coordinator must prove the current epoch and stored row/AAD, handle mixed
    generations safely and commit with CAS. Do not derive a new epoch from an
    arbitrary caller input or treat this primitive as the rotation lifecycle.
    """
    if (
        type(new_kek_id) is not int
        or not 1 <= sealed.kek_id < new_kek_id < 2**31
        or new_kek_id != sealed.kek_id + 1
        or old_master == new_master
    ):
        raise ValueError("invalid rewrap transition")
    try:
        dek = AESGCM(derive_kek(old_master, sealed.kek_id)).decrypt(
            sealed.dek_nonce, sealed.wrapped_dek, aad
        )
        if len(dek) != 32:
            raise ValueError
        dek_nonce = os.urandom(12)
        wrapped = AESGCM(derive_kek(new_master, new_kek_id)).encrypt(dek_nonce, dek, aad)
    except (InvalidTag, ValueError) as exc:
        raise DecryptError("解密失败") from exc
    # Preserve the original payload ciphertext, payload nonce and AAD exactly.
    return Sealed(new_kek_id, wrapped, dek_nonce, sealed.nonce, sealed.ciphertext)


def platform_aad(name: str, version: int) -> bytes:
    return f"platform|{name}|{version}".encode()


class MasterKeyMismatch(Exception):
    """14 §3.6 第 9 条 `master_key_mismatch`。"""


async def ensure_master_key_canary(
    tx: Tx, master_key: Secret, previous: Secret | None = None, *, create_missing: bool = True
) -> bool:
    """首次启动写入金丝雀,之后核对。返回 True 表示本次新写入。

    并发启动的多个实例:`ON CONFLICT DO NOTHING` 保证只有一份;没写进去的实例接着读出来核对。
    核对失败只抛异常,不改库(14-12)。
    """
    # Local import avoids a sealing <-> epoch resolver module cycle.
    from datafoundation.store.key_epoch_db import LegacyKeyring, load_db_keyring

    ring = await load_db_keyring(tx, master_key, previous)
    if not isinstance(ring, LegacyKeyring):
        # The active registry canary is authoritative after verified adoption.
        # A prepared future node may read with its previous key, but all
        # business writers separately enforce ring.writable.
        return False
    if ring.canary_verified:
        return False
    if not create_missing:
        raise MasterKeyMismatch("master_key_mismatch")
    # Missing only: a bad/tampered existing canary must never be replaced.
    # This is the original explicit first-start bootstrap allowance, not an
    # envelope-writer fallback after activation.
    if (
        await tx.fetchval(
            "SELECT EXISTS(SELECT 1 FROM df.platform_secrets WHERE name=$1)", CANARY_NAME
        )
        is not False
    ):
        raise MasterKeyMismatch("master_key_mismatch")
    sealed = seal(master_key, CANARY_PLAINTEXT, platform_aad(CANARY_NAME, 1), 1)
    inserted = await tx.fetchval(
        """INSERT INTO df.platform_secrets
             (name, version, kek_id, wrapped_dek, dek_nonce, nonce, ciphertext)
           SELECT $1,1,$2,$3,$4,$5,$6
           WHERE EXISTS(SELECT 1 FROM df.key_epoch_state
                        WHERE singleton=true AND phase='legacy_unverified')
           ON CONFLICT(name) DO NOTHING RETURNING true""",
        CANARY_NAME,
        sealed.kek_id,
        sealed.wrapped_dek,
        sealed.dek_nonce,
        sealed.nonce,
        sealed.ciphertext,
    )
    # Existing 0018 trigger holds its state lock through this transaction.
    # Even an active=1 adoption racing a bootstrap cannot commit a new
    # legacy canary: re-read the actual state after any attempted insert.
    latest = await load_db_keyring(tx, master_key, previous)
    if not isinstance(latest, LegacyKeyring) or not latest.canary_verified:
        raise MasterKeyMismatch("master_key_mismatch")
    if inserted and not latest.writable:
        raise MasterKeyMismatch("master_key_mismatch")
    return inserted is True
