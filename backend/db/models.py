import uuid
import enum
from sqlalchemy import Column, String, Float, Integer, ForeignKey, DateTime, Enum as SQLEnum, Text, Boolean, LargeBinary, Date, JSON
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from geoalchemy2 import Geometry

from db.session import Base

class UserRole(str, enum.Enum):
    FARMER = "farmer"
    ADMIN = "admin"

class FarmStatus(str, enum.Enum):
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    BOUNDARY_INVALID = "BOUNDARY_INVALID"

class SoilReportSource(str, enum.Enum):
    OCR = "OCR"
    FALLBACK = "FALLBACK"

class AssessmentType(str, enum.Enum):
    CROP_HEALTH = "crop_health"
    YIELD_PREDICTION = "yield_prediction"
    RISK_SCORE = "risk_score"
    ADVISORY = "advisory"
    DAMAGE_ASSESSMENT = "damage_assessment"

class PolicyStatus(str, enum.Enum):
    QUOTED = "QUOTED"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"

class ClaimEventType(str, enum.Enum):
    HAILSTORM = "hailstorm"
    DROUGHT = "drought"
    FLOOD = "flood"
    PEST = "pest"
    UNSEASONAL_RAIN = "unseasonal_rain"
    OTHER = "other"

class ClaimStatus(str, enum.Enum):
    SUBMITTED = "SUBMITTED"
    AI_ASSESSED = "AI_ASSESSED"
    UNDER_REVIEW = "UNDER_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"

class NotificationType(str, enum.Enum):
    CLAIM_STATUS = "CLAIM_STATUS"
    POLICY_STATUS = "POLICY_STATUS"
    WEATHER_ALERT = "WEATHER_ALERT"
    RISK_ALERT = "RISK_ALERT"
    SYSTEM_ALERT = "SYSTEM_ALERT"

class User(Base):
    __tablename__ = "users"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    phone = Column(String, unique=True, index=True, nullable=True) # Farmer identity
    email = Column(String, unique=True, index=True, nullable=True) # User email (Admin or linked Google email)
    google_id = Column(String, unique=True, index=True, nullable=True) # Google OAuth stable provider ID (sub)
    name = Column(String, nullable=True)
    role = Column(SQLEnum(UserRole), default=UserRole.FARMER)
    language = Column(String, default="en")
    hashed_password = Column(String, nullable=True) # For admins
    is_approved = Column(Boolean, default=True) # Requires approval by existing admin if new admin
    avatar_url = Column(Text, nullable=True) # Profile photo URL or Data URI
    created_at = Column(DateTime, default=func.now())
    
    # Regulatory & Audit Retention (CERT-In & DPDP Act 2023)
    registration_ip = Column(String(45), nullable=True)
    last_login_ip = Column(String(45), nullable=True)
    deleted_ip = Column(String(45), nullable=True)
    is_deleted = Column(Boolean, default=False, index=True)
    deleted_at = Column(DateTime, nullable=True)
    purge_scheduled_at = Column(DateTime, nullable=True)
    deleted_by_id = Column(UUID(as_uuid=True), nullable=True)
    deletion_reason = Column(Text, nullable=True)

    # Account Restoration Governance (DPDP Act Sec 6 Re-Consent)
    restore_requested = Column(Boolean, default=False, index=True)
    restore_requested_at = Column(DateTime, nullable=True)
    restore_reason = Column(Text, nullable=True)
    restored_at = Column(DateTime, nullable=True)
    restored_by_id = Column(UUID(as_uuid=True), nullable=True)
    
    farms = relationship("Farm", back_populates="owner", foreign_keys="Farm.user_id")
    webauthn_credentials = relationship("WebAuthnCredential", back_populates="user", foreign_keys="WebAuthnCredential.user_id")

class Farm(Base):
    __tablename__ = "farms"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    name = Column(String, nullable=False)
    khasra_number = Column(String, nullable=True)
    crop = Column(String, nullable=True)
    sowing_date = Column(DateTime, nullable=True)
    soil_type = Column(String, nullable=True)
    irrigation_type = Column(String, nullable=True)
    boundary = Column(Geometry(geometry_type='POLYGON', srid=4326))
    area_m2 = Column(Float)
    status = Column(SQLEnum(FarmStatus), default=FarmStatus.PENDING)
    created_at = Column(DateTime, default=func.now())
    
    owner = relationship("User", back_populates="farms", foreign_keys=[user_id])
    claims = relationship("Claim", back_populates="farm", foreign_keys="Claim.farm_id")
    soil_reports = relationship("SoilReport", back_populates="farm")
    policies = relationship("InsurancePolicy", back_populates="farm", foreign_keys="InsurancePolicy.farm_id")

class SoilReport(Base):
    __tablename__ = "soil_reports"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    farm_id = Column(UUID(as_uuid=True), ForeignKey("farms.id"))
    source = Column(SQLEnum(SoilReportSource))
    n = Column(Float)
    p = Column(Float)
    k = Column(Float)
    ph = Column(Float)
    confidence = Column(Float)
    raw_text = Column(Text, nullable=True)
    created_at = Column(DateTime, default=func.now())
    
    farm = relationship("Farm", back_populates="soil_reports")

