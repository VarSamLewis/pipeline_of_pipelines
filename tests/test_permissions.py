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
    import ui
    from db_ops import get_session
    from models import MappingSpec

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
        organization = Organization(name="Another tenant")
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
