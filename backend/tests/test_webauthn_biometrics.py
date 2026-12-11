"""
Automated Cryptographic & Security Test Suite for FIDO2 / WebAuthn Fingerprint Authentication.

Uses real ECDSA P-256 WebAuthn keypairs, CBOR attestation objects, authenticatorData, and
clientDataJSON signatures (verified end-to-end by py_webauthn) against an isolated async
in-memory session / mock DB adapter or SQLAlchemy tables.
"""

import hashlib
import json
import os
import struct
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn import base64url_to_bytes
from webauthn.helpers import bytes_to_base64url

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.security import create_access_token, decode_access_token_payload
from db.models import BiometricEnrollmentToken, User, UserRole, WebAuthnChallenge, WebAuthnCredential
from services.webauthn_service import (
    _RATE_BUCKETS,
    WebAuthnServiceError,
    build_login_options,
    build_registration_options,
    consume_assisted_enrollment_token,
    create_assisted_enrollment_token,
    deactivate_user_credentials,
    enforce_rate_limit,
    resolve_assisted_enrollment_token,
    verify_and_store_registration,
    verify_login_assertion,
)


class FakeAuthenticator:
    """Real software FIDO2 P-256 ECDSA authenticator for cryptographic end-to-end verification."""

    def __init__(self, rp_id: str = "localhost", origin: str = "http://localhost:5173"):
        self.rp_id = rp_id
        self.origin = origin
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(32)
        self.sign_count = 0

    def _cose_public_key_bytes(self) -> bytes:
        pub_numbers = self.private_key.public_key().public_numbers()
        x = pub_numbers.x.to_bytes(32, "big")
        y = pub_numbers.y.to_bytes(32, "big")
        cose_map = {
            1: 2,   # kty: EC2
            3: -7,  # alg: ES256
            -1: 1,  # crv: P-256
            -2: x,
            -3: y,
        }
        return cbor2.dumps(cose_map)

    def make_registration_credential(self, challenge_b64: str, origin_override: str = None, sign_count: int = 0) -> dict:
        origin = origin_override or self.origin
        client_data = json.dumps({
            "type": "webauthn.create",
            "challenge": challenge_b64,
            "origin": origin,
            "crossOrigin": False,
        }).encode("utf-8")

        rp_id_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        flags = 0x01 | 0x04 | 0x40  # UP + UV + AT
        aaguid = b"\x00" * 16
        cred_len = struct.pack(">H", len(self.credential_id))
        cose_pub = self._cose_public_key_bytes()
        auth_data = rp_id_hash + bytes([flags]) + struct.pack(">I", sign_count) + aaguid + cred_len + self.credential_id + cose_pub

        attestation_obj = cbor2.dumps({
            "fmt": "none",
            "attStmt": {},
            "authData": auth_data,
        })

        cred_b64 = bytes_to_base64url(self.credential_id)
        return {
            "id": cred_b64,
            "rawId": cred_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data),
                "attestationObject": bytes_to_base64url(attestation_obj),
                "transports": ["internal"],
            },
        }

    def make_assertion_credential(
        self,
        challenge_b64: str,
        origin_override: str = None,
        sign_count_override: int = None,
    ) -> dict:
        origin = origin_override or self.origin
        if sign_count_override is not None:
            sc = sign_count_override
        else:
            self.sign_count += 1
            sc = self.sign_count

        client_data = json.dumps({
            "type": "webauthn.get",
            "challenge": challenge_b64,
            "origin": origin,
            "crossOrigin": False,
        }).encode("utf-8")

        rp_id_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        flags = 0x01 | 0x04  # UP + UV
        auth_data = rp_id_hash + bytes([flags]) + struct.pack(">I", sc)

        client_data_hash = hashlib.sha256(client_data).digest()
        signature = self.private_key.sign(auth_data + client_data_hash, ec.ECDSA(hashes.SHA256()))

        cred_b64 = bytes_to_base64url(self.credential_id)
        return {
            "id": cred_b64,
            "rawId": cred_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data),
                "authenticatorData": bytes_to_base64url(auth_data),
                "signature": bytes_to_base64url(signature),
            },
        }


