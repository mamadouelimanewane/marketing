"""Service invité de démonstration. N’expose aucune route d’administration."""

import hmac
import json
import os
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .demo_routes import guest_origin
from .demo_storage import DemoProblem, DemoStorage
from .storage import Storage


HERE = Path(__file__).resolve().parent
COOKIE = "marketing_demo"
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
}


def session_proof(session):
    return hmac.digest(session.encode("ascii"), b"marketing-demo-step", "sha256").hex()


def create_guest(database: Path | None = None, *, store=None, allowed_hosts=None, base_url=None):
    storage = store or Storage(database or Path(os.environ.get("MARKETING_DB", HERE.parent / "data" / "marketing.db")))
    demos = DemoStorage(storage)
    _, host, secure, _ = guest_origin(base_url)
    template = Jinja2Templates(directory=str(HERE / "templates"))
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or (host, "127.0.0.1", "localhost"))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def show(request, name, context=None, status=200):
        return template.TemplateResponse(request=request, name=name, context=context or {},
                                         status_code=status, headers=HEADERS)

    def blocked(request):
        return show(request, "guest_open.html", {"error": "Ce lien est expiré, révoqué ou invalide."}, 404)

    @app.get("/")
    @app.get("/open")
    def index(request: Request):
        return show(request, "guest_open.html")

    @app.post("/open")
    def redeem(request: Request, token: str = Form()):
        result = demos.redeem(token.strip())
        if result is None:
            return blocked(request)
        public_id, session, duration = result
        path = f"/spaces/{public_id}"
        response = RedirectResponse(path, status_code=303, headers=HEADERS)
        response.set_cookie(COOKIE, session, max_age=duration, httponly=True, secure=secure, samesite="lax", path=path)
        return response

    @app.get("/spaces/{public_id}")
    def visit(request: Request, public_id: str):
        session = request.cookies.get(COOKIE, "")
        space = demos.visit(public_id, session)
        if space is None:
            return blocked(request)
        return show(request, "guest_space.html", {
            "space": space, "scenario": json.loads(space["fixture"]), "public_id": public_id,
            "steps": (space["step_one"], space["step_two"], space["step_three"]), "proof": session_proof(session),
        })

    @app.post("/spaces/{public_id}/steps/{step}")
    def complete(request: Request, public_id: str, step: int, proof: str = Form()):
        session = request.cookies.get(COOKIE, "")
        if (not session.isascii() or not proof.isascii() or not session
                or not hmac.compare_digest(proof, session_proof(session)) or step not in {1, 2, 3}):
            return blocked(request)
        try:
            if not demos.finish_step(public_id, session, step):
                return blocked(request)
        except DemoProblem as error:
            return show(request, "guest_open.html", {"error": str(error)}, 409)
        return RedirectResponse(f"/spaces/{public_id}", status_code=303, headers=HEADERS)

    return app


app = create_guest()
