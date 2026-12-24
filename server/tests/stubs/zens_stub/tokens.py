"""桩的签名钥匙环与令牌(03 §2.2 令牌体系、§2.3 签名钥匙与 JWKS)。

- 钥匙编号 `zk_<YYYYMMDD>_<8 位十六进制>`(03 §1.2);状态 `active` → `retiring` → `retired`,
  同一时刻至多一把 `active`;`retiring` 满 24 小时后读取钥匙集时置 `retired`(03 §2.3)。
- JWKS 含 `active` 与 `retiring`,按 `kid` 升序;没有钥匙时 `{"keys":[]}`。
- 令牌一律 EdDSA 紧凑序列化;`forge()` 给控制接口「签发任意令牌」用(17 §5.1):可改 `alg`、篡改字段、
  改一个签名字节,供数据基座令牌校验的反例用例。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from tests.stubs.zens_stub import ed25519

ISSUER = "zens"
RETIRING_KEEP = timedelta(hours=24)  # 03 §2.3:> 最长令牌寿命 600 秒 + 扩展 JWKS 缓存 1 小时


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def compact_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass
class SigningKey:
    kid: str
    seed: bytes
    status: str  # active | retiring | retired
    created_at: datetime
    retiring_at: datetime | None = None
    retired_at: datetime | None = None

    @property
    def public(self) -> bytes:
        return ed25519.public_key(self.seed)

    def jwk(self) -> dict[str, str]:
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": b64url(self.public),
            "kid": self.kid,
            "use": "sig",
            "alg": "EdDSA",
        }


@dataclass
class KeyRing:
    keys: list[SigningKey] = field(default_factory=list)

    def _new_kid(self, now: datetime) -> str:
        while True:
            kid = f"zk_{now:%Y%m%d}_{secrets.token_hex(4)}"
            if all(k.kid != kid for k in self.keys):
                return kid

    def refresh(self, now: datetime) -> None:
        for key in self.keys:
            if (
                key.status == "retiring"
                and key.retiring_at
                and now - key.retiring_at >= RETIRING_KEEP
            ):
                key.status = "retired"
                key.retired_at = now

    def active(self, now: datetime) -> SigningKey:
        """当前签名钥匙;第一次需要签名时生成(03 §2.3「生成」)。"""
        self.refresh(now)
        for key in self.keys:
            if key.status == "active":
                return key
        key = SigningKey(self._new_kid(now), secrets.token_bytes(32), "active", now)
        self.keys.append(key)
        return key

    def rotate(self, now: datetime) -> SigningKey:
        """手动轮换:原 active 置 retiring,新钥匙 active(03 §2.3「轮换」)。"""
        self.refresh(now)
        for key in self.keys:
            if key.status == "active":
                key.status = "retiring"
                key.retiring_at = now
        key = SigningKey(self._new_kid(now), secrets.token_bytes(32), "active", now)
        self.keys.append(key)
        return key

    def jwks(self, now: datetime) -> dict[str, list[dict[str, str]]]:
        self.refresh(now)
        live = [k for k in self.keys if k.status in ("active", "retiring")]
        return {"keys": [k.jwk() for k in sorted(live, key=lambda k: k.kid)]}

    def find(self, kid: str, now: datetime) -> SigningKey | None:
        self.refresh(now)
        for key in self.keys:
            if key.kid == kid and key.status in ("active", "retiring"):
                return key
        return None

    def listing(self) -> list[dict[str, Any]]:
        def ts(v: datetime | None) -> str | None:
            return v.isoformat() if v else None

        return [
            {
                "kid": k.kid,
                "status": k.status,
                "created_at": ts(k.created_at),
                "retiring_at": ts(k.retiring_at),
                "retired_at": ts(k.retired_at),
            }
            for k in sorted(self.keys, key=lambda k: k.kid)
        ]


def encode(header: dict[str, Any], claims: dict[str, Any], key: SigningKey) -> str:
    signing_input = f"{b64url(compact_json(header))}.{b64url(compact_json(claims))}"
    signature = ed25519.sign(key.seed, signing_input.encode("ascii"))
    return f"{signing_input}.{b64url(signature)}"


def sign(typ: str, claims: dict[str, Any], key: SigningKey) -> str:
    return encode({"alg": "EdDSA", "kid": key.kid, "typ": typ}, claims, key)


def decode_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, str]:
    """拆出 JOSE 头、载荷、签名与签名输入;格式不对抛 ValueError(调用方按 401 处理)。"""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("令牌不是三段")
    header = json.loads(b64url_decode(parts[0]))
    claims = json.loads(b64url_decode(parts[1]))
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise ValueError("令牌头或载荷不是对象")
    return header, claims, b64url_decode(parts[2]), f"{parts[0]}.{parts[1]}"


def verify(token: str, ring: KeyRing, now: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    """验签:`alg = EdDSA`、`kid` 在钥匙集里、签名正确(03 §2.4 第 1 步的密码学部分)。"""
    header, claims, signature, signing_input = decode_unverified(token)
    if header.get("alg") != "EdDSA":
        raise ValueError("alg 不是 EdDSA")
    key = ring.find(str(header.get("kid", "")), now)
    if key is None:
        raise ValueError("kid 不在钥匙集")
    if not ed25519.verify(key.public, signing_input.encode("ascii"), signature):
        raise ValueError("签名不对")
    return header, claims


def base_claims(now: datetime, lifetime: int, **values: Any) -> dict[str, Any]:
    iat = int(now.timestamp())
    claims: dict[str, Any] = {"iss": ISSUER}
    claims.update(values)
    claims.update({"iat": iat, "exp": iat + lifetime, "jti": str(uuid.uuid4())})
    return claims


def forge(
    ring: KeyRing,
    now: datetime,
    header: dict[str, Any],
    claims: dict[str, Any],
    flip_signature_byte: int | None = None,
) -> str:
    """控制接口「签发任意令牌」(17 §5.1):头与载荷原样采用,`alg` 决定怎么签。

    - `EdDSA`:用当前 active 钥匙签(头里写了别的 `kid` 时照写,验签会失败,用于「不认识的 kid」反例);
    - `none`:不签名,第三段为空;
    - `HS256`:用固定的测试串做 HMAC(模拟「把公钥当 HMAC 密钥」一类的算法混淆攻击);
    - `flip_signature_byte`:把签名的第 N 个字节翻转一位。
    """
    key = ring.active(now)
    head = dict(header)
    alg = head.setdefault("alg", "EdDSA")
    head.setdefault("kid", key.kid)
    signing_input = f"{b64url(compact_json(head))}.{b64url(compact_json(claims))}"
    if alg == "EdDSA":
        signature = ed25519.sign(key.seed, signing_input.encode("ascii"))
    elif alg == "none":
        signature = b""
    else:
        mac_key = hashlib.sha256(key.public).digest()
        signature = hmac.new(mac_key, signing_input.encode("ascii"), hashlib.sha256).digest()
    if flip_signature_byte is not None and signature:
        index = flip_signature_byte % len(signature)
        flipped = bytearray(signature)
        flipped[index] ^= 0x01
        signature = bytes(flipped)
    return f"{signing_input}.{b64url(signature)}"
