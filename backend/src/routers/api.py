"""JSON API routes for the auditable data-transformation platform.

This module exposes HTTP endpoints for:
- Client and ingestion-batch management
- Raw file upload and registration
- File parsing, profiling, and evidence extraction
- Vector evidence search
- LLM-assisted mapping proposal and human approval
- Artifact generation and Polars pipeline execution
- Audit log and lineage queries

Every significant step is exposed as an endpoint so a human reviewer can
inspect and approve before moving to the next stage:
    1. Is it mapped correctly?
       -> /mapping-specs/{id}/propose + /approve
    2. Does the code make sense?
       -> /mapping-specs/{id}/generate + /output-folder/.../pipeline.py
    3. Do the results match?
       -> /mapping-specs/{id}/execute + /output-folder/.../results.csv
"""

# ruff: noqa: E402
# Load environment variables before any module-level env reads.
from __future__ import annotations

from dotenv import load_dotenv

load_dotenv()

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from access_control import require_execution_run_access, require_mapping_spec_access
from adaptive_pipeline import (
    CandidateSupersededError,
    WorkerUnavailableError,
    approve_candidate,
    execute_candidate,
    get_candidates,
    prepare_candidate,
    reconcile_candidate,
)
from auth_service import (
    AUTH_BYPASS_LOCAL,
    CLERK_JWT_TEMPLATE,
    CLERK_PUBLISHABLE_KEY,
    CLERK_SIGN_IN_URL,
    authenticate_clerk_session,
    clear_session,
    create_session,
    require_admin,
    require_auth,
    require_client_membership,
)
from config import get_settings
from db_ops import (
    approve_business_rule,
    create_business_rule,
    create_mapping_spec,
    create_raw_file,
    get_mapping_spec,
    get_raw_file_by_id,
    get_session,
    get_spreadsheet_profile,
    ingest_client_folder,
    list_raw_files_by_batch,
    search_evidence_by_text,
    write_audit_log,
)
from dependencies import get_artifact_store, get_object_store
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.templating import Jinja2Templates
from file_ops import (
    compute_sha256,
    detect_file_type,
    store_raw_upload,
)
from models import TargetSchema
from pipeline_diagnostics import PipelineExecutionError
from pydantic import ValidationError
from repositories.clients import (
    create_client,
    create_ingestion_batch,
    get_client_by_id,
    get_ingestion_batch,
)
from repositories.mappings import require_editable
from sqlalchemy import desc
from starlette.datastructures import URL
from workflow import (
    approve_mapping,
    approve_result,
    create_mapping_revision,
    generate_artifacts,
    get_generated_artifact_filename,
    get_mapping_review,
    get_result_review,
    propose_mapping,
    reject_mapping,
    reject_result,
    rerun_mapping_with_feedback,
    save_mapping_feedback,
)

app = APIRouter()
templates = Jinja2Templates(directory=str(get_settings().templates_dir))


@app.get("/health")
def health() -> dict[str, str]:
    """Return the liveness status used by local and Cloud Run probes."""
    return {"status": "ok"}


@app.get("/capabilities")
def capabilities() -> dict[str, bool]:
    """Advertise whether code review must precede pipeline publication."""
    return {"candidate_review": bool(get_settings().candidate_worker_url)}


