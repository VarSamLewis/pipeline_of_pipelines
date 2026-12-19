"""UI and API share the two-role policy without weakening tenant isolation."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def member_context(client, registered_client, monkeypatch):
    import access_control
    import auth_service
    from db_ops import get_session
    from models import (
        MappingColumn,
        MappingSpec,
        MappingSpecStatus,
        OrganizationMembership,
        PlatformRole,
        User,
    )
    from routers import api

    with get_session() as session:
        user = User(
            external_user_id=f"member-{uuid.uuid4()}",
            email=f"member-{uuid.uuid4()}@example.com",
            platform_role=PlatformRole.USER,
        )
        session.add(user)
        session.flush()
        session.add(
            OrganizationMembership(
                user_id=user.id,
                organization_id=uuid.UUID(registered_client["organization_id"]),
            )
        )
        spec = MappingSpec(
            client_id=uuid.UUID(registered_client["id"]),
            status=MappingSpecStatus.PROPOSED,
            target_schema_json={
                "tables": [{"name": "records", "columns": [{"name": "id"}]}]
            },
        )
        session.add(spec)
        session.flush()
        session.add(
            MappingColumn(
                mapping_spec_id=spec.id,
                target_table="records",
                target_column="id",
            )
        )
        session.commit()
        session.refresh(user)
        session.refresh(spec)
    monkeypatch.setattr(auth_service, "AUTH_BYPASS_LOCAL", False)
    monkeypatch.setattr(access_control, "AUTH_BYPASS_LOCAL", False)
    monkeypatch.setattr(api, "AUTH_BYPASS_LOCAL", False)
    monkeypatch.setitem(
        client.app.dependency_overrides, auth_service.require_auth, lambda: user
    )
    monkeypatch.setitem(
        client.app.dependency_overrides, auth_service.require_ui_auth, lambda: user
    )
    return user, spec, registered_client


@pytest.mark.parametrize("interface", ["api", "browser"])
def test_members_can_approve_in_both_interfaces(
    client: TestClient, member_context, monkeypatch, interface: str
) -> None:
    from db_ops import get_session
    from models import MappingSpec
    from routers import web as ui

    user, spec, _ = member_context
    if interface == "api":
        response = client.post(
            f"/mapping-specs/{spec.id}/approve", json={"reviewer": "spoofed actor"}
        )
        assert response.status_code == 200, response.text
    else:
        monkeypatch.setattr(ui, "execute_candidate", lambda *_args: uuid.uuid4())
        response = client.post(f"/mapping/{spec.id}/confirm", follow_redirects=False)
        assert response.status_code == 303, response.text
    with get_session() as session:
        assert session.get(MappingSpec, spec.id).approved_by == str(user.id)


def test_members_cannot_manage_users_even_through_services(
    client: TestClient, member_context
) -> None:
    from workflow import invite_organization_reviewer

    user, _, registered = member_context
    assert client.get("/admin/users").status_code == 403
    response = client.post(
        "/settings/invitations",
        data={
            "organization_id": registered["organization_id"],
            "email": "new@example.com",
        },
    )
    assert response.status_code == 403
    assert "Invite user" not in client.get("/settings").text
    with pytest.raises(PermissionError, match="Admin"):
        invite_organization_reviewer(
            uuid.UUID(registered["organization_id"]), "new@example.com", user
        )


def test_members_can_manage_their_provider_but_not_other_organizations(
    client: TestClient, member_context
) -> None:
    from db_ops import get_session
    from models import Client, MappingSpec, Organization

    _, _, registered = member_context
    response = client.post(
        f"/settings/{registered['organization_id']}/api-key",
        data={
            "api_key": "member-provider-key",
            "provider_base_url": "https://api.openai.com/v1",
        },
    )
    assert response.status_code == 200
    with get_session() as session:
        organization = Organization(name=f"Another tenant {uuid.uuid4()}")
        session.add(organization)
        session.flush()
        other_client = Client(name="Another client", organization_id=organization.id)
        session.add(other_client)
        session.flush()
        spec = MappingSpec(client_id=other_client.id)
        session.add(spec)
        session.commit()
        session.refresh(spec)
        session.refresh(organization)
    assert client.get(f"/mapping-specs/{spec.id}").status_code == 403
    assert client.get(f"/mapping/{spec.id}").status_code == 403
    response = client.post(
        f"/settings/{organization.id}/api-key",
        data={
            "api_key": "wrong-tenant",
            "provider_base_url": "https://api.openai.com/v1",
        },
    )
    assert response.status_code == 403


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("interface", ["api", "browser"])
def test_result_review_preserves_execution_truth(
    client: TestClient, member_context, decision: str, interface: str
) -> None:
    from datetime import UTC, datetime

    from db_ops import get_session
    from models import ExecutionRun, ExecutionStatus

    user, spec, registered = member_context
    finished = datetime.now(UTC).replace(tzinfo=None)
    with get_session() as session:
        run = ExecutionRun(
            client_id=spec.client_id,
            mapping_spec_id=spec.id,
            organization_id=uuid.UUID(registered["organization_id"]),
            status=ExecutionStatus.SUCCESS,
            finished_at=finished,
        )
        session.add(run)
        session.commit()
        session.refresh(run)
    if interface == "api":
        path = f"/execution-runs/{run.id}/{decision}"
        response = client.post(path, json={"reason": "Business mismatch"})
        assert response.status_code == 200, response.text
    else:
        action = "confirm" if decision == "approve" else "reject"
        path = f"/results/{run.id}/{action}"
        response = client.post(
            path, data={"reason": "Business mismatch"}, follow_redirects=False
        )
        assert response.status_code == (200 if decision == "approve" else 303)
    actual = client.get(f"/execution-runs/{run.id}").json()
    assert actual["status"] == "success"
    assert actual["review_status"] == (
        "approved" if decision == "approve" else "rejected"
    )
    assert actual["finished_at"] == finished.isoformat()
    assert actual["reviewed_by_user_id"] == str(user.id)
    assert actual["reviewed_at"]
    if decision == "reject":
        assert actual["review_reason"] == "Business mismatch"
    # A retry cannot overwrite the original decision metadata.
    repeated = client.post(
        f"/execution-runs/{run.id}/{decision}", json={"reason": "different"}
    )
    assert repeated.status_code == 200
    assert client.get(f"/execution-runs/{run.id}").json() == actual
    opposite = "reject" if decision == "approve" else "approve"
    assert (
        client.post(f"/execution-runs/{run.id}/{opposite}", json={}).status_code == 422
    )


@pytest.mark.parametrize(
    "status", ["pending", "running", "failed", "timed_out", "cancelled"]
)
def test_unsuccessful_executions_cannot_be_reviewed(
    client: TestClient, member_context, status: str
) -> None:
    from db_ops import get_session
    from models import ExecutionRun, ExecutionStatus

    _, spec, _ = member_context
    with get_session() as session:
        run = ExecutionRun(
            client_id=spec.client_id,
            mapping_spec_id=spec.id,
            status=ExecutionStatus(status),
        )
        session.add(run)
        session.commit()
        session.refresh(run)
    for decision in ("approve", "reject"):
        response = client.post(f"/execution-runs/{run.id}/{decision}", json={})
        assert response.status_code == 422, response.text
    assert client.post(f"/results/{run.id}/confirm").status_code == 422
    actual = client.get(f"/execution-runs/{run.id}").json()
    assert actual["status"] == status
    assert actual["review_status"] == "pending"
    assert actual["reviewed_at"] is None
