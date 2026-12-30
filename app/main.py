from fastapi import FastAPI, status
from fastapi.responses import JSONResponse

from app.config import settings
from app.db.session import check_db_connection

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Multi-tenant AI receptionist and conflict-free scheduling engine.",
)


@app.get("/health", tags=["system"])
async def health_check() -> JSONResponse:
    try:
        db_ok = await check_db_connection()
    except Exception as exc:  # noqa: BLE001 - health check returns 503 on any failure
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "degraded",
                "app": settings.app_name,
                "version": settings.app_version,
                "database": "disconnected",
                "detail": str(exc),
            },
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "status": "ok",
            "app": settings.app_name,
            "version": settings.app_version,
            "database": "connected" if db_ok else "unreachable",
        },
    )
