"""
Entry point.

  /app             the mini app (opened from Telegram)
  /api/app/*       the mini app's API          /media/*   signed file links
  /api/bot/webhook Telegram updates            /health    for Docker
  /api/tiktok/callback  TikTok API sign-in
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse

from . import api, bot, channel_checks, core, db as dbmod, edits, jobs, montage, pipeline, tg, updates
from .config import settings as env

WEB = Path(__file__).resolve().parent.parent / "web"
VERSION = updates.version()

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "httpcore"):            # their INFO lines carry the bot token
    logging.getLogger(noisy).setLevel(logging.WARNING)


def seed(db) -> None:
    from . import profiles
    from .models import Preset
    first = profiles.ensure_default(db)
    if db.query(Preset).count() == 0:
        db.add(Preset(name="Основной", settings=montage.merged({}), profile_id=first.id))
        db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if dbmod.engine is None:
        dbmod.init_engine()
    dbmod.create_all()
    db = dbmod.SessionLocal()
    try:
        seed(db)
        pipeline.recover(db)
        channel_checks.recover(db)
        edits.recover(db)
        for problem in env.problems():
            core.log.warning("CONFIG: %s", problem)
        if env.tunnel_metrics_url:
            tg.follow_tunnel(db)
        elif env.bot_setup and env.bot_token and env.https and not env.no_jobs:
            for line in tg.setup(db):
                core.log.info("bot %s", line)
    finally:
        db.close()
    tasks = [] if env.no_jobs else jobs.start()
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(title="ClipFlow", version=VERSION, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None,
              telemetry={"logs": False})  # ClipFlow already logs through Python logging.
app.include_router(api.router)
app.include_router(bot.router)


class BodyLimit:
    """Request bodies: big only where files are uploaded."""

    def __init__(self, app, small: int, big: int):
        self.app, self.small, self.big = app, small, big

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        limit = self.big if path.endswith("/upload") or path == "/api/app/assets" else self.small
        length = dict(scope.get("headers") or []).get(b"content-length", b"")
        if length.isdigit() and int(length) > limit:
            await PlainTextResponse("request too large", status_code=413)(scope, receive, send)
            return
        seen = 0

        async def limited():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > limit:
                    raise HTTPException(413, "request too large")
            return message

        await self.app(scope, limited, send)


app.add_middleware(BodyLimit, small=8 * 1024 * 1024, big=(api.MAX_UPLOAD_MB + 10) * 1024 * 1024)

APP_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; "
           "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
           "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; media-src 'self' blob:; "
           "connect-src 'self'; frame-ancestors https://web.telegram.org https://*.telegram.org; "
           "base-uri 'none'; form-action 'none'")


@app.get("/app")
def mini_app():
    return FileResponse(WEB / "app.html", media_type="text/html",
                        headers={"Content-Security-Policy": APP_CSP, "Cache-Control": "no-cache",
                                 "X-Content-Type-Options": "nosniff"})


@app.get("/")
def root():
    return RedirectResponse("/app")


@app.get("/health")
def health():
    return {"ok": True, "version": VERSION}