def require_client_id_access(
    client_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> None:
    """Authorize access to a client addressed by its UUID."""
    if AUTH_BYPASS_LOCAL:
        return
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(404, "Client not found")
        require_client_membership(session, user, client.id)


def require_raw_file_access(
    raw_file_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> None:
    """Authorize access through the raw file's owning client."""
    if AUTH_BYPASS_LOCAL:
        return
    with get_session() as session:
        raw_file = get_raw_file_by_id(session, raw_file_id)
        if raw_file is None:
            raise HTTPException(404, "Raw file not found")
        require_client_membership(session, user, raw_file.client_id)


def require_business_rule_access(
    rule_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> None:
    """Authorize access through a business rule's owning client."""
    if AUTH_BYPASS_LOCAL:
        return
    from models import BusinessRule

    with get_session() as session:
        rule = session.get(BusinessRule, rule_id)
        if rule is None:
            raise HTTPException(404, "Business rule not found")
        require_client_membership(session, user, rule.client_id)


def require_staging_column_access(
    staging_column_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> None:
    """Authorize lineage through staging column, table, and execution run."""
    if AUTH_BYPASS_LOCAL:
        return
    from models import ExecutionRun, StagingColumn, StagingTable

    with get_session() as session:
        column = session.get(StagingColumn, staging_column_id)
        if column is None:
            raise HTTPException(404, "Staging column not found")
        table = session.get(StagingTable, column.staging_table_id)
        if table is None:
            raise HTTPException(404, "Staging table not found")
        run = session.get(ExecutionRun, table.execution_run_id)
        if run is None:
            raise HTTPException(404, "Execution run not found")
        require_client_membership(session, user, run.client_id)


def require_output_folder_access(
    folder_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> None:
    """Authorize an output folder through its mapping-spec identifier."""
    require_mapping_spec_access(folder_id, user)


@app.get("/login")
def login_page(request: Request) -> RedirectResponse:
    """Redirect to the upload page or Clerk sign-in."""
    if AUTH_BYPASS_LOCAL:
        return RedirectResponse(url="/upload")
    return RedirectResponse(url="/auth/login")


# ---------------------------------------------------------------------------
# Root redirect
# ---------------------------------------------------------------------------


@app.get("/")
def root(request: Request) -> Response:
    """Render a static, single-document landing page with workflow entry points."""
    return templates.TemplateResponse(
        request,
        "home.html",
        {"request": request},
    )


# ---------------------------------------------------------------------------
# Clerk authentication routes
# ---------------------------------------------------------------------------


@app.get("/auth/login")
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


@app.get("/auth/callback")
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


@app.post("/auth/session")
def create_authenticated_session(request: Request) -> dict[str, str]:
    """Verify a Clerk bearer token and establish the local session."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Bearer Clerk session token required")
    user = authenticate_clerk_session(token)
    create_session(request, user.id)
    return {"status": "ok"}


@app.post("/auth/logout")
def logout(request: Request) -> RedirectResponse:
    """Clear the session and return to the login page."""
    clear_session(request)
    response = RedirectResponse(url="/login", status_code=303)
    return response


@app.get("/auth/me")
def me(user: Any = Depends(require_auth)) -> dict[str, Any]:
    """Return the currently authenticated user."""
    return {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
        "platform_role": user.platform_role.value,
    }


@app.get("/admin/users")
def list_users(
    user: Any = Depends(require_admin),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List provisioned platform users (admin only)."""
    from models import User
    from sqlmodel import select

    with get_session() as session:
        statement = select(User).order_by(User.email).limit(limit)
        users = session.exec(statement).all()
        return [
            {
                "id": str(u.id),
                "email": u.email,
                "name": u.name,
                "platform_role": u.platform_role.value,
                "last_login_at": (
                    u.last_login_at.isoformat() if u.last_login_at else None
                ),
            }
            for u in users
        ]


@app.post("/admin/users/{user_id}/role")
def set_user_role(
    user_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_admin),
) -> dict[str, Any]:
    """Update a provisioned user's platform role (admin only)."""
    from models import PlatformRole, User

    try:
        role = PlatformRole(payload["platform_role"])
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, "Invalid role") from exc
    with get_session() as session:
        updated = session.get(User, user_id)
        if updated is None:
            raise HTTPException(404, "User not found")
        updated.platform_role = role
        updated.session_version += 1
        session.add(updated)
        session.commit()
        session.refresh(updated)
    return {
        "id": str(updated.id),
        "email": updated.email,
        "name": updated.name,
        "platform_role": updated.platform_role.value,
    }


@app.get("/admin/organizations/{organization_id}/members")
def list_organization_members(
    organization_id: uuid.UUID,
    user: Any = Depends(require_admin),
) -> list[dict[str, Any]]:
    """List active and revoked memberships for one organization."""
    from models import Organization, OrganizationMembership, User
    from sqlmodel import select

    with get_session() as session:
        if session.get(Organization, organization_id) is None:
            raise HTTPException(404, "Organization not found")
        rows = session.exec(
            select(OrganizationMembership, User)
            .join(User, cast(Any, User.id) == OrganizationMembership.user_id)
            .where(OrganizationMembership.organization_id == organization_id)
            .order_by(User.email)
        ).all()
        return [
            {
                "user_id": str(member_user.id),
                "email": member_user.email,
                "role": member.role.value,
                "revoked_at": member.revoked_at.isoformat()
                if member.revoked_at
                else None,
            }
            for member, member_user in rows
        ]


@app.post("/admin/organizations/{organization_id}/members")
def set_organization_member(
    organization_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_admin),
) -> dict[str, str]:
    """Create, restore, or change a member's organization role."""
    from models import Organization, OrganizationMembership, OrganizationRole, User
    from sqlmodel import select

    try:
        user_id = uuid.UUID(payload["user_id"])
        role = OrganizationRole(payload.get("role", "member"))
        if role != OrganizationRole.MEMBER:
            raise ValueError("Organization membership does not grant an admin role")
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, "user_id and a valid role are required") from exc
    with get_session() as session:
        if session.get(Organization, organization_id) is None:
            raise HTTPException(404, "Organization not found")
        member_user = session.get(User, user_id)
        if member_user is None:
            raise HTTPException(404, "User not found")
        membership = session.exec(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_id == user_id,
            )
        ).first()
        if membership is None:
            membership = OrganizationMembership(
                organization_id=organization_id, user_id=user_id, role=role
            )
        else:
            membership.role = role
            membership.revoked_at = None
            member_user.session_version += 1
            session.add(member_user)
        session.add(membership)
        session.commit()
        return {"user_id": str(user_id), "role": role.value}


@app.post("/admin/organizations/{organization_id}/members/{user_id}/revoke")
def revoke_organization_member(
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    user: Any = Depends(require_admin),
) -> dict[str, str]:
    """Revoke organization access and invalidate the user's active sessions."""
    from models import OrganizationMembership, User
    from sqlmodel import select

    with get_session() as session:
        membership = session.exec(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_id == user_id,
                cast(Any, OrganizationMembership.revoked_at).is_(None),
            )
        ).first()
        if membership is None:
            raise HTTPException(404, "Active organization membership not found")
        member_user = session.get(User, user_id)
        if member_user is None:
            raise HTTPException(404, "User not found")
        membership.revoked_at = datetime.now(UTC).replace(tzinfo=None)
        member_user.session_version += 1
        session.add(membership)
        session.add(member_user)
        session.commit()
    return {"user_id": str(user_id), "status": "revoked"}


@app.get("/admin/invitations")
def list_invitations(
    status: str | None = Query(default=None, pattern="^(pending|accepted|revoked)$"),
    limit: int = Query(100, ge=1, le=500),
    user: Any = Depends(require_admin),
) -> list[dict[str, Any]]:
    """List beta invitations, optionally filtered by lifecycle status."""
    from models import BetaInvitation
    from sqlmodel import select

    with get_session() as session:
        statement = select(BetaInvitation).order_by(
            desc(BetaInvitation.created_at)  # type: ignore[arg-type]
        )
        if status:
            statement = statement.where(BetaInvitation.status == status)
        invitations = session.exec(statement.limit(limit)).all()
    return [
        {
            "id": str(invitation.id),
            "email": invitation.email,
            "organization_id": str(invitation.organization_id),
            "role": invitation.role.value,
            "status": invitation.status,
            "created_at": invitation.created_at.isoformat(),
            "updated_at": invitation.updated_at.isoformat(),
        }
        for invitation in invitations
    ]


@app.post("/admin/invitations")
def create_invitation(
    payload: dict[str, Any],
    user: Any = Depends(require_admin),
) -> dict[str, Any]:
    """Create or update a pending organization invitation for a Clerk email."""
    from models import BetaInvitation, OrganizationRole
    from sqlmodel import select

    email = payload.get("email")
    organization_id = payload.get("organization_id")
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(422, "email is required")
    try:
        organization_id = uuid.UUID(organization_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "organization_id is required") from exc
    role = OrganizationRole.MEMBER
    email = email.strip().lower()
    now = datetime.now(UTC).replace(tzinfo=None)

    with get_session() as session:
        from models import Organization

        if session.get(Organization, organization_id) is None:
            raise HTTPException(404, "Organization not found")
        invitation = session.exec(
            select(BetaInvitation).where(
                BetaInvitation.email == email,
                BetaInvitation.organization_id == organization_id,
                BetaInvitation.status == "pending",
            )
        ).first()
        if invitation is None:
            invitation = BetaInvitation(
                email=email, organization_id=organization_id, role=role
            )
        else:
            invitation.role = role
            invitation.updated_at = now
        session.add(invitation)
        session.commit()
        session.refresh(invitation)
        write_audit_log(
            session,
            "beta_invitation_created",
            "BetaInvitation",
            invitation.id,
            user.id,
            user.email,
            {
                "email": email,
                "organization_id": str(organization_id),
                "role": role.value,
            },
        )
        session.refresh(invitation)
        result = {
            "id": str(invitation.id),
            "email": invitation.email,
            "organization_id": str(invitation.organization_id),
            "role": invitation.role.value,
            "status": invitation.status,
        }
    return result