class AIAssessment(Base):
    __tablename__ = "ai_assessments"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    farm_id = Column(UUID(as_uuid=True), ForeignKey("farms.id"))
    type = Column(SQLEnum(AssessmentType))
    payload = Column(JSONB)
    model_version = Column(String)
    confidence = Column(Float)
    low_confidence = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())

class InsurancePolicy(Base):
    __tablename__ = "policies"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    farm_id = Column(UUID(as_uuid=True), ForeignKey("farms.id"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    premium = Column(Float)
    sum_insured = Column(Float)
    risk_score_id = Column(UUID(as_uuid=True), ForeignKey("ai_assessments.id"), nullable=True)
    status = Column(SQLEnum(PolicyStatus), default=PolicyStatus.QUOTED)
    canonical_hash = Column(String, nullable=True)
    tx_hash = Column(String, nullable=True)
    created_at = Column(DateTime, default=func.now())
    
    user = relationship("User", foreign_keys=[user_id])
    farm = relationship("Farm", back_populates="policies", foreign_keys=[farm_id])

class Claim(Base):
    __tablename__ = "claims"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    policy_id = Column(UUID(as_uuid=True), ForeignKey("policies.id"), nullable=True)
    farm_id = Column(UUID(as_uuid=True), ForeignKey("farms.id"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    event_type = Column(SQLEnum(ClaimEventType))
    description = Column(Text)
    evidence_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=True)
    damage_pct = Column(Float, nullable=True)
    ai_confidence = Column(Float, nullable=True)
    status = Column(SQLEnum(ClaimStatus), default=ClaimStatus.SUBMITTED)
    canonical_hash = Column(String, nullable=True)
    tx_hash = Column(String, nullable=True)
    reviewed_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now())
    
    farm = relationship("Farm", back_populates="claims", foreign_keys=[farm_id])
    user = relationship("User", foreign_keys=[user_id])
    reviewer = relationship("User", foreign_keys=[reviewed_by])

class Notification(Base):
    __tablename__ = "notifications"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    type = Column(SQLEnum(NotificationType))
    ref_id = Column(UUID(as_uuid=True), nullable=True)
    message = Column(Text)
    read = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())
    
    user = relationship("User", foreign_keys=[user_id])

class FileRecord(Base):
    __tablename__ = "files"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    data = Column(LargeBinary, nullable=False)
    mime_type = Column(String, nullable=False)
    created_at = Column(DateTime, default=func.now())


class MandiPriceRecord(Base):
    __tablename__ = "mandi_rates"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    state = Column(String(100), index=True, nullable=False)
    district = Column(String(100), nullable=True)
    market = Column(String(150), index=True, nullable=False)
    commodity = Column(String(100), index=True, nullable=False)
    variety = Column(String(100), nullable=True)
    grade = Column(String(50), nullable=True)
    arrival_date = Column(String(50), nullable=True)
    rate_date = Column(Date, default=func.current_date(), index=True)
    min_price = Column(Float, nullable=False)
    max_price = Column(Float, nullable=False)
    modal_price = Column(Float, nullable=False)
    created_at = Column(DateTime, default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True)
    action = Column(String(60), nullable=False, index=True) # e.g. ACCOUNT_DELETED_BY_FARMER, ACCOUNT_TERMINATED_BY_ADMIN
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)
    details = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=func.now(), index=True)


class WebAuthnCredential(Base):
    """Stores FIDO2/WebAuthn public keys per user (never stores raw biometric data)."""
    __tablename__ = "webauthn_credentials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    credential_id = Column(String(512), unique=True, index=True, nullable=False)
    public_key = Column(LargeBinary, nullable=False)
    sign_count = Column(Integer, default=0, nullable=False)
    transports = Column(JSON, nullable=True)
    aaguid = Column(String(64), nullable=True)
    device_label = Column(String(120), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(DateTime, default=func.now())
    last_used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="webauthn_credentials", foreign_keys=[user_id])


class WebAuthnChallenge(Base):
    """Single-use, short-lived cryptographic challenge for WebAuthn ceremonies."""
    __tablename__ = "webauthn_challenges"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    challenge = Column(String(256), unique=True, index=True, nullable=False)
    ceremony = Column(String(32), nullable=False)  # register | assisted_register | login
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    expected_role = Column(String(20), nullable=True)  # farmer | admin
    expires_at = Column(DateTime, nullable=False, index=True)
    consumed_at = Column(DateTime, nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime, default=func.now())


class BiometricEnrollmentToken(Base):
    """Single-use 10-minute Admin-issued token for assisted illiterate farmer biometric enrollment."""
    __tablename__ = "biometric_enrollment_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    token_hash = Column(String(128), unique=True, index=True, nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_by_admin_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    consumed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now())


