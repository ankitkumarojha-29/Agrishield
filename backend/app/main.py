from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import os
from core.config import settings

from api import auth, farms, weather, satellite, ai, notifications, admin, files, mandi

app = FastAPI(title=settings.PROJECT_NAME, openapi_url=f"{settings.API_V1_STR}/openapi.json")

_cors_origins = [o.strip() for o in (settings.CORS_ALLOWED_ORIGINS or "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_origin_regex=r"https?://.*",
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )


UPLOAD_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads")
if not os.path.exists(UPLOAD_DIR):
    os.makedirs(UPLOAD_DIR)

app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")


from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.exceptions import RequestValidationError

@app.exception_handler(FastAPIHTTPException)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if isinstance(exc.detail, dict) and "success" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    
    import uuid
    from datetime import datetime
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "data": None,
            "meta": {
                "request_id": str(uuid.uuid4()),
                "timestamp": datetime.utcnow().isoformat()
            },
            "error": {
                "code": "HTTP_ERROR",
                "message": str(exc.detail),
                "details": {}
            }
        }
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    import uuid
    from datetime import datetime
    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "data": None,
            "meta": {
                "request_id": str(uuid.uuid4()),
                "timestamp": datetime.utcnow().isoformat()
            },
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Invalid request payload",
                "details": {"errors": exc.errors()}
            }
        }
    )

@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    import uuid
    from datetime import datetime
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "data": None,
            "meta": {
                "request_id": str(uuid.uuid4()),
                "timestamp": datetime.utcnow().isoformat()
            },
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": str(exc),
                "details": {}
            }
        }
    )


@app.api_route("/health", methods=["GET", "HEAD"])
@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    return {"status": "OK", "service": "AgriShield Integration API"}


@app.on_event("startup")
async def start_periodic_farm_monitor():
    import asyncio
    import logging
    app_logger = logging.getLogger("agrishield.main")

    # Security guard: warn or block insecure default SECRET_KEY
    if settings.SECRET_KEY in ("", "supersecretkey", "replace-with-a-secure-random-secret-key"):
        if (settings.ENVIRONMENT or "development").strip().lower() == "production":
            raise RuntimeError("SECURITY VIOLATION: SECRET_KEY must be set to a strong random secret in production.")
        app_logger.warning("SECURITY NOTICE: Using default SECRET_KEY in development mode. Set a strong SECRET_KEY in production.")

    # Ensure all database schema upgrades (regulatory audit columns, tables) exist idempotently
    try:
        from db.schema_upgrade import ensure_schema_upgrades
        await ensure_schema_upgrades()
    except Exception as up_err:
        app_logger.warning(f"Schema upgrade check on startup notice: {up_err}")

    async def periodic_worker():
        # Stagger startup by 60 seconds so initial user logins and cold-start requests get 100% CPU/bandwidth
        await asyncio.sleep(60)
        while True:
            try:
                from db.session import AsyncSessionLocal
                from services.farm_monitor_service import auto_monitor_all_registered_farms
                async with AsyncSessionLocal() as session:
                    count = await auto_monitor_all_registered_farms(session)
                    if count > 0:
                        app_logger.info(f"Background farm monitor generated {count} automated alerts.")
            except asyncio.CancelledError:
                break
            except Exception as e:
                app_logger.warning(f"Background farm monitor iteration error: {e}")
            await asyncio.sleep(600)

    async def periodic_ai_reconciler():
        # Stagger startup by 30 seconds, then check every 90 seconds
        # When AI tunnel is turned on, automatically reconciles all models (Crop Health, Yield, Risk, Soil OCR)
        await asyncio.sleep(30)
        while True:
            try:
                from db.session import AsyncSessionLocal
                from services.ai_reconciliation_service import reconcile_all_pending_ai_assessments
                async with AsyncSessionLocal() as session:
                    summary = await reconcile_all_pending_ai_assessments(session)
                    if summary.get("total_reconciled", 0) > 0:
                        app_logger.info(
                            f"AI Auto-Reconciler synchronized {summary['total_reconciled']} record(s): "
                            f"scans={summary['crop_scans']}, yield={summary['yield_predictions']}, "
                            f"risk={summary['risk_scores']}, soil={summary['soil_reports']}"
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                app_logger.debug(f"AI Auto-Reconciler pass: {e}")
            await asyncio.sleep(90)

    async def periodic_retention_worker():
        # Stagger startup by 120 seconds, then runs daily (every 86,400s)
        # Purges expired quarantined accounts past Day 180 under DPDP Act 2023 Sec 8(7)
        await asyncio.sleep(120)
        while True:
            try:
                from db.session import AsyncSessionLocal
                from services.account_retention_service import purge_expired_quarantined_accounts
                async with AsyncSessionLocal() as session:
                    purged = await purge_expired_quarantined_accounts(session)
                    if purged > 0:
                        app_logger.info(f"Day 181 Statutory Smart Anonymization: purged PII from {purged} accounts.")
            except asyncio.CancelledError:
                break
            except Exception as e:
                app_logger.debug(f"Day 181 Retention worker pass: {e}")
            await asyncio.sleep(86400)

    asyncio.create_task(periodic_worker())
    asyncio.create_task(periodic_ai_reconciler())
    asyncio.create_task(periodic_retention_worker())


@app.on_event("shutdown")
async def shutdown_http_pool():
    from core.http_client import close_http_client
    await close_http_client()



api_router = FastAPI()

@api_router.exception_handler(FastAPIHTTPException)
@api_router.exception_handler(StarletteHTTPException)
async def api_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if isinstance(exc.detail, dict) and "success" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    import uuid
    from datetime import datetime
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "data": None,
            "meta": {
                "request_id": str(uuid.uuid4()),
                "timestamp": datetime.utcnow().isoformat()
            },
            "error": {
                "code": "HTTP_ERROR",
                "message": str(exc.detail),
                "details": {}
            }
        }
    )

