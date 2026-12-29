from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.sessions import SessionMiddleware

from app import config
from app.core.database import StorageFull, StorageOffline
from app.music import routes, subsonic
from app.web import admin


def create_app() -> FastAPI:
    app = FastAPI(title="Qelvion", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax",
                       https_only=config.BASE_URL.startswith("https://"), max_age=14 * 86400)

    @app.exception_handler(StorageFull)
    @app.exception_handler(StorageOffline)
    async def storage_error(request: Request, exc: Exception):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    for router in (admin.public, admin.api, routes.router, subsonic.router):
        app.include_router(router)
    return app
