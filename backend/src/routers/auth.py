"""Browser sign-in and session HTTP adapters."""

from __future__ import annotations

import json
from typing import Any

from auth_service import (
    AUTH_BYPASS_LOCAL,
    CLERK_JWT_TEMPLATE,
    CLERK_PUBLISHABLE_KEY,
    CLERK_SIGN_IN_URL,
    authenticate_clerk_session,
    clear_session,
    create_session,
    require_auth,
)
from config import get_settings
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.datastructures import URL

router = APIRouter()
templates = Jinja2Templates(directory=str(get_settings().templates_dir))


@router.get("/login")
def login_page(request: Request) -> RedirectResponse:
    """Redirect to the upload page or Clerk sign-in."""
    return RedirectResponse(url="/upload" if AUTH_BYPASS_LOCAL else "/auth/login")


@router.get("/")
def root(request: Request) -> Response:
    """Render the public application landing page."""
    return templates.TemplateResponse(request, "home.html", {"request": request})


@router.get("/auth/login")
def login(request: Request) -> RedirectResponse:
    """Redirect the browser to Clerk's hosted sign-in page."""
    if AUTH_BYPASS_LOCAL:
        return RedirectResponse(url="/upload")
    if not CLERK_SIGN_IN_URL:
        raise HTTPException(500, "CLERK_SIGN_IN_URL is not configured")
    callback_url = str(request.url_for("auth_callback").replace(scheme="https"))
    return RedirectResponse(
        url=str(URL(CLERK_SIGN_IN_URL).include_query_params(redirect_url=callback_url))
    )


@router.get("/auth/callback")
def auth_callback() -> Response:
    """Exchange the Clerk browser session for a verified local session."""
    if AUTH_BYPASS_LOCAL:
        return RedirectResponse(url="/upload")
    if not CLERK_PUBLISHABLE_KEY:
        raise HTTPException(500, "CLERK_PUBLISHABLE_KEY is not configured")
    jwt_template = json.dumps(CLERK_JWT_TEMPLATE)
    publishable_key = json.dumps(CLERK_PUBLISHABLE_KEY)
    return HTMLResponse(
        f"""<!doctype html><title>Signing in</title><p>Signing you in...</p>
<script>
async function startClerkSession() {{
  try {{
    await Clerk.load();
    const token = await Clerk.session?.getToken({{template: {jwt_template}}});
    if (!token) throw new Error("No active Clerk session");
    const response = await fetch("/auth/session", {{
      method: "POST", credentials: "same-origin",
      headers: {{"Authorization": "Bearer " + token}}
    }});
    if (!response.ok) throw new Error("Sign-in was not authorized");
    window.location.replace("/upload");
  }} catch (error) {{ document.body.textContent = error.message || "Sign-in failed"; }}
}}
</script>
<script async crossorigin="anonymous" onload="startClerkSession()"
 src="https://cdn.jsdelivr.net/npm/@clerk/clerk-js@5/dist/clerk.browser.js"
 data-clerk-publishable-key={publishable_key}></script>"""
    )


@router.post("/auth/session")
def create_authenticated_session(request: Request) -> dict[str, str]:
    """Verify a Clerk bearer token and establish the local session."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Bearer Clerk session token required")
    user = authenticate_clerk_session(token)
    create_session(request, user.id)
    return {"status": "ok"}


@router.post("/auth/logout")
def logout(request: Request) -> RedirectResponse:
    """Clear the session and return to the login page."""
    clear_session(request)
    return RedirectResponse(url="/login", status_code=303)


@router.get("/auth/me")
def me(user: Any = Depends(require_auth)) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
        "platform_role": user.platform_role.value,
    }
