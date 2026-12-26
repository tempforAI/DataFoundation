"""Independent signature tests with actual v1.0 contract sample shapes."""

import base64
import json
import unittest
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized

pytestmark = pytest.mark.security


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def encode(obj: dict[str, Any]) -> str:
    return b64(json.dumps(obj).encode())


class VerifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.private = Ed25519PrivateKey.generate()
        self.client_id, self.tid, self.iid = (str(uuid4()) for _ in range(3))
        self.clock = 1_000_000.0
        self.fetches = 0
        self.keys = {"keys": [self.jwk("a", self.private)]}
        self.cache = JWKSCache(self.fetch, monotonic=lambda: self.clock)
        self.verifier = TokenVerifier(self.cache, self.client_id, "sample", now=lambda: self.clock)
        self.seen: set[str] = set()

    @staticmethod
    def jwk(kid: str, private: Ed25519PrivateKey) -> dict[str, str]:
        return {
            "kid": kid,
            "alg": "EdDSA",
            "kty": "OKP",
            "crv": "Ed25519",
            "use": "sig",
            "x": b64(private.public_key().public_bytes_raw()),
        }

    async def fetch(self) -> dict[str, Any]:
        self.fetches += 1
        return self.keys

    async def installed(self, tid: str, iid: str) -> bool:
        return (tid, iid) == (self.tid, self.iid)

    async def replay(self, tenant_id: str, jti: str, purpose: str, expiry: int) -> bool:
        self.assertEqual(tenant_id, self.tid)
        self.assertIn(purpose, {"action", "cancel"})
        self.assertGreater(expiry, self.clock)
        if jti in self.seen:
            return False
        self.seen.add(jti)
        return True

    def fixture(self, sample: str) -> dict[str, Any]:
        root = Path(__file__).resolve().parents[3]
        path = root / "contract-tests" / "v1.0" / "identity" / sample
        value: dict[str, Any] = json.loads(path.read_text())
        for key, item in value.items():
            if item == "{{uuid}}":
                value[key] = str(uuid4())
            elif item == "{{int}}":
                value[key] = int(self.clock)
            elif item == "{{str}}":
                value[key] = "nonce"
            elif item == "{{ref}}":
                value[key] = "preview-1"
        value.update(tid=self.tid, iid=self.iid, iat=int(self.clock), exp=int(self.clock + 120))
        if "cid" in value:
            value["cid"] = self.client_id
        aud = value["aud"]
        if isinstance(aud, str):
            value["aud"] = self.client_id
        else:
            value["aud"] = [self.client_id if x == "{{uuid}}" else x for x in aud]
        return value

    def sign(
        self,
        claims: dict[str, Any],
        typ: str = "zens-call+jwt",
        *,
        header: dict[str, Any] | None = None,
        private: Ed25519PrivateKey | None = None,
    ) -> str:
        prefix = encode(header or {"alg": "EdDSA", "typ": typ, "kid": "a"}) + "." + encode(claims)
        return prefix + "." + b64((private or self.private).sign(prefix.encode()))

    async def catalog(self, token: str) -> dict[str, Any]:
        return await self.verifier.callback(
            "Bearer " + token, purpose="catalog", installation=self.installed
        )

    async def test_catalog_contract(self) -> None:
        claims = self.fixture("claims-call-catalog.json")
        self.assertEqual((await self.catalog(self.sign(claims)))["tid"], self.tid)
        self.assertEqual(self.fetches, 1)

    async def test_tampered_header_and_signature(self) -> None:
        claims = self.fixture("claims-call-catalog.json")
        for alg in ("none", "HS256", "RS256"):
            with self.assertRaises(Unauthorized):
                await self.catalog(
                    self.sign(claims, header={"alg": alg, "kid": "a", "typ": "zens-call+jwt"})
                )
        with self.assertRaises(Unauthorized):
            await self.catalog(self.sign(claims, private=Ed25519PrivateKey.generate()))
        token = self.sign(claims)
        first, _, last = token.split(".")
        with self.assertRaises(Unauthorized):
            await self.catalog(first + ".é." + last)

    async def test_each_claim_bound(self) -> None:
        claims = self.fixture("claims-call-catalog.json")
        wrong = {
            "iss": "other",
            "aud": [str(uuid4())],
            "cid": str(uuid4()),
            "tid": str(uuid4()),
            "iid": str(uuid4()),
            "pur": "cancel",
            "ext": "other",
            "exp": int(self.clock - 60),
            "iat": int(self.clock + 60),
            "sub": None,
            "jti": False,
        }
        for key, value in wrong.items():
            with self.subTest(key=key), self.assertRaises(Unauthorized):
                await self.catalog(self.sign(claims | {key: value}))

    async def test_identity_nonce(self) -> None:
        claims = self.fixture("claims-id.json")
        token = self.sign(claims, "JWT")
        self.assertEqual(
            (await self.verifier.identity(token, nonce="nonce", installation=self.installed))[
                "sub"
            ],
            claims["sub"],
        )
        with self.assertRaises(Unauthorized):
            await self.verifier.identity(token, nonce="wrong", installation=self.installed)
        with self.assertRaises(Unauthorized):
            await self.catalog(token)

    async def test_tool_name(self) -> None:
        claims = self.fixture("claims-user-tool.json")
        token = self.sign(claims, "zens-user+jwt")
        await self.verifier.callback(
            "Bearer " + token,
            purpose="tool",
            tool="lookup_items",
            installation=self.installed,
        )
        with self.assertRaises(Unauthorized):
            await self.verifier.callback(
                "Bearer " + token,
                purpose="tool",
                tool="wrong",
                installation=self.installed,
            )

    async def test_action_replay_requires_persistent_consumer(self) -> None:
        claims = self.fixture("claims-user-action.json")
        auth = "Bearer " + self.sign(claims, "zens-user+jwt")
        with self.assertRaises(Unauthorized):
            await self.verifier.callback(
                auth, purpose="action", ref="preview-1", installation=self.installed
            )
        await self.verifier.callback(
            auth,
            purpose="action",
            ref="preview-1",
            installation=self.installed,
            claim_replay=self.replay,
        )
        with self.assertRaises(Unauthorized):
            await self.verifier.callback(
                auth,
                purpose="action",
                ref="preview-1",
                installation=self.installed,
                claim_replay=self.replay,
            )

    async def test_cancel_ref_and_replay(self) -> None:
        claims = self.fixture("claims-call-cancel.json")
        auth = "Bearer " + self.sign(claims)
        with self.assertRaises(Unauthorized):
            await self.verifier.callback(
                auth,
                purpose="cancel",
                ref="wrong",
                installation=self.installed,
                claim_replay=self.replay,
            )
        await self.verifier.callback(
            auth,
            purpose="cancel",
            ref="preview-1",
            installation=self.installed,
            claim_replay=self.replay,
        )
        with self.assertRaises(Unauthorized):
            await self.verifier.callback(
                auth,
                purpose="cancel",
                ref="preview-1",
                installation=self.installed,
                claim_replay=self.replay,
            )

    async def test_duplicate_signed_claim_rejected(self) -> None:
        claims = self.fixture("claims-call-catalog.json")
        payload = json.dumps(claims).rstrip("}") + ',"iss":"zens"}'
        prefix = encode({"alg": "EdDSA", "typ": "zens-call+jwt", "kid": "a"}) + "."
        prefix += b64(payload.encode())
        token = prefix + "." + b64(self.private.sign(prefix.encode()))
        with self.assertRaises(Unauthorized):
            await self.catalog(token)

    async def test_rotation_throttle_and_expiry(self) -> None:
        await self.cache.key("a")
        key_b = Ed25519PrivateKey.generate()
        self.keys["keys"].append(self.jwk("b", key_b))
        with self.assertRaises(Unauthorized):
            await self.cache.key("b")
        self.assertEqual(self.fetches, 1)
        self.clock += 60
        await self.cache.key("b")
        self.assertEqual(self.fetches, 2)
        self.keys = {"keys": [self.jwk("b", key_b)]}
        self.clock += 3600
        with self.assertRaises(Unauthorized):
            await self.cache.key("a")

    async def test_duplicate_jwks_kid_rejected(self) -> None:
        self.keys["keys"].append(self.jwk("a", Ed25519PrivateKey.generate()))
        with self.assertRaises(Unauthorized):
            await self.cache.key("a")


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_no_redirect_or_credentials_to_wrong_route(self) -> None:
        requests: list[httpx.Request] = []

        def response(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://other.test"})

        client = ZensClient("https://zens.test", transport=httpx.MockTransport(response))
        try:
            with self.assertRaises(BridgeError):
                await client.request(Endpoint.JWKS, bearer="secret")
            with self.assertRaises(BridgeError):
                await client.jwks()
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].url.host, "zens.test")
            self.assertNotIn("Authorization", requests[0].headers)
        finally:
            await client.aclose()

    async def test_retry_after(self) -> None:
        requests: list[httpx.Request] = []

        def response(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "30"})

        client = ZensClient("https://zens.test", transport=httpx.MockTransport(response))
        try:
            for _ in range(2):
                with self.assertRaises(BridgeError) as error:
                    await client.request(Endpoint.ORG_VERSION, bearer="token")
                self.assertEqual(error.exception.status, 429)
            self.assertEqual(len(requests), 1)
        finally:
            await client.aclose()

    async def test_oversize_and_duplicate_keys(self) -> None:
        for content in (b"x" * (1024 * 1024 + 1), b'{"keys":[],"keys":[]}'):
            client = ZensClient(
                "https://zens.test",
                transport=httpx.MockTransport(
                    lambda _, content=content: httpx.Response(
                        200,
                        headers={"Content-Type": "application/json"},
                        content=content,
                    )
                ),
            )
            try:
                with self.assertRaises(BridgeError):
                    await client.jwks()
            finally:
                await client.aclose()

    def test_invalid_origin(self) -> None:
        for origin in (
            "http://zens.test",
            "https://a:b@zens.test",
            "https://zens.test/path",
        ):
            with self.assertRaises(ValueError):
                ZensClient(origin)
