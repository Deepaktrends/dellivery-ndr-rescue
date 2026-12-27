"""API liveness/readiness and fail-closed evaluator router gating.

No automatic table creation or migration runs at startup.
"""
import os

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.database import check_database


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {'true', '1', 'yes', 'on'}:
        return True
    if normalized in {'false', '0', 'no', 'off'}:
        return False
    raise ValueError(f'{name} must be a boolean')


def create_app(eval_router: APIRouter | None = None) -> FastAPI:
    app = FastAPI(
        title='Dellivery NDR Rescue',
        description='AI-powered delivery recovery system',
        version='1.0.0',
    )
    origins = [item.strip() for item in os.getenv(
        'CORS_ORIGINS', 'http://localhost:5173,http://127.0.0.1:5173'
    ).split(',') if item.strip()]
    if '*' in origins:
        raise ValueError('Wildcard CORS origins are not permitted with credentials')
    app.add_middleware(
        CORSMiddleware, allow_origins=origins, allow_credentials=True,
        allow_methods=['*'], allow_headers=['*'],
    )

    @app.get('/')
    def home():
        return {'message': 'Dellivery NDR Rescue API is running!'}

    @app.get('/health')
    def health():
        return {'status': 'healthy', 'service': 'dellivery-backend'}

    @app.get('/ready')
    def readiness():
        try:
            if check_database() == 1:
                return {'status': 'ready', 'database': 'connected'}
        except Exception:
            # No database URL, credentials, SQL or exception text in responses.
            pass
        return JSONResponse(status_code=503, content={'status': 'not_ready', 'database': 'unavailable'})

    from backend.ops_routes import router as ops_router
    from backend.chat_routes import router as chat_router

    app.include_router(ops_router)
    app.include_router(chat_router)

    if _env_bool('ENABLE_EVAL_HOOKS'):
        if eval_router is None:
            try:
                from backend.eval_routes import router as eval_router
            except ModuleNotFoundError as exc:
                if exc.name != 'backend.eval_routes':
                    raise
                raise RuntimeError(
                    'ENABLE_EVAL_HOOKS is enabled, but backend.eval_routes is not implemented'
                ) from None

        app.include_router(eval_router)

    return app


app = create_app()