@app.post("/admin/invitations/{invitation_id}/revoke")
def revoke_invitation(
    invitation_id: uuid.UUID,
    user: Any = Depends(require_admin),
) -> dict[str, str]:
    """Revoke a pending invitation before it can provision an account."""
    from models import BetaInvitation

    with get_session() as session:
        invitation = session.get(BetaInvitation, invitation_id)
        if invitation is None:
            raise HTTPException(404, "Invitation not found")
        if invitation.status == "pending":
            invitation.status = "revoked"
            invitation.updated_at = datetime.now(UTC).replace(tzinfo=None)
            session.add(invitation)
            session.commit()
        write_audit_log(
            session,
            "beta_invitation_revoked",
            "BetaInvitation",
            invitation.id,
            user.id,
            user.email,
            {"email": invitation.email},
        )
        status = invitation.status
    return {"id": str(invitation_id), "status": status}


# ---------------------------------------------------------------------------
# Client and ingestion batch endpoints
# ---------------------------------------------------------------------------


@app.post("/clients")
def create_client_endpoint(
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Register a new retrieval client inside an organization."""
    organization_id = payload.get("organization_id")
    try:
        organization_id = uuid.UUID(organization_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "organization_id is required") from exc
    with get_session() as session:
        from models import OrganizationMembership
        from sqlmodel import select

        membership = session.exec(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_id == user.id,
                cast(Any, OrganizationMembership.revoked_at).is_(None),
            )
        ).first()
        if not AUTH_BYPASS_LOCAL and membership is None:
            raise HTTPException(403, "Organization membership required")
        client = create_client(
            session,
            name=payload["name"],
            organization_id=organization_id,
            metadata=payload.get("metadata", {}),
        )
        write_audit_log(
            session,
            "client_created",
            "Client",
            client.id,
            user.id,
            user.email,
            payload,
        )
        return {
            "id": str(client.id),
            "name": client.name,
            "created_at": client.created_at.isoformat(),
        }


@app.get("/clients")
def list_clients_endpoint(
    user: Any = Depends(require_auth),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List all clients."""
    from models import Client, OrganizationMembership
    from sqlmodel import select

    with get_session() as session:
        statement = select(Client).order_by(cast(Any, Client.created_at).desc())
        if not AUTH_BYPASS_LOCAL:
            statement = statement.join(
                OrganizationMembership,
                cast(Any, OrganizationMembership.organization_id)
                == Client.organization_id,
            ).where(
                OrganizationMembership.user_id == user.id,
                cast(Any, OrganizationMembership.revoked_at).is_(None),
            )
        statement = statement.limit(limit)
        clients = session.exec(statement).all()
        return [
            {
                "id": str(c.id),
                "name": c.name,
                "created_at": c.created_at.isoformat(),
            }
            for c in clients
        ]


@app.get("/clients/{client_id}", dependencies=[Depends(require_client_id_access)])
def get_client(
    client_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Fetch a client by UUID."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        return {
            "id": str(client.id),
            "name": client.name,
            "metadata": client.meta,
            "created_at": client.created_at.isoformat(),
        }


@app.post(
    "/clients/{client_id}/batches",
    dependencies=[Depends(require_client_id_access)],
)
def create_ingestion_batch_endpoint(
    client_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Create a new ingestion batch for a client."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        batch = create_ingestion_batch(
            session,
            client_id=client.id,
            label=payload.get("label"),
            metadata=payload.get("metadata", {}),
        )
        session.commit()
        return {
            "id": str(batch.id),
            "client_id": str(batch.client_id),
            "label": batch.label,
            "created_at": batch.created_at.isoformat(),
        }


@app.get(
    "/clients/{client_id}/batches",
    dependencies=[Depends(require_client_id_access)],
)
def list_ingestion_batches_endpoint(
    client_id: uuid.UUID,
    user: Any = Depends(require_auth),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List ingestion batches for a client."""
    from models import IngestionBatch
    from sqlmodel import select

    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        statement = (
            select(IngestionBatch)
            .where(IngestionBatch.client_id == client.id)
            .order_by(cast(Any, IngestionBatch.created_at).desc())
            .limit(limit)
        )
        batches = session.exec(statement).all()
        return [
            {
                "id": str(b.id),
                "label": b.label,
                "created_at": b.created_at.isoformat(),
            }
            for b in batches
        ]


@app.get(
    "/clients/{client_id}/batches/{batch_id}",
    dependencies=[Depends(require_client_id_access)],
)
def get_ingestion_batch_endpoint(
    client_id: uuid.UUID,
    batch_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Fetch an ingestion batch and its files."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        batch = get_ingestion_batch(session, batch_id)
        if batch is None or batch.client_id != client.id:
            raise HTTPException(status_code=404, detail="Batch not found")
        raw_files = list_raw_files_by_batch(session, batch.id)
        return {
            "id": str(batch.id),
            "client_id": str(batch.client_id),
            "label": batch.label,
            "files": [
                {
                    "id": str(f.id),
                    "original_filename": f.original_filename,
                    "mime_type": f.mime_type,
                    "status": f.status.value,
                    "sha256": f.sha256,
                }
                for f in raw_files
            ],
        }


# ---------------------------------------------------------------------------
# Raw file endpoints
# ---------------------------------------------------------------------------


@app.post(
    "/clients/{client_id}/batches/{batch_id}/files",
    dependencies=[Depends(require_client_id_access)],
)
def upload_raw_file(
    client_id: uuid.UUID,
    batch_id: uuid.UUID,
    file: UploadFile = File(...),
    metadata: str = Form("{}"),
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Upload a raw file into immutable object storage and register metadata."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        batch = get_ingestion_batch(session, batch_id)
        if batch is None or batch.client_id != client.id:
            raise HTTPException(status_code=404, detail="Batch not found")

        settings = get_settings()
        existing_files = list_raw_files_by_batch(session, batch.id)
        if len(existing_files) >= settings.max_source_files:
            raise HTTPException(422, "Batch has reached the maximum source file count")
        max_upload_size = settings.max_upload_size_bytes
        contents = file.file.read(max_upload_size + 1)
        if len(contents) > max_upload_size:
            raise HTTPException(413, "Uploaded file exceeds the size limit")
        if (
            sum(raw_file.size_bytes for raw_file in existing_files) + len(contents)
            > settings.max_total_upload_size_bytes
        ):
            raise HTTPException(413, "Upload exceeds the batch total size limit")
        sha256 = compute_sha256(contents)
        mime_type = file.content_type or "application/octet-stream"
        file_type = detect_file_type(file.filename or "unknown", contents)
        if file_type == "csv":
            mime_type = "text/csv"
        elif file_type == "xlsx":
            mime_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )

        from models import Organization

        organization = session.get(Organization, client.organization_id)
        if organization is None:
            raise HTTPException(404, "Client organization not found")
        object_store = get_object_store()
        storage_key = store_raw_upload(
            object_store,
            organization.name,
            str(organization.id),
            client.name,
            str(client.id),
            file.filename or "unknown",
            contents,
        )

        raw_file = create_raw_file(
            session=session,
            client_id=client.id,
            ingestion_batch_id=batch.id,
            original_filename=file.filename or "unknown",
            storage_key=storage_key,
            sha256=sha256,
            size_bytes=len(contents),
            mime_type=mime_type,
            metadata=json.loads(metadata),
        )
        return {
            "id": str(raw_file.id),
            "original_filename": raw_file.original_filename,
            "sha256": raw_file.sha256,
            "status": raw_file.status.value,
            "uploaded_at": raw_file.uploaded_at.isoformat(),
        }


@app.get("/raw-files/{raw_file_id}", dependencies=[Depends(require_raw_file_access)])
def get_raw_file(
    raw_file_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Fetch a raw file registration record."""
    with get_session() as session:
        raw_file = get_raw_file_by_id(session, raw_file_id)
        if raw_file is None:
            raise HTTPException(status_code=404, detail="Raw file not found")
        return {
            "id": str(raw_file.id),
            "original_filename": raw_file.original_filename,
            "mime_type": raw_file.mime_type,
            "status": raw_file.status.value,
            "sha256": raw_file.sha256,
            "size_bytes": raw_file.size_bytes,
            "uploaded_at": raw_file.uploaded_at.isoformat(),
            "metadata": raw_file.meta,
        }


@app.post(
    "/raw-files/{raw_file_id}/parse",
    dependencies=[Depends(require_raw_file_access)],
)
def parse_raw_file(
    raw_file_id: uuid.UUID,
    byok_api_key: str | None = Header(default=None, alias="X-OpenAI-Api-Key"),
    byok_base_url: str | None = Header(default=None, alias="X-OpenAI-Base-Url"),
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Parse a raw file into structured facts, profiles, and evidence."""
    from byok import (
        get_organization_api_key,
        get_organization_provider_base_url,
        validate_provider_base_url,
    )
    from db_ops import parse_raw_file_with_status

    with get_session() as session:
        raw_file = get_raw_file_by_id(session, raw_file_id)
        if raw_file is None:
            raise HTTPException(status_code=404, detail="Raw file not found")
        if bool(byok_api_key) != bool(byok_base_url):
            raise HTTPException(
                422, "BYOK key and provider URL must be supplied together"
            )
        if byok_base_url:
            try:
                byok_base_url = validate_provider_base_url(byok_base_url)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        client = get_client_by_id(session, raw_file.client_id)
        if client is None or client.organization_id is None:
            raise HTTPException(404, "Client not found")
        api_key = byok_api_key or get_organization_api_key(
            session, client.organization_id
        )
        base_url = byok_base_url or get_organization_provider_base_url(
            session, client.organization_id
        )
        if not api_key or not base_url:
            raise HTTPException(422, "Organization provider credentials are required")

        object_store = get_object_store()
        file_bytes = object_store.get(raw_file.storage_key)
        file_type = detect_file_type(raw_file.original_filename, file_bytes)

        try:
            parse_raw_file_with_status(
                session,
                raw_file,
                file_bytes,
                file_type,
                api_key=api_key,
                base_url=base_url,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        profile = get_spreadsheet_profile(session, raw_file.id)
        return {
            "raw_file_id": str(raw_file.id),
            "status": raw_file.status.value,
            "profile": profile.profile_json if profile else None,
        }


@app.post(
    "/clients/{client_id}/ingest-folder",
    dependencies=[Depends(require_client_id_access)],
)
def ingest_client_folder_endpoint(
    client_id: uuid.UUID,
    folder_path: str = Form(
        ..., description="Absolute or relative path to the client folder."
    ),
    label: str | None = Form(None, description="Optional batch label."),
    byok_api_key: str | None = Header(default=None, alias="X-OpenAI-Api-Key"),
    byok_base_url: str | None = Header(default=None, alias="X-OpenAI-Base-Url"),
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Ingest a local client folder during local development only."""
    if get_settings().app_environment != "local":
        raise HTTPException(403, "Server-path ingestion is only available locally")
    from byok import (
        get_organization_api_key,
        get_organization_provider_base_url,
        validate_provider_base_url,
    )

    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        if bool(byok_api_key) != bool(byok_base_url):
            raise HTTPException(
                422, "BYOK key and provider URL must be supplied together"
            )
        if byok_base_url:
            try:
                byok_base_url = validate_provider_base_url(byok_base_url)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if client.organization_id is None:
            raise HTTPException(404, "Client not found")
        api_key = byok_api_key or get_organization_api_key(
            session, client.organization_id
        )
        base_url = byok_base_url or get_organization_provider_base_url(
            session, client.organization_id
        )
        if not api_key or not base_url:
            raise HTTPException(422, "Organization provider credentials are required")

        object_store = get_object_store()
        result = ingest_client_folder(
            session,
            client_id=client.id,
            folder_path=folder_path,
            object_store=object_store,
            label=label,
            api_key=api_key,
            base_url=base_url,
        )
        return {
            "client_id": str(result.client_id),
            "ingestion_batch_id": str(result.ingestion_batch_id),
            "raw_file_ids": [str(rid) for rid in result.raw_file_ids],
            "parsed_count": result.parsed_count,
            "failed_count": result.failed_count,
        }


@app.post(
    "/clients/{client_id}/target-schema",
    dependencies=[Depends(require_client_id_access)],
)
def upload_target_schema(
    client_id: uuid.UUID,
    schema_file: UploadFile = File(
        ..., description="JSON file describing the target schema."
    ),
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Upload and persist a target-schema JSON file for a client."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")

        max_upload_size = get_settings().max_upload_size_bytes
        content = schema_file.file.read(max_upload_size + 1)
        if len(content) > max_upload_size:
            raise HTTPException(413, "Schema file exceeds the size limit")
        schema = TargetSchema.model_validate_json(content)

        get_artifact_store().write_target_schema(str(client.id), schema)

        return {
            "client_id": str(client.id),
            "schema": schema.model_dump(mode="json"),
        }


@app.get(
    "/clients/{client_id}/target-schema",
    dependencies=[Depends(require_client_id_access)],
)
def get_target_schema(
    client_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Return the latest target schema for a client."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")

    try:
        return (
            get_artifact_store()
            .read_target_schema(str(client.id))
            .model_dump(mode="json")
        )
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="Target schema not found",
        ) from None


# ---------------------------------------------------------------------------
# Evidence and profiling endpoints
# ---------------------------------------------------------------------------


@app.get(
    "/raw-files/{raw_file_id}/profile",
    dependencies=[Depends(require_raw_file_access)],
)
def get_spreadsheet_profile_endpoint(
    raw_file_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Return the stored spreadsheet profile for a raw file."""
    with get_session() as session:
        raw_file = get_raw_file_by_id(session, raw_file_id)
        if raw_file is None:
            raise HTTPException(status_code=404, detail="Raw file not found")
        profile = get_spreadsheet_profile(session, raw_file_id)
        if profile is None:
            raise HTTPException(status_code=404, detail="Profile not found")
        return {
            "raw_file_id": str(raw_file_id),
            "profile": profile.profile_json,
        }


@app.get("/evidence/search")
def search_evidence_endpoint(
    query: str = Query(..., description="Plain-text query string."),
    client_id: uuid.UUID | None = Query(None, description="Optional client filter."),
    top_k: int = Query(5, ge=1, le=100),
    byok_api_key: str | None = Header(default=None, alias="X-OpenAI-Api-Key"),
    byok_base_url: str | None = Header(default=None, alias="X-OpenAI-Base-Url"),
    user: Any = Depends(require_auth),
) -> list[dict[str, Any]]:
    """Search extracted evidence by full text within an authorized client."""
    from byok import (
        get_organization_api_key,
        get_organization_provider_base_url,
        validate_provider_base_url,
    )

    if client_id is None:
        raise HTTPException(422, "client_id is required")
    if bool(byok_api_key) != bool(byok_base_url):
        raise HTTPException(422, "BYOK key and provider URL must be supplied together")
    if byok_base_url:
        try:
            byok_base_url = validate_provider_base_url(byok_base_url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        require_client_membership(session, user, client.id)
        if client.organization_id is None:
            raise HTTPException(404, "Client not found")
        api_key = byok_api_key or get_organization_api_key(
            session, client.organization_id
        )
        base_url = byok_base_url or get_organization_provider_base_url(
            session, client.organization_id
        )
        if not api_key or not base_url:
            raise HTTPException(422, "Organization provider credentials are required")
        items = search_evidence_by_text(
            session,
            query,
            client.id,
            top_k=top_k,
            api_key=api_key,
            base_url=base_url,
        )
        return [
            {
                "id": str(item.id),
                "raw_file_id": str(item.raw_file_id),
                "evidence_type": item.evidence_type,
                "content": item.content[:500],
                "page_ref": item.page_ref,
                "chunk_index": item.chunk_index,
            }
            for item in items
        ]


# ---------------------------------------------------------------------------
# Business rule endpoints
# ---------------------------------------------------------------------------


@app.post(
    "/clients/{client_id}/rules",
    dependencies=[Depends(require_client_id_access)],
)
def create_business_rule_endpoint(
    client_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Create a new business rule draft."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        rule = create_business_rule(
            session,
            client_id=client.id,
            rule_text=payload["rule_text"],
            evidence_ids=[uuid.UUID(x) for x in payload.get("evidence_ids", [])],
            metadata=payload.get("metadata", {}),
        )
        return {
            "id": str(rule.id),
            "rule_text": rule.rule_text,
            "status": rule.status.value,
            "created_at": rule.created_at.isoformat(),
        }


@app.post(
    "/rules/{rule_id}/approve",
    dependencies=[Depends(require_business_rule_access)],
)
def approve_business_rule_endpoint(
    rule_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Approve a business rule."""
    with get_session() as session:
        rule = approve_business_rule(session, rule_id, str(user.id))
        if rule is None:
            raise HTTPException(status_code=404, detail="Rule not found")
        return {
            "id": str(rule.id),
            "status": rule.status.value,
            "approved_by": rule.approved_by,
            "approved_at": rule.approved_at.isoformat() if rule.approved_at else None,
        }


@app.get(
    "/clients/{client_id}/rules",
    dependencies=[Depends(require_client_id_access)],
)
def list_business_rules_endpoint(
    client_id: uuid.UUID,
    user: Any = Depends(require_auth),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List business rules for a client."""
    from db_ops import list_business_rules

    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        rules = list_business_rules(session, client.id)
        return [
            {
                "id": str(r.id),
                "rule_text": r.rule_text,
                "status": r.status.value,
                "approved_by": r.approved_by,
                "created_at": r.created_at.isoformat(),
            }
            for r in rules[:limit]
        ]


# ---------------------------------------------------------------------------
# Mapping specification endpoints
# ---------------------------------------------------------------------------


@app.post(
    "/clients/{client_id}/mapping-specs",
    dependencies=[Depends(require_client_id_access)],
)
def create_mapping_spec_endpoint(
    client_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Create independent specs for one or more target schemas and shared sources."""
    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        if "target_schemas" in payload:
            if "target_schema" in payload:
                raise HTTPException(
                    422, "Supply target_schema or target_schemas, not both"
                )
            raw_schemas = payload["target_schemas"]
            if not isinstance(raw_schemas, list) or not 1 <= len(raw_schemas) <= 10:
                raise HTTPException(422, "Select between 1 and 10 target schemas")
        else:
            if "target_schema" not in payload:
                raise HTTPException(422, "A target schema is required")
            raw_schemas = [payload["target_schema"]]

        # Validate every schema and source before creating any draft.
        try:
            target_schemas = [TargetSchema.model_validate(raw) for raw in raw_schemas]
            raw_file_ids = [
                uuid.UUID(x) for x in payload.get("source_raw_file_ids", [])
            ]
        except (ValidationError, ValueError, TypeError) as exc:
            raise HTTPException(422, "Invalid target schema or source file ID") from exc
        for raw_file_id in raw_file_ids:
            raw_file = get_raw_file_by_id(session, raw_file_id)
            if raw_file is None or raw_file.client_id != client.id:
                raise HTTPException(422, "Source file does not belong to this client")

        drafts = []
        for target_schema in target_schemas:
            spec = create_mapping_spec(
                session,
                client_id=client.id,
                source_raw_file_ids=raw_file_ids,
                target_schema=target_schema,
                description=payload.get("description"),
            )
            drafts.append(
                {
                    "id": str(spec.id),
                    "client_id": str(spec.client_id),
                    "status": spec.status.value,
                    "target_schema": spec.target_schema_json,
                    "description": spec.description,
                }
            )
        return {"mapping_specs": drafts} if "target_schemas" in payload else drafts[0]


@app.get("/mapping-specs")
def list_mapping_specs_endpoint(
    user: Any = Depends(require_auth),
    client_id: uuid.UUID | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List mapping specs, optionally filtered by client or status."""
    from models import Client, MappingSpec, OrganizationMembership
    from sqlmodel import select

    with get_session() as session:
        statement = select(MappingSpec).order_by(
            cast(Any, MappingSpec.created_at).desc()
        )
        if client_id:
            client = get_client_by_id(session, client_id)
            if client is None:
                raise HTTPException(status_code=404, detail="Client not found")
            require_client_membership(session, user, client.id)
            statement = statement.where(MappingSpec.client_id == client.id)
        elif not AUTH_BYPASS_LOCAL:
            statement = (
                statement.join(Client, cast(Any, Client.id) == MappingSpec.client_id)
                .join(
                    OrganizationMembership,
                    cast(Any, OrganizationMembership.organization_id)
                    == Client.organization_id,
                )
                .where(
                    OrganizationMembership.user_id == user.id,
                    cast(Any, OrganizationMembership.revoked_at).is_(None),
                )
            )
        if status:
            statement = statement.where(MappingSpec.status == status)
        specs = session.exec(statement.limit(limit)).all()
        return [
            {
                "id": str(s.id),
                "client_id": str(s.client_id),
                "status": s.status.value,
                "description": s.description,
                "created_at": s.created_at.isoformat(),
            }
            for s in specs
        ]


@app.get(
    "/mapping-specs/{spec_id}",
    dependencies=[Depends(require_mapping_spec_access)],
)
def get_mapping_spec_endpoint(
    spec_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Fetch a mapping specification and its columns."""
    try:
        review = get_mapping_review(spec_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        **review,
        "target_schema": review["target_schema_json"],
    }


@app.post(
    "/mapping-specs/{spec_id}/propose",
    dependencies=[Depends(require_mapping_spec_access)],
)
def propose_mapping_spec_endpoint(
    spec_id: uuid.UUID,
    payload: dict[str, Any] | None = None,
    byok_api_key: str | None = Header(default=None, alias="X-OpenAI-Api-Key"),
    byok_base_url: str | None = Header(default=None, alias="X-OpenAI-Base-Url"),
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Ask the organization's provider to propose mappings for a draft specification.

    A caller may provide request-scoped OpenAI-compatible credentials using
    ``X-OpenAI-Api-Key`` and ``X-OpenAI-Base-Url``.
    """
    payload = payload or {}
    if "api_key" in payload or "base_url" in payload:
        raise HTTPException(
            422,
            "Use X-OpenAI-Api-Key and X-OpenAI-Base-Url for request-scoped BYOK",
        )
    if bool(byok_api_key) != bool(byok_base_url):
        raise HTTPException(422, "BYOK key and provider URL must be supplied together")
    if byok_base_url:
        from byok import validate_provider_base_url

        try:
            byok_base_url = validate_provider_base_url(byok_base_url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    try:
        mapping = propose_mapping(
            spec_id,
            model=payload.get("model"),
            api_key=byok_api_key,
            base_url=byok_base_url,
            top_k_evidence=payload.get("top_k_evidence", 10),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return mapping


@app.post(
    "/mapping-specs/{spec_id}/approve",
    dependencies=[Depends(require_mapping_spec_access)],
)
def approve_mapping_spec_endpoint(
    spec_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Approve a proposed mapping specification."""
    try:
        spec = approve_mapping(
            spec_id,
            reviewer=str(user.id),
            notes=payload.get("notes"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "id": str(spec.id),
        "status": spec.status.value,
        "approved_by": spec.approved_by,
        "approved_at": spec.approved_at.isoformat() if spec.approved_at else None,
    }


@app.post(
    "/mapping-specs/{spec_id}/reject",
    dependencies=[Depends(require_mapping_spec_access)],
)
def reject_mapping_spec_endpoint(
    spec_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Reject a mapping specification."""
    try:
        spec = reject_mapping(
            spec_id,
            reason=payload.get("reason", ""),
            reviewer=user.email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"id": str(spec.id), "status": spec.status.value}


@app.patch(
    "/mapping-specs/{spec_id}/columns/{column_id}",
    dependencies=[Depends(require_mapping_spec_access)],
)
def update_mapping_column_endpoint(
    spec_id: uuid.UUID,
    column_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Update a single mapping column (reviewer+)."""
    from models import MappingColumn

    with get_session() as session:
        try:
            require_editable(session, spec_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        column = session.get(MappingColumn, column_id)
        if column is None or column.mapping_spec_id != spec_id:
            raise HTTPException(status_code=404, detail="Mapping column not found")

        if "transformation_logic" in payload:
            column.transformation_logic = payload["transformation_logic"]
        if "polars_expression" in payload:
            column.polars_expression = payload["polars_expression"]
        if "source_columns" in payload:
            column.source_columns_json = payload["source_columns"]
        if "tests" in payload:
            column.tests = payload["tests"]
        session.add(column)
        session.commit()
        session.refresh(column)
        return {
            "id": str(column.id),
            "target_table": column.target_table,
            "target_column": column.target_column,
            "transformation_logic": column.transformation_logic,
            "polars_expression": column.polars_expression,
            "tests": column.tests,
        }


@app.post(
    "/mapping-specs/{spec_id}/revisions",
    dependencies=[Depends(require_mapping_spec_access)],
)
def create_mapping_revision_endpoint(
    spec_id: uuid.UUID, user: Any = Depends(require_auth)
) -> dict[str, Any]:
    """Fork a mapping into an unapproved draft with independent column IDs."""
    try:
        return create_mapping_revision(spec_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post(
    "/mapping-specs/{spec_id}/columns/{column_id}/feedback",
    dependencies=[Depends(require_mapping_spec_access)],
)
def save_mapping_feedback_endpoint(
    spec_id: uuid.UUID,
    column_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, str]:
    """Persist reviewer feedback for one proposed mapping field."""
    try:
        feedback = save_mapping_feedback(
            spec_id,
            column_id,
            author_user_id=user.id,
            comment=str(payload.get("comment", "")),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"id": str(feedback.id), "status": "saved"}


@app.post(
    "/mapping-specs/{spec_id}/rerun",
    dependencies=[Depends(require_mapping_spec_access)],
)
def rerun_mapping_with_feedback_endpoint(
    spec_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, str]:
    """Create and propose a new mapping-spec revision using saved feedback."""
    try:
        revision_id = rerun_mapping_with_feedback(spec_id)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"id": str(revision_id), "status": "proposed"}


# ---------------------------------------------------------------------------
# Code generation and execution endpoints
# ---------------------------------------------------------------------------


@app.post(
    "/mapping-specs/{spec_id}/generate",
    dependencies=[Depends(require_mapping_spec_access)],
)
def generate_artifacts_endpoint(
    spec_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Generate Polars artifacts from an approved mapping spec."""
    if get_settings().candidate_worker_url:
        raise HTTPException(409, "Review an isolated candidate before publishing")
    output_folder, artifacts = generate_artifacts(spec_id)
    return {
        "spec_id": str(spec_id),
        "output_folder": str(output_folder),
        "artifacts": [
            {
                "id": str(a.id),
                "type": a.artifact_type,
                "file_path": a.file_path,
            }
            for a in artifacts
        ],
    }


@app.post(
    "/mapping-specs/{spec_id}/output-folder",
    dependencies=[Depends(require_mapping_spec_access)],
)
def generate_output_folder_endpoint(
    spec_id: uuid.UUID,
    payload: dict[str, Any] | None = None,
    user: Any = Depends(require_auth),
) -> None:
    """Direct legacy execution requests to the worker-backed run endpoint."""
    payload = payload or {}
    if "output_folder" in payload:
        raise HTTPException(422, "output_folder is server managed")
    raise HTTPException(
        409,
        f"Use POST /mapping-specs/{spec_id}/execute for worker-backed execution",
    )


@app.get(
    "/output-folders/{folder_id}/pipeline.py",
    dependencies=[Depends(require_output_folder_access)],
)
def get_generated_pipeline_py(
    folder_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> PlainTextResponse:
    """Return the generated single-file Polars pipeline for human review."""
    try:
        filename = get_generated_artifact_filename(folder_id, "pipeline")
        content = get_artifact_store().read_artifact(folder_id, filename)
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="generated pipeline not found",
        ) from None
    return PlainTextResponse(content.decode("utf-8"), media_type="text/x-python")


@app.get(
    "/output-folders/{folder_id}/mapping.json",
    dependencies=[Depends(require_output_folder_access)],
)
def get_generated_mapping_json(
    folder_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Return the generated mapping.json for human review."""
    try:
        filename = get_generated_artifact_filename(folder_id, "mapping")
        content = get_artifact_store().read_artifact(folder_id, filename)
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="generated mapping not found",
        ) from None
    return cast(dict[str, Any], json.loads(content))


@app.get(
    "/output-folders/{folder_id}/results.csv",
    dependencies=[Depends(require_output_folder_access)],
)
def get_generated_results_csv(
    folder_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> Response:
    """Return the generated results.csv for human review."""
    try:
        filename = get_generated_artifact_filename(folder_id, "results")
        content = get_artifact_store().read_artifact(folder_id, filename)
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="generated results not found",
        ) from None
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get(
    "/output-folders/{folder_id}/tables/{table_name}.csv",
    dependencies=[Depends(require_output_folder_access)],
)
def get_generated_table_csv(
    folder_id: uuid.UUID,
    table_name: str,
    user: Any = Depends(require_auth),
) -> Response:
    """Download one target table when a mapping produces multiple CSVs."""
    if Path(table_name).name != table_name or table_name in {".", ".."}:
        raise HTTPException(404, "Target table not found")
    mapping = get_mapping_review(folder_id)
    if table_name not in {
        table["name"] for table in mapping["target_schema_json"].get("tables", [])
    }:
        raise HTTPException(404, "Target table not found")
    filename = f"{table_name}.csv"
    try:
        content = get_artifact_store().read_artifact(folder_id, filename)
    except FileNotFoundError:
        raise HTTPException(404, "Target table CSV not found") from None
    return Response(content=content, media_type="text/csv")


@app.post(
    "/mapping-specs/{spec_id}/execute",
    dependencies=[Depends(require_mapping_spec_access)],
)
def execute_pipeline(
    spec_id: uuid.UUID,
    payload: dict[str, Any] | None = None,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Execute the Polars transformation pipeline for an approved spec."""
    payload = payload or {}
    if "output_folder" in payload:
        raise HTTPException(422, "output_folder is server managed")
    try:
        run_id = execute_candidate(spec_id, str(user.id))
        candidate = next(
            item
            for item in get_candidates(spec_id)
            if item.result.get("publishing_run_id") == str(run_id)
        )
        output_names = candidate.result.get("outputs", [])
        return {
            "execution_run_id": str(run_id),
            "spec_id": str(spec_id),
            "status": "success",
            "review_status": "pending",
            "target_environment": payload.get("target_environment", "local"),
            "csv_paths": {
                Path(name).stem: str(get_artifact_store().folder(spec_id) / name)
                for name in output_names
            },
        }
    except PipelineExecutionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except WorkerUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CandidateSupersededError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=500, detail="Pipeline request failed; review server diagnostics"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post(
    "/mapping-specs/{spec_id}/candidates",
    dependencies=[Depends(require_mapping_spec_access)],
)
def prepare_pipeline_candidate(
    spec_id: uuid.UUID, user: Any = Depends(require_auth)
) -> dict[str, Any]:
    """Run no more than three isolated previews before requesting code review."""
    try:
        candidate = prepare_candidate(spec_id)
    except WorkerUnavailableError as exc:
        raise HTTPException(503, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    return {
        "id": str(candidate.id),
        "attempt": candidate.attempt,
        "status": candidate.status,
    }


@app.get(
    "/mapping-specs/{spec_id}/candidates",
    dependencies=[Depends(require_mapping_spec_access)],
)
def list_pipeline_candidates(
    spec_id: uuid.UUID, user: Any = Depends(require_auth)
) -> list[dict[str, Any]]:
    """Return candidate code and preview results for authorized human review."""
    return [
        {
            "id": str(item.id),
            "attempt": item.attempt,
            "status": item.status,
            "mode": item.mode,
            "script": item.script,
            "source_hashes": item.source_hashes,
            "result": item.result,
        }
        for item in get_candidates(spec_id)
    ]


@app.post(
    "/mapping-specs/{spec_id}/candidates/{candidate_id}/approve",
    dependencies=[Depends(require_mapping_spec_access)],
)
def approve_pipeline_candidate(
    spec_id: uuid.UUID,
    candidate_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, str]:
    """Explicitly approve reviewed code and publish only its previewed output."""
    try:
        run_id = approve_candidate(spec_id, candidate_id, str(user.id))
    except (CandidateSupersededError, ValueError) as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    return {"execution_run_id": str(run_id)}


@app.post(
    "/mapping-specs/{spec_id}/candidates/{candidate_id}/reconcile",
    dependencies=[Depends(require_mapping_spec_access)],
)
def reconcile_pipeline_candidate(
    spec_id: uuid.UUID,
    candidate_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, str]:
    """Finish or roll back a publication interrupted by a crash or timeout."""
    try:
        run_id = reconcile_candidate(spec_id, candidate_id, str(user.id))
    except (CandidateSupersededError, ValueError) as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    return {"execution_run_id": str(run_id)}


@app.get(
    "/execution-runs/{run_id}",
    dependencies=[Depends(require_execution_run_access)],
)
def get_execution_run(
    run_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Fetch an execution run with validation results."""
    try:
        review = get_result_review(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    run = review["run"]
    return {
        "id": str(run.id),
        "mapping_spec_id": str(run.mapping_spec_id),
        "status": run.status.value,
        "review_status": run.review_status.value,
        "reviewed_by_user_id": str(run.reviewed_by_user_id)
        if run.reviewed_by_user_id
        else None,
        "reviewed_at": run.reviewed_at.isoformat() if run.reviewed_at else None,
        "review_reason": run.review_reason,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "validation_results": [
            {
                "id": str(result.id),
                "test_name": result.test_name,
                "severity": result.severity,
                "passed": result.passed,
                "details": result.details,
            }
            for result in review["validation_results"]
        ],
    }


@app.get("/execution-runs")
def list_execution_runs_endpoint(
    user: Any = Depends(require_auth),
    spec_id: uuid.UUID | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List execution runs, optionally filtered by spec or status."""
    from models import Client, ExecutionRun, OrganizationMembership
    from sqlmodel import select

    with get_session() as session:
        statement = select(ExecutionRun).order_by(
            cast(Any, ExecutionRun.started_at).desc()
        )
        if spec_id:
            spec = get_mapping_spec(session, spec_id)
            if spec is None:
                raise HTTPException(404, "Mapping spec not found")
            require_client_membership(session, user, spec.client_id)
            statement = statement.where(ExecutionRun.mapping_spec_id == spec_id)
        elif not AUTH_BYPASS_LOCAL:
            statement = (
                statement.join(Client, cast(Any, Client.id) == ExecutionRun.client_id)
                .join(
                    OrganizationMembership,
                    cast(Any, OrganizationMembership.organization_id)
                    == Client.organization_id,
                )
                .where(
                    OrganizationMembership.user_id == user.id,
                    cast(Any, OrganizationMembership.revoked_at).is_(None),
                )
            )
        if status:
            statement = statement.where(ExecutionRun.status == status)
        runs = session.exec(statement.limit(limit)).all()
        return [
            {
                "id": str(r.id),
                "mapping_spec_id": str(r.mapping_spec_id),
                "status": r.status.value,
                "review_status": r.review_status.value,
                "target_environment": r.target_environment,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in runs
        ]


@app.post(
    "/execution-runs/{run_id}/approve",
    dependencies=[Depends(require_execution_run_access)],
)
def approve_execution_run_endpoint(
    run_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Publish an execution run (approver only)."""
    try:
        run = approve_result(run_id, reviewer_user_id=user.id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "id": str(run.id),
        "status": run.status.value,
        "review_status": run.review_status.value,
        "reviewed_by_user_id": str(run.reviewed_by_user_id),
        "reviewed_at": run.reviewed_at.isoformat() if run.reviewed_at else None,
    }


@app.post(
    "/execution-runs/{run_id}/reject",
    dependencies=[Depends(require_execution_run_access)],
)
def reject_execution_run_endpoint(
    run_id: uuid.UUID,
    payload: dict[str, Any],
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Reject an execution run and return it for correction."""
    try:
        reject_result(run_id, payload.get("reason", ""), reviewer_user_id=user.id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"id": str(run_id), "status": "success", "review_status": "rejected"}


# ---------------------------------------------------------------------------
# Audit and lineage endpoints
# ---------------------------------------------------------------------------


@app.get("/audit-log")
def query_audit_log(
    entity_type: str | None = Query(None),
    entity_id: uuid.UUID | None = Query(None),
    event_type: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    user: Any = Depends(require_admin),
) -> list[dict[str, Any]]:
    """Query the append-only audit log."""
    from models import AuditLog as ALModel

    with get_session() as session:
        statement = __import__("sqlmodel").select(ALModel)
        if entity_type:
            statement = statement.where(ALModel.entity_type == entity_type)
        if entity_id:
            statement = statement.where(ALModel.entity_id == entity_id)
        if event_type:
            statement = statement.where(ALModel.event_type == event_type)
        statement = statement.order_by(cast(Any, ALModel.recorded_at).desc()).limit(
            limit
        )
        logs = session.exec(statement).all()
        return [
            {
                "id": str(log.id),
                "event_type": log.event_type,
                "entity_type": log.entity_type,
                "entity_id": str(log.entity_id),
                "actor": log.actor,
                "payload": log.payload,
                "recorded_at": log.recorded_at.isoformat(),
            }
            for log in logs
        ]


@app.get(
    "/lineage/staging-columns/{staging_column_id}",
    dependencies=[Depends(require_staging_column_access)],
)
def get_staging_column_lineage(
    staging_column_id: uuid.UUID,
    user: Any = Depends(require_auth),
) -> dict[str, Any]:
    """Return full provenance for a published staging column."""
    from db_ops import get_lineage_for_staging_column

    with get_session() as session:
        return get_lineage_for_staging_column(session, staging_column_id)
