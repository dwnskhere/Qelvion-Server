"""Admin account and general options, kept in the tracking database."""
from app import config
from app.core import crypto
from app.core.database import db


class Settings:
    username = "admin"
    password_hash = ""
    base_url = ""

    async def load(self) -> None:
        doc = await db.tracking["settings"].find_one({"_id": "app"}) or {}
        self.username = doc.get("username") or config.ADMIN_USERNAME
        self.password_hash = doc.get("password_hash", "")
        self.base_url = doc.get("base_url") or config.BASE_URL
        if not self.password_hash:
            if len(config.ADMIN_PASSWORD) < 8:
                raise RuntimeError("Set ADMIN_PASSWORD (8 or more characters) for the first start")
            await self.save(username=self.username, password_hash=crypto.hash_password(config.ADMIN_PASSWORD))

    async def save(self, **values) -> None:
        await db.tracking["settings"].update_one({"_id": "app"}, {"$set": values}, upsert=True)
        for key, value in values.items():
            setattr(self, key, value)


settings = Settings()
