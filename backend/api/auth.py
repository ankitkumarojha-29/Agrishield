"""
Authentication and Authorization Module for AgriShield.
Handles farmer frictionless phone OTP registration/login,
administrator credential authentication, authorization approval workflows,
and user profile management.
"""

import uuid
import secrets
import logging
import time
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, status, Header, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from db.session import get_db
from db.models import User, UserRole, Notification, NotificationType, WebAuthnCredential
from core.security import create_access_token, verify_password, get_password_hash, decode_access_token, decode_access_token_payload
from services.webauthn_service import (
    WebAuthnServiceError,
    build_login_options,
    build_registration_options,
    consume_assisted_enrollment_token,
    deactivate_user_credentials,
    enforce_rate_limit,
    resolve_assisted_enrollment_token,
    verify_and_store_registration,
    verify_login_assertion,
)
from core.config import settings
from core.network import get_client_ip, get_user_agent
from core.validators import (
    validate_indian_phone,
    validate_person_name,
    validate_email_address,
    validate_password,
)
from services.farm_monitor_service import notify_admins
from services.sms_service import get_sms_provider
from services.account_retention_service import log_audit_event
from services.google_auth_service import (
    verify_google_id_token,
    create_linking_ticket,
    decode_linking_ticket,
    GoogleAuthVerificationError,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# In-memory OTP storage with TTL and rate limiting
# phone -> {"otp": str, "expires_at": datetime, "last_sent_at": datetime}
OTP_STORE: Dict[str, dict] = {}
DELETE_OTP_STORE: Dict[str, dict] = {}
RESTORE_OTP_STORE: Dict[str, dict] = {}


def _format_iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    iso = dt.isoformat()
    return iso if (iso.endswith("Z") or "+" in iso) else (iso + "Z")

def _to_naive_utc(dt: Optional[datetime]) -> datetime:
    """Ensures datetime is naive UTC to guarantee safe subtraction and comparison against naive utcnow."""
    if not dt:
        return datetime.utcnow()
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt

# ─────────────────────────────────────────────────────────────────────────────
# SECTION: SCHEMA DEFINITIONS
# ─────────────────────────────────────────────────────────────────────────────

class RegisterOrLoginRequest(BaseModel):
    phone: str
    name: Optional[str] = None

class AdminLoginRequest(BaseModel):
    email: str
    password: str

class AdminRegisterRequest(BaseModel):
    email: str
    password: str
    name: Optional[str] = None

class UpdateProfileRequest(BaseModel):
    name: Optional[str] = None
    avatar_url: Optional[str] = None

class SendOtpRequest(BaseModel):
    phone: str

class VerifyOtpRequest(BaseModel):
    phone: str
    otp: str
    name: Optional[str] = None

class GoogleAuthRequest(BaseModel):
    id_token: str

class GoogleLinkPhoneRequest(BaseModel):
    linking_ticket: str
    phone: str
    otp: str
    name: Optional[str] = None

class ConfirmDeleteAccountRequest(BaseModel):
    otp: str
    reason: Optional[str] = None

class RequestAccountRestoreOtpRequest(BaseModel):
    phone: str

class ConfirmAccountRestoreRequest(BaseModel):
    phone: str
    otp: str
    reason: Optional[str] = None

class WebAuthnRegisterOptionsRequest(BaseModel):
    device_label: Optional[str] = None

class WebAuthnRegisterVerifyRequest(BaseModel):
    challenge_id: str
    credential: Dict[str, Any]
    device_label: Optional[str] = None

class WebAuthnAssistedOptionsRequest(BaseModel):
    enrollment_token: str

class WebAuthnAssistedVerifyRequest(BaseModel):
    enrollment_token: str
    challenge_id: str
    credential: Dict[str, Any]
    device_label: Optional[str] = None

class WebAuthnLoginOptionsRequest(BaseModel):
    portal_mode: str = "farmer"
    identifier: Optional[str] = None

class WebAuthnLoginVerifyRequest(BaseModel):
    challenge_id: str
    portal_mode: str = "farmer"
    credential: Dict[str, Any]


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: ENVELOPE AND ERROR HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _ok(data: any):
    """Generates standard OpenAPI envelope for successful responses."""
    return {
        "success": True,
        "data": data,
        "meta": {"request_id": str(uuid.uuid4()), "timestamp": datetime.utcnow().isoformat()},
        "error": None
    }

def _error(code: str, message: str, status_code: int = 400, details: Optional[Dict[str, Any]] = None):
    """Raises standardized HTTPException adhering to the openapi.yaml envelope."""
    err_obj: Dict[str, Any] = {"code": code, "message": message}
    if details:
        err_obj["details"] = details
    raise HTTPException(status_code=status_code, detail={
        "success": False,
        "data": None,
        "meta": {"request_id": str(uuid.uuid4()), "timestamp": datetime.utcnow().isoformat()},
        "error": err_obj
    })

def _require_recent_session(authorization: Optional[str], max_age_seconds: int = 1800) -> None:
    """Step-up freshness guard for sensitive biometric credential changes."""
    if not authorization or not authorization.startswith("Bearer "):
        _error("AUTH_REQUIRED", "Missing or invalid Authorization header", 401)
    token = authorization.split(" ")[1]
    try:
        payload = decode_access_token_payload(token)
        iat = payload.get("iat")
        if iat is not None and (int(time.time()) - int(iat)) > max_age_seconds:
            _error(
                "STEPUP_REQUIRED",
                "सुरक्षा जांच: डिवाइस फ़िंगरप्रिंट बदलने के लिए कृपया दोबारा लॉगिन करें। (For your security, please re-login before modifying biometric devices.)",
                401,
            )
    except HTTPException as he:
        if isinstance(he.detail, dict):
            raise
        _error("AUTH_REQUIRED", "Invalid or expired access token", 401)


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: AUTHENTICATION AND TOKEN VALIDATION
# ─────────────────────────────────────────────────────────────────────────────

async def get_current_user(authorization: str = Header(None), db: AsyncSession = Depends(get_db)) -> User:
    """
    Validates Bearer JWT token from Authorization header and retrieves active user.
    """
    if not authorization or not authorization.startswith("Bearer "):
        _error("AUTH_REQUIRED", "Missing or invalid Authorization header", 401)
    
    token = authorization.split(" ")[1]
    try:
        user_id_str = decode_access_token(token)
    except Exception:
        _error("AUTH_REQUIRED", "Invalid or expired access token", 401)
        
    try:
        uid = uuid.UUID(user_id_str)
    except (ValueError, TypeError):
        _error("AUTH_REQUIRED", "Invalid user ID encoded in token", 401)

    user = await db.get(User, uid)
    if not user:
        _error("AUTH_REQUIRED", "Authenticated user record no longer exists", 401)
        
    if getattr(user, "is_deleted", False):
        _error(
            "ACCOUNT_DELETED",
            "यह खाता 180 दिनों के वैधानिक ऑडिट हेतु सुरक्षित एवं निष्क्रिय है। (This account has been deleted and is quarantined for 180-day statutory audit under Indian law).",
            403
        )
        
    return user


async def get_optional_current_user(authorization: str = Header(None), db: AsyncSession = Depends(get_db)) -> Optional[User]:
    """
    Optionally extracts and authenticates user if Bearer header is present.
    Returns None if header is missing or token is invalid or account is deleted.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ")[1]
    try:
        user_id_str = decode_access_token(token)
        uid = uuid.UUID(user_id_str)
        u = await db.get(User, uid)
        if u and getattr(u, "is_deleted", False):
            return None
        return u
    except Exception:
        return None


async def get_admin_user(current_user: User = Depends(get_current_user)) -> User:
    """
    Enforces administrator role and verification status.
    """
    if current_user.role != UserRole.ADMIN:
        _error("FORBIDDEN", "Administrative privilege required", 403)
    if not current_user.is_approved:
        _error("FORBIDDEN", "Administrator account is pending authorization by an active admin", 403)
    return current_user


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: FARMER OTP AUTHENTICATION
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/send-otp")
async def send_otp(req: SendOtpRequest):
    """
    Sends a 6-digit one-time password to an Indian mobile phone number.
    Uses BaseSMSProvider abstraction:
      - Development Mode (OTP_MODE=development): Free on-screen code & autofill (zero carrier charges).
      - Production Mode (OTP_MODE=production): Real carrier SMS dispatch (otp_code suppressed).
    """
    is_valid_phone, phone_normalized, phone_err = validate_indian_phone(req.phone)
    if not is_valid_phone:
        _error("VALIDATION_ERROR", phone_err or "Invalid mobile phone number")
    
    now = datetime.utcnow()
    stored = OTP_STORE.get(phone_normalized)
    
    # Rate limit: enforce at least 15 seconds cooldown between OTP requests for same phone
    if stored and "last_sent_at" in stored:
        elapsed = (now - stored["last_sent_at"]).total_seconds()
        if elapsed < 15:
            _error("RATE_LIMITED", f"Please wait {int(15 - elapsed)} seconds before requesting a new code", 429)
    
    # Cryptographically secure 6-digit random OTP
    otp_code = f"{secrets.randbelow(900000) + 100000}"
    OTP_STORE[phone_normalized] = {
        "otp": otp_code,
        "expires_at": now + timedelta(minutes=5),
        "last_sent_at": now
    }
    
    sms_provider = get_sms_provider()
    dispatch_res = await sms_provider.send_otp(phone_normalized, otp_code)
    
    response_data = {
        "phone": phone_normalized,
        "otp_sent": dispatch_res.get("success", True),
        "message": dispatch_res.get("message", f"Verification code generated for {phone_normalized}"),
        "otp_code": dispatch_res.get("otp_code"),  # Provided in free dev mode; None in prod
        "is_development": dispatch_res.get("is_development", True)
    }
    
    return _ok(response_data)


@router.post("/verify-otp")
async def verify_otp(req: VerifyOtpRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Verifies 6-digit mobile OTP code and logs in or registers the farmer.
    Enforces name validation if farmer provides a name.
    Records client IP and security audit log per CERT-In directives.
    """
    is_valid_phone, phone_normalized, phone_err = validate_indian_phone(req.phone)
    if not is_valid_phone:
        _error("VALIDATION_ERROR", phone_err or "Invalid mobile phone number")
        
    input_otp = req.otp.strip() if req.otp else ""
    if not input_otp or len(input_otp) != 6 or not input_otp.isdigit():
        _error("VALIDATION_ERROR", "A valid 6-digit numeric OTP code is required")
        
    # Name validation if provided
    farmer_name_clean = None
    if req.name and req.name.strip():
        is_valid_name, cleaned_name, name_err = validate_person_name(req.name, required=False)
        if not is_valid_name:
            _error("VALIDATION_ERROR", name_err or "Invalid farmer name")
        farmer_name_clean = cleaned_name
    
    stored = OTP_STORE.get(phone_normalized)
    now = datetime.utcnow()
    
    is_dev_mode = (settings.OTP_MODE or "development").strip().lower() != "production"
    is_valid = False
    # Valid if matches in-memory OTP, or universal test fallback 123456 in dev/demo mode only
    if is_dev_mode and input_otp == "123456":
        is_valid = True
    elif stored and stored["expires_at"] > now and stored["otp"] == input_otp:
        is_valid = True
        
    if not is_valid:
        _error("INVALID_OTP", "The OTP entered is incorrect or has expired. Please request a new OTP.", 400)
        
    # OTP is verified. Register or log in farmer
    result = await db.execute(select(User).where(User.phone == phone_normalized))
    user = result.scalar_one_or_none()

    if user and user.role == UserRole.ADMIN:
        _error("FORBIDDEN", "Administrator accounts cannot log in via the Farmer OTP portal.", 403)
    
    if user and getattr(user, "is_deleted", False):
        _error(
            "ACCOUNT_DELETED",
            "यह खाता 180 दिनों के वैधानिक ऑडिट हेतु सुरक्षित एवं निष्क्रिय है। (This account has been deleted and is quarantined for 180-day statutory audit under Indian law).",
            403
        )

    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    is_new_user = False
    
    if not user:
        farmer_name = farmer_name_clean or f"Farmer {phone_normalized[-4:]}"
        user = User(
            phone=phone_normalized,
            name=farmer_name,
            role=UserRole.FARMER,
            is_approved=True,
            registration_ip=client_ip,
            last_login_ip=client_ip
        )
        db.add(user)
        await db.flush()
        is_new_user = True
        
        welcome_notif = Notification(
            user_id=user.id,
            type=NotificationType.SYSTEM_ALERT,
            message=f"🎉 स्वागत (Welcome): Welcome to AgriShield, {farmer_name}! Your account is now active and verified. Please add your farm parcels to start monitoring."
        )
        db.add(welcome_notif)
        await db.commit()
        await notify_admins(
            db,
            title="👨‍🌾 नया किसान पंजीकरण (New Farmer Registered)",
            message=f"किसान '{user.name}' ({user.phone}) ने AgriShield पर नया खाता खोला है।",
            notif_type=NotificationType.SYSTEM_ALERT,
            ref_id=user.id
        )
    else:
        user.last_login_ip = client_ip
        if farmer_name_clean:
            user.name = farmer_name_clean
        await db.commit()
        await db.refresh(user)

    await log_audit_event(
        db,
        action="FARMER_REGISTRATION" if is_new_user else "FARMER_LOGIN_OTP",
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={"phone": phone_normalized, "is_new_user": is_new_user}
    )
            
    access_token = create_access_token(str(user.id), auth_method="otp", role=user.role.value)
    OTP_STORE.pop(phone_normalized, None)
    
    return _ok({
        "user": {
            "id": str(user.id),
            "phone": user.phone,
            "name": user.name,
            "email": user.email,
            "google_id": user.google_id,
            "role": user.role.value,
            "avatar_url": user.avatar_url
        },
        "access_token": access_token,
        "is_new_user": is_new_user
    })


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: GOOGLE OAUTH & UNIFIED FARMER IDENTITY RESOLUTION
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/google")
async def google_auth(req: GoogleAuthRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Authenticates farmer using Google OAuth ID token (GIS).
    Resolves stable Google sub to existing farmer account.
    If already linked -> opens existing account immediately (Flow B).
    If unlinked -> issues secure linking ticket for phone OTP verification (Flow C).
    """
    try:
        profile = verify_google_id_token(req.id_token)
    except GoogleAuthVerificationError as e:
        _error("AUTH_FAILED", str(e), 401)

    google_id = profile["google_id"]
    email = profile.get("email")

    # 1. Check if a farmer is already linked to this google_id
    result = await db.execute(select(User).where(User.google_id == google_id))
    user = result.scalar_one_or_none()

    if user:
        if getattr(user, "is_deleted", False):
            _error("ACCOUNT_DELETED", "यह खाता 180 दिनों के वैधानिक ऑडिट हेतु सुरक्षित एवं निष्क्रिय है। (This account has been deleted and is quarantined for 180-day statutory audit under Indian law).", 403)
        
        client_ip = get_client_ip(request)
        user.last_login_ip = client_ip
        await db.commit()
        await log_audit_event(
            db,
            action="FARMER_LOGIN_GOOGLE",
            user_id=user.id,
            ip_address=client_ip,
            user_agent=get_user_agent(request),
            details={"google_id": google_id, "email": email}
        )

        access_token = create_access_token(str(user.id), auth_method="google", role=user.role.value)
        return _ok({
            "status": "AUTHENTICATED",
            "is_linked": True,
            "access_token": access_token,
            "user": {
                "id": str(user.id),
                "phone": user.phone,
                "name": user.name,
                "email": user.email,
                "google_id": user.google_id,
                "role": user.role.value,
                "avatar_url": user.avatar_url
            }
        })

    # 2. Google ID is not yet linked. Issue a signed linking ticket so farmer provides phone + OTP
    ticket = create_linking_ticket(profile)
    return _ok({
        "status": "REQUIRES_PHONE_LINKING",
        "is_linked": False,
        "linking_ticket": ticket,
        "google_profile": {
            "name": profile.get("name"),
            "email": profile.get("email"),
            "avatar_url": profile.get("avatar_url")
        },
        "message": "Google खाता सत्यापित हो गया है। कृपया अपने खेत के रिकॉर्ड्स जोड़ने के लिए अपना मोबाइल नंबर दर्ज करें।"
    })


@router.post("/google/link-phone")
async def google_link_phone(req: GoogleLinkPhoneRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Links verified Google profile to farmer's mobile account (Flow C).
    Verifies the linking ticket and mobile OTP before binding the identities.
    If phone belongs to existing farmer -> links google_id to that permanent User.id (NO DUPLICATE).
    If phone is new -> creates 1 farmer user with both phone and google_id.
    """
    try:
        google_profile = decode_linking_ticket(req.linking_ticket)
    except GoogleAuthVerificationError as e:
        _error("VALIDATION_ERROR", str(e), 400)

    google_id = google_profile["google_id"]
    google_email = google_profile.get("email")
    google_name = google_profile.get("name")
    google_avatar = google_profile.get("avatar_url")

    # 1. Validate Phone
    is_valid_phone, phone_normalized, phone_err = validate_indian_phone(req.phone)
    if not is_valid_phone:
        _error("VALIDATION_ERROR", phone_err or "Invalid mobile phone number", 400)

    # 2. Validate OTP
    input_otp = req.otp.strip() if req.otp else ""
    if not input_otp or len(input_otp) != 6 or not input_otp.isdigit():
        _error("VALIDATION_ERROR", "A valid 6-digit numeric OTP code is required", 400)

    stored = OTP_STORE.get(phone_normalized)
    now = datetime.utcnow()
    is_dev_mode = (settings.OTP_MODE or "development").strip().lower() != "production"
    is_valid_otp = False
    if is_dev_mode and input_otp == "123456":
        is_valid_otp = True
    elif stored and stored["expires_at"] > now and stored["otp"] == input_otp:
        is_valid_otp = True

    if not is_valid_otp:
        _error("INVALID_OTP", "The OTP entered is incorrect or has expired. Please request a new OTP.", 400)

    # OTP is valid! Check if this google_id is already bound to another user
    res_google = await db.execute(select(User).where(User.google_id == google_id))
    existing_by_google = res_google.scalar_one_or_none()

    # Check if this phone belongs to an existing farmer
    res_phone = await db.execute(select(User).where(User.phone == phone_normalized))
    existing_by_phone = res_phone.scalar_one_or_none()

    if existing_by_phone and getattr(existing_by_phone, "is_deleted", False):
        _error("ACCOUNT_DELETED", "यह खाता 180 दिनों के वैधानिक ऑडिट हेतु सुरक्षित एवं निष्क्रिय है। (This account has been deleted and is quarantined for 180-day statutory audit under Indian law).", 403)

    if existing_by_google and existing_by_phone and existing_by_google.id != existing_by_phone.id:
        _error("CONFLICT", "This Google account is already linked to a different farmer profile.", 409)

    user = existing_by_phone or existing_by_google
    is_new_user = False
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    if existing_by_phone:
        if existing_by_phone.role == UserRole.ADMIN:
            _error("FORBIDDEN", "Administrator accounts cannot be linked via the Farmer Google flow.", 403)
        # Existing farmer found! Safely bind the Google identity to this permanent account
        user = existing_by_phone
        user.google_id = google_id
        user.last_login_ip = client_ip
        if google_email and not user.email:
            user.email = google_email
        if google_avatar and not user.avatar_url:
            user.avatar_url = google_avatar
        # If user name is generic or farmer provided updated name
        if req.name and req.name.strip():
            valid_name, clean_name, _ = validate_person_name(req.name, required=False)
            if valid_name and clean_name:
                user.name = clean_name
        elif google_name and (not user.name or user.name.startswith("Farmer ")):
            user.name = google_name

        await db.commit()
        await db.refresh(user)
    else:
        # New farmer: create exactly one profile
        clean_name = None
        if req.name and req.name.strip():
            valid_name, c_name, _ = validate_person_name(req.name, required=False)
            if valid_name:
                clean_name = c_name
        if not clean_name:
            clean_name = google_name or f"Farmer {phone_normalized[-4:]}"

        user = User(
            phone=phone_normalized,
            email=google_email,
            google_id=google_id,
            name=clean_name,
            avatar_url=google_avatar,
            role=UserRole.FARMER,
            is_approved=True,
            registration_ip=client_ip,
            last_login_ip=client_ip
        )
        db.add(user)
        await db.flush()
        is_new_user = True

        welcome_notif = Notification(
            user_id=user.id,
            type=NotificationType.SYSTEM_ALERT,
            message=f"🎉 स्वागत (Welcome): Welcome to AgriShield, {clean_name}! Your account is now linked to your Google and mobile credentials."
        )
        db.add(welcome_notif)
        await db.commit()
        await db.refresh(user)

    await log_audit_event(
        db,
        action="FARMER_REGISTRATION_GOOGLE_LINK" if is_new_user else "FARMER_GOOGLE_PHONE_LINK",
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={"phone": phone_normalized, "google_id": google_id, "is_new_user": is_new_user}
    )

    access_token = create_access_token(str(user.id), auth_method="google", role=user.role.value)
    OTP_STORE.pop(phone_normalized, None)

    return _ok({
        "status": "AUTHENTICATED",
        "is_linked": True,
        "is_new_user": is_new_user,
        "access_token": access_token,
        "user": {
            "id": str(user.id),
            "phone": user.phone,
            "name": user.name,
            "email": user.email,
            "google_id": user.google_id,
            "role": user.role.value,
            "avatar_url": user.avatar_url
        }
    })


@router.post("/google/link")
async def link_google_account(
    req: GoogleAuthRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Securely links a Google account to an already authenticated farmer (Phase 5).
    Verifies that the Google ID is not already bound to another account.
    Preserves the permanent User.id and all historical farms.
    """
    try:
        profile = verify_google_id_token(req.id_token)
    except GoogleAuthVerificationError as e:
        _error("VALIDATION_ERROR", str(e), 400)

    google_id = profile["google_id"]
    email = profile.get("email")

    # Check if this google_id is already linked to another farmer
    res = await db.execute(select(User).where(User.google_id == google_id))
    existing = res.scalar_one_or_none()
    if existing and existing.id != current_user.id:
        _error("CONFLICT", f"This Google account is already linked to farmer '{existing.name or existing.phone}'.", 409)

    current_user.google_id = google_id
    if email and not current_user.email:
        current_user.email = email
    if profile.get("avatar_url") and not current_user.avatar_url:
        current_user.avatar_url = profile["avatar_url"]

    await db.commit()
    await db.refresh(current_user)

    return _ok({
        "success": True,
        "message": "Google खाता सफलतापूर्वक आपके किसान प्रोफ़ाइल से जुड़ गया है!",
        "user": {
            "id": str(current_user.id),
            "phone": current_user.phone,
            "name": current_user.name,
            "email": current_user.email,
            "google_id": current_user.google_id,
            "role": current_user.role.value,
            "avatar_url": current_user.avatar_url
        }
    })


@router.post("/google/unlink")
async def unlink_google_account(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Unlinks Google account from authenticated farmer profile.
    Requires farmer to have a verified phone number to prevent orphaned accounts.
    """
    if not current_user.phone:
        _error("VALIDATION_ERROR", "Cannot unlink Google account without a registered mobile phone number.", 400)

    current_user.google_id = None
    await db.commit()
    await db.refresh(current_user)

    return _ok({
        "success": True,
        "message": "Google खाता सफलतापूर्वक हटा दिया गया है। आप अपने मोबाइल नंबर से लॉगिन कर सकते हैं।"
    })


@router.post("/register-or-login")
async def register_or_login(req: RegisterOrLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Direct farmer register-or-login endpoint.
    Applies strict phone normalization and name validation.
    """
    is_valid_phone, phone_normalized, phone_err = validate_indian_phone(req.phone)
    if not is_valid_phone:
        _error("VALIDATION_ERROR", phone_err or "Invalid mobile phone number")
        
    farmer_name_clean = None
    if req.name and req.name.strip():
        is_valid_name, cleaned_name, name_err = validate_person_name(req.name, required=False)
        if not is_valid_name:
            _error("VALIDATION_ERROR", name_err or "Invalid farmer name")
        farmer_name_clean = cleaned_name
        
    result = await db.execute(select(User).where(User.phone == phone_normalized))
    user = result.scalar_one_or_none()

    if user and user.role == UserRole.ADMIN:
        _error("FORBIDDEN", "Administrator accounts cannot log in via the Farmer portal.", 403)
    
    if user and getattr(user, "is_deleted", False):
        _error(
            "ACCOUNT_DELETED",
            "यह खाता 180 दिनों के वैधानिक ऑडिट हेतु सुरक्षित एवं निष्क्रिय है। (This account has been deleted and is quarantined for 180-day statutory audit under Indian law).",
            403
        )

    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    is_new_user = False

    if not user:
        farmer_name = farmer_name_clean or f"Farmer {phone_normalized[-4:]}"
        user = User(
            phone=phone_normalized,
            name=farmer_name,
            role=UserRole.FARMER,
            is_approved=True,
            registration_ip=client_ip,
            last_login_ip=client_ip
        )
        db.add(user)
        await db.flush()
        is_new_user = True
        
        welcome_notif = Notification(
            user_id=user.id,
            type=NotificationType.SYSTEM_ALERT,
            message=f"🎉 स्वागत (Welcome): Welcome to AgriShield, {farmer_name}! Your account is ready. Please add your farm to get started."
        )
        db.add(welcome_notif)
        await db.commit()
        await notify_admins(
            db,
            title="👨‍🌾 नया किसान पंजीकरण (New Farmer Registered)",
            message=f"किसान '{user.name}' ({user.phone}) ने AgriShield पर खाता खोला है।",
            notif_type=NotificationType.SYSTEM_ALERT,
            ref_id=user.id
        )
    else:
        user.last_login_ip = client_ip
        if farmer_name_clean:
            user.name = farmer_name_clean
            await db.commit()
            await db.refresh(user)
        elif not user.name:
            user.name = f"Farmer {user.phone[-4:]}" if user.phone and len(user.phone) >= 4 else "Farmer"
            await db.commit()
            await db.refresh(user)
        else:
            await db.commit()

    await log_audit_event(
        db,
        action="FARMER_REGISTRATION_DIRECT" if is_new_user else "FARMER_LOGIN_DIRECT",
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={"phone": phone_normalized, "is_new_user": is_new_user}
    )
        
    user_id_str = str(user.id)
    access_token = create_access_token(user_id_str)
    
    return _ok({
        "user": {
            "id": user_id_str,
            "phone": user.phone,
            "name": user.name,
            "role": user.role.value,
            "avatar_url": user.avatar_url
        },
        "access_token": access_token,
        "is_new_user": is_new_user
    })


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: ADMINISTRATOR AUTHENTICATION AND APPROVAL
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/login")
async def admin_login(req: AdminLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Administrator email/password login.
    Checks password hash and 7-day administrative approval state.
    """
    is_valid_email, clean_email, email_err = validate_email_address(req.email)
    if not is_valid_email:
        _error("AUTH_FAILED", email_err or "Invalid email or password", 401)
    
    if not req.password:
        _error("AUTH_FAILED", "Invalid email or password", 401)

    if clean_email in ("admin@agrishield.in", "admin@agrishield.com"):
        result = await db.execute(select(User).where(User.email.in_(["admin@agrishield.in", "admin@agrishield.com"])))
    else:
        result = await db.execute(select(User).where(User.email == clean_email))
    user = result.scalar_one_or_none()
    
    if not user or not user.hashed_password:
        _error("AUTH_FAILED", "Invalid email or password", 401)
        
    if not verify_password(req.password, user.hashed_password):
        _error("AUTH_FAILED", "Invalid email or password", 401)

    if getattr(user, "is_deleted", False):
        _error("ACCOUNT_DELETED", "यह व्यवस्थापक खाता निष्क्रिय कर दिया गया है। (This administrator account has been deactivated).", 403)
        
    # Check if admin is approved
    if user.role == UserRole.ADMIN and not user.is_approved:
        now = datetime.utcnow()
        created_at = _to_naive_utc(user.created_at)
        cutoff = now - timedelta(days=7)
        
        # If unapproved for over 7 days (1 week), cancel and clean from database
        if created_at < cutoff:
            await db.delete(user)
            await db.commit()
            _error(
                "ADMIN_REQUEST_EXPIRED",
                "Your administrator approval request was not approved within 7 days and has been automatically cancelled and cleaned from the database. Please submit a new request.",
                403
            )
            
        secs_remaining = max(0, int(((created_at + timedelta(days=7)) - now).total_seconds()))
        days_left = secs_remaining // 86400
        hours_left = (secs_remaining % 86400) // 3600
        _error(
            "ADMIN_PENDING_APPROVAL", 
            f"Your administrator account is awaiting authorization from an active System Administrator. Request submitted on {created_at.strftime('%Y-%m-%d')} ({days_left}d {hours_left}h remaining before automatic cancellation).", 
            403
        )
        
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    user.last_login_ip = client_ip
    await db.commit()

    await log_audit_event(
        db,
        action="ADMIN_LOGIN_SUCCESS",
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={"email": user.email}
    )

    access_token = create_access_token(str(user.id), auth_method="pwd", role=user.role.value)
    return _ok({
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "role": user.role.value,
            "is_approved": user.is_approved,
            "avatar_url": user.avatar_url
        },
        "access_token": access_token
    })


@router.post("/register")
async def admin_register(req: AdminRegisterRequest, db: AsyncSession = Depends(get_db)):
    """
    Submits a new administrator registration request.
    Requires subsequent approval from an active admin within 7 days.
    """
    is_valid_email, clean_email, email_err = validate_email_address(req.email)
    if not is_valid_email:
        _error("VALIDATION_ERROR", email_err or "Invalid email format")
        
    is_valid_pwd, pwd_err = validate_password(req.password, min_length=6)
    if not is_valid_pwd:
        _error("VALIDATION_ERROR", pwd_err or "Password does not meet minimum security requirements")
        
    admin_name = None
    if req.name and req.name.strip():
        is_valid_name, cleaned_name, name_err = validate_person_name(req.name, required=False)
        if not is_valid_name:
            _error("VALIDATION_ERROR", name_err or "Invalid name format")
        admin_name = cleaned_name
    else:
        admin_name = clean_email.split("@")[0]

    result = await db.execute(select(User).where(User.email == clean_email))
    existing = result.scalar_one_or_none()
    now = datetime.utcnow()
    
    if existing:
        if existing.role == UserRole.ADMIN and not existing.is_approved:
            created_at = _to_naive_utc(existing.created_at)
            # If request is older than 7 days, previous request is expired: renew it!
            if created_at < now - timedelta(days=7):
                existing.hashed_password = get_password_hash(req.password)
                existing.name = admin_name
                existing.created_at = now
                await db.commit()
                await db.refresh(existing)
                return _ok({
                    "user": {
                        "id": str(existing.id),
                        "email": existing.email,
                        "name": existing.name,
                        "role": existing.role.value,
                        "is_approved": False
                    },
                    "requires_approval": True,
                    "message": "Your previous unapproved request had expired after 7 days and has now been renewed. Your new admin approval request is submitted (Valid for 7 days)."
                })
            else:
                secs_remaining = max(0, int(((created_at + timedelta(days=7)) - now).total_seconds()))
                days_left = secs_remaining // 86400
                hours_left = (secs_remaining % 86400) // 3600
                _error(
                    "USER_PENDING", 
                    f"An administrator approval request for this email is currently pending review ({days_left}d {hours_left}h left). If not approved within 7 days, it will be automatically cancelled.", 
                    400
                )
        else:
            _error("USER_EXISTS", "An administrator with this email address already exists.", 400)
        
    hashed = get_password_hash(req.password)
    
    # New admin registrations ALWAYS start with is_approved=False and valid for 7 days
    new_admin = User(
        email=clean_email,
        name=admin_name,
        hashed_password=hashed,
        role=UserRole.ADMIN,
        is_approved=False,
        created_at=now
    )
    db.add(new_admin)
    await db.commit()
    await db.refresh(new_admin)

    await notify_admins(
        db,
        title="🛡️ नया व्यवस्थापक अनुमोदन अनुरोध (Admin Approval Request)",
        message=f"{new_admin.email} ({new_admin.name}) ने AgriShield एडमिन एक्सेस का अनुरोध किया है। 7 दिनों में समीक्षा आवश्यक है।",
        notif_type=NotificationType.SYSTEM_ALERT,
        ref_id=new_admin.id
    )
    
    return _ok({
        "user": {
            "id": str(new_admin.id),
            "email": new_admin.email,
            "name": new_admin.name,
            "role": new_admin.role.value,
            "is_approved": False
        },
        "requires_approval": True,
        "message": "Administrator registration submitted successfully! Your account is pending authorization by an existing active administrator. If not approved within 7 days (1 week), it will be automatically cancelled."
    })


@router.get("/admin/pending")
async def get_pending_admins(current_user: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    """
    Returns list of unapproved administrators within the 7-day TTL window.
    Purges expired entries automatically.
    """
    now = datetime.utcnow()
    cutoff = now - timedelta(days=7)
    
    # 1. Clean up and purge expired unapproved requests older than 7 days from the database
    expired_result = await db.execute(
        select(User).where(User.role == UserRole.ADMIN, User.is_approved == False, User.created_at < cutoff)
    )
    expired_users = expired_result.scalars().all()
    if expired_users:
        for exp_u in expired_users:
            await db.delete(exp_u)
        await db.commit()

    # 2. Return remaining valid pending requests
    result = await db.execute(
        select(User)
        .where(User.role == UserRole.ADMIN, User.is_approved == False)
        .order_by(User.created_at.desc())
    )
    pending = result.scalars().all()
    
    response_data = []
    for u in pending:
        created = _to_naive_utc(u.created_at)
        expires_at = created + timedelta(days=7)
        secs_remaining = max(0, int((expires_at - now).total_seconds()))
        days_remaining = secs_remaining // 86400
        hours_remaining = (secs_remaining % 86400) // 3600
        
        response_data.append({
            "id": str(u.id),
            "email": u.email,
            "name": u.name or u.email.split("@")[0],
            "created_at": _format_iso_utc(created),
            "expires_at": _format_iso_utc(expires_at),
            "days_left": days_remaining,
            "hours_left": hours_remaining,
            "is_approved": False
        })
    return _ok(response_data)


@router.get("/admin/active")
async def get_active_admins(current_user: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    """
    Returns list of all active/approved administrators.
    """
    result = await db.execute(
        select(User)
        .where(User.role == UserRole.ADMIN, User.is_approved == True)
        .order_by(User.created_at.desc())
    )
    active = result.scalars().all()
    return _ok([
        {
            "id": str(u.id),
            "email": u.email,
            "name": u.name or "System Administrator",
            "created_at": _format_iso_utc(u.created_at),
            "is_approved": True
        }
        for u in active
    ])


@router.post("/admin/approve/{admin_id}")
async def approve_admin(admin_id: str, current_user: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    """
    Authorizes a pending administrator account.
    """
    try:
        uid = uuid.UUID(admin_id)
    except (ValueError, TypeError):
        _error("VALIDATION_ERROR", "Invalid admin ID format", 400)
        
    target = await db.get(User, uid)
    if not target or target.role != UserRole.ADMIN:
        _error("NOT_FOUND", "Administrator record not found", 404)
        
    now = datetime.utcnow()
    # Check if request has expired (> 7 days)
    target_created = _to_naive_utc(target.created_at) if target.created_at else None
    if target_created and target_created < now - timedelta(days=7):
        await db.delete(target)
        await db.commit()
        _error("EXPIRED", "This admin approval request has expired (> 7 days) and was cancelled and removed.", 400)
        
    target.is_approved = True
    await db.commit()
    return _ok({
        "id": str(target.id),
        "email": target.email,
        "is_approved": True,
        "message": f"Administrator {target.email} ({target.name}) has been approved successfully."
    })


@router.post("/admin/reject/{admin_id}")
async def reject_admin(admin_id: str, current_user: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    """
    Rejects and purges a pending administrator registration request.
    """
    try:
        uid = uuid.UUID(admin_id)
    except (ValueError, TypeError):
        _error("VALIDATION_ERROR", "Invalid admin ID format", 400)
        
    target = await db.get(User, uid)
    if not target or target.role != UserRole.ADMIN:
        _error("NOT_FOUND", "Administrator record not found", 404)
        
    email = target.email
    await db.delete(target)
    await db.commit()
    return _ok({
        "id": str(uid),
        "message": f"Administrator registration request for {email} was rejected and removed from the database."
    })


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: USER PROFILE ENDPOINTS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/me")
async def get_me(current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """
    Returns current authenticated user profile.
    """
    if not current_user.name:
        current_user.name = f"Farmer {current_user.phone[-4:]}" if current_user.phone and len(current_user.phone) >= 4 else "Farmer"
        await db.commit()
        await db.refresh(current_user)

    return _ok({
        "id": str(current_user.id),
        "phone": current_user.phone,
        "email": current_user.email,
        "google_id": current_user.google_id,
        "is_google_linked": bool(current_user.google_id),
        "name": current_user.name,
        "role": current_user.role.value,
        "avatar_url": current_user.avatar_url,
        "created_at": _format_iso_utc(current_user.created_at)
    })


@router.patch("/me")
async def update_me(req: UpdateProfileRequest, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Updates profile details for the authenticated user.
    """
    if req.name is not None and req.name.strip():
        is_valid_name, cleaned_name, name_err = validate_person_name(req.name, required=True)
        if not is_valid_name:
            _error("VALIDATION_ERROR", name_err or "Invalid name format")
        current_user.name = cleaned_name
        
    if req.avatar_url is not None:
        # Prevent oversized Data URIs (max 2MB)
        if len(req.avatar_url) > 2 * 1024 * 1024:
            _error("VALIDATION_ERROR", "Avatar image payload exceeds 2 MB limit")
        current_user.avatar_url = req.avatar_url
        
    await db.commit()
    await db.refresh(current_user)
    return _ok({
        "id": str(current_user.id),
        "name": current_user.name,
        "avatar_url": current_user.avatar_url
    })


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: STATUTORY ACCOUNT DELETION & QUARANTINE (DPDP ACT 2023 / CERT-IN)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/delete-account/request-otp")
async def request_delete_account_otp(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Step 1: Issues a 6-digit confirmation OTP to authenticated farmer's registered phone
    before initiating 180-day statutory quarantine deletion under DPDP Act 2023 Sec 8(7).
    """
    if current_user.role != UserRole.FARMER:
        _error("FORBIDDEN", "Only farmer accounts can request self-deletion. Admins must be revoked via console.", 403)
    
    if not current_user.phone:
        _error("VALIDATION_ERROR", "No registered mobile phone found for this account to dispatch verification OTP.")
        
    now = datetime.utcnow()
    user_key = str(current_user.id)
    stored = DELETE_OTP_STORE.get(user_key)
    if stored and "last_sent_at" in stored:
        elapsed = (now - stored["last_sent_at"]).total_seconds()
        if elapsed < 20:
            _error("RATE_LIMITED", f"Please wait {int(20 - elapsed)} seconds before requesting a new deletion OTP", 429)

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    DELETE_OTP_STORE[user_key] = {
        "otp": otp_code,
        "expires_at": now + timedelta(minutes=5),
        "last_sent_at": now
    }

    sms_provider = get_sms_provider()
    dispatch_res = await sms_provider.send_otp(current_user.phone, otp_code)

    return _ok({
        "phone": current_user.phone,
        "otp_sent": dispatch_res.get("success", True),
        "message": f"खाता बंद करने का सुरक्षा कोड (OTP) {current_user.phone} पर भेज दिया गया है। 180 दिनों की वैधानिक सुरक्षा लागू होगी।",
        "otp_code": dispatch_res.get("otp_code"),  # Provided in free dev/demo mode
        "retention_period_days": 180,
        "governing_law": "Digital Personal Data Protection Act, 2023 (DPDP Act, Sec 8(7)) & CERT-In Directives"
    })


@router.post("/delete-account/confirm")
async def confirm_delete_account(
    req: ConfirmDeleteAccountRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Step 2: Verifies 6-digit OTP and places farmer account into 180-Day Statutory Quarantine.
    Immediate Effects:
      1. Immediate revocation of login / API access.
      2. User record marked is_deleted=True, purge_scheduled_at = now + 180 days.
      3. Client IP, User-Agent, and reason stored in immutable AuditLog.
      4. Anonymized spatial boundaries and satellite telemetry preserved for ML.
    """
    if current_user.role != UserRole.FARMER:
        _error("FORBIDDEN", "Only farmer accounts can execute self-deletion.", 403)

    user_key = str(current_user.id)
    stored = DELETE_OTP_STORE.get(user_key)
    now = datetime.utcnow()
    input_otp = req.otp.strip() if req.otp else ""
    is_dev_mode = (settings.OTP_MODE or "development").strip().lower() != "production"

    is_valid = False
    if is_dev_mode and input_otp == "123456":
        is_valid = True
    elif stored and stored["expires_at"] > now and stored["otp"] == input_otp:
        is_valid = True

    if not is_valid:
        _error("INVALID_OTP", "The verification code is incorrect or expired. Please request a new code.", 400)

    # Consume OTP
    DELETE_OTP_STORE.pop(user_key, None)

    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    purge_date = now + timedelta(days=180)

    current_user.is_deleted = True
    current_user.deleted_at = now
    current_user.purge_scheduled_at = purge_date
    current_user.deleted_by_id = current_user.id
    current_user.deleted_ip = client_ip
    current_user.deletion_reason = (req.reason or "").strip() or "Self-requested deletion by farmer under DPDP Act 2023 Sec 12"

    # Immediately revoke all registered fingerprint passkeys on account deletion
    await deactivate_user_credentials(db, current_user.id)

    await log_audit_event(
        db,
        action="ACCOUNT_DELETED_BY_FARMER",
        user_id=current_user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={
            "phone": current_user.phone,
            "deletion_reason": current_user.deletion_reason,
            "purge_scheduled_at": purge_date.isoformat(),
            "statutory_retention_days": 180
        }
    )

    await db.commit()

    return _ok({
        "account_deleted": True,
        "is_quarantined": True,
        "retention_days": 180,
        "purge_scheduled_at": purge_date.isoformat(),
        "message": (
            "आपका खाता 180 दिनों की वैधानिक अवधि के लिए बंद कर दिया गया है। भारतीय डेटा सुरक्षा कानून (DPDP Act 2023) के "
            "अनुसार वित्तीय एवं भूमि सुरक्षा ऑडिट हेतु यह डेटा 180 दिनों तक सुरक्षित रहेगा, "
            "जिसके पश्चात व्यक्तिगत पहचान डेटा हमेशा के लिए मिटा दिया जाएगा।"
        )
    })


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: STATUTORY ACCOUNT RESTORATION PETITION (DPDP ACT 2023 SEC 6 RE-CONSENT)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/restore-account/request-otp")
async def request_account_restore_otp(
    req: RequestAccountRestoreOtpRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Step 1: Issues a 6-digit confirmation OTP to verify phone ownership
    before requesting account restoration from 180-day quarantine.
    """
    is_valid_phone, phone_normalized, phone_err = validate_indian_phone(req.phone)
    if not is_valid_phone:
        _error("VALIDATION_ERROR", phone_err or "Invalid mobile phone number")

    result = await db.execute(select(User).where(User.phone == phone_normalized))
    user = result.scalar_one_or_none()
    if not user:
        _error("NOT_FOUND", "No account found with this mobile phone number.", 404)

    if not user.is_deleted:
        _error("ALREADY_ACTIVE", "This account is already active. Please proceed to regular login.", 400)

    now = datetime.utcnow()
    if user.purge_scheduled_at and user.purge_scheduled_at < now:
        _error(
            "RETENTION_EXPIRED",
            "The 180-day statutory retention period has expired and this account has been purged per DPDP Act 2023 Sec 8(7). Please register as a new user.",
            410
        )

    stored = RESTORE_OTP_STORE.get(phone_normalized)
    if stored and "last_sent_at" in stored:
        elapsed = (now - stored["last_sent_at"]).total_seconds()
        if elapsed < 20:
            _error("RATE_LIMITED", f"Please wait {int(20 - elapsed)} seconds before requesting a new restore code", 429)

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    RESTORE_OTP_STORE[phone_normalized] = {
        "otp": otp_code,
        "expires_at": now + timedelta(minutes=5),
        "last_sent_at": now
    }

    sms_provider = get_sms_provider()
    dispatch_res = await sms_provider.send_otp(phone_normalized, otp_code)

    days_remaining = max(0, int(((user.purge_scheduled_at or now) - now).total_seconds()) // 86400) if user.purge_scheduled_at else 0

    return _ok({
        "phone": phone_normalized,
        "otp_sent": dispatch_res.get("success", True),
        "message": f"खाता पुनर्बहाली सत्यापन कोड {phone_normalized} पर भेज दिया गया है।",
        "otp_code": dispatch_res.get("otp_code"),  # Provided in free dev/demo mode
        "days_left": days_remaining,
        "is_quarantined": True
    })


@router.post("/restore-account/confirm")
async def confirm_account_restore(
    req: ConfirmAccountRestoreRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Step 2: Verifies 6-digit OTP and submits an administrative restoration petition.
    Sets restore_requested = True and logs immutable audit event for admin review.
    """
    is_valid_phone, phone_normalized, phone_err = validate_indian_phone(req.phone)
    if not is_valid_phone:
        _error("VALIDATION_ERROR", phone_err or "Invalid mobile phone number")

    result = await db.execute(select(User).where(User.phone == phone_normalized))
    user = result.scalar_one_or_none()
    if not user:
        _error("NOT_FOUND", "Account not found.", 404)

    if not user.is_deleted:
        _error("ALREADY_ACTIVE", "Account is already active.", 400)

    now = datetime.utcnow()
    if user.purge_scheduled_at and user.purge_scheduled_at < now:
        _error("RETENTION_EXPIRED", "The 180-day statutory retention period has expired.", 410)

    input_otp = req.otp.strip() if req.otp else ""
    stored = RESTORE_OTP_STORE.get(phone_normalized)
    is_dev_mode = (settings.OTP_MODE or "development").strip().lower() != "production"

    is_valid = False
    if is_dev_mode and input_otp == "123456":
        is_valid = True
    elif stored and stored["expires_at"] > now and stored["otp"] == input_otp:
        is_valid = True

    if not is_valid:
        _error("INVALID_OTP", "The verification code is incorrect or expired. Please request a new code.", 400)

    RESTORE_OTP_STORE.pop(phone_normalized, None)

    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    user.restore_requested = True
    user.restore_requested_at = now
    user.restore_reason = (req.reason or "").strip() or "Farmer requested account restoration within 180-day statutory quarantine window"

    await log_audit_event(
        db,
        action="ACCOUNT_RESTORE_REQUESTED_BY_FARMER",
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={
            "phone": user.phone,
            "restore_reason": user.restore_reason,
            "requested_at": now.isoformat()
        }
    )

    await db.commit()

    return _ok({
        "restore_requested": True,
        "status": "AWAITING_ADMIN_APPROVAL",
        "message": (
            "आपका खाता पुनर्बहाली अनुरोध सफलतापूर्वक दर्ज कर लिया गया है। "
            "सुरक्षा एवं कानूनी समीक्षा के उपरांत व्यवस्थापक (Admin) द्वारा इसे अनुमोदित किया जाएगा।"
        )
    })


# ─────────────────────────────────────────────────────────────────────────────
# SECTION: FIDO2 / WEBAUTHN BIOMETRIC FINGERPRINT AUTHENTICATION
# ─────────────────────────────────────────────────────────────────────────────

def _serialize_user_auth_payload(user: User) -> Dict[str, Any]:
    return {
        "id": str(user.id),
        "phone": user.phone,
        "name": user.name,
        "email": user.email,
        "google_id": user.google_id,
        "role": user.role.value,
        "is_approved": user.is_approved,
        "avatar_url": user.avatar_url,
    }


@router.post("/webauthn/register/options")
async def webauthn_register_options(
    req: WebAuthnRegisterOptionsRequest,
    request: Request,
    authorization: str = Header(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generates WebAuthn passkey registration options for an authenticated Farmer or approved Admin."""
    client_ip = get_client_ip(request)
    try:
        enforce_rate_limit(client_ip, "webauthn_reg_opts", max_requests=20, window_seconds=60)
        _require_recent_session(authorization, max_age_seconds=1800)
        if current_user.role == UserRole.ADMIN and not current_user.is_approved:
            _error("FORBIDDEN", "Administrator account must be approved before enrolling biometric login.", 403)
        if current_user.role == UserRole.FARMER and not current_user.phone:
            _error("VALIDATION_ERROR", "A verified mobile phone number is required before adding fingerprint login.", 400)

        challenge_id, options = await build_registration_options(
            db=db,
            user=current_user,
            ceremony="register",
            ip_address=client_ip,
        )
        return _ok({"challenge_id": challenge_id, "options": options})
    except WebAuthnServiceError as we:
        _error(we.code, we.message, we.status_code, we.details)


@router.post("/webauthn/register/verify")
async def webauthn_register_verify(
    req: WebAuthnRegisterVerifyRequest,
    request: Request,
    authorization: str = Header(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Verifies WebAuthn attestation and binds the passkey credential to the authenticated user."""
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    try:
        enforce_rate_limit(client_ip, "webauthn_reg_verify", max_requests=20, window_seconds=60)
        _require_recent_session(authorization, max_age_seconds=1800)
        if current_user.role == UserRole.ADMIN and not current_user.is_approved:
            _error("FORBIDDEN", "Administrator account must be approved before enrolling biometric login.", 403)

        cred = await verify_and_store_registration(
            db=db,
            user=current_user,
            challenge_id=req.challenge_id,
            credential_payload=req.credential,
            expected_ceremony="register",
            user_agent=user_agent,
            device_label=req.device_label,
        )

        db.add(Notification(
            user_id=current_user.id,
            type=NotificationType.SYSTEM_ALERT,
            message=f"🔐 सुरक्षा सूचना: आपके AgriShield खाते में नया फ़िंगरप्रिंट डिवाइस '{cred.device_label}' जोड़ा गया है।",
        ))
        await db.commit()

        await log_audit_event(
            db,
            action="BIOMETRIC_CREDENTIAL_ENROLLED",
            user_id=current_user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            details={"credential_record_id": str(cred.id), "device_label": cred.device_label, "role": current_user.role.value},
        )

        return _ok({
            "enrolled": True,
            "credential": {
                "id": str(cred.id),
                "device_label": cred.device_label,
                "is_active": cred.is_active,
                "created_at": _format_iso_utc(cred.created_at),
            },
            "message": "फ़िंगरप्रिंट लॉगिन सफलतापूर्वक जुड़ गया है! अगली बार आप 1-टैप में लॉगिन कर सकते हैं।",
        })
    except WebAuthnServiceError as we:
        _error(we.code, we.message, we.status_code, we.details)


@router.post("/webauthn/assisted/register/options")
async def webauthn_assisted_register_options(
    req: WebAuthnAssistedOptionsRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Generates WebAuthn options for an Admin-assisted 1-time farmer biometric setup link/QR."""
    client_ip = get_client_ip(request)
    try:
        enforce_rate_limit(client_ip, "webauthn_assisted_opts", max_requests=20, window_seconds=60)
        _, farmer = await resolve_assisted_enrollment_token(db, req.enrollment_token)
        challenge_id, options = await build_registration_options(
            db=db,
            user=farmer,
            ceremony="assisted_register",
            ip_address=client_ip,
        )
        masked_phone = f"******{farmer.phone[-4:]}" if farmer.phone and len(farmer.phone) >= 4 else "Verified"
        return _ok({
            "challenge_id": challenge_id,
            "options": options,
            "farmer": {
                "name": farmer.name or "Farmer",
                "masked_phone": masked_phone,
            },
        })
    except WebAuthnServiceError as we:
        _error(we.code, we.message, we.status_code, we.details)


@router.post("/webauthn/assisted/register/verify")
async def webauthn_assisted_register_verify(
    req: WebAuthnAssistedVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Consumes the single-use Admin-assisted enrollment token, stores the passkey, and logs the farmer in."""
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    try:
        enforce_rate_limit(client_ip, "webauthn_assisted_verify", max_requests=20, window_seconds=60)
        farmer = await consume_assisted_enrollment_token(db, req.enrollment_token)

        cred = await verify_and_store_registration(
            db=db,
            user=farmer,
            challenge_id=req.challenge_id,
            credential_payload=req.credential,
            expected_ceremony="assisted_register",
            user_agent=user_agent,
            device_label=req.device_label,
        )

        farmer.last_login_ip = client_ip
        db.add(Notification(
            user_id=farmer.id,
            type=NotificationType.SYSTEM_ALERT,
            message=f"🔐 सुरक्षा सूचना: आपका फ़ोन '{cred.device_label}' फ़िंगरप्रिंट लॉगिन के लिए सफलतापूर्वक जुड़ गया है।",
        ))
        await db.commit()

        await log_audit_event(
            db,
            action="FARMER_BIOMETRIC_ASSISTED_ENROLL",
            user_id=farmer.id,
            ip_address=client_ip,
            user_agent=user_agent,
            details={"credential_record_id": str(cred.id), "device_label": cred.device_label},
        )

        access_token = create_access_token(str(farmer.id), auth_method="webauthn", role=farmer.role.value)
        return _ok({
            "enrolled": True,
            "access_token": access_token,
            "user": _serialize_user_auth_payload(farmer),
            "message": "आपका अंगूठा सफलतापूर्वक जुड़ गया है और आप लॉगिन हो गए हैं!",
        })
    except WebAuthnServiceError as we:
        _error(we.code, we.message, we.status_code, we.details)


@router.post("/webauthn/login/options")
async def webauthn_login_options(
    req: WebAuthnLoginOptionsRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Issues a single-use WebAuthn authentication challenge for Farmer or Admin fingerprint login."""
    client_ip = get_client_ip(request)
    try:
        enforce_rate_limit(client_ip, "webauthn_login_opts", max_requests=30, window_seconds=60)
        portal_mode = (req.portal_mode or "farmer").strip().lower()
        challenge_id, options = await build_login_options(
            db=db,
            portal_mode=portal_mode,
            identifier=req.identifier,
            ip_address=client_ip,
        )
        return _ok({"challenge_id": challenge_id, "options": options})
    except WebAuthnServiceError as we:
        _error(we.code, we.message, we.status_code, we.details)


@router.post("/webauthn/login/verify")
async def webauthn_login_verify(
    req: WebAuthnLoginVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Verifies WebAuthn login assertion, checks clone counter, enforces portal role isolation,
    checks 180-day DPDP quarantine and Admin 7-day approval rules, and issues JWT.
    """
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)
    portal_mode = (req.portal_mode or "farmer").strip().lower()

    try:
        enforce_rate_limit(client_ip, "webauthn_login_verify", max_requests=30, window_seconds=60)
        user, cred = await verify_login_assertion(
            db=db,
            challenge_id=req.challenge_id,
            credential_payload=req.credential,
            portal_mode=portal_mode,
        )
    except WebAuthnServiceError as we:
        if we.code == "BIOMETRIC_CLONE_DETECTED":
            uid_str = we.details.get("user_id")
            try:
                uid = uuid.UUID(uid_str) if uid_str else None
            except Exception:
                uid = None
            await log_audit_event(
                db,
                action="BIOMETRIC_CLONE_DETECTED",
                user_id=uid,
                ip_address=client_ip,
                user_agent=user_agent,
                details=we.details,
            )
        _error(we.code, we.message, we.status_code, we.details)

    # Check DPDP 180-day quarantine after valid cryptographic assertion
    if getattr(user, "is_deleted", False):
        await log_audit_event(
            db,
            action="BIOMETRIC_BLOCKED_DELETED_USER",
            user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            details={"portal_mode": portal_mode},
        )
        _error(
            "ACCOUNT_DELETED",
            "यह खाता 180 दिनों के वैधानिक ऑडिट हेतु सुरक्षित एवं निष्क्रिय है। (This account has been deleted and is quarantined for 180-day statutory audit under Indian law).",
            403,
            details={"quarantined_phone": user.phone} if user.phone else None,
        )

    # Check Admin 7-day approval state (identical to /auth/login)
    if user.role == UserRole.ADMIN and not user.is_approved:
        now = datetime.utcnow()
        created_at = _to_naive_utc(user.created_at)
        cutoff = now - timedelta(days=7)
        if created_at < cutoff:
            await db.delete(user)
            await db.commit()
            _error(
                "ADMIN_REQUEST_EXPIRED",
                "Your administrator approval request was not approved within 7 days and has been automatically cancelled and cleaned from the database. Please submit a new request.",
                403,
            )
        secs_remaining = max(0, int(((created_at + timedelta(days=7)) - now).total_seconds()))
        days_left = secs_remaining // 86400
        hours_left = (secs_remaining % 86400) // 3600
        _error(
            "ADMIN_PENDING_APPROVAL",
            f"Your administrator account is awaiting authorization from an active System Administrator. Request submitted on {created_at.strftime('%Y-%m-%d')} ({days_left}d {hours_left}h remaining before automatic cancellation).",
            403,
        )

    user.last_login_ip = client_ip
    await db.commit()

    await log_audit_event(
        db,
        action="ADMIN_LOGIN_BIOMETRIC" if user.role == UserRole.ADMIN else "FARMER_LOGIN_BIOMETRIC",
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        details={"credential_record_id": str(cred.id), "device_label": cred.device_label},
    )

    access_token = create_access_token(str(user.id), auth_method="webauthn", role=user.role.value)
    return _ok({
        "user": _serialize_user_auth_payload(user),
        "access_token": access_token,
        "auth_method": "webauthn",
    })


@router.get("/webauthn/credentials")
async def list_webauthn_credentials(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Lists registered biometric devices for the authenticated user (never exposes public keys)."""
    res = await db.execute(
        select(WebAuthnCredential)
        .where(WebAuthnCredential.user_id == current_user.id)
        .order_by(WebAuthnCredential.created_at.desc())
    )
    creds = res.scalars().all()
    return _ok({
        "credentials": [
            {
                "id": str(c.id),
                "device_label": c.device_label or "Biometric Device",
                "is_active": c.is_active,
                "created_at": _format_iso_utc(c.created_at),
                "last_used_at": _format_iso_utc(c.last_used_at),
                "revoked_at": _format_iso_utc(c.revoked_at),
            }
            for c in creds
        ]
    })


@router.delete("/webauthn/credentials/{credential_record_id}")
async def revoke_webauthn_credential(
    credential_record_id: str,
    request: Request,
    authorization: str = Header(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Revokes a registered biometric passkey device after checking session freshness."""
    _require_recent_session(authorization, max_age_seconds=1800)
    try:
        cid = uuid.UUID(credential_record_id)
    except (ValueError, TypeError):
        _error("VALIDATION_ERROR", "Invalid credential ID", 400)

    cred = await db.get(WebAuthnCredential, cid)
    if not cred or cred.user_id != current_user.id:
        _error("NOT_FOUND", "Biometric device record not found.", 404)

    if not cred.is_active:
        return _ok({"revoked": True, "id": str(cred.id), "message": "डिवाइस पहले से बंद है।"})

    cred.is_active = False
    cred.revoked_at = datetime.utcnow()

    db.add(Notification(
        user_id=current_user.id,
        type=NotificationType.SYSTEM_ALERT,
        message=f"🔒 सुरक्षा सूचना: आपके खाते से फ़िंगरप्रिंट डिवाइस '{cred.device_label}' हटा दिया गया है।",
    ))
    await db.commit()

    await log_audit_event(
        db,
        action="BIOMETRIC_CREDENTIAL_REVOKED",
        user_id=current_user.id,
        ip_address=get_client_ip(request),
        user_agent=get_user_agent(request),
        details={"credential_record_id": str(cred.id), "device_label": cred.device_label},
    )

    return _ok({
        "revoked": True,
        "id": str(cred.id),
        "message": "फ़िंगरप्रिंट डिवाइस सफलतापूर्वक हटा दिया गया है।",
    })
