"""
FIDO2 / WebAuthn Biometric Authentication Service for AgriShield.

Security guarantees:
- Raw biometric data (fingerprint images/templates) NEVER leaves the user's device.
- Only asymmetric COSE public keys and credential IDs are persisted.
- Every ceremony uses a 32-byte CSPRNG single-use challenge stored in DB with atomic consumption.
- Strict RP_ID and Origin validation prevents phishing / cross-origin replay.
- Monotonic sign_count verification detects cloned authenticators.
- Strict role isolation prevents Farmer credentials from accessing Admin Console and vice versa.
"""

import hashlib
import json
import logging
import secrets
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from webauthn import (
    base64url_to_bytes,
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.exceptions import (
    InvalidAuthenticationResponse,
    InvalidRegistrationResponse,
)
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from core.config import settings
from db.models import (
    BiometricEnrollmentToken,
    User,
    UserRole,
    WebAuthnChallenge,
    WebAuthnCredential,
)

logger = logging.getLogger("agrishield.webauthn")

# Lightweight per-process sliding window rate limiter for WebAuthn endpoints
_RATE_BUCKETS: Dict[str, List[float]] = defaultdict(list)


class WebAuthnServiceError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        details: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def enforce_rate_limit(ip_address: str, action: str, max_requests: int = 25, window_seconds: int = 60) -> None:
    """Sliding-window per-IP rate limiter to prevent brute-force and challenge flooding."""
    key = f"{action}:{ip_address or 'unknown'}"
    now = time.monotonic()
    cutoff = now - window_seconds
    recent = [ts for ts in _RATE_BUCKETS[key] if ts > cutoff]
    if len(recent) >= max_requests:
        _RATE_BUCKETS[key] = recent
        raise WebAuthnServiceError(
            "RATE_LIMITED",
            "बहुत अधिक प्रयास किए गए। कृपया कुछ सेकंड बाद पुनः प्रयास करें। (Too many requests. Please wait a moment.)",
            status_code=429,
        )
    recent.append(now)
    _RATE_BUCKETS[key] = recent


def get_rp_id() -> str:
    return (settings.WEBAUTHN_RP_ID or "localhost").strip().lower()


def get_allowed_origins() -> List[str]:
    raw = settings.WEBAUTHN_ALLOWED_ORIGINS or ""
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if not origins:
        origins = ["http://localhost:5173", "http://127.0.0.1:5173"]
    return origins


def parse_device_label(user_agent: Optional[str], custom_label: Optional[str] = None) -> str:
    if custom_label and custom_label.strip():
        return custom_label.strip()[:120]
    ua = (user_agent or "").lower()
    os_name = "Device"
    if "android" in ua:
        os_name = "Android"
    elif "iphone" in ua:
        os_name = "iPhone"
    elif "ipad" in ua:
        os_name = "iPad"
    elif "windows" in ua:
        os_name = "Windows"
    elif "macintosh" in ua or "mac os" in ua:
        os_name = "Mac"
    elif "linux" in ua:
        os_name = "Linux"

    browser = "Browser"
    if "edg/" in ua:
        browser = "Edge"
    elif "chrome/" in ua and "edg/" not in ua:
        browser = "Chrome"
    elif "safari/" in ua and "chrome/" not in ua:
        browser = "Safari"
    elif "firefox/" in ua:
        browser = "Firefox"
    return f"{os_name} {browser}"[:120]


def _format_user_display_name(user: User) -> str:
    if user.role == UserRole.ADMIN:
        return f"Admin: {user.name or user.email or 'Administrator'}"
    last4 = user.phone[-4:] if user.phone and len(user.phone) >= 4 else "ID"
    return f"{user.name or 'Farmer'} ({last4})"


def _format_user_account_name(user: User) -> str:
    if user.role == UserRole.ADMIN:
        return user.email or str(user.id)
    return user.phone or user.email or str(user.id)


async def _cleanup_expired_challenges(db: AsyncSession) -> None:
    cutoff = datetime.utcnow() - timedelta(hours=1)
    try:
        await db.execute(delete(WebAuthnChallenge).where(WebAuthnChallenge.expires_at < cutoff))
    except Exception:
        pass


async def create_challenge(
    db: AsyncSession,
    ceremony: str,
    user_id: Optional[uuid.UUID] = None,
    expected_role: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> WebAuthnChallenge:
    await _cleanup_expired_challenges(db)
    ttl = max(60, int(settings.WEBAUTHN_CHALLENGE_TTL_SECONDS or 180))
    now = datetime.utcnow()
    challenge_b64 = bytes_to_base64url(secrets.token_bytes(32))
    row = WebAuthnChallenge(
        id=uuid.uuid4(),
        challenge=challenge_b64,
        ceremony=ceremony,
        user_id=user_id,
        expected_role=expected_role,
        expires_at=now + timedelta(seconds=ttl),
        ip_address=ip_address,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def consume_challenge(
    db: AsyncSession,
    challenge_id_str: str,
    expected_ceremony: str,
) -> WebAuthnChallenge:
    try:
        cid = uuid.UUID(challenge_id_str)
    except (ValueError, TypeError):
        raise WebAuthnServiceError(
            "BIOMETRIC_CHALLENGE_EXPIRED",
            "सत्यापन सत्र अमान्य या समाप्त हो गया है। कृपया पुनः प्रयास करें। (Invalid or expired challenge).",
            status_code=400,
        )

    now = datetime.utcnow()
    res = await db.execute(
        update(WebAuthnChallenge)
        .where(
            WebAuthnChallenge.id == cid,
            WebAuthnChallenge.ceremony == expected_ceremony,
            WebAuthnChallenge.consumed_at.is_(None),
            WebAuthnChallenge.expires_at > now,
        )
        .values(consumed_at=now)
    )
    if (res.rowcount or 0) != 1:
        await db.rollback()
        raise WebAuthnServiceError(
            "BIOMETRIC_CHALLENGE_EXPIRED",
            "फ़िंगरप्रिंट सत्र समाप्त हो गया है या पहले ही उपयोग किया जा चुका है। कृपया दोबारा दबाएं। (Biometric challenge expired or already used).",
            status_code=400,
        )

    await db.commit()
    row = await db.get(WebAuthnChallenge, cid)
    if not row:
        raise WebAuthnServiceError(
            "BIOMETRIC_CHALLENGE_EXPIRED",
            "Biometric challenge not found.",
            status_code=400,
        )
    return row


async def build_registration_options(
    db: AsyncSession,
    user: User,
    ceremony: str = "register",
    ip_address: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    active_creds_res = await db.execute(
        select(WebAuthnCredential).where(
            WebAuthnCredential.user_id == user.id,
            WebAuthnCredential.is_active == True,
        )
    )
    active_creds = active_creds_res.scalars().all()
    exclude_credentials = [
        PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id))
        for c in active_creds
    ]

    challenge_row = await create_challenge(
        db=db,
        ceremony=ceremony,
        user_id=user.id,
        expected_role=user.role.value,
        ip_address=ip_address,
    )

    options = generate_registration_options(
        rp_id=get_rp_id(),
        rp_name=settings.WEBAUTHN_RP_NAME or "AgriShield",
        user_id=user.id.bytes,
        user_name=_format_user_account_name(user),
        user_display_name=_format_user_display_name(user),
        challenge=base64url_to_bytes(challenge_row.challenge),
        timeout=max(60000, int(settings.WEBAUTHN_CHALLENGE_TTL_SECONDS or 180) * 1000),
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=exclude_credentials,
    )
    return str(challenge_row.id), json.loads(options_to_json(options))


async def verify_and_store_registration(
    db: AsyncSession,
    user: User,
    challenge_id: str,
    credential_payload: Dict[str, Any],
    expected_ceremony: str = "register",
    user_agent: Optional[str] = None,
    device_label: Optional[str] = None,
) -> WebAuthnCredential:
    challenge_row = await consume_challenge(db, challenge_id, expected_ceremony)
    if challenge_row.user_id != user.id:
        raise WebAuthnServiceError(
            "FORBIDDEN",
            "Challenge does not belong to the authenticated user.",
            status_code=403,
        )

    try:
        verified = verify_registration_response(
            credential=credential_payload,
            expected_challenge=base64url_to_bytes(challenge_row.challenge),
            expected_rp_id=get_rp_id(),
            expected_origin=get_allowed_origins(),
            require_user_verification=True,
        )
    except InvalidRegistrationResponse as exc:
        logger.warning(f"WebAuthn registration verification failed for user {user.id}: {exc}")
        raise WebAuthnServiceError(
            "BIOMETRIC_VERIFICATION_FAILED",
            "फ़िंगरप्रिंट पंजीकरण सत्यापित नहीं हो सका। कृपया पुनः प्रयास करें। (Fingerprint registration verification failed).",
            status_code=400,
        )

    cred_id_b64 = bytes_to_base64url(verified.credential_id)

    # Enforce strict 1-credential = 1-user uniqueness
    existing_res = await db.execute(
        select(WebAuthnCredential).where(WebAuthnCredential.credential_id == cred_id_b64)
    )
    existing = existing_res.scalar_one_or_none()
    if existing:
        if existing.user_id != user.id:
            raise WebAuthnServiceError(
                "CONFLICT",
                "यह डिवाइस फ़िंगरप्रिंट पहले से किसी अन्य खाते से जुड़ा है। (This passkey is already bound to another account).",
                status_code=409,
            )
        raise WebAuthnServiceError(
            "CONFLICT",
            "यह डिवाइस पहले से आपके खाते से जुड़ा हुआ है। (This device is already registered on your account).",
            status_code=409,
        )

    transports = None
    resp_obj = credential_payload.get("response") if isinstance(credential_payload, dict) else None
    if isinstance(resp_obj, dict) and isinstance(resp_obj.get("transports"), list):
        transports = [str(t) for t in resp_obj["transports"][:10]]

    cred = WebAuthnCredential(
        id=uuid.uuid4(),
        user_id=user.id,
        credential_id=cred_id_b64,
        public_key=verified.credential_public_key,
        sign_count=int(verified.sign_count or 0),
        transports=transports,
        aaguid=str(verified.aaguid) if getattr(verified, "aaguid", None) else None,
        device_label=parse_device_label(user_agent, device_label),
        is_active=True,
    )
    db.add(cred)
    await db.commit()
    await db.refresh(cred)
    return cred


async def build_login_options(
    db: AsyncSession,
    portal_mode: str,
    identifier: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    if portal_mode not in ("farmer", "admin"):
        raise WebAuthnServiceError("VALIDATION_ERROR", "portal_mode must be 'farmer' or 'admin'", 400)

    allow_credentials: Optional[List[PublicKeyCredentialDescriptor]] = None

    # On Admin portal, if an email identifier is supplied, scope passkey picker to that admin's credentials
    if portal_mode == "admin" and identifier and identifier.strip():
        clean_email = identifier.strip().lower()
        user_res = await db.execute(
            select(User).where(
                User.email == clean_email,
                User.role == UserRole.ADMIN,
                User.is_deleted == False,
            )
        )
        admin_user = user_res.scalar_one_or_none()
        if admin_user:
            creds_res = await db.execute(
                select(WebAuthnCredential).where(
                    WebAuthnCredential.user_id == admin_user.id,
                    WebAuthnCredential.is_active == True,
                )
            )
            creds = creds_res.scalars().all()
            if creds:
                allow_credentials = [
                    PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id))
                    for c in creds
                ]

    challenge_row = await create_challenge(
        db=db,
        ceremony="login",
        user_id=None,
        expected_role=portal_mode,
        ip_address=ip_address,
    )

    options = generate_authentication_options(
        rp_id=get_rp_id(),
        challenge=base64url_to_bytes(challenge_row.challenge),
        timeout=max(60000, int(settings.WEBAUTHN_CHALLENGE_TTL_SECONDS or 180) * 1000),
        allow_credentials=allow_credentials,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return str(challenge_row.id), json.loads(options_to_json(options))


async def verify_login_assertion(
    db: AsyncSession,
    challenge_id: str,
    credential_payload: Dict[str, Any],
    portal_mode: str,
) -> Tuple[User, WebAuthnCredential]:
    if portal_mode not in ("farmer", "admin"):
        raise WebAuthnServiceError("VALIDATION_ERROR", "portal_mode must be 'farmer' or 'admin'", 400)

    challenge_row = await consume_challenge(db, challenge_id, "login")
    if challenge_row.expected_role != portal_mode:
        raise WebAuthnServiceError(
            "BIOMETRIC_ROLE_MISMATCH",
            "यह लॉगिन अनुरोध इस पोर्टल के लिए मान्य नहीं है। (Portal mismatch).",
            status_code=403,
        )

    cred_id_raw = None
    if isinstance(credential_payload, dict):
        cred_id_raw = credential_payload.get("id") or credential_payload.get("rawId")
    if not cred_id_raw or not isinstance(cred_id_raw, str):
        raise WebAuthnServiceError(
            "BIOMETRIC_VERIFICATION_FAILED",
            "फ़िंगरप्रिंट डेटा अमान्य है। (Malformed biometric credential).",
            status_code=400,
        )

    cred_res = await db.execute(
        select(WebAuthnCredential).where(WebAuthnCredential.credential_id == cred_id_raw)
    )
    cred = cred_res.scalar_one_or_none()
    if not cred:
        raise WebAuthnServiceError(
            "BIOMETRIC_VERIFICATION_FAILED",
            "इस फ़ोन पर कोई पंजीकृत AgriShield फ़िंगरप्रिंट नहीं मिला। कृपया OTP या Google से लॉगिन करके जोड़ें। (No registered fingerprint credential found).",
            status_code=401,
        )

    if not cred.is_active:
        raise WebAuthnServiceError(
            "BIOMETRIC_CREDENTIAL_REVOKED",
            "यह फ़िंगरप्रिंट डिवाइस सुरक्षा कारणों से बंद (Revoked) कर दिया गया है। कृपया OTP या पासवर्ड से लॉगिन करें।",
            status_code=401,
        )

    user = await db.get(User, cred.user_id)
    if not user:
        raise WebAuthnServiceError(
            "BIOMETRIC_VERIFICATION_FAILED",
            "उपयोगकर्ता खाता उपलब्ध नहीं है।",
            status_code=401,
        )

    # Verify cryptographic signature BEFORE revealing any account state (role / deletion / approval)
    try:
        verified = verify_authentication_response(
            credential=credential_payload,
            expected_challenge=base64url_to_bytes(challenge_row.challenge),
            expected_rp_id=get_rp_id(),
            expected_origin=get_allowed_origins(),
            credential_public_key=cred.public_key,
            credential_current_sign_count=cred.sign_count,
            require_user_verification=True,
        )
    except InvalidAuthenticationResponse as exc:
        err_msg = str(exc)
        logger.warning(f"WebAuthn assertion failed for cred {cred.id}: {err_msg}")
        if cred.sign_count > 0 and "sign count" in err_msg.lower():
            cred.is_active = False
            cred.revoked_at = datetime.utcnow()
            await db.commit()
            raise WebAuthnServiceError(
                "BIOMETRIC_CLONE_DETECTED",
                "संदिग्ध क्लोन डिवाइस गतिविधि के कारण यह फ़िंगरप्रिंट लॉक कर दिया गया है। कृपया OTP/पासवर्ड से लॉगिन करें।",
                status_code=401,
                details={"cred_id": str(cred.id), "user_id": str(user.id)},
            )
        raise WebAuthnServiceError(
            "BIOMETRIC_VERIFICATION_FAILED",
            "फ़िंगरप्रिंट सत्यापन विफल रहा। कृपया पुनः प्रयास करें। (Fingerprint verification failed).",
            status_code=401,
        )

    # Clone detection: only trigger when stored sign_count > 0 and incoming counter did not advance
    new_count = int(verified.new_sign_count or 0)
    if cred.sign_count > 0 and new_count <= cred.sign_count:
        cred.is_active = False
        cred.revoked_at = datetime.utcnow()
        await db.commit()
        raise WebAuthnServiceError(
            "BIOMETRIC_CLONE_DETECTED",
            "संदिग्ध क्लोन डिवाइस गतिविधि के कारण यह फ़िंगरप्रिंट लॉक कर दिया गया है। कृपया OTP/पासवर्ड से लॉगिन करें।",
            status_code=401,
            details={"cred_id": str(cred.id), "user_id": str(user.id)},
        )

    cred.sign_count = new_count
    cred.last_used_at = datetime.utcnow()

    # Enforce strict portal role isolation
    if portal_mode == "admin" and user.role != UserRole.ADMIN:
        await db.commit()
        raise WebAuthnServiceError(
            "BIOMETRIC_ROLE_MISMATCH",
            "यह फ़िंगरप्रिंट किसान खाते का है, Admin Console के लिए नहीं। कृपया Farmer Portal से लॉगिन करें।",
            status_code=403,
        )
    if portal_mode == "farmer" and user.role != UserRole.FARMER:
        await db.commit()
        raise WebAuthnServiceError(
            "BIOMETRIC_ROLE_MISMATCH",
            "यह फ़िंगरप्रिंट व्यवस्थापक (Admin) खाते का है। कृपया Admin Console से लॉगिन करें।",
            status_code=403,
        )

    await db.commit()
    return user, cred


def hash_enrollment_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def create_assisted_enrollment_token(
    db: AsyncSession,
    farmer: User,
    admin: User,
    ttl_minutes: int = 10,
) -> Tuple[str, datetime]:
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_enrollment_token(raw_token)
    expires_at = datetime.utcnow() + timedelta(minutes=ttl_minutes)
    row = BiometricEnrollmentToken(
        id=uuid.uuid4(),
        token_hash=token_hash,
        user_id=farmer.id,
        created_by_admin_id=admin.id,
        expires_at=expires_at,
    )
    db.add(row)
    await db.commit()
    return raw_token, expires_at


async def resolve_assisted_enrollment_token(
    db: AsyncSession,
    raw_token: str,
) -> Tuple[BiometricEnrollmentToken, User]:
    if not raw_token or len(raw_token.strip()) < 16:
        raise WebAuthnServiceError(
            "BIOMETRIC_ENROLLMENT_TOKEN_INVALID",
            "अमान्य नामांकन लिंक। कृपया व्यवस्थापक से नया लिंक लें। (Invalid enrollment token).",
            status_code=400,
        )
    token_hash = hash_enrollment_token(raw_token.strip())
    res = await db.execute(
        select(BiometricEnrollmentToken).where(BiometricEnrollmentToken.token_hash == token_hash)
    )
    tok = res.scalar_one_or_none()
    now = datetime.utcnow()
    if not tok or tok.consumed_at is not None or tok.expires_at <= now:
        raise WebAuthnServiceError(
            "BIOMETRIC_ENROLLMENT_TOKEN_INVALID",
            "यह फ़िंगरप्रिंट नामांकन लिंक समाप्त हो गया है या पहले उपयोग हो चुका है। (Enrollment link expired or already used).",
            status_code=400,
        )
    farmer = await db.get(User, tok.user_id)
    if not farmer or farmer.role != UserRole.FARMER or getattr(farmer, "is_deleted", False):
        raise WebAuthnServiceError(
            "BIOMETRIC_ENROLLMENT_TOKEN_INVALID",
            "यह किसान खाता सक्रिय नहीं है।",
            status_code=403,
        )
    return tok, farmer


async def consume_assisted_enrollment_token(
    db: AsyncSession,
    raw_token: str,
) -> User:
    tok, farmer = await resolve_assisted_enrollment_token(db, raw_token)
    now = datetime.utcnow()
    res = await db.execute(
        update(BiometricEnrollmentToken)
        .where(
            BiometricEnrollmentToken.id == tok.id,
            BiometricEnrollmentToken.consumed_at.is_(None),
            BiometricEnrollmentToken.expires_at > now,
        )
        .values(consumed_at=now)
    )
    if (res.rowcount or 0) != 1:
        await db.rollback()
        raise WebAuthnServiceError(
            "BIOMETRIC_ENROLLMENT_TOKEN_INVALID",
            "यह फ़िंगरप्रिंट नामांकन लिंक पहले ही उपयोग किया जा चुका है। (Enrollment link already consumed).",
            status_code=400,
        )
    await db.commit()
    return farmer


async def deactivate_user_credentials(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Deactivates all biometric credentials when a user account is deleted/quarantined."""
    now = datetime.utcnow()
    res = await db.execute(
        update(WebAuthnCredential)
        .where(
            WebAuthnCredential.user_id == user_id,
            WebAuthnCredential.is_active == True,
        )
        .values(is_active=False, revoked_at=now)
    )
    return res.rowcount or 0
