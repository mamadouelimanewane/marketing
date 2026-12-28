"""Vercel entry point for the private Torodo workspace."""

import os
import re

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from marketing.app import create_app
from marketing.demo_guest import create_guest
from marketing.turso_storage import TursoStorage


def vercel_app():
    url = os.environ.get("TURSO_DATABASE_URL")
    token = os.environ.get("TURSO_AUTH_TOKEN")
    csrf = os.environ.get("MARKETING_CSRF_SECRET", "")
    hosts = tuple(
        value for name in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL")
        if (value := os.environ.get(name)) and re.fullmatch(r"[a-zA-Z0-9.-]+", value)
    )
    service = os.environ.get("MARKETING_VERCEL_ROLE", "admin")
    if url and token and hosts:
        if service == "guest":
            return create_guest(store=TursoStorage(url, token), allowed_hosts=hosts, base_url=f"https://{hosts[0]}")
        if service == "admin" and len(csrf) >= 32:
            return create_app(store=TursoStorage(url, token), allowed_hosts=hosts, csrf_secret=csrf)

    unconfigured = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @unconfigured.get("/{path:path}")
    def unavailable():
        return PlainTextResponse("L’espace Torodo attend sa configuration de stockage.", status_code=503,
                                 headers={"Cache-Control": "no-store"})

    return unconfigured


app = vercel_app()
