import os

from dotenv import load_dotenv

load_dotenv("config.env")


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip().strip('"')


API_ID = int(_env("API_ID", "0") or 0)
API_HASH = _env("API_HASH")
BOT_TOKEN = _env("BOT_TOKEN")
DATABASE = [u.strip() for u in _env("DATABASE").split(",") if u.strip()]
DB_NAME = _env("DB_NAME", "qelvion")
SECRET_KEY = _env("SECRET_KEY")
ADMIN_USERNAME = _env("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")
BASE_URL = _env("BASE_URL").rstrip("/")
PORT = int(_env("PORT", "8000"))


def problems() -> list:
    out = [f"{n} is missing" for n, v in (("API_ID", API_ID), ("API_HASH", API_HASH), ("BOT_TOKEN", BOT_TOKEN)) if not v]
    if len(DATABASE) < 2:
        out.append("DATABASE needs at least two comma-separated addresses: tracking, storage")
    if len(SECRET_KEY) < 16:
        out.append("SECRET_KEY must be at least 16 characters")
    return out