class InMemoryWebAuthnStore:
    """Minimal deterministic in-memory DB session matching SQLAlchemy operations used in webauthn_service."""

    def __init__(self):
        self.users = {}
        self.credentials = {}
        self.challenges = {}
        self.tokens = {}

    def add(self, obj):
        if isinstance(obj, User):
            self.users[obj.id] = obj
        elif isinstance(obj, WebAuthnCredential):
            self.credentials[obj.id] = obj
        elif isinstance(obj, WebAuthnChallenge):
            self.challenges[obj.id] = obj
        elif isinstance(obj, BiometricEnrollmentToken):
            self.tokens[obj.id] = obj

    async def commit(self):
        return None

    async def flush(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, obj):
        return None

    async def get(self, model, pk):
        if model is User:
            return self.users.get(pk)
        if model is WebAuthnChallenge:
            return self.challenges.get(pk)
        if model is WebAuthnCredential:
            return self.credentials.get(pk)
        if model is BiometricEnrollmentToken:
            return self.tokens.get(pk)
        return None


def _compile_stmt_params(stmt):
    return stmt.compile().params


class FakeAsyncDB(InMemoryWebAuthnStore):
    """Executes the select/update/delete statements generated by webauthn_service against in-memory dicts."""

    async def execute(self, stmt):
        sql = str(stmt)
        params = _compile_stmt_params(stmt)
        res = MagicMock()

        if sql.startswith("DELETE FROM webauthn_challenges"):
            cutoff = params.get("expires_at_1")
            to_del = [k for k, v in self.challenges.items() if cutoff and v.expires_at < cutoff]
            for k in to_del:
                del self.challenges[k]
            res.rowcount = len(to_del)
            return res

        if sql.startswith("UPDATE webauthn_challenges"):
            cid = params.get("id_1")
            ceremony = params.get("ceremony_1")
            now_bound = params.get("expires_at_1")
            consumed_val = params.get("consumed_at")
            row = self.challenges.get(cid)
            if row and row.ceremony == ceremony and row.consumed_at is None and row.expires_at > now_bound:
                row.consumed_at = consumed_val
                res.rowcount = 1
            else:
                res.rowcount = 0
            return res

        if sql.startswith("UPDATE webauthn_credentials"):
            uid = params.get("user_id_1")
            rev_at = params.get("revoked_at")
            count = 0
            for c in self.credentials.values():
                if c.user_id == uid and c.is_active:
                    c.is_active = False
                    c.revoked_at = rev_at
                    count += 1
            res.rowcount = count
            return res

        if sql.startswith("UPDATE biometric_enrollment_tokens"):
            tid = params.get("id_1")
            now_bound = params.get("expires_at_1")
            consumed_val = params.get("consumed_at")
            tok = self.tokens.get(tid)
            if tok and tok.consumed_at is None and tok.expires_at > now_bound:
                tok.consumed_at = consumed_val
                res.rowcount = 1
            else:
                res.rowcount = 0
            return res

        if "FROM webauthn_credentials" in sql:
            if "credential_id" in params or "credential_id_1" in params:
                cid_val = params.get("credential_id_1") or params.get("credential_id")
                found = next((c for c in self.credentials.values() if c.credential_id == cid_val), None)
                res.scalar_one_or_none.return_value = found
                res.scalars.return_value.all.return_value = [found] if found else []
                return res
            uid = params.get("user_id_1")
            only_active = params.get("is_active_1")
            rows = [
                c for c in self.credentials.values()
                if c.user_id == uid and (only_active is None or c.is_active == only_active)
            ]
            res.scalars.return_value.all.return_value = rows
            res.scalar_one_or_none.return_value = rows[0] if rows else None
            return res

        if "FROM users" in sql:
            email_val = params.get("email_1")
            found = next(
                (u for u in self.users.values() if u.email == email_val and not u.is_deleted),
                None,
            )
            res.scalar_one_or_none.return_value = found
            return res

        if "FROM biometric_enrollment_tokens" in sql:
            thash = params.get("token_hash_1")
            found = next((t for t in self.tokens.values() if t.token_hash == thash), None)
            res.scalar_one_or_none.return_value = found
            return res

        res.rowcount = 0
        res.scalar_one_or_none.return_value = None
        res.scalars.return_value.all.return_value = []
        return res


