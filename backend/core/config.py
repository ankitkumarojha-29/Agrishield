from pathlib import Path
from pydantic_settings import BaseSettings

_env_path = Path(__file__).resolve().parents[1] / ".env"

class Settings(BaseSettings):
    PROJECT_NAME: str = "AgriShield API"
    API_V1_STR: str = "/api/v1"

    # Database — loaded from .env
    DATABASE_URL: str = ""

    # JWT Auth — loaded from .env
    ENVIRONMENT: str = "development"  # "development" | "production"
    SECRET_KEY: str = "supersecretkey"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8  # 8 days

    # CORS (comma-separated allowed origins in production; empty = dev wildcard)
    CORS_ALLOWED_ORIGINS: str = ""

    # WebAuthn / FIDO2 Fingerprint Passkeys
    WEBAUTHN_RP_ID: str = "localhost"
    WEBAUTHN_RP_NAME: str = "AgriShield"
    WEBAUTHN_ALLOWED_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"
    WEBAUTHN_CHALLENGE_TTL_SECONDS: int = 180

    # Google OAuth 2.0 & OTP Mode
    GOOGLE_CLIENT_ID: str = ""
    OTP_MODE: str = "development"  # "development" (free on-screen/autofill) | "production" (real SMS provider)
    SMS_PROVIDER_API_KEY: str = ""

    # AI Service
    AI_SERVICE_URL: str = "http://localhost:8001"
    AI_MODE: str = "live"   # live | mock
    MOCK_MODE: bool = False

    # Blockchain — loaded from .env
    POLYGON_RPC_URL: str = ""
    POLYGON_PRIVATE_KEY: str = ""
    SMART_CONTRACT_ADDRESS: str = ""

    # Satellite, Weather & Mandi APIs
    COPERNICUS_CLIENT_ID: str = ""
    COPERNICUS_CLIENT_SECRET: str = ""
    OPENWEATHER_API_KEY: str = ""
    AGMARKNET_API_KEY: str = ""

    model_config = {"env_file": str(_env_path), "extra": "ignore"}

settings = Settings()