@api_router.exception_handler(RequestValidationError)
async def api_validation_exception_handler(request: Request, exc: RequestValidationError):
    import uuid
    from datetime import datetime
    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "data": None,
            "meta": {
                "request_id": str(uuid.uuid4()),
                "timestamp": datetime.utcnow().isoformat()
            },
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Invalid request payload",
                "details": {"errors": exc.errors()}
            }
        }
    )

@api_router.exception_handler(Exception)
async def api_generic_exception_handler(request: Request, exc: Exception):
    import uuid
    from datetime import datetime
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "data": None,
            "meta": {
                "request_id": str(uuid.uuid4()),
                "timestamp": datetime.utcnow().isoformat()
            },
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": str(exc),
                "details": {}
            }
        }
    )


@api_router.get("/meta")
def get_meta():
    from services.ai_client import get_effective_ai_service_url
    return {
        "version": "1.0.0",
        "ai_service_url": get_effective_ai_service_url(),
        "ai_mode": settings.AI_MODE,
        "mock_mode": settings.MOCK_MODE,
        "features": [
            "crop-health", "yield-prediction", "risk-score",
            "soil-ocr", "advisory", "blockchain-verification",
            "weather", "insurance", "claims"
        ],
        "model_versions": {
            "yield": "yield-v1.0.0",
            "risk": "risk-v1.0.0",
            "crop_health": "effnet-crop-v1",
            "damage": "effnet-damage-v1",
            "soil_ocr": "easyocr-v1.0",
            "advisory": "advisory-rules-v1.0"
        }
    }


# All farm-scoped routes (including AI proxy, weather, soil) live inside farms.py
api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
api_router.include_router(farms.router, prefix="/farms", tags=["farms"])
api_router.include_router(notifications.router, prefix="/notifications", tags=["notifications"])
api_router.include_router(weather.router, prefix="/weather", tags=["weather"])
api_router.include_router(satellite.router, prefix="/satellite", tags=["satellite"])
api_router.include_router(admin.router, prefix="/admin", tags=["admin"])
api_router.include_router(files.router, prefix="/files", tags=["files"])
api_router.include_router(mandi.router, prefix="/mandi", tags=["mandi"])

app.mount(settings.API_V1_STR, api_router)
