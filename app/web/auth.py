import time

from fastapi import HTTPException, Request

_failures: dict = {}


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return forwarded or (request.client.host if request.client else "")


def too_many(ip: str) -> bool:
    _failures[ip] = [t for t in _failures.get(ip, []) if t > time.time() - 600]
    return len(_failures[ip]) >= 20


def failed(ip: str) -> None:
    if len(_failures) > 1000:
        _failures.clear()
    _failures.setdefault(ip, []).append(time.time())


def require_auth(request: Request) -> bool:
    from app.core.settings import settings

    #----- The stored hash is part of the session, so a password change ends other sessions
    if request.session.get("admin") == settings.password_hash[-16:]:
        return True
    if "/api/" in request.url.path:
        raise HTTPException(401, "Sign in again")
    raise HTTPException(303, headers={"Location": "/login"})