class TestWebAuthnBiometricsPipeline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _RATE_BUCKETS.clear()
        self.db = FakeAsyncDB()
        self.farmer = User(
            id=uuid.uuid4(),
            phone="+919876543210",
            name="Ramesh Kumar",
            role=UserRole.FARMER,
            is_approved=True,
            is_deleted=False,
        )
        self.farmer2 = User(
            id=uuid.uuid4(),
            phone="+919111222333",
            name="Suresh Patel",
            role=UserRole.FARMER,
            is_approved=True,
            is_deleted=False,
        )
        self.admin = User(
            id=uuid.uuid4(),
            email="admin@agrishield.com",
            name="System Admin",
            role=UserRole.ADMIN,
            is_approved=True,
            is_deleted=False,
        )
        self.db.add(self.farmer)
        self.db.add(self.farmer2)
        self.db.add(self.admin)

    async def test_farmer_register_and_1tap_login_happy_path(self):
        auth = FakeAuthenticator()
        cid, reg_opts = await build_registration_options(self.db, self.farmer, "register", "127.0.0.1")
        self.assertIn("43210"[-4:], reg_opts["user"]["displayName"])

        reg_payload = auth.make_registration_credential(reg_opts["challenge"], sign_count=1)
        cred = await verify_and_store_registration(
            self.db, self.farmer, cid, reg_payload, "register", "Mozilla/5.0 (Linux; Android 14) Chrome/120.0"
        )
        self.assertEqual(cred.user_id, self.farmer.id)
        self.assertEqual(cred.device_label, "Android Chrome")
        self.assertTrue(cred.is_active)

        # Returning 1-tap login
        lcid, login_opts = await build_login_options(self.db, "farmer", None, "127.0.0.1")
        assertion = auth.make_assertion_credential(login_opts["challenge"], sign_count_override=2)
        logged_user, used_cred = await verify_login_assertion(self.db, lcid, assertion, "farmer")

        self.assertEqual(logged_user.id, self.farmer.id)
        self.assertEqual(used_cred.sign_count, 2)
        self.assertIsNotNone(used_cred.last_used_at)

    async def test_replay_attack_rejected(self):
        auth = FakeAuthenticator()
        cid, reg_opts = await build_registration_options(self.db, self.farmer)
        await verify_and_store_registration(
            self.db, self.farmer, cid, auth.make_registration_credential(reg_opts["challenge"]), "register"
        )

        lcid, login_opts = await build_login_options(self.db, "farmer")
        assertion = auth.make_assertion_credential(login_opts["challenge"])

        await verify_login_assertion(self.db, lcid, assertion, "farmer")
        # Second use of exact same challenge/assertion must fail atomically
        with self.assertRaises(WebAuthnServiceError) as ctx:
            await verify_login_assertion(self.db, lcid, assertion, "farmer")
        self.assertEqual(ctx.exception.code, "BIOMETRIC_CHALLENGE_EXPIRED")

    async def test_wrong_origin_phishing_rejected(self):
        auth = FakeAuthenticator()
        cid, reg_opts = await build_registration_options(self.db, self.farmer)
        await verify_and_store_registration(
            self.db, self.farmer, cid, auth.make_registration_credential(reg_opts["challenge"]), "register"
        )

        lcid, login_opts = await build_login_options(self.db, "farmer")
        evil_assertion = auth.make_assertion_credential(
            login_opts["challenge"], origin_override="https://evil-phishing.example.com"
        )
        with self.assertRaises(WebAuthnServiceError) as ctx:
            await verify_login_assertion(self.db, lcid, evil_assertion, "farmer")
        self.assertEqual(ctx.exception.code, "BIOMETRIC_VERIFICATION_FAILED")

    async def test_role_isolation_blocks_farmer_on_admin_and_admin_on_farmer(self):
        farmer_auth = FakeAuthenticator()
        cid1, reg1 = await build_registration_options(self.db, self.farmer)
        await verify_and_store_registration(
            self.db, self.farmer, cid1, farmer_auth.make_registration_credential(reg1["challenge"]), "register"
        )

        admin_auth = FakeAuthenticator()
        cid2, reg2 = await build_registration_options(self.db, self.admin)
        await verify_and_store_registration(
            self.db, self.admin, cid2, admin_auth.make_registration_credential(reg2["challenge"]), "register"
        )

        # Farmer credential used on Admin portal -> 403 BIOMETRIC_ROLE_MISMATCH
        lcid_a, opts_a = await build_login_options(self.db, "admin")
        with self.assertRaises(WebAuthnServiceError) as ctx1:
            await verify_login_assertion(
                self.db, lcid_a, farmer_auth.make_assertion_credential(opts_a["challenge"]), "admin"
            )
        self.assertEqual(ctx1.exception.code, "BIOMETRIC_ROLE_MISMATCH")
        self.assertEqual(ctx1.exception.status_code, 403)

        # Admin credential used on Farmer portal -> 403 BIOMETRIC_ROLE_MISMATCH
        lcid_f, opts_f = await build_login_options(self.db, "farmer")
        with self.assertRaises(WebAuthnServiceError) as ctx2:
            await verify_login_assertion(
                self.db, lcid_f, admin_auth.make_assertion_credential(opts_f["challenge"]), "farmer"
            )
        self.assertEqual(ctx2.exception.code, "BIOMETRIC_ROLE_MISMATCH")
        self.assertEqual(ctx2.exception.status_code, 403)

    async def test_clone_detection_locks_credential_on_sign_count_rollback(self):
        auth = FakeAuthenticator()
        cid, reg_opts = await build_registration_options(self.db, self.farmer)
        cred = await verify_and_store_registration(
            self.db, self.farmer, cid, auth.make_registration_credential(reg_opts["challenge"], sign_count=5), "register"
        )

        lcid, opts = await build_login_options(self.db, "farmer")
        # Counter rollback (5 -> 3) simulates a cloned hardware authenticator
        rolled_back = auth.make_assertion_credential(opts["challenge"], sign_count_override=3)
        with self.assertRaises(WebAuthnServiceError) as ctx:
            await verify_login_assertion(self.db, lcid, rolled_back, "farmer")
        self.assertEqual(ctx.exception.code, "BIOMETRIC_CLONE_DETECTED")
        self.assertFalse(cred.is_active)

    async def test_synced_passkey_zero_sign_count_allowed(self):
        auth = FakeAuthenticator()
        cid, reg_opts = await build_registration_options(self.db, self.farmer)
        await verify_and_store_registration(
            self.db, self.farmer, cid, auth.make_registration_credential(reg_opts["challenge"], sign_count=0), "register"
        )

        lcid, opts = await build_login_options(self.db, "farmer")
        user, cred = await verify_login_assertion(
            self.db, lcid, auth.make_assertion_credential(opts["challenge"], sign_count_override=0), "farmer"
        )
        self.assertEqual(user.id, self.farmer.id)
        self.assertEqual(cred.sign_count, 0)

    async def test_cross_user_duplicate_credential_rejected(self):
        auth = FakeAuthenticator()
        cid1, reg1 = await build_registration_options(self.db, self.farmer)
        await verify_and_store_registration(
            self.db, self.farmer, cid1, auth.make_registration_credential(reg1["challenge"]), "register"
        )

        # Second farmer attempts to register exact same credential_id -> 409 CONFLICT
        cid2, reg2 = await build_registration_options(self.db, self.farmer2)
        with self.assertRaises(WebAuthnServiceError) as ctx:
            await verify_and_store_registration(
                self.db, self.farmer2, cid2, auth.make_registration_credential(reg2["challenge"]), "register"
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_deactivated_credential_blocked_after_account_deletion(self):
        auth = FakeAuthenticator()
        cid, reg_opts = await build_registration_options(self.db, self.farmer)
        await verify_and_store_registration(
            self.db, self.farmer, cid, auth.make_registration_credential(reg_opts["challenge"]), "register"
        )

        revoked_count = await deactivate_user_credentials(self.db, self.farmer.id)
        self.assertEqual(revoked_count, 1)

        lcid, opts = await build_login_options(self.db, "farmer")
        with self.assertRaises(WebAuthnServiceError) as ctx:
            await verify_login_assertion(self.db, lcid, auth.make_assertion_credential(opts["challenge"]), "farmer")
        self.assertEqual(ctx.exception.code, "BIOMETRIC_CREDENTIAL_REVOKED")

    async def test_assisted_enrollment_token_single_use_flow(self):
        raw_token, _ = await create_assisted_enrollment_token(self.db, self.farmer, self.admin, ttl_minutes=10)
        _, resolved_farmer = await resolve_assisted_enrollment_token(self.db, raw_token)
        self.assertEqual(resolved_farmer.id, self.farmer.id)

        consumed_farmer = await consume_assisted_enrollment_token(self.db, raw_token)
        self.assertEqual(consumed_farmer.id, self.farmer.id)

        # Re-using the single-use assisted link must fail
        with self.assertRaises(WebAuthnServiceError) as ctx:
            await consume_assisted_enrollment_token(self.db, raw_token)
        self.assertEqual(ctx.exception.code, "BIOMETRIC_ENROLLMENT_TOKEN_INVALID")

    async def test_rate_limit_and_jwt_amr_claims(self):
        for _ in range(5):
            enforce_rate_limit("198.51.100.1", "unit_test_bucket", max_requests=5, window_seconds=60)
        with self.assertRaises(WebAuthnServiceError) as ctx:
            enforce_rate_limit("198.51.100.1", "unit_test_bucket", max_requests=5, window_seconds=60)
        self.assertEqual(ctx.exception.status_code, 429)

        tok = create_access_token(str(self.farmer.id), auth_method="webauthn", role="farmer")
        payload = decode_access_token_payload(tok)
        self.assertEqual(payload["sub"], str(self.farmer.id))
        self.assertEqual(payload["amr"], ["webauthn"])
        self.assertEqual(payload["role"], "farmer")
        self.assertIn("iat", payload)


class TestWebAuthnHTTPEndpoints(unittest.IsolatedAsyncioTestCase):
    """End-to-end FastAPI HTTP router tests covering every role, state, and step-up guard."""

    async def asyncSetUp(self):
        import httpx
        from app.main import app, api_router
        from db.session import get_db

        _RATE_BUCKETS.clear()
        self.db = FakeAsyncDB()
        self.farmer = User(
            id=uuid.uuid4(),
            phone="+919876543210",
            name="Ramesh Kumar",
            role=UserRole.FARMER,
            is_approved=True,
            is_deleted=False,
        )
        self.admin = User(
            id=uuid.uuid4(),
            email="admin@agrishield.com",
            name="System Admin",
            role=UserRole.ADMIN,
            is_approved=True,
            is_deleted=False,
        )
        self.pending_admin = User(
            id=uuid.uuid4(),
            email="pending@agrishield.com",
            name="Pending Admin",
            role=UserRole.ADMIN,
            is_approved=False,
            created_at=datetime.utcnow(),
            is_deleted=False,
        )
        self.db.add(self.farmer)
        self.db.add(self.admin)
        self.db.add(self.pending_admin)

        async def _override_get_db():
            yield self.db

        app.dependency_overrides[get_db] = _override_get_db
        api_router.dependency_overrides[get_db] = _override_get_db
        self._app = app
        self._api_router = api_router
        self._get_db = get_db
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self._app.dependency_overrides.pop(self._get_db, None)
        self._api_router.dependency_overrides.pop(self._get_db, None)

    async def test_http_farmer_enroll_login_quarantine_and_stepup_revoke(self):
        farmer_jwt = create_access_token(str(self.farmer.id), auth_method="otp", role="farmer")
        headers = {"Authorization": f"Bearer {farmer_jwt}"}
        auth = FakeAuthenticator()

        # 1. Register passkey via HTTP
        r_opt = await self.client.post("/api/v1/auth/webauthn/register/options", json={}, headers=headers)
        self.assertEqual(r_opt.status_code, 200)
        cid = r_opt.json()["data"]["challenge_id"]
        opts = r_opt.json()["data"]["options"]

        r_ver = await self.client.post(
            "/api/v1/auth/webauthn/register/verify",
            json={"challenge_id": cid, "credential": auth.make_registration_credential(opts["challenge"])},
            headers=headers,
        )
        self.assertEqual(r_ver.status_code, 200)
        cred_record_id = r_ver.json()["data"]["credential"]["id"]

        # 2. List credentials
        r_list = await self.client.get("/api/v1/auth/webauthn/credentials", headers=headers)
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.json()["data"]["credentials"]), 1)

        # 3. 1-tap Farmer login via HTTP
        l_opt = await self.client.post("/api/v1/auth/webauthn/login/options", json={"portal_mode": "farmer"})
        self.assertEqual(l_opt.status_code, 200)
        l_cid = l_opt.json()["data"]["challenge_id"]
        l_opts = l_opt.json()["data"]["options"]

        l_ver = await self.client.post(
            "/api/v1/auth/webauthn/login/verify",
            json={
                "challenge_id": l_cid,
                "portal_mode": "farmer",
                "credential": auth.make_assertion_credential(l_opts["challenge"]),
            },
        )
        self.assertEqual(l_ver.status_code, 200)
        self.assertEqual(l_ver.json()["data"]["user"]["id"], str(self.farmer.id))

        # 4. Deleted/quarantined farmer must get 403 ACCOUNT_DELETED with quarantined_phone
        self.farmer.is_deleted = True
        q_opt = await self.client.post("/api/v1/auth/webauthn/login/options", json={"portal_mode": "farmer"})
        q_ver = await self.client.post(
            "/api/v1/auth/webauthn/login/verify",
            json={
                "challenge_id": q_opt.json()["data"]["challenge_id"],
                "portal_mode": "farmer",
                "credential": auth.make_assertion_credential(q_opt.json()["data"]["options"]["challenge"]),
            },
        )
        self.assertEqual(q_ver.status_code, 403)
        self.assertEqual(q_ver.json()["error"]["code"], "ACCOUNT_DELETED")
        self.assertEqual(q_ver.json()["error"]["details"]["quarantined_phone"], "+919876543210")

        # 5. Stale token cannot revoke credential (STEPUP_REQUIRED)
        self.farmer.is_deleted = False
        import time as _time
        from jose import jwt as jose_jwt
        from core.config import settings
        now_ts = int(_time.time())
        stale_jwt = jose_jwt.encode(
            {"sub": str(self.farmer.id), "iat": now_ts - 3600, "exp": now_ts + 3600},
            settings.SECRET_KEY,
            algorithm=settings.ALGORITHM,
        )
        r_stale = await self.client.delete(
            f"/api/v1/auth/webauthn/credentials/{cred_record_id}",
            headers={"Authorization": f"Bearer {stale_jwt}"},
        )
        self.assertEqual(r_stale.status_code, 401)
        self.assertEqual(r_stale.json()["error"]["code"], "STEPUP_REQUIRED")

        # 6. Fresh token revokes credential cleanly
        r_del = await self.client.delete(
            f"/api/v1/auth/webauthn/credentials/{cred_record_id}",
            headers=headers,
        )
        self.assertEqual(r_del.status_code, 200)
        self.assertTrue(r_del.json()["data"]["revoked"])

    async def test_http_admin_assisted_enrollment_and_pending_admin_gate(self):
        admin_jwt = create_access_token(str(self.admin.id), auth_method="pwd", role="admin")
        admin_headers = {"Authorization": f"Bearer {admin_jwt}"}

        # 1. Admin issues 10-min setup token for illiterate farmer
        tok_res = await self.client.post(
            f"/api/v1/admin/farmers/{self.farmer.id}/biometric-enrollment-token",
            headers=admin_headers,
        )
        self.assertEqual(tok_res.status_code, 200)
        enroll_token = tok_res.json()["data"]["enrollment_token"]

        # 2. Farmer opens link -> gets options + masked preview
        opt_res = await self.client.post(
            "/api/v1/auth/webauthn/assisted/register/options",
            json={"enrollment_token": enroll_token},
        )
        self.assertEqual(opt_res.status_code, 200)
        self.assertEqual(opt_res.json()["data"]["farmer"]["masked_phone"], "******3210")

        auth = FakeAuthenticator()
        ver_res = await self.client.post(
            "/api/v1/auth/webauthn/assisted/register/verify",
            json={
                "enrollment_token": enroll_token,
                "challenge_id": opt_res.json()["data"]["challenge_id"],
                "credential": auth.make_registration_credential(opt_res.json()["data"]["options"]["challenge"]),
            },
        )
        self.assertEqual(ver_res.status_code, 200)
        self.assertTrue(ver_res.json()["data"]["enrolled"])
        self.assertTrue(ver_res.json()["data"]["access_token"])

        # 3. Unapproved admin cannot enroll or bypass approval via biometric
        pending_jwt = create_access_token(str(self.pending_admin.id), auth_method="pwd", role="admin")
        pend_res = await self.client.post(
            "/api/v1/auth/webauthn/register/options",
            json={},
            headers={"Authorization": f"Bearer {pending_jwt}"},
        )
        self.assertEqual(pend_res.status_code, 403)


if __name__ == "__main__":
    unittest.main()
